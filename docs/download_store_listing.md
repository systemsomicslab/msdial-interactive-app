# Read-Only Store Listing

`msdial_app.download_store.store_listing(workspace_root, repository, accession, url)`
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
containers, not extracted raw files. CRC32 strings are uppercase, eight hex
digits. Missing CRCs for extracted files are computed from the verified tree and
marked `crc32_source: computed`. Directory, dropped metadata and removed nested
container rows without a stored CRC remain empty: bytes no longer present are
never reconstructed or assigned a fabricated content key.

Nonarchives return one file row with `archive: ""`, `depth: 0`,
`disposition: extracted`, and a computed CRC32. The path is the URL path decoded
once, relative to the unique exact accession segment, retaining `raw/` and the
vendor directory hierarchy. Ambiguous URLs refuse rather than guessing a root.
This is accession-relative, not relative to the object's basename: URL aliases
sharing identical content can therefore retain distinct deposit paths.

Provenance contains `method: download_store`, `version: 1.0.0`, `object_id`,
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
Callers must budget/authorize these reads; this API has no metadata-only flag.
Real-store acceptance must not invoke it on missing-CRC archives or nonarchives
when raw-byte reads are prohibited. No persisted inventory or CRC cache is changed.
