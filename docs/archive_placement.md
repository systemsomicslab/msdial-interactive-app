# Archive Storage and Console Placement

The accession download store can hold safe archive members longer than Windows
MAX_PATH. It calls `extract_archive(..., allow_long_paths=True)`, writing and
verifying validated names through Windows extended targets. Nested extraction,
cleanup and the move into the store use the same form. Store inventory and reuse
checks include these members. This does not require LongPathsEnabled or change
object identity, checksums, archive readers or unsafe-name/link/case guards.

Direct extraction retains its existing path limits unless the caller explicitly
opts in. A store tree is not a Console input: unit materialization independently
requires files at most 259 characters and directories at most 247 characters.

At unit materialization, only a vendor container whose natural location would
exceed these limits is moved, whole, to `x<archive-number>_<n>/<original-name>`.
The original `.d` or `.raw` name and every internal path, including `.m` method
folders, are retained. A container still too long at this location is refused
before any unit files are written. Windows settings and workspace roots do not
change.

Only exceptional placements add `project.repository_metadata.archive_placements`
(`msdial-archive-placements.v1`). Its entries name the archive, original member,
natural source path and placed path, all relative. `omitted` records overlong
members the unit does not keep. Extraction records carry the same placement map
and omissions; deposited member TSVs are not rewritten. Normal placements add
no fields. CSV matching, sample attribution, curated lineage/reconciliation and
archive listing references use this map, while the original selection and its
digest stay unchanged. Unknown selection is not permission to omit a container.

## Archives that share a file name

Two archives of a unit may hold one path with different contents. Without a
curated selection the lease refuses the unit (`same_path`). With one, every
archive of the unit unpacks to a folder of its own, `a<archive-number>`, and
`archive_placements` has one entry for each archive: its name, an empty source
path (all of that archive) and that folder, with the reason
`same_name_in_several_archives`. A kept member is looked for only in the folder
of the archive its item names, and the lineage row says which archive that is
(`triage_archive`). A folder of the unit's own files named like one of these
gives another prefix (`aa1`).

An archive is what this unit's own repository entry calls it (the file name of
its URL, `archive_file_name` in the download record). The download store keeps
the name under which any unit first fetched the same bytes; that name decides
nothing. Without acquisition times in the raw headers, two files of one name
get an analytical order each, archive by archive.

The selection has to name the archive of each kept member. These stay refused:

- an item that names no one archive of the unit;
- one content kept twice. Sizes and CRC32 are compared, and the extracted files
  where a listing has no CRC32 (tar);
- a child that keeps a path from several archives, and a person's acquisition
  decision, since both name their input by path alone;
- archives whose members lie under a `FILES/` folder (`declared analysis inputs
  are not in the download`), although one archive alone may have such a folder;
- a kept repository file outside any archive, beside the archives: it has no
  archive to name.

Archives that agree on every path they share keep their usual layout.
