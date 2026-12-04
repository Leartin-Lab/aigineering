# Historical handoff and edit views

Historical handoff and edit commands serialize the selected durable row and
its revision directly. They preserve the original metadata, including recorded
hold IDs and edit details. The compatibility field `unblock_command` is empty
because historical holds have no current effect and the fresh unblock writer
has been retired.

The historical view regression checks row order, exact revisions, nested edit
metadata, and Store immutability. See
[`tests/test_task_lineage.py`](../tests/test_task_lineage.py).
