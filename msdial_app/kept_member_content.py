"""Whether a kept member is, in the download, the file that was approved.

The selection a person approves states the size and CRC32 of each kept member as its archive listing gave them
(curated_selection.selection_canonical). ``approved_contents`` puts them on the selection's rows, and
``check_kept_members`` compares them with what the lease unpacked, before anything of it is placed: a deposit whose
archives were exchanged after the approval would else give each sample another file, under every right name.

WHAT IS COMPARED. The size and the CRC32, each where the listing gives it. A vendor folder has neither of its own, so
it is held to the files the listing has in it: their number, total size, and one digest of their names, sizes and
CRC32. What a SCIEX reader opens with a kept .wiff or .wiff2 (travels_with_sciex_file: x.wiff.scan, x.timeseries.data)
is compared with it, by the rows the same listing has for it: the scan data of a .wiff are in its .wiff.scan. A converted
input is compared by the file it is converted from, because the comparison is of archive members.

WHAT IS NOT, AND WHY IS RECORDED (not_compared_because, on the kept item or in the lease's record). A member the
listing does not have, or gives neither value for; a vendor folder whose files are repository files of their own (nothing
says that the listing names them all); and one for which nothing says which archive a value belongs to: the selection
names none and several hold the member, or two archives have one name. Such a value may be right for a file that is not
the one compared, so a difference shows no change.

NO ARCHIVE IS READ AGAIN FOR IT. The member listing of an extraction holds the CRC32 of the archive's own directory
(zip, 7z, rar), and the extraction, which wrote each file from its archive once, failed unless the file had it: that
entry says what a second reading would. A lease that finds the archive unpacked by another unit has the same listing.
A file is read only where the approved listing gives a CRC32 and the archive has none to compare it with (tar, a
compressed stream, a repository file outside any archive), and only where its size agrees.
"""

from __future__ import annotations

import hashlib
import os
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

# not_compared_because, of a kept member and of a file read with it.
NOT_IN_LISTING = "not_in_listing"
NO_LISTED_VALUE = "no_size_or_crc32_listed"
# Several archives of the listing, or of the download, hold it, and nothing says which of them the value is of.
ARCHIVE_NOT_TOLD = "archive_not_told"
FILES_OF_THEIR_OWN = "repository_files_of_their_own"
# Only a CRC32 is listed, and the download has none: an archive without them, expanded inside another and gone.
NO_CRC32_TO_COMPARE = "no_crc32_in_the_download"
# The approved selection was put together by a version that did not put the listed values on it (before 0.5.88).
SELECTION_HAS_NO_VALUES = "selection_has_no_listed_values"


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


def _read_with(paths: Iterable[str], kept: Iterable[str]) -> dict[str, list[str]]:
    """{each kept .wiff or .wiff2: those of ``paths`` that its reader opens with it (travels_with_sciex_file)}."""
    from .repository_reanalysis import SCIEX_SUFFIXES, travels_with_sciex_file

    wanted = {path for path in kept if path.endswith(SCIEX_SUFFIXES)}
    found: dict[str, list[str]] = {}
    for path in paths if wanted else ():
        folder, slash, name = path.rpartition("/")
        parts = name.split(".")
        stems = (".".join(parts[:end]) for end in range(1, len(parts)))
        for primary in {one for stem in stems for one in (stem, *(stem + suffix for suffix in SCIEX_SUFFIXES))}:
            if folder + slash + primary in wanted and travels_with_sciex_file(name, primary):
                found.setdefault(folder + slash + primary, []).append(path)
    return found


def _named(things: Iterable[Any], archive: Any, name: Callable[[Any], Any] = str) -> list[Any]:
    """Those of ``things`` whose archive (``name`` of each) is ``archive``. A listing made before 2026-12-28 has "_" for
    every other character of an archive's name, which counts where no name is the same."""
    things = list(things)
    for form in (lambda text: str(text or "").casefold(), _plain):
        found = [thing for thing in things if form(name(thing)) == form(archive)]
        if found:
            return found
    return []


def _plain(archive: Any) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(archive or "")).casefold()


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


