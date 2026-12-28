"""Portable archive-member identity across exceptional short Console placements."""

from pathlib import PurePosixPath
from typing import Any, Callable, Iterable, Mapping

SCHEMA = "msdial-archive-placements.v1"
# Why an archive unpacks to a folder of its own (an entry with an empty source_path: all of that archive's paths).
SAME_NAME_IN_SEVERAL_ARCHIVES = "same_name_in_several_archives"


def relocate(path: str, entries: Iterable[Mapping[str, Any]], *, reverse: bool = False,
             archive: str = "") -> str:
    """Translate a relative path on component boundaries; longest matching container wins.

    An entry with an empty source_path is a whole archive's: every path of it lies under placed_path. A path given
    without its archive then has no one place and is refused, never taken from the first archive.
    """
    source, target = ("placed_path", "source_path") if reverse else ("source_path", "placed_path")
    path = str(path).replace("\\", "/").strip("/")
    matches = []
    for entry in entries:
        if archive and str(entry.get("archive") or "").casefold() != archive.casefold():
            continue
        before = str(entry.get(source) or "").replace("\\", "/").strip("/")
        after = str(entry.get(target) or "").replace("\\", "/").strip("/")
        if (before or after) and (not before or path.casefold() == before.casefold()
                                  or path.casefold().startswith(before.casefold() + "/")):
            rest = path[len(before):].strip("/")
            matches.append((len(before), "/".join(part for part in (after, rest) if part)))
    if len({value for length, value in matches if length == max((n for n, _ in matches), default=0)}) > 1:
        raise ValueError("Ambiguous cross-archive source placement")
    return max(matches, default=(0, path))[1]


def metadata_entries(metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
    block = metadata.get("archive_placements") or {}
    return list(block.get("entries") or []) if isinstance(block, Mapping) else []


def in_own_folders(entries: Iterable[Mapping[str, Any]]) -> bool:
    """Whether the unit's archives lie in folders of their own, because several hold one path with different bytes."""
    return any(entry.get("reason") == SAME_NAME_IN_SEVERAL_ARCHIVES for entry in entries)


def plan_short_containers(
    rows: list[dict[str, Any]], data_root: str, *, placement: str = "", archive: str = "",
    kept: Callable[[str], bool] = lambda path: True, namespace: str = "x1",
    reserved: Iterable[str] = (), max_path: int = 259, max_directory: int = 247,
) -> dict[str, Any]:
    """Plan only overlong vendor containers (whole), or omit explicitly non-kept overlong members.

    Member names have already passed archive listing validation. The materializer independently
    validates every target, collision and final Console length before writing anything.
    """
    prefix = placement.strip("/")
    base_length = len(str(data_root).rstrip("\\/"))
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        path = str(row["path"])
        parts = path.split("/")
        container = next(("/".join(parts[:i + 1]) for i, part in enumerate(parts)
                          if part.casefold().endswith((".d", ".raw"))
                          and (i < len(parts) - 1 or row.get("type") == "dir")), "")
        groups.setdefault(container or path, []).append(row)
    occupied = {str(name).casefold().split("/")[0] for name in reserved}
    occupied.update(str(row["path"]).casefold().split("/")[0] for row in rows)
    entries = []
    omitted = []
    paths: dict[str, str | None] = {}
    counter = 0
    for member, members in sorted(groups.items()):
        # Explicit non-container directory rows must not hide independently grouped descendants.
        if all(row.get("type") == "dir" for row in members) and any(
                str(row["path"]).casefold().startswith(member.casefold() + "/") for row in rows):
            continue
        natural = "/".join(part for part in (prefix, member) if part)
        def too_long(row):
            relative = "/".join(part for part in (prefix, str(row["path"])) if part)
            directory = relative if row.get("type") == "dir" else relative.rpartition("/")[0]
            return (base_length + 1 + len(relative) > max_path
                    or (base_length + 1 + len(directory) if directory else base_length) > max_directory)
        if not any(too_long(row) for row in members):
            continue
        if not kept(natural):
            paths[member] = None
            omitted.append({"archive": archive, "member_path": member, "source_path": natural,
                            "reason": "not_kept_overlong", "files": sum(row.get("type") == "file" for row in members)})
            continue
        is_container = member.casefold().endswith((".d", ".raw")) and any(
            str(row["path"]) != member or row.get("type") == "dir" for row in members)
        if not is_container:
            # No shortening rule for a single file or a non-vendor directory. The final guard refuses it.
            continue
        while True:
            counter += 1
            folder = f"{namespace}{counter}"
            if folder.casefold() not in occupied:
                break
        occupied.add(folder.casefold())
        target = folder + "/" + PurePosixPath(member).name
        paths[member] = target
        entries.append({"archive": archive, "member_path": member, "source_path": natural,
                        "placed_path": target, "reason": "console_path_limit"})
    return {"entries": entries, "omitted": omitted, "member_paths": paths}


def mapped_member(path: str, paths: Mapping[str, str | None], placement: str = "") -> str | None:
    """A store-tree path's unit target, or None when its whole container was left out."""
    for source in sorted(paths, key=len, reverse=True):
        if path.casefold() == source.casefold() or path.casefold().startswith(source.casefold() + "/"):
            target = paths[source]
            return None if target is None else target + path[len(source):]
    return "/".join(part for part in (placement, path) if part)
