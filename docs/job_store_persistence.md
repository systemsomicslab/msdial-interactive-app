# Job registry persistence

Updates mark a coalesced writer dirty; they do not serialize or write while
holding `JOBS_LOCK`. The writer takes a detached snapshot under that lock and
serializes/fsyncs/atomically replaces the compact registry outside it. Ordinary
updates write at most once every three seconds. Terminal transitions request an
immediate checkpoint; job-worker completion, POST handling and normal shutdown
flush outstanding writes outside the lock before returning.

The registry omits per-job logs. Files beside it, under `<registry-stem>.logs`,
retain a bounded tail (200 lines, 4096 characters per line, 65536 total). Filenames
are hashes of job IDs, not caller-supplied paths. Legacy embedded logs still load;
new registries load their separate tail. Runtime log buffers remain unchanged.
This is not a promise that an uncheckpointed running update survives a power cut.
Atomic replacement preserves the previous complete store if a write fails.
Final flush errors are reported to stderr rather than truncating the old store.

`MSDIAL_INTERACTIVE_JOBS_FILE` continues to isolate independent backends. No
existing campaign registry is migrated or rewritten by development or installation;
only a backend started with the new code uses this writer.

Console discovery caches source Git facts for 15 seconds. Explicit inspection and
run provenance use fresh Git facts, so the discovery cache is not scientific
attestation of a binary or working tree.
