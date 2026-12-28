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

## A kept member is the file that was approved

An archive's name says nothing about its content, so the lease also compares each
kept member with the size and CRC32 its approved listing gave it (from 0.5.88,
`msdial_app/kept_member_content.py`). A selection's row or added member carries
them as `listed`, the values of `selection_sha256`. A member with another size or
CRC32 refuses the unit at the extract stage, `curated_selection_content_mismatch`,
and `download_failure.refusal` names the members with their `approved` and
`found` values. The comparison itself deletes nothing; a campaign may discard a
refused unit's raw data afterwards. A retry gives the same refusal while the
deposit is as it is.

- Each of the two is compared where the listing gives it. A tar's listing often
  has sizes only; another file of the same size is not noticed there.
- A vendor folder is compared by the files the listing has in it: their number,
  total size, and one digest of their names, sizes and CRC32 (`content_sha256`).
  Empty files and dropped operating-system files do not count.
- The files a SCIEX reader opens with a kept `.wiff` or `.wiff2` are part of it:
  those the lease keeps beside it (`travels_with_sciex_file`: `x.wiff.scan`,
  `x.wiff.<n>.scan`, `x.wiff2.scan`, `x.timeseries.data`). Each is compared by its
  own row of the same listing (`listed.companions`; the selection hash holds the
  member's values only). The refusal names the member and the file
  (`companion`), with `found` null where the member's archive no longer has it.
- A member of an archive inside the archive is compared by the inner archive's
  row, and an input converted from mzXML by the mzXML.
- The archive a listing names may be another than the item's, where the listing
  has the path in one archive only. The selection hash states that archive's
  values, so they are what is compared. The refusal says that the archive named
  is not the one listed (`listed_in_another_archive`).
- The parts of a split unit are not compared again; their parent was.

The CRC32 is the one of the archive's own directory (zip, 7z, rar), as the member
listing of the extraction has it. The extraction wrote each file from its archive
and failed unless the file had that CRC32, so a second reading would say the same;
the listing is also there for a unit that finds the archive unpacked by another.
Where the archive has none (tar, a compressed stream, a repository file outside
any archive) and the approved listing gives one, the kept file is read once per
lease, if its size agrees. The stage's `kept_member_content` counts both.

What is not compared refuses nothing. `kept_member_content` counts it by reason
(`not_compared_because`), for the members and for the files read with them
(`companions`), and a kept item says its own reason in the same field. So a unit
whose listing has none of its members says that nothing was compared.

| Reason | What it means |
|---|---|
| `not_in_listing` | The listing has no row for it. |
| `no_size_or_crc32_listed` | The listing gives neither value. |
| `archive_not_told` | Several archives hold it, and nothing says which of them the listed value is of. |
| `repository_files_of_their_own` | The files of a vendor folder are repository files, and nothing says that the listing names them all. |
| `no_crc32_in_the_download` | Only a CRC32 is listed, and the download has none to compare it with. |
| `selection_has_no_listed_values` | The unit's selection was made before 0.5.88. |

`archive_not_told` has three cases:

- The item names no archive, or one the listing does not have the path in, and
  the listing has it in several with other contents.
- The item names no archive, the listing has the member in one, and another
  archive of the download holds more of it (parts of one vendor folder). The
  listed archive's part is compared, and a difference there still refuses.
- Two archives have one file name (`pos/data.zip` and `neg/data.zip`), which is all
  a listing says of them. Parts of one vendor folder are compared together, and
  match where they are the files the listing has. Otherwise nothing shows which
  archive was listed. A single file that neither archive holds as listed is
  still refused.

A listing of both such archives, for a unit that downloads one of them, reads as
one archive that lost files where both hold parts of one vendor folder: that unit
is still refused.
