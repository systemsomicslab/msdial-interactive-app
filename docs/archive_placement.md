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