def _listed_file(listing: Mapping[str, Mapping[str, Any]], path: str, archive: str) -> tuple[dict[str, Any] | None, str]:
    """({archive, size, crc32} the listing gives a file, as the selection's hash holds them; or None, and why not)."""
    first = listing.get(_selection_member(path).casefold())
    if not first:
        return None, NOT_IN_LISTING
    row = _listed_member(listing, path, archive)
    content = {"archive": row.get("archive"), "size": row.get("size"), "crc32": _crc(row.get("crc32"))}
    others = [] if archive else (first.get("other_archives") or {}).values()
    if not row or row.get("contents_differ") or any(
            (one.get("size"), _crc(one.get("crc32"))) != (content["size"], content["crc32"]) for one in others):
        return None, ARCHIVE_NOT_TOLD
    return (None, NO_LISTED_VALUE) if content["size"] is None and content["crc32"] is None else (content, "")


def approved_contents(
    listing: Mapping[str, Mapping[str, Any]], items: Iterable[tuple[str, str]]
) -> list[dict[str, Any]]:
    """What each kept item (member path, archive) is held to, as fields of the item: ``listed``, or
    ``not_compared_because`` where the listing gives nothing to hold it to.

    ``listed`` is {archive, size, crc32} of a file, as the selection's hash holds them, and {archive, files, size,
    compared_by, content_sha256} of a vendor folder. A .wiff or .wiff2 has ``companions``, where the listing has files
    its reader opens with it: {member_path, archive, size, crc32} of each, or {member_path, not_compared_because}.
    """
    items = [(_key(member), _selection_member(member), str(archive or "").strip()) for member, archive in items]
    wanted = {key for key, _member, _archive in items}
    folders: dict[str, dict[str, list[tuple[str, int | None, str | None]]]] = {}
    differing: set[tuple[str, str]] = set()
    beside = _read_with(listing, wanted)
    for path, row in listing.items():
        for folder, name in _inside(_key(path), wanted):
            if not name or _metadata_entry(path):
                continue
            for one in (row, *(row.get("other_archives") or {}).values()):
                held = folders.setdefault(folder, {}).setdefault(str(one.get("archive") or ""), [])
                held.append((name, one.get("size"), _crc(one.get("crc32"))))
                if one.get("contents_differ"):
                    differing.add((folder, str(one.get("archive") or "")))
    found: list[dict[str, Any]] = []
    for key, member, archive in items:
        if key in folders:
            names = list(folders[key])
            chosen = _named(names, archive) or names
            content = _folder(folders[key][chosen[0]]) if len(chosen) == 1 else None
            why = (ARCHIVE_NOT_TOLD if len(chosen) > 1 or (key, chosen[0]) in differing
                   else FILES_OF_THEIR_OWN if not chosen[0] else "" if content else NO_LISTED_VALUE)
            found.append({"not_compared_because": why} if why else {"listed": {"archive": chosen[0], **content}})
            continue
        listed, why = _listed_file(listing, member, archive)
        if listed is None:
            found.append({"not_compared_because": why})
            continue
        companions = []
        for path in sorted(beside.get(key, ())):
            # A parsed listing has its paths case-folded; the member's own spelling is kept as far as it goes.
            same = len(os.path.commonprefix([member.casefold(), path]))
            shown = member[:same] + path[same:] if member[:same].casefold() == path[:same] else path
            content, why = _listed_file(listing, path, listed["archive"] or archive)
            companions.append({"member_path": shown, **(content or {"not_compared_because": why})})
        found.append({"listed": {**listed, **({"companions": companions} if companions else {})}})
    return found


class _File:
    """One file of the download: its path as the archive or the repository names it, its archive by this unit's own name
    for it, the archive inside that one it lay in (or ''), where it is on disk now (None for an archive that was
    expanded), its size, and the CRC32 its archive's directory gives."""

    def __init__(self, member: str, number: int, archive: str, inner: str, path: Path | None, size: int,
                 crc32: str | None) -> None:
        self.name, self.member, self.group = member, _key(member), (number, inner)
        self.archive, self.inner, self.path, self.size = archive, inner, path, size
        self.crc32 = crc32 if size else "00000000"
        self.computed = False


