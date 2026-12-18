"""The installed smoke must signal a running follower, even on slow imports."""

import json
import os
import signal
import subprocess
import sys

import pytest

from scripts.installed_task_logs_smoke import _interrupt_follow

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX pipe and SIGINT")


def _follower(code):
    return subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_interrupt_waits_for_complete_event_and_retains_read_ahead():
    with _follower(r"""
import os, time
time.sleep(0.4)
os.write(1, b'{"type":"ev')
time.sleep(0.05)
try:
    os.write(1, b'ent","ok":true}\n{"type":"event","ok":true}\n')
    time.sleep(10)
except KeyboardInterrupt:
    print('{"type":"end","status":"interrupted"}')
""") as child:
        result, ready = _interrupt_follow(child)
    assert ready and result.returncode == 0
    rows = list(map(json.loads, result.stdout.splitlines()))
    assert [row["type"] for row in rows] == ["event", "event", "end"]
    assert rows[-1]["status"] == "interrupted"


def test_follow_timeout_reaps_unready_child():
    with _follower("import time; time.sleep(10)") as child:
        result, ready = _interrupt_follow(child, timeout=0.1)
        assert not ready and child.poll() == result.returncode == -signal.SIGKILL


def test_follow_early_exit_preserves_diagnostics_without_sending_interrupt():
    with _follower("import sys; print('early', file=sys.stderr); sys.exit(7)") as child:
        result, ready = _interrupt_follow(child)
    assert not ready and result.returncode == 7
    assert result.stderr == b"early\n"
