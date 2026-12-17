# Read-Only Store Listing

`msdial_app.download_store.store_listing(workspace_root, repository, accession, url, *, compute_crc32=True)`
returns a dictionary compatible with `remote_archive.list_remote_zip`'s listing
consumer. It neither downloads nor writes, takes no store lock, and never calls
store reuse, extraction, claims, or GC. Listing names/content keys are evidence
of the deposit, not evidence of acquisition mode or scientific eligibility.

Success returns `ok: true`, schema `msdial-remote-archive-listing.v1`, `url`,
`size_bytes`, `entry_count`, `file_count`, `directory_count`, `uncompressed_bytes`,
`members`, `warnings`, and `provenance`. Zip-specific central-directory fields
are not supplied. Counts include container and dropped-metadata rows; consumers
must inspect disposition rather than treating every file row as an input.

Archive members preserve `path`, `size`, `crc32`, `modified`, `depth`, `archive`,
`member_name`, `type` (`file`/`dir`), and `disposition`, adding `is_directory`.
Depth-2 rows name their inner archive's path. `expanded_archive` rows remain
containers, not extracted raw files. CRC32 strings are eight hex digits, normalized
to uppercase in the default mode. Missing CRCs for extracted files are computed from the verified tree and
marked `crc32_source: computed`. Directory, dropped metadata and removed nested
container rows without a stored CRC remain empty: bytes no longer present are
never reconstructed or assigned a fabricated content key.

Nonarchives return one file row with `archive: ""`, `depth: 0`,
`disposition: extracted`, and a computed CRC32. The path is the URL path decoded
once, relative to the unique exact accession segment, retaining `raw/` and the
vendor directory hierarchy. Ambiguous URLs refuse rather than guessing a root.
This is accession-relative, not relative to the object's basename: URL aliases
sharing identical content can therefore retain distinct deposit paths.

Provenance contains `method: download_store`, `version: 1.1.0`, `object_id`,
`sha256`, `installed_at`, and the index's `validators`. No local store path or
raw bytes are returned. Refusals return `ok: false`, the same schema,
`reason: store_listing_refused`, `detail`, and available provenance, with no
partial `members`. Missing/malformed records, stale indices, tombstones, unsafe
paths/reparse points, identity/hash mismatches, inconsistent sizes, and changed
size/mtime inventories refuse. Metadata and file identities are rechecked before
returning, without locking out writers. This is not an atomic store snapshot.

## Read Budget

CRC-bearing archive listings read only metadata and file stats. Their listing
SHA-256 is checked against the extraction record, whose object SHA-256 and byte
size must agree with the entry. The raw archive is not rehashed. Tree integrity
uses the store's existing verified size/mtime inventory, not per-member SHA-256
(the inventory does not contain those hashes). Changes preserving size and mtime
cannot be detected by that metadata-only check.

Missing extracted CRCs require reading those tree files in full. Nonarchives
require reading the object in full, checking SHA-256 and MD5 while computing CRC.
Callers must budget/authorize these reads. No persisted inventory or CRC cache is changed.

### Metadata-Only Preview

Pass the keyword-only `compute_crc32=False` to read/stat metadata only, including
for missing-CRC archives and nonarchives. All identity, alias, readiness, listing
hash, inventory size/mtime and path validations still apply. Existing archive
CRCs are returned unchanged, including their case. Every missing CRC remains
blank and is explicitly marked `crc32_source: not_computed`; zero is never used
as a placeholder. This mode does not claim that raw object hashes were re-read.

Both modes report provenance fields:

- `required_crc32_bytes`: total raw bytes needed for missing, computable keys,
  determined before any CRC reads. For nonarchives this is the object size.
- `crc32_bytes_read`: actual bytes read for CRC calculation (always 0 in preview).
- `complete_content_keys`: true only if all file rows have CRC32 keys. Missing
  directory keys do not affect this flag; missing dropped/container keys do.
- `object_hashes_verified`: true only when this call re-read nonarchive bytes
  and matched SHA-256 and MD5. False for previews and metadata-only archives.

Thus a preview with missing keys succeeds as a name/size listing, but reports
`complete_content_keys: false`. A zero-byte file still has a blank, not-computed
key in preview, even though its required byte budget is zero. Default four-argument
calls continue to compute missing keys and validate nonarchive byte hashes.
Refusals expose actual bytes read so far, but may omit `required_crc32_bytes`
when invalid metadata prevented establishing a complete budget.
