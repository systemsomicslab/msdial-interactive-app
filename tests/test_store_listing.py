"""Synthetic, offline store-listing contract, including metadata-only archive reads."""
import hashlib
import io
import os
import tarfile
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from msdial_app import archives, download_store as ds


def zip_bytes(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as handle:
        for name, data in files.items():
            handle.writestr(name, data)
    return out.getvalue()


class StoreListingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = ds.DownloadStore(self.root, "metabobank", "MTBKS220")

    def install(self, data=b"synthetic bytes", name="desktop.ini", relative=None, extract=False):
        url = "https://example.invalid/deposit/MTBKS220/" + (relative or "raw/sample.d/" + name)
        sha = hashlib.sha256(data).hexdigest()
        oid = sha[:16]
        directory = self.store.object_directory(oid)
        obj = directory / "obj" / name
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_bytes(data)
        key = self.store.url_key(url)
        entry = dict(schema=ds.OBJECT_SCHEMA, object_id=oid, name=name, size_bytes=len(data),
                     sha256=sha, md5=hashlib.md5(data).hexdigest(), state="ready",
                     installed_at="2026-12-17T00:00:00Z", urls=[dict(url=url, url_key=key, name=name)])
        rows = [ds._member_row(directory, obj)]
        if extract:
            entry["extraction"] = archives.extract_archive(
                obj, directory / "t", listing_directory=directory, archive_sha256=sha, allow_long_paths=True)
            tree_rows = [ds._member_row(directory, p) for p in ds._walk_files(directory / "t")]
            rows += tree_rows
            entry["tree"] = dict(path="t", files=len(tree_rows), bytes=sum(r["size"] for r in tree_rows))
        self.store._write_members(oid, rows)
        ds._write_json_atomic(self.store.entry_path(oid), entry)
        index = dict(schema=ds.INDEX_SCHEMA, url=url, url_key=key, object_id=oid, name=name,
                     validators={"etag": '"synthetic"', "content_length": len(data)})
        ds._write_json_atomic(self.store.index_path(key), index)
        return url, entry

    def listing(self, url, **kwargs):
        return ds.store_listing(self.root, "metabobank", "MTBKS220", url, **kwargs)

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob("*") if p.is_file()}

    def rewrite_listing(self, entry, transform):
        path = self.store.object_directory(entry["object_id"]) / ("archive-members-" + entry["sha256"][:12] + ".tsv")
        data = transform(path.read_text(encoding="utf-8")).encode()
        path.write_bytes(data)
        entry["extraction"]["members_tsv"]["sha256"] = hashlib.sha256(data).hexdigest()
        ds._write_json_atomic(self.store.entry_path(entry["object_id"]), entry)

    def test_zip_crc_metadata_only_and_read_only(self):
        url, entry = self.install(zip_bytes({"a.raw": b"raw", "dir/b.wiff": b"wiff"}), "sample.zip", extract=True)
        before = self.snapshot()
        original = Path.open

        def metadata_only(path, *args, **kwargs):
            if "/obj/" in path.as_posix() or "/t/" in path.as_posix():
                raise AssertionError("Raw-byte read for a CRC-bearing listing")
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "open", metadata_only):
            result = self.listing(url)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provenance"]["sha256"], entry["sha256"])
        self.assertEqual(result["provenance"]["method"], "download_store")
        self.assertEqual(result["members"][0]["crc32"], f"{zlib.crc32(b'raw'):08X}")
        self.assertNotIn("crc32_source", result["members"][0])
        self.assertEqual(before, self.snapshot())

    def test_7z_crc_metadata_fixture(self):
        # Metadata contract fixture: no 7z executable or external dependency required.
        url, entry = self.install(zip_bytes({"a.raw": b"raw"}), "source.zip", extract=True)
        directory = self.store.object_directory(entry["object_id"])
        (directory / "obj/source.zip").rename(directory / "obj/source.7z")
        entry["name"] = "source.7z"
        entry["extraction"]["archive_name"] = "source.7z"
        entry["urls"][0]["name"] = "source.7z"
        ds._write_json_atomic(self.store.entry_path(entry["object_id"]), entry)
        index = self.store.lookup(url)
        index["name"] = "source.7z"
        ds._write_json_atomic(self.store.index_path(self.store.url_key(url)), index)
        rows = ds._read_members(self.store.members_path(entry["object_id"]))
        rows[0]["path"] = "obj/source.7z"
        ds.DownloadStore._write_members(self.store, entry["object_id"], rows)
        self.rewrite_listing(entry, lambda text: text.replace("source.zip", "source.7z"))
        self.assertTrue(self.listing(url)["ok"])

    def test_tar_missing_crc_computed_without_writes(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as handle:
            item = tarfile.TarInfo("sample.raw")
            item.size = 3
            handle.addfile(item, io.BytesIO(b"raw"))
        url, _ = self.install(out.getvalue(), "sample.tar.gz", extract=True)
        before = self.snapshot()
        result = self.listing(url)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["members"][0]["crc32_source"], "computed")
        self.assertEqual(result["members"][0]["crc32"], f"{zlib.crc32(b'raw'):08X}")
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 3)
        self.assertEqual(result["provenance"]["crc32_bytes_read"], 3)
        self.assertTrue(result["provenance"]["complete_content_keys"])
        self.assertEqual(before, self.snapshot())

    def metadata_preview(self, url):
        original = Path.open

        def metadata_only(path, *args, **kwargs):
            if "/obj/" in path.as_posix() or "/t/" in path.as_posix():
                raise AssertionError("Preview tried to open raw/archive bytes")
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "open", metadata_only), mock.patch.object(
            zlib, "crc32", side_effect=AssertionError("Preview attempted CRC computation")
        ):
            return self.listing(url, compute_crc32=False)

    def test_tar_preview_denies_raw_open_and_reports_missing_keys(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as handle:
            for name, data in [("sample.raw", b"raw"), ("other.raw", b"other")]:
                item = tarfile.TarInfo(name)
                item.size = len(data)
                handle.addfile(item, io.BytesIO(data))
        url, _ = self.install(out.getvalue(), "sample.tar.gz", extract=True)
        before = self.snapshot()
        result = self.metadata_preview(url)
        self.assertTrue(result["ok"], result)
        for row in result["members"]:
            self.assertEqual((row["crc32"], row["crc32_source"]), ("", "not_computed"))
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 8)
        self.assertEqual(result["provenance"]["crc32_bytes_read"], 0)
        self.assertFalse(result["provenance"]["complete_content_keys"])
        self.assertFalse(result["provenance"]["object_hashes_verified"])
        self.assertEqual(before, self.snapshot())

    def test_nonarchive_preview_denies_raw_open_and_does_not_claim_hash_verification(self):
        url, _ = self.install(b"raw")
        before = self.snapshot()
        result = self.metadata_preview(url)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["members"][0]["path"], "raw/sample.d/desktop.ini")
        self.assertEqual((result["members"][0]["crc32"], result["members"][0]["crc32_source"]),
                         ("", "not_computed"))
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 3)
        self.assertEqual(result["provenance"]["crc32_bytes_read"], 0)
        self.assertFalse(result["provenance"]["complete_content_keys"])
        self.assertFalse(result["provenance"]["object_hashes_verified"])
        self.assertEqual(before, self.snapshot())
        complete = self.listing(url)
        self.assertTrue(complete["ok"], complete)
        self.assertTrue(complete["provenance"]["object_hashes_verified"])
        self.assertTrue(complete["provenance"]["complete_content_keys"])
        self.assertEqual(complete["provenance"]["crc32_bytes_read"], 3)

    def test_preview_preserves_existing_crc_case_and_counts_only_missing_bytes(self):
        url, entry = self.install(zip_bytes({"a.raw": b"raw", "b.raw": b"other"}), "sample.zip", extract=True)
        existing = f"{zlib.crc32(b'raw'):08x}"
        self.rewrite_listing(entry, lambda text: text.replace(existing.upper(), existing).replace(
            f"{zlib.crc32(b'other'):08X}", ""))
        result = self.metadata_preview(url)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["members"][0]["crc32"], existing)
        self.assertNotIn("crc32_source", result["members"][0])
        self.assertEqual(result["members"][1]["crc32"], "")
        self.assertEqual(result["members"][1]["crc32_source"], "not_computed")
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 5)
        self.assertFalse(result["provenance"]["complete_content_keys"])

    def test_zero_byte_preview_does_not_invent_zero_crc(self):
        url, _ = self.install(b"")
        result = self.metadata_preview(url)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["members"][0]["crc32"], "")
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 0)
        self.assertFalse(result["provenance"]["complete_content_keys"])

    def test_preview_keeps_readiness_identity_and_inventory_validation(self):
        url, entry = self.install()
        for change in [dict(state="collected"), dict(sha256="f" * 64), dict(size_bytes=1), dict(urls=[])]:
            ds._write_json_atomic(self.store.entry_path(entry["object_id"]), {**entry, **change})
            self.assertFalse(self.metadata_preview(url)["ok"])
        ds._write_json_atomic(self.store.entry_path(entry["object_id"]), entry)
        obj = self.store.object_directory(entry["object_id"]) / "obj" / entry["name"]
        before = obj.stat()
        os.utime(obj, ns=(before.st_atime_ns, before.st_mtime_ns + 1000000))
        self.assertFalse(self.metadata_preview(url)["ok"])

    def test_preview_complete_existing_keys_and_boolean_keyword_contract(self):
        url, _ = self.install(zip_bytes({"a.raw": b"raw"}), "sample.zip", extract=True)
        result = self.metadata_preview(url)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["provenance"]["complete_content_keys"])
        self.assertEqual(result["provenance"]["required_crc32_bytes"], 0)
        self.assertEqual(result["provenance"]["crc32_bytes_read"], 0)
        self.assertFalse(self.listing(url, compute_crc32="false")["ok"])
        with self.assertRaises(TypeError):
            ds.store_listing(self.root, "metabobank", "MTBKS220", url, False)

    def test_nested_archive_preserves_lineage_and_container(self):
        inner = zip_bytes({"sample.raw": b"raw"})
        url, _ = self.install(zip_bytes({"inner.zip": inner}), "outer.zip", extract=True)
        result = self.listing(url)
        self.assertTrue(result["ok"], result)
        container, member = result["members"]
        self.assertEqual(container["disposition"], "expanded_archive")
        self.assertEqual(container["size"], len(inner))
        self.assertEqual(container["crc32"], f"{zlib.crc32(inner):08X}")
        self.assertEqual((member["archive"], member["depth"], member["type"]), ("inner.zip", 2, "file"))

    def test_two_nonarchives_and_aliases_keep_url_path(self):
        url, entry = self.install()
        second, _ = self.install(b"different bytes", "analysis.tdf")
        alias = url.replace("sample.d", "other.d")
        index = self.store.lookup(url)
        index.update(url=alias, url_key=self.store.url_key(alias))
        ds._write_json_atomic(self.store.index_path(self.store.url_key(alias)), index)
        entry["urls"].append(dict(url=alias, url_key=self.store.url_key(alias), name=entry["name"]))
        ds._write_json_atomic(self.store.entry_path(entry["object_id"]), entry)
        before = self.snapshot()
        for target, expected in [(url, "raw/sample.d/desktop.ini"), (alias, "raw/other.d/desktop.ini"),
                                 (second, "raw/sample.d/analysis.tdf")]:
            result = self.listing(target)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["members"][0]["path"], expected)
            self.assertEqual(result["members"][0]["crc32_source"], "computed")
        self.assertEqual(before, self.snapshot())

    def test_entry_identity_state_size_and_alias_refusals(self):
        url, entry = self.install()
        for change in [dict(state="collected"), dict(state="fetching"), dict(collected_at="today"),
                       dict(sha256="f" * 64), dict(size_bytes=1), dict(urls=[]), dict(name="../bad")]:
            with self.subTest(change=change):
                ds._write_json_atomic(self.store.entry_path(entry["object_id"]), {**entry, **change})
                self.assertFalse(self.listing(url)["ok"])

    def test_changed_index_and_bad_hash_refuse(self):
        url, entry = self.install()
        index = self.store.lookup(url)
        for change in [dict(object_id="f" * 16), dict(url="https://wrong.invalid"), dict(name="other.ini")]:
            ds._write_json_atomic(self.store.index_path(self.store.url_key(url)), {**index, **change})
            self.assertFalse(self.listing(url)["ok"])
        ds._write_json_atomic(self.store.index_path(self.store.url_key(url)), index)
        path = self.store.object_directory(entry["object_id"]) / "obj" / entry["name"]
        before = path.stat()
        path.write_bytes(b"X" * before.st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(self.listing(url)["ok"])

    def test_listing_hash_size_and_unsafe_path_refusals(self):
        for bad in ["../evil", "/absolute.raw", "C:/evil.raw", "dir/../../evil", "dir\\evil", "good.raw"]:
            with self.subTest(path=bad):
                url, entry = self.install(zip_bytes({"good.raw": b"raw"}), "sample.zip", extract=True)
                self.rewrite_listing(entry, lambda text: text.replace("good.raw\tfile\t3", bad + "\tfile\t4"))
                self.assertFalse(self.listing(url)["ok"])
                # Repeated fixture uses the same object; remove only this synthetic tree for re-extraction.
                ds.unlink_tree(self.store.object_directory(entry["object_id"]) / "t")

    def test_listing_hash_tampering_and_inventory_traversal_refuse(self):
        url, entry = self.install(zip_bytes({"a.raw": b"raw"}), "sample.zip", extract=True)
        path = self.store.object_directory(entry["object_id"]) / ("archive-members-" + entry["sha256"][:12] + ".tsv")
        path.write_bytes(path.read_bytes() + b"changed")
        self.assertFalse(self.listing(url)["ok"])
        self.store.members_path(entry["object_id"]).write_text("path\tsize\tcrc\tmtime_ns\n../outside\t3\t\t1\n")
        self.assertFalse(self.listing(url)["ok"])

    def test_missing_store_does_not_create_anything(self):
        self.assertFalse(self.listing("https://example.invalid/MTBKS220/raw/x")["ok"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_concurrent_index_replacement_refuses_without_partial_members(self):
        url, _ = self.install()
        original = zlib.crc32

        def replace_index(data, crc=0):
            index = self.store.lookup(url)
            index["object_id"] = "f" * 16
            ds._write_json_atomic(self.store.index_path(self.store.url_key(url)), index)
            return original(data, crc)

        with mock.patch.object(zlib, "crc32", replace_index):
            result = self.listing(url)
        self.assertFalse(result["ok"])
        self.assertNotIn("members", result)

    def test_broken_nested_lineage_refuses(self):
        inner = zip_bytes({"sample.raw": b"raw"})
        url, entry = self.install(zip_bytes({"inner.zip": inner}), "outer.zip", extract=True)
        self.rewrite_listing(entry, lambda text: text.replace("\t2\tinner.zip\t", "\t2\tmissing.zip\t"))
        self.assertFalse(self.listing(url)["ok"])

    def test_tree_mtime_taint_refuses(self):
        url, entry = self.install(zip_bytes({"a.raw": b"raw"}), "sample.zip", extract=True)
        path = self.store.object_directory(entry["object_id"]) / "t/a.raw"
        details = path.stat()
        os.utime(path, ns=(details.st_atime_ns, details.st_mtime_ns + 1000000))
        self.assertFalse(self.listing(url)["ok"])

    def test_encoded_traversal_url_refuses(self):
        url, _ = self.install(relative="raw/%2e%2e/evil.ini")
        self.assertFalse(self.listing(url)["ok"])

    def test_nested_container_size_disagreement_refuses(self):
        inner = zip_bytes({"sample.raw": b"raw"})
        url, entry = self.install(zip_bytes({"inner.zip": inner}), "outer.zip", extract=True)
        entry["extraction"]["nested"][0]["archive_bytes"] += 1
        ds._write_json_atomic(self.store.entry_path(entry["object_id"]), entry)
        self.assertFalse(self.listing(url)["ok"])

    def test_reparse_point_refuses_before_opening_object(self):
        url, entry = self.install()
        original = ds._is_link_like
        obj = self.store.object_directory(entry["object_id"]) / "obj" / entry["name"]
        inode = obj.stat().st_ino
        with mock.patch.object(ds, "_is_link_like", side_effect=lambda st: st.st_ino == inode or original(st)):
            self.assertFalse(self.listing(url)["ok"])

    def test_malformed_late_row_does_not_compute_any_crc(self):
        url, entry = self.install(zip_bytes({"a.raw": b"raw"}), "sample.zip", extract=True)
        self.rewrite_listing(entry, lambda text: text.replace(f"{zlib.crc32(b'raw'):08X}", "") +
                             "../unsafe\tfile\t1\t\t\t1\tsample.zip\tunsafe\textracted\n")
        with mock.patch.object(zlib, "crc32", side_effect=AssertionError("Premature tree-byte read")):
            self.assertFalse(self.listing(url)["ok"])


if __name__ == "__main__":
    unittest.main()
