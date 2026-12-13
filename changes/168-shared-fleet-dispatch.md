# Share local dispatch and keep failure messages paired

Status: implemented on dev.

Local quick runs use the same signed slot selection as targeted runs and
Fleet. Bounded and persistent slots share one pull loop with independent
SQLite connections. Persistent slots hold admission through invocation and
synchronization, release before waiting and drain admitted work on stop.

A bounded fleet collects each failure detail once, including safe details for
late slot exceptions. After all slots join, it renders messages in that same
order. Concurrent failures cannot swap messages relative to their details.
This ordering describes collection, not the chronology of external calls.

An untargeted single cycle still reports the selected Task's trace count
without loading an unused global event window. Targeted cycles share the
revision-bounded attribution path.

See [Fleet regressions](../tests/test_local_fleet.py) and
[quick-run isolation](../tests/test_quick_run_isolation.py).
