"""Synthetic store trees can exceed Console limits without relaxing archive safety."""

import io
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from msdial_app import archives
from msdial_app.diagnostic_paths import extended_path
from msdial_app.download_store import DownloadStore, unlink_tree


class StoreLongPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(lambda: archives._remove_tree(self.root))
        self.member = "/".join(["folder" * 8] * 6 + ["run.d", "AcqData", "method.m", "data.bin"])
        self.assertGreater(len(self.member), 300)

    def archive(self, entries):
        path = self.root / "bundle.zip"
        with zipfile.ZipFile(path, "w") as handle:
            for name, content in entries:
                handle.writestr(name, content)
        return path

    def test_long_member_extracts_verifies_moves_and_keeps_the_reader(self):
        archive = self.archive([(self.member, b"complete method")])
        destination = self.root / "x"
        with patch.object(archives, "find_sevenzip", side_effect=AssertionError("reader changed")):
            record = archives.extract_archive(archive, destination, allow_long_paths=True,
                                              listing_directory=self.root / "provenance")
        self.assertEqual("zipfile", record["reader"])
        moved = self.root / "t"
        os.replace(extended_path(destination, always=True), extended_path(moved, always=True))
        self.assertEqual(b"complete method", Path(extended_path(moved / self.member)).read_bytes())
        self.assertEqual(1, archives._verify_tree(moved, {self.member.casefold(): 15}, [], "test")["files"])
        self.assertTrue(record["crc_verified"])
        self.assertEqual(archives.file_sha256(archive), record["archive_sha256"])
        listing = Path(record["members_tsv"]["path"])
        self.assertIn(self.member, listing.read_text(encoding="utf-8"))
        # Verification must see deep members, not silently omit them when walking a plain root.
        Path(extended_path(moved / self.member)).write_bytes(b"changed")
        with self.assertRaisesRegex(archives.ArchiveError, "wrong size"):
            archives._verify_tree(moved, {self.member.casefold(): 15}, [], "test")

    def test_store_inventory_reuse_and_removal_include_long_members(self):
        archive = self.archive([(self.member, b"vendor method")])
        payload = archive.read_bytes()
        store = DownloadStore(self.root / "workspace", "metabolomics_workbench", "ST000001")

        class Fetcher:
            def fetch(self, url, destination, progress_callback=None):
                destination.write_bytes(payload)
                return {}

        def extract(source, staging):
            staging.rmdir()
            return archives.extract_archive(source, staging, allow_long_paths=True)

        first = store.fetch_or_reuse("https://example.org/bundle.zip", "bundle.zip", unit_id="a",
                                    fetcher=Fetcher(), extract=extract)
        self.assertEqual(1, store.entry(first["object_id"])["tree"]["files"])
        self.assertTrue(store.verify_members(first["object_id"])["intact"])
        second = store.fetch_or_reuse("https://example.org/bundle.zip", "bundle.zip", unit_id="b",
                                     fetcher=Fetcher(), extract=extract)
        self.assertEqual("reused", second["action"])
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertTrue(unlink_tree(store.object_directory(first["object_id"]) / "t")["complete"])

    def test_tar_over_300_characters(self):
        archive = self.root / "bundle.tar"
        with tarfile.open(archive, "w") as handle:
            info = tarfile.TarInfo(self.member)
            info.size = 4
            handle.addfile(info, io.BytesIO(b"data"))
        record = archives.extract_archive(archive, self.root / "tar", allow_long_paths=True)
        self.assertEqual(b"data", Path(extended_path(self.root / "tar" / self.member)).read_bytes())
        self.assertEqual(1, record["tree"]["files"])
        with self.assertRaises(archives.ArchiveError) as caught:
            archives.extract_archive(archive, self.root / "refused")
        self.assertIn("path_too_long", [row["reason"] for row in caught.exception.rejected])

    def test_real_sevenzip_long_and_plain_output_argument(self):
        tool = archives.find_sevenzip()
        if not tool:
            self.skipTest("7-Zip not installed; no download")
        source = self.root / "source"
        deep = Path(extended_path(source / self.member))
        deep.parent.mkdir(parents=True)
        deep.write_bytes(b"data")
        archive = self.root / "bundle.7z"
        subprocess.run([tool.executable, "a", str(archive), "."], cwd=extended_path(source),
                       check=True, capture_output=True)
        record = archives.extract_archive(archive, self.root / "seven", allow_long_paths=True)
        self.assertEqual(b"data", Path(extended_path(self.root / "seven" / self.member)).read_bytes())
        with self.assertRaises(archives.ArchiveError):
            archives.extract_archive(archive, self.root / "refused")
        short = self.archive([("sample.mzML", b"data")])
        record = archives.extract_archive(short, self.root / "plain", reader="sevenzip")
        self.assertFalse(any(arg.startswith("-o\\\\?\\") for arg in record["argv"]))

    def test_long_mode_preserves_all_unsafe_listing_guards(self):
        for name, reason in [("../evil", "parent_traversal"), ("C:/evil", "drive_path"),
                             ("ads:evil", "colon_in_name"), ("NUL.txt", "reserved_name"),
                             ("/evil", "absolute_path"), ("//host/share", "unc_path"),
                             ("trail. ", "trailing_dot_or_space")]:
            with self.subTest(name=name):
                archive = self.archive([(self.member, b"safe"), (name, b"unsafe")])
                with self.assertRaises(archives.ArchiveError) as caught:
                    archives.extract_archive(archive, self.root / "out", allow_long_paths=True)
                self.assertIn(reason, [item["reason"] for item in caught.exception.rejected])
                self.assertFalse((self.root / "out.partial").exists())
        archive = self.archive([("Folder/a", b"a"), ("folder/b", b"b")])
        with self.assertRaises(archives.ArchiveError) as caught:
            archives.extract_archive(archive, self.root / "out", allow_long_paths=True)
        self.assertEqual("case_duplicate", caught.exception.rejected[0]["reason"])
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive = self.archive([(link, "../outside")])
        with self.assertRaises(archives.ArchiveError) as caught:
            archives.extract_archive(archive, self.root / "out", allow_long_paths=True)
        self.assertEqual("symbolic_link", caught.exception.rejected[0]["reason"])

    def test_nested_long_archive_and_short_archive_use_existing_reader(self):
        nested = io.BytesIO()
        with zipfile.ZipFile(nested, "w") as handle:
            handle.writestr("sample.mzML", b"<mzML/>")
        member = self.member.rsplit("/", 4)[0] + "/nested.zip"
        archive = self.archive([(member, nested.getvalue())])
        record = archives.extract_archive(archive, self.root / "out", allow_long_paths=True)
        self.assertEqual(2, record["lineage"]["archives"])
        self.assertEqual("zipfile", record["nested"][0]["reader"])
        archive = self.archive([("sample.mzML", b"<mzML/>")])
        before = archives.extract_archive(archive, self.root / "short1")
        after = archives.extract_archive(archive, self.root / "short2", allow_long_paths=True)
        for key in ("reader", "tool", "tree", "archive_sha256", "crc_verified"):
            self.assertEqual(before[key], after[key])


if __name__ == "__main__":
    unittest.main()
