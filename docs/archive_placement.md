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
