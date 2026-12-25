"""Test-only provisioning and audit helpers for the dual-mode golden chain.

The Redis leg must run against a real Redis service. Provisioning failures are
hard failures: this module never skips a Redis case.

Isolation contract:
- Self-provisioned mode starts a dedicated loopback ``redis:7.4-alpine``
  container labeled ``aig.test.slice=S01-W06`` and
  ``aig.test.role=dual-mode-golden``, uses a random loopback port and a random
  Redis DB index (0-15), and removes its own container plus any labeled orphan
  whose owning test PID is gone.
- ``AIG_REDIS_TEST_URL`` takes precedence and must name a dedicated test
  service. If the URL omits a DB index, a random index 0-15 is selected to
  avoid collisions; an explicit DB path is kept as supplied. Domain-derived
  stream keys isolate runs within the selected DB; this module never runs
  FLUSHDB.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

REDIS_IMAGE = "redis:7.4-alpine"
REDIS_LABEL = "aig.test.slice=S01-W06"
_REDIS_RUN_LABEL = "aig.test.role=dual-mode-golden"
_PING_TIMEOUT_SECONDS = 15.0
_SWEEP_LIMIT = 32
_DOCKER_PORT = re.compile(r"127\.0\.0\.1:(\d+)\Z")


def _require_redis_client():
    """Return the Redis client class or explain which interpreter is wrong."""
    try:
        from redis import Redis
    except ImportError as exc:
        raise RuntimeError(
            "The golden redis leg requires the 'redis' Python package, but "
            f"test interpreter {sys.executable} cannot import it. Run pytest "
            "with the repository .venv interpreter (for example "
            ".venv/bin/python) where the dev extras are installed; set "
            "PYTHONPATH to the worktree src as well."
        ) from exc
    return Redis


def _sanitize_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port is not None else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _external_url_with_db_index(url: str) -> tuple[str, int | None]:
    parts = urlsplit(url)
    path = parts.path or ""
    if path in ("", "/"):
        index = secrets.randbelow(16)
        return (
            urlunsplit(
                (parts.scheme, parts.netloc, f"/{index}", parts.query, parts.fragment)
            ),
            index,
        )
    candidate = path.lstrip("/")
    if candidate.isdigit():
        return url, int(candidate)
    raise RuntimeError(
        "AIG_REDIS_TEST_URL has a non-numeric DB path; use redis://host:port[/db]"
    )


def _redis_version(url: str) -> str:
    """Wait with a bounded PING retry; return the server version or fail hard."""
    Redis = _require_redis_client()
    try:
        client = Redis.from_url(
            url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
            decode_responses=True,
        )
    except Exception as exc:
        raise RuntimeError(f"Redis URL is invalid ({type(exc).__name__})") from None
    deadline = time.monotonic() + _PING_TIMEOUT_SECONDS
    last_error = "unavailable"
    try:
        while time.monotonic() < deadline:
            try:
                if client.ping():
                    try:
                        info = client.info("server")
                    except Exception:
                        return ""
                    version = info.get("redis_version", "")
                    return str(version or "")
            except Exception as exc:
                last_error = type(exc).__name__
            time.sleep(0.2)
    finally:
        try:
            client.close()
        except Exception:
            pass
    raise RuntimeError(
        f"Redis PING did not succeed within {_PING_TIMEOUT_SECONDS:.0f}s "
        f"({last_error}); Redis leg requires a real service"
    )


def _sweep_orphan_containers(docker: str, *, current_token: str) -> list[str]:
    """Remove bounded labeled containers whose owning test PID is gone.

    Containers from a still-running concurrent test (live PID) and the current
    run token are preserved. This is best-effort cleanup; failures are ignored
    here so they cannot mask the primary test result.
    """
    removed: list[str] = []
    try:
        listing = subprocess.run(
            [
                docker,
                "ps",
                "-aq",
                "--filter",
                f"label={REDIS_LABEL}",
                "--filter",
                f"label={_REDIS_RUN_LABEL}",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return removed
    if listing.returncode != 0:
        return removed
    container_ids = [
        line.strip() for line in listing.stdout.splitlines() if line.strip()
    ][:_SWEEP_LIMIT]
    for container_id in container_ids:
        try:
            inspected = subprocess.run(
                [
                    docker,
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "aig.test.run"}}|'
                    '{{index .Config.Labels "aig.test.pid"}}|'
                    "{{.State.Status}}",
                    container_id,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception:
            continue
        if inspected.returncode != 0:
            continue
        parts = inspected.stdout.strip().split("|", 2)
        if len(parts) != 3:
            continue
        run_label, pid_value, status = parts
        if run_label == current_token:
            continue
        if pid_value.isdigit():
            pid = int(pid_value)
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except OSError:
                continue
            else:
                continue
        elif status == "running":
            # A running container without a verifiable owner PID is preserved.
            continue
        try:
            result = subprocess.run(
                [docker, "rm", "-f", container_id],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:
            continue
        if result.returncode == 0 or "No such container" in (result.stderr or ""):
            removed.append(container_id)
    return removed


@dataclass
class RedisProvision:
    """One provisioned loopback Redis endpoint and its cleanup obligation."""

    source: str
    url: str
    container_id: str | None = None
    docker_bin: str | None = None
    port: int | None = None
    db_index: int | None = None
    redis_version: str = ""
    run_token: str | None = None
    _closed: bool = False

    def summary(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "redis_url": _sanitize_url(self.url),
            "container_id": self.container_id,
            "port": self.port,
            "db_index": self.db_index,
            "redis_version": self.redis_version,
        }

    def teardown(self) -> None:
        if self._closed:
            return
        if self.container_id is None:
            self._closed = True
            return
        docker = self.docker_bin or shutil.which("docker")
        if docker is None:
            raise RuntimeError(
                "Docker disappeared before Redis container teardown; "
                f"remove labeled containers for {REDIS_LABEL} manually"
            )
        error = None
        try:
            result = subprocess.run(
                [docker, "rm", "-f", self.container_id],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as exc:
            result = None
            error = f"Redis container teardown failed ({type(exc).__name__})"
        if result is not None and result.returncode != 0:
            if "No such container" not in (result.stderr or ""):
                detail = (result.stderr or result.stdout or "").strip().splitlines()
                suffix = f": {detail[-1][:200]}" if detail else ""
                error = f"Redis container teardown failed{suffix}"
        self.container_id = None
        if self.run_token:
            _sweep_orphan_containers(docker, current_token=self.run_token)
        self._closed = True
        if error is not None:
            raise RuntimeError(error)


def provision_redis(*, external_url: str | None) -> RedisProvision:
    """Use an explicit test URL or self-provision a labeled Docker container."""
    _require_redis_client()
    if external_url:
        try:
            chosen_url, db_index = _external_url_with_db_index(external_url)
            version = _redis_version(chosen_url)
        except RuntimeError as exc:
            raise RuntimeError(
                f"AIG_REDIS_TEST_URL is set but unusable: {exc}"
            ) from None
        return RedisProvision(
            source="AIG_REDIS_TEST_URL",
            url=chosen_url,
            db_index=db_index,
            redis_version=version,
        )

    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError(
            "Docker is required to self-provision the golden redis leg "
            f"({REDIS_IMAGE}); install Docker and ensure the image is present, "
            "or set AIG_REDIS_TEST_URL to a dedicated test Redis service. "
            f"Test interpreter: {sys.executable}"
        )
    token = secrets.token_hex(8)
    _sweep_orphan_containers(docker, current_token=token)
    try:
        started = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "-d",
                "--label",
                REDIS_LABEL,
                "--label",
                _REDIS_RUN_LABEL,
                "--label",
                f"aig.test.run={token}",
                "--label",
                f"aig.test.pid={os.getpid()}",
                "-p",
                "127.0.0.1::6379",
                REDIS_IMAGE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as exc:
        raise RuntimeError(
            f"failed to start Docker Redis {REDIS_IMAGE} ({type(exc).__name__}); "
            f"test interpreter: {sys.executable}"
        ) from None
    if started.returncode != 0:
        detail = (started.stderr or started.stdout or "").strip().splitlines()
        suffix = f": {detail[-1][:200]}" if detail else f"exit {started.returncode}"
        raise RuntimeError(
            f"failed to start Docker Redis {REDIS_IMAGE}{suffix}; "
            f"ensure Docker is usable and image {REDIS_IMAGE} is present "
            f"(or set AIG_REDIS_TEST_URL). Test interpreter: {sys.executable}"
        )
    lines = [line.strip() for line in started.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("Docker did not return a Redis container ID")
    provision = RedisProvision(
        source="docker",
        url="",
        container_id=lines[-1],
        docker_bin=docker,
        run_token=token,
    )
    try:
        published = subprocess.run(
            [docker, "port", provision.container_id, "6379/tcp"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if published.returncode != 0:
            raise RuntimeError("docker port failed for the Redis container")
        port = None
        for line in published.stdout.splitlines():
            match = _DOCKER_PORT.fullmatch(line.strip())
            if match is not None:
                port = int(match.group(1))
                break
        if port is None:
            raise RuntimeError("Docker published no loopback port for Redis")
        db_index = secrets.randbelow(16)
        url = f"redis://127.0.0.1:{port}/{db_index}"
        version = _redis_version(url)
    except Exception as exc:
        try:
            provision.teardown()
        except Exception as cleanup_error:
            raise RuntimeError(f"{exc}; cleanup failed: {cleanup_error}") from exc
        raise
    provision.url = url
    provision.port = port
    provision.db_index = db_index
    provision.redis_version = version
    return provision


def record_golden_event(payload: dict[str, Any]) -> None:
    """Append one private evidence line when the caller requests diagnostics."""
    target = os.environ.get("AIG_GOLDEN_EVIDENCE_LOG")
    if not target:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, sort_keys=True, default=str) + "\n")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def directory_listing(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


def cleanup_transient_sidecars(
    store_path: Path, *, baseline_names: set[str]
) -> list[str]:
    """Remove SQLite read-only sidecars that the audit phase created itself."""
    removed: list[str] = []
    for suffix in ("-wal", "-shm"):
        sidecar = store_path.with_name(store_path.name + suffix)
        if sidecar.name in baseline_names or not sidecar.exists():
            continue
        sidecar.unlink()
        removed.append(sidecar.name)
    return removed
