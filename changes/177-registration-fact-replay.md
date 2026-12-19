# 177. Preserve current Worker registration on fact replay

Implemented on dev. Appending an existing `worker.registered` fact through
the trusted SQLite Store returns its original revision and leaves the current
registration untouched. Previously, replaying an older fact could replace a
later disabled registration with an enabled one. A different effective payload
under the same record ID still raises an immutable record conflict.

New registration facts update the routing view in commit order. Explicit
rebuilds derive the same view from the ordered facts. Signed Candidate replay
continues to read the original publication after authentication.