def _downloaded(project: Any, downloads: list[dict[str, Any]], extractions: list[dict[str, Any]]) -> Iterator[_File]:
    """Every file the lease holds."""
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
            yield _File(row["path"], number, own, inner, path, int(row["size"]), _crc(row["crc32"]))
    listed = {str(item.url): str(item.name) for item in project.files}
    for item in downloads:
        if item.get("archive"):
            continue
        url = str(item.get("source_url") or "")
        # The listing names such a file by its place in the deposit: what follows the accession in its URL.
        below = urllib.parse.unquote(urllib.parse.urlsplit(url).path).partition(f"/{project.accession}/")[2]
        path = Path(str(item.get("cache_object_path") or item["path"]))
        yield _File(below or listed.get(url) or path.name, -1, "", "", path, int(item["size_bytes"]), None)


def _crc32_of(path: Path, beat: Callable[[], None]) -> str:
    crc = 0
    with open(extended_path(path), "rb") as handle:
        while block := handle.read(_BLOCK):
            crc = zlib.crc32(block, crc)
            beat()
    return f"{crc:08X}"


def _told(content: Mapping[str, Any] | None) -> str:
    if content is None:
        return "no such file"
    said = [f"{content['files']} files"] if "files" in content else []
    said += [f"{content['size']} bytes"] if content.get("size") is not None else []
    said += [f"CRC32 {content['crc32']}"] if content.get("crc32") else []
    said += [f"content {content['content_sha256'][:12]}"] if content.get("content_sha256") else []
    return ", ".join(said)


def _difference(item: Mapping[str, Any]) -> str:
    member, companion, archive = item["member_path"], item.get("companion"), item["archive"]
    approved, listed_in = item["approved"], item["approved"].get("archive")
    of = f"{member} of {archive or 'no archive'}"
    another = item.get("listed_in_another_archive")
    return (
        f"{f'{companion}, which is read with {of},' if companion else of} was approved with {_told(approved)}"
        f"{f' (as listed in {listed_in})' if listed_in and not another and _plain(listed_in) != _plain(archive) else ''}"
        f", and the download holds {_told(item['found'])}"
        + (f" (the archive named is not the one listed: the listing has {companion or member} in {listed_in}, not in "
           f"{archive}, and the approved values are those of {listed_in})" if another else "")
    )


def _archive_of(parts: list[tuple[str, _File]]) -> str:
    return parts[0][1].archive


def _inner_of(parts: list[tuple[str, _File]]) -> str:
    return parts[0][1].inner


def _places(groups: list[Any], archive: str, listed_in: str) -> tuple[list[Any], list[Any]]:
    """(the places of the archive the member is from, the others of an item that names no archive).

    The archive is the one the item names, else the one the listing has it in: by this unit's own name, else by the name
    an archive inside another has. Where no place has either name, every place is as good as the next.
    """
    for name in (_archive_of, _inner_of) if archive or listed_in else (_archive_of,):
        named = _named(groups, archive or listed_in, name)
        if named:
            # An item of no archive that the listing has in none is a repository file of its own.
            return named, [] if archive or not listed_in else [
                parts for parts in groups if not any(parts is one for one in named)]
    return groups, []


