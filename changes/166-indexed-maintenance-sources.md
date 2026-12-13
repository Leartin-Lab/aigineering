# Select recovery sources before loading evidence

Status: implemented on dev.

Each maintenance pass still handles Worker failures before rejected results.
Each phase reads its own revision boundary. Indexed scans of failure, rejection
and historical projection records preserve log order. An idle pass skips raw
Candidate evidence and terminal history. When there is a relevant rejection,
the phase still reads the receipt, historical output and terminal record types
up to that boundary. Existing proof and funding checks still govern publication.

Failure, rejection and expiry replay use the indexed declaration revision
to count newly observed recovery Tasks once per phase. No persistent cursor
suppresses an older source. Later commits remain visible on subsequent passes,
including after restart.

See [maintenance tests](../tests/test_runtime_maintenance.py) and
[cancellation during execution](../tests/test_terminal_rejection_recovery.py).
