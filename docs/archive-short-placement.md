# Exceptional Archive Placement

Only actual directory containers (`.d` and Waters `.raw`) may be shortened. An
overlong single Thermo `.raw` file has no shortening rule and is refused as
`path_too_long`. Kept members are placed whole or refused, never silently omitted
by an explicit ancestor directory entry. Omission is only for non-kept members.

Kept and declared member identity includes the archive. If exceptional shortening
would give a deposited source path more than one archive, placement refuses as
`same_path`, regardless of ordering or lexical ties. This does not enable I3:
ordinary layouts and natural identical-content merging remain unchanged.

The retained five-accession proof uses a 101-character modeled data root. The
actual kept ST002977 `.raw` files were already within the Console limits and
were NOT shortened. Its overlong unkept `.d` method folders are a different case.

The companion campaign gate independently checks cross-record map sources,
declared archive identity, listing membership, download hashes and workspace
roots. The 259/247 file/directory limits and method-folder integrity remain.