def check_kept_members(
    project: Any,
    downloads: list[dict[str, Any]],
    extractions: list[dict[str, Any]],
    beat: Callable[[str], None] = lambda name: None,
) -> dict[str, Any] | None:
    """Compare each kept member with the content it was approved with; None where no listing was bound to the selection.

    Raises CuratedSelectionError (curated_selection_content_mismatch), naming each member, and the file read with it
    where that is what differs, with the approved and the found values. The comparison deletes nothing. Returns the
    counts the lease records: the members that match, those of them by size alone, those compared with nothing and why,
    those the download does not have (the lease refuses such a unit itself), where each compared CRC32 came from, and
    the same for the files read with a kept .wiff or .wiff2 (companions), where there are any.
    """
    from .repository_reanalysis import _allowlist_forms

    selection = project.repository_metadata.get("curated_selection") or {}
    kept = [row for row in [*(selection.get("rows_kept") or []), *(selection.get("added_members_admitted") or [])]
            if isinstance(row, dict)]
    if not any(row.get("listed") or row.get("not_compared_because") for row in kept) and not (
            kept and selection.get("selection_listing_entries")):
        return None
    counts: dict[str, Any] = {
        "members": len(kept), "matched": 0, "by_size_only": 0, "not_compared": 0, "not_found": 0,
        "crc32_from_archive_directory": 0, "crc32_computed": 0, "crc32_bytes_read": 0}
    companions: dict[str, Any] = {"files": 0, "matched": 0, "by_size_only": 0, "not_compared": 0, "not_found": 0}
    wanted = {_key(row.get("member_path")) for row in kept if row.get("listed")}
    files = list(_downloaded(project, downloads, extractions)) if wanted else []
    held: dict[str, dict[tuple[int, str, str], list[tuple[str, _File]]]] = {}
    # Under the listing's own path; else, as the lease admits its inputs, less its first folder.
    for forms in (lambda path: {path}, _allowlist_forms):
        missing = wanted - set(held)
        for file in files if missing else ():
            for form in forms(file.member):
                for key, name in _inside(form, missing):
                    place = (*file.group, file.member[:len(file.member) - len(form)])
                    held.setdefault(key, {}).setdefault(place, []).append((name, file))
    by_member: dict[str, list[_File]] = {}
    for file in files:
        by_member.setdefault(file.member, []).append(file)
    beside = _read_with(by_member, {file.member for places in held.values() for parts in places.values()
                                    for name, file in parts if not name})
    summed_files: set[_File] = set()

    def crc_of(file: _File) -> str | None:
        if file.crc32 is None and file.path is not None:
            file.crc32, file.computed = _crc32_of(file.path, lambda: beat(file.name)), True
            counts["crc32_bytes_read"] += file.size
        return file.crc32

    def compare(approved: Mapping[str, Any], parts: list[tuple[str, _File]]) -> tuple[dict[str, Any], bool, bool]:
        """(what the download holds, whether it is what was approved, whether a CRC32 said so)."""
        only = parts[0][1] if len(parts) == 1 and not parts[0][0] else None
        if only is not None:
            found: dict[str, Any] = {"archive": only.archive or None, "size": only.size, "crc32": only.crc32}
            same = "files" not in approved and approved["size"] in (None, only.size)
            if same and approved["crc32"]:
                found["crc32"] = crc_of(only)
                same = found["crc32"] in (None, approved["crc32"])
            return found, same, bool(approved.get("crc32") and found["crc32"])
        by = str(approved.get("compared_by") or "size")
        rows = [(name, file) for name, file in parts if name and file.size]
        whole = _folder(((name, file.size, None) for name, file in rows), "size") or {"files": 0, "size": 0}
        if "crc32" in by and whole["files"] == approved["files"] and approved["size"] in (None, whole["size"]):
            for _name, file in rows:
                crc_of(file)
        whole = _folder(((name, file.size, file.crc32) for name, file in rows), by) or whole
        return ({"archive": _archive_of(parts) or None, **whole},
                "files" in approved and whole.get("content_sha256") == approved["content_sha256"], "crc32" in by)

    def settle(
        approved: Mapping[str, Any], places: list[Any], others: Iterable[Any] = ()
    ) -> tuple[str, dict[str, Any] | None]:
        """("matched", "by_size_only", "changed" with what the download holds, or why it was compared with nothing).

        It is changed where the place that is known to be the member's differs, or, of several, none has the file. A
        vendor folder that several archives hold parts of may also be what was approved with all its parts together.
        """
        every = [compare(approved, parts) for parts in [*places, *others]]
        same = [one[1] for one in every]
        if not all(same) and "files" in approved and len(every) > 1:
            together = {name: (name, file) for parts in [*others, *places] for name, file in parts}
            whole = compare(approved, list(together.values()))
            every, same = ([whole], [True]) if whole[1] else (every, same)
        if not all(same):
            own = same[:len(places)]
            told = len({parts[0][1].group for parts in places}) == 1
            if all(own) or (not told and ("files" in approved or any(own))):
                return ARCHIVE_NOT_TOLD, None
            return "changed", every[own.index(False)][0]
        if not all(summed for _found, _same, summed in every):
            return ("by_size_only" if approved["size"] is not None else NO_CRC32_TO_COMPARE), None
        summed_files.update(file for parts in [*places, *others] for _name, file in parts if file.size)
        return "matched", None

    def tally(into: dict[str, Any], said: str) -> None:
        if said in ("matched", "by_size_only"):
            into["matched"] += 1
            into["by_size_only"] += said == "by_size_only"
        elif said == "not_found":
            into["not_found"] += 1
        else:
            into["not_compared"] += 1
            why = into.setdefault("not_compared_because", {})
            why[said] = why.get(said, 0) + 1

    def companions_of(approved: Mapping[str, Any], places: list[Any]) -> dict[str, Any] | None:
        """Compare what is read with a kept SCIEX file; the first that is not what was approved, else None."""
        primaries = [parts[0][1] for parts in places]
        groups = {file.group for file in primaries}
        there: dict[str, list[_File]] = {}
        for path in sorted({path for primary in primaries for path in beside.get(primary.member, ())}):
            there.setdefault(path.rpartition("/")[2], []).extend(by_member[path])
        for listed in approved.get("companions") or []:
            companions["files"] += 1
            found = there.pop(_key(listed["member_path"]).rpartition("/")[2], [])
            # Beside the member, in its own archive; one the listing has in another archive, in that one.
            same_archive = listed.get("archive") == approved.get("archive")
            own = [] if same_archive else (_named(found, listed.get("archive"), lambda file: file.archive)
                                           or _named(found, listed.get("archive"), lambda file: file.inner))
            own = own or [file for file in found if file.group in groups] or found
            if listed.get("not_compared_because"):
                said, holds = listed["not_compared_because"], None
            elif own:
                said, holds = settle(listed, [[("", file)] for file in own])
            else:
                # Its own archive no longer has it. A file, or an archive, that the unit does not download shows nothing.
                gone = same_archive and all(file.archive for file in primaries)
                said, holds = "changed" if gone else "not_found", None
            if said == "changed":
                return {"companion": listed["member_path"], "found": holds,
                        "approved": {name: listed[name] for name in ("archive", "size", "crc32")}}
            tally(companions, said)
        for _name in there:
            companions["files"] += 1
            tally(companions, NOT_IN_LISTING)
        return None

    changed: list[dict[str, Any]] = []
    for row in kept:
        member, archive, approved = str(row.get("member_path") or ""), str(row.get("archive") or ""), row.get("listed")
        groups = list(held.get(_key(member), {}).values())
        if not approved or not groups:
            tally(counts, "not_found" if approved else str(row.get("not_compared_because") or SELECTION_HAS_NO_VALUES))
            continue
        places, others = _places(groups, archive, str(approved.get("archive") or ""))
        said, holds = settle(approved, places, others)
        differs = ({"approved": {name: value for name, value in approved.items() if name != "companions"}, "found": holds}
                   if said == "changed" else companions_of(approved, places) if said in ("matched", "by_size_only") else None)
        if differs is None:
            tally(counts, said)
            continue
        # The listing may have the member in no archive of the name the item gives, nor in one inside it.
        listed_in = approved.get("archive")
        inside = [name for parts in places for name in (_inner_of(parts), _inner_of(parts).rpartition("/")[2])]
        another = (archive and listed_in and differs["approved"].get("archive") == listed_in
                   and _plain(listed_in) not in map(_plain, (archive, *inside)))
        changed.append({"member_path": member, "archive": archive or None, **differs,
                        **({"listed_in_another_archive": True} if another else {})})
    if changed:
        shown = "; ".join(_difference(item) for item in changed[:5])
        raise CuratedSelectionError(
            CURATED_SELECTION_CONTENT_MISMATCH,
            f"{len(changed)} of {len(kept)} member(s) the curated selection of {project.analysis_unit_id} keeps are not "
            f"what was approved: {shown}{'; ...' if len(changed) > 5 else ''}. The repository's files changed "
            "after they were listed for the triage, or the listing was of other files. The comparison itself deleted "
            "nothing; a campaign may discard a refused unit's raw data afterwards. The unit has to be triaged again from "
            "what the repository holds now.",
            members=changed[:_REPORTED], member_count=len(changed),
        )
    for file in summed_files:
        counts["crc32_computed" if file.computed else "crc32_from_archive_directory"] += 1
    return {**counts, **({"companions": companions} if companions["files"] else {})}
