"""Whether a kept member is, in the download, the file that was approved.

The selection a person approves states the size and CRC32 of each kept member as its archive listing gave them
(curated_selection.selection_canonical). ``approved_contents`` puts them on the selection's rows, and
``check_kept_members`` compares them with what the lease unpacked, before anything of it is placed: a deposit whose
archives were exchanged after the approval would else give each sample another file, under every right name.

WHAT IS COMPARED. The size and the CRC32, each where the listing gives it. A vendor folder has neither of its own, so
it is held to the files the listing has in it: their number, total size, and one digest of their names, sizes and
CRC32. Not compared are a member the listing does not have, or gives neither for, and a vendor folder whose files are
repository files of their own (nothing says that the listing names them all). A converted input is compared by the file it
is converted from, because the comparison is of archive members.

NO ARCHIVE IS READ AGAIN FOR IT. The member listing of an extraction holds the CRC32 of the archive's own directory
(zip, 7z, rar), and the extraction, which wrote each file from its archive once, failed unless the file had it: that
entry says what a second reading would. A lease that finds the archive unpacked by another unit has the same listing.
A file is read only where the approved listing gives a CRC32 and the archive has none to compare it with (tar, a
compressed stream, a repository file outside any archive), and only where its size agrees.
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from .archives import _metadata_entry
from .curated_selection import CURATED_SELECTION_CONTENT_MISMATCH, CuratedSelectionError, _listed_member, _selection_member
from .diagnostic_paths import extended_path

_BLOCK = 64 * 1024 * 1024
_REPORTED = 50


def _key(path: Any) -> str:
    return "/".join(part for part in _selection_member(path).split("/") if part not in ("", ".")).casefold()


def _crc(value: Any) -> str | None:
    return str(value).strip().upper().zfill(8) if str(value or "").strip() else None


def _inside(path: str, wanted: set[str]) -> Iterator[tuple[str, str]]:
    """(each wanted path that ``path`` is, or lies below, and the rest of it: '' for the path itself)."""
    end = path.find("/")
    while end >= 0:
        if path[:end] in wanted:
            yield path[:end], path[end + 1:]
        end = path.find("/", end + 1)
    if path in wanted:
        yield path, ""


def _folder(parts: Iterable[tuple[str, int | None, str | None]], by: str = "") -> dict[str, Any] | None:
    """What the files (path inside the folder, size, CRC32) of a vendor folder are, or None where nothing says it.

    ``by`` is what the approved folder is known by; without it, what every file here gives. An empty file or folder is
    left out: listings differ in how they state one. A name outside ASCII counts by its content alone, since readers
    of one archive may decode it differently.
    """
    parts = [(name, size, crc) for name, size, crc in parts
             if size or (size is None and crc not in (None, "00000000"))]
    sized, summed = (all(part[index] is not None for part in parts) for index in (1, 2))
    by = by or "_and_".join(name for name, given in (("size", sized), ("crc32", summed)) if given)
    if not parts or not by:
        return None
    lines = sorted(f"{name if name.isascii() else ''}\t{size if 'size' in by else ''}\t{crc if 'crc32' in by else ''}"
                   for name, size, crc in parts)
    return {"files": len(parts), "size": sum(size for _name, size, _crc in parts) if sized else None,
            "compared_by": by, "content_sha256": hashlib.sha256("\n".join(lines).encode("ascii")).hexdigest()}


def approved_contents(
    listing: Mapping[str, Mapping[str, Any]], items: Iterable[tuple[str, str]]
) -> list[dict[str, Any] | None]:
    """What the listing gives for each kept item (member path, archive): {archive, size, crc32} of a file, as the
    selection's hash holds them; {archive, files, size, compared_by, content_sha256} of a vendor folder; None where it
    gives neither a size nor a CRC32."""
    items = [(_key(member), member, str(archive or "").strip()) for member, archive in items]
    wanted = {key for key, _member, _archive in items}
    folders: dict[str, dict[str, list[tuple[str, int | None, str | None]]]] = {}
    for path, row in listing.items():
        for folder, name in _inside(_key(path), wanted):
            if not name or _metadata_entry(path):
                continue
            for one in (row, *(row.get("other_archives") or {}).values()):
                held = folders.setdefault(folder, {}).setdefault(str(one.get("archive") or ""), [])
                held.append((name, one.get("size"), _crc(one.get("crc32"))))
    found: list[dict[str, Any] | None] = []
    for key, member, archive in items:
        if key in folders:
            names = list(folders[key])
            # A listing made before 2026-12-28 has "_" for every other character of the archive's name.
            for asked in (archive, re.sub(r"[^A-Za-z0-9._-]", "_", archive)):
                named = [name for name in names if name.casefold() == asked.casefold()]
                if named:
                    break
            chosen = named or (names if len(names) == 1 else [])
            content = _folder(folders[key][chosen[0]]) if chosen and chosen[0] else None
            found.append(content and {"archive": chosen[0], **content})
            continue
        row = _listed_member(listing, member, archive)
        size, crc = row.get("size"), _crc(row.get("crc32"))
        found.append(None if size is None and crc is None else
                     {"archive": row.get("archive"), "size": size, "crc32": crc})
    return found


class _File:
    """One file of the download: its archive by this unit's own name for it, the archive inside that one it lay in (or
    ''), where it is on disk now (None for an archive that was expanded), its size, and the CRC32 its archive's
    directory gives."""

    def __init__(self, number: int, archive: str, inner: str, path: Path | None, size: int, crc32: str | None) -> None:
        self.group, self.archive, self.inner, self.path, self.size = (number, inner), archive, inner, path, size
        self.crc32 = crc32 if size else "00000000"
        self.computed = False


def _downloaded(project: Any, downloads: list[dict[str, Any]], extractions: list[dict[str, Any]]) -> Iterator[tuple[str, _File]]:
    """(path as the archive or the repository names it, file) for every file the lease holds."""
    from .repository_reanalysis import _read_members_listing

    for number, record in enumerate(extractions):
        listing = record.get("members_tsv") or {}
        if not listing.get("path"):
            continue
        # The name the store gives the archive (archive_name, and the listing's rows) is that of the unit that fetched
        # these bytes first, and may be the one this unit has for another archive.
        stored = str(record.get("archive_name") or "")
        own = str(record.get("unit_archive_name") or stored)
        root = Path(str((record.get("store_extraction") or {}).get("tree") or record.get("destination") or ""))
        for row in _read_members_listing(Path(str(listing["path"]))):
            if row.get("type") != "file" or row.get("disposition") not in {"extracted", "expanded_archive"}:
                continue
            inner = "" if row["archive"] == stored else row["archive"]
            path = root.joinpath(*row["path"].split("/")) if row["disposition"] == "extracted" else None
            yield _key(row["path"]), _File(number, own, inner, path, int(row["size"]), _crc(row["crc32"]))
    listed = {str(item.url): str(item.name) for item in project.files}
    for item in downloads:
        if item.get("archive"):
            continue
        url = str(item.get("source_url") or "")
        # The listing names such a file by its place in the deposit: what follows the accession in its URL.
        below = urllib.parse.unquote(urllib.parse.urlsplit(url).path).partition(f"/{project.accession}/")[2]
        path = Path(str(item.get("cache_object_path") or item["path"]))
        yield _key(below or listed.get(url) or path.name), _File(-1, "", "", path, int(item["size_bytes"]), None)


def _crc32_of(path: Path, beat: Callable[[], None]) -> str:
    crc = 0
    with open(extended_path(path), "rb") as handle:
        while block := handle.read(_BLOCK):
            crc = zlib.crc32(block, crc)
            beat()
    return f"{crc:08X}"


def _told(content: Mapping[str, Any]) -> str:
    said = [f"{content['files']} files"] if "files" in content else []
    said += [f"{content['size']} bytes"] if content.get("size") is not None else []
    said += [f"CRC32 {content['crc32']}"] if content.get("crc32") else []
    said += [f"content {content['content_sha256'][:12]}"] if content.get("content_sha256") else []
    return ", ".join(said)


def _difference(item: Mapping[str, Any]) -> str:
    approved, listed_in = item["approved"], item["approved"].get("archive")
    where = "" if (listed_in or None) == item["archive"] else f" (as listed in {listed_in or 'no archive'})"
    return (f"{item['member_path']} of {item['archive'] or 'no archive'} was approved with {_told(approved)}{where}, "
            f"and the download holds {_told(item['found'])}")


def check_kept_members(
    project: Any,
    downloads: list[dict[str, Any]],
    extractions: list[dict[str, Any]],
    beat: Callable[[str], None] = lambda name: None,
) -> dict[str, int] | None:
    """Compare each kept member with the content it was approved with; None where the unit has none to compare.

    Raises CuratedSelectionError (curated_selection_content_mismatch), naming each member with its approved and found
    values, where one differs. Nothing is deleted: the download and what was unpacked of it stay as they are. Returns
    the counts the lease records: the members that match, those of them by size alone, those nothing was listed for,
    those the download does not have (the lease refuses such a unit itself), and where each compared CRC32 came from.
    """
    from .repository_reanalysis import _allowlist_forms

    selection = project.repository_metadata.get("curated_selection") or {}
    kept = [row for row in [*(selection.get("rows_kept") or []), *(selection.get("added_members_admitted") or [])]
            if isinstance(row, dict)]
    if not any(row.get("listed") for row in kept):
        return None
    counts = {"members": len(kept), "matched": 0, "by_size_only": 0, "not_compared": 0, "not_found": 0,
              "crc32_from_archive_directory": 0, "crc32_computed": 0, "crc32_bytes_read": 0}
    files = list(_downloaded(project, downloads, extractions))
    held: dict[str, dict[tuple[int, str, str], list[tuple[str, _File]]]] = {}
    # Under the listing's own path; else, as the lease admits its inputs, less its first folder.
    for forms in (lambda path: {path}, _allowlist_forms):
        missing = {_key(row.get("member_path")) for row in kept if row.get("listed")} - set(held)
        for path, file in files if missing else ():
            for form in forms(path):
                for key, name in _inside(form, missing):
                    place = (*file.group, path[:len(path) - len(form)])
                    held.setdefault(key, {}).setdefault(place, []).append((name, file))

    def crc_of(file: _File, member: str) -> str | None:
        if file.crc32 is None and file.path is not None:
            file.crc32, file.computed = _crc32_of(file.path, lambda: beat(member)), True
            counts["crc32_bytes_read"] += file.size
        return file.crc32

    def compare(approved: Mapping[str, Any], parts: list[tuple[str, _File]], member: str) -> tuple[dict[str, Any], bool, bool]:
        """(what the download holds, whether it is what was approved, whether a CRC32 said so)."""
        alone = parts[0][1] if len(parts) == 1 and not parts[0][0] else None
        if alone is not None:
            found: dict[str, Any] = {"archive": alone.archive or None, "size": alone.size, "crc32": alone.crc32}
            same = "files" not in approved and approved["size"] in (None, alone.size)
            if same and approved["crc32"]:
                found["crc32"] = crc_of(alone, member)
                same = found["crc32"] in (None, approved["crc32"])
            return found, same, bool(approved.get("crc32") and found["crc32"])
        by = str(approved.get("compared_by") or "size")
        rows = [(name, file) for name, file in parts if name and file.size]
        whole = _folder(((name, file.size, None) for name, file in rows), "size") or {"files": 0, "size": 0}
        if "crc32" in by and whole["files"] == approved["files"] and approved["size"] in (None, whole["size"]):
            for _name, file in rows:
                crc_of(file, member)
        whole = _folder(((name, file.size, file.crc32) for name, file in rows), by) or whole
        return ({"archive": parts[0][1].archive or None, **whole},
                "files" in approved and whole.get("content_sha256") == approved["content_sha256"], "crc32" in by)

    changed: list[dict[str, Any]] = []
    for row in kept:
        member, archive, approved = str(row.get("member_path") or ""), str(row.get("archive") or ""), row.get("listed")
        groups = list(held.get(_key(member), {}).values())
        if not approved or not groups:
            counts["not_found" if approved else "not_compared"] += 1
            continue
        for name in (lambda file: file.archive, lambda file: file.inner):
            named = [parts for parts in groups if name(parts[0][1]).casefold() == archive.casefold()]
            if named:
                groups = named
                break
        by_crc = True
        for parts in groups:
            found, same, summed = compare(approved, parts, member)
            by_crc = by_crc and summed
            if not same:
                changed.append({"member_path": member, "archive": archive or None, "approved": dict(approved), "found": found})
                break
            for _name, file in parts if summed else ():
                counts["crc32_computed" if file.computed else "crc32_from_archive_directory"] += bool(file.size)
        else:
            # A CRC32 without a size, of an archive that was expanded and is gone, compares with nothing.
            compared = by_crc or approved["size"] is not None
            counts["matched" if compared else "not_compared"] += 1
            counts["by_size_only"] += compared and not by_crc
    if changed:
        shown = "; ".join(_difference(item) for item in changed[:5])
        raise CuratedSelectionError(
            CURATED_SELECTION_CONTENT_MISMATCH,
            f"{len(changed)} of {len(kept)} member(s) the curated selection of {project.analysis_unit_id} keeps are not "
            f"what was approved: {shown}{'; ...' if len(changed) > 5 else ''}. The repository's files changed "
            "after they were listed for the triage, or the listing was of other files. Nothing was deleted. The unit "
            "has to be triaged again from what the repository holds now.",
            members=changed[:_REPORTED], member_count=len(changed),
        )
    return counts
