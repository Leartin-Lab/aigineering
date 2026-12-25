"""Redis query projections remain disposable views over committed facts."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
import unicodedata
from uuid import uuid4
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

import pytest

from aigineering.adapters.redis_query import (
    CorruptQueryProjection,
    QueryProjectionUnavailable,
    RedisQueryProjection,
    _READ_ASSERTIONS,
)
from aigineering.core.control_plane import (
    build_control_plane_asset,
    build_control_plane_contract,
)
from aigineering.core.ids import compute_content_hash
from aigineering.core.query_projection import (
    QUERY_PROJECTION_SCHEMA,
    StoreQueryProjection,
    build_query_snapshot,
)
from aigineering.core.sqlite_store import SQLiteStore
from conftest import candidate_runtime
from aigineering.protocol.asset_graph import (
    create_content_object,
    create_definition_content_assertion,
    create_signed_definition,
)
from aigineering.protocol.effect_builders import (
    content_publication_effect,
    definition_content_assertion_effect,
    definition_publication_effect,
)


class FakeRedisError(Exception):
    pass


class FakeWatchError(FakeRedisError):
    pass


class FakeRedis:
    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.fail = False
        self._versions: dict[str, int] = {}

    def _check(self) -> None:
        if self.fail:
            raise FakeRedisError("unavailable")

    def _changed(self, key: str) -> None:
        self._versions[key] = self._versions.get(key, 0) + 1

    def get(self, key: str):
        self._check()
        return self.strings.get(key)

    def set(self, key: str, value: str):
        self._check()
        self.strings[key] = str(value)
        self._changed(key)
        return True

    def hset(self, key: str, *, mapping: dict[str, str]):
        self._check()
        self.hashes.setdefault(key, {}).update(
            {str(name): str(value) for name, value in mapping.items()}
        )
        self._changed(key)
        return len(mapping)

    def hgetall(self, key: str):
        self._check()
        return dict(self.hashes.get(key, {}))

    def sadd(self, key: str, *values: str):
        self._check()
        target = self.sets.setdefault(key, set())
        before = len(target)
        target.update(str(value) for value in values)
        if len(target) != before:
            self._changed(key)
        return len(target) - before

    def smembers(self, key: str):
        self._check()
        return set(self.sets.get(key, set()))

    def sismember(self, key: str, value: str) -> bool:
        self._check()
        return str(value) in self.sets.get(key, set())

    def srem(self, key: str, *values: str) -> int:
        self._check()
        target = self.sets.get(key, set())
        removed = 0
        for value in values:
            if str(value) in target:
                target.remove(str(value))
                removed += 1
        if removed:
            self._changed(key)
        return removed

    def scard(self, key: str) -> int:
        self._check()
        return len(self.sets.get(key, set()))

    def delete(self, *keys: str) -> int:
        self._check()
        removed = 0
        for key in keys:
            found = False
            for bucket in (self.strings, self.hashes, self.sets):
                if key in bucket:
                    del bucket[key]
                    found = True
            if found:
                removed += 1
                self._changed(key)
        return removed

    def mget(self, keys: list[str]):
        self._check()
        return [self.strings.get(key) for key in keys]

    def scan_iter(self, *, match: str):
        import fnmatch

        self._check()
        keys = set(self.strings) | set(self.hashes) | set(self.sets)
        return iter(sorted(key for key in keys if fnmatch.fnmatch(key, match)))

    def eval(self, script: str, numkeys: int, *arguments):
        self._check()
        keys = list(arguments[:numkeys])
        argv = list(arguments[numkeys:])
        if script == _READ_ASSERTIONS:
            root, *filters = keys
            ids = self.smembers(f"{root}:assertions")
            checks = self.smembers(f"{root}:assertion-proofs")
            if str(len(ids)) != argv[0] or len(checks) != len(ids):
                return None
            expected = {}
            for item in checks:
                key, definition, content, checksum = json.loads(item)
                payload = self.get(f"{root}:assertion:{key}")
                if (
                    key not in ids
                    or payload is None
                    or hashlib.sha1(
                        f"{key}:{definition}:{content}:{payload}".encode(),
                        usedforsecurity=False,
                    ).hexdigest()
                    != checksum
                ):
                    return None
                for kind, token in (("definition", definition), ("content", content)):
                    expected.setdefault(f"{root}:assertion-{kind}:{token}", set()).add(
                        key
                    )
            if any(self.smembers(k) != v for k, v in expected.items()):
                return None
            selected = ids.intersection(*(self.smembers(k) for k in filters))
            return self.mget([f"{root}:assertion:{key}" for key in sorted(selected)])
        meta_key, active_key, generation = keys[:3]
        operations_json, metadata_json, deletes_json, activate, digest, mode = argv
        if meta_key in self.strings or meta_key in self.sets:
            raise FakeRedisError("WRONGTYPE metadata is not a hash")
        meta = self.hashes.setdefault(meta_key, {})
        meta["status"] = "repairing"
        self._changed(meta_key)
        for key in __import__("json").loads(deletes_json):
            if key != meta_key and key.startswith(generation + ":"):
                self.strings.pop(key, None)
                self.hashes.pop(key, None)
                self.sets.pop(key, None)
                self._changed(key)
        for command, key, value in __import__("json").loads(operations_json):
            if command == "SET":
                self.strings[key] = value
                self.hashes.pop(key, None)
                self.sets.pop(key, None)
                self._changed(key)
            elif command == "SADD":
                if key in self.strings or key in self.hashes:
                    raise FakeRedisError("WRONGTYPE query index is not a set")
                target = self.sets.setdefault(key, set())
                before = len(target)
                target.add(value)
                if before != len(target):
                    self._changed(key)
            else:
                raise AssertionError("unexpected query operation " + command)
        metadata = __import__("json").loads(metadata_json)
        if meta_key in self.strings or meta_key in self.sets:
            raise FakeRedisError("WRONGTYPE metadata is not a hash")
        meta.update(metadata)
        if mode == "counts":
            for key, field in zip(
                keys[3:],
                (
                    "asset_count",
                    "contract_count",
                    "content_count",
                    "definition_count",
                    "assertion_count",
                ),
                strict=True,
            ):
                meta[field] = str(len(self.sets.get(key, set())))
        meta["status"] = "ready"
        self._changed(meta_key)
        if activate == "1":
            self.set(active_key, digest)
        return 1

    def pipeline(self, *, transaction: bool):
        self._check()
        pipeline = FakePipeline(self)
        if not transaction:
            pipeline.multi()
        return pipeline

    def flushall(self):
        keys = set(self.strings) | set(self.hashes) | set(self.sets)
        self.strings.clear()
        self.hashes.clear()
        self.sets.clear()
        for key in keys:
            self._changed(key)


class FakePipeline:
    def __init__(self, client: FakeRedis) -> None:
        self._client = client
        self._commands: list[tuple[str, tuple, dict]] = []
        self._watched: dict[str, int] = {}
        self._queueing = False

    def watch(self, *keys: str):
        self._client._check()
        if self._queueing:
            raise AssertionError("WATCH must precede MULTI")
        for key in keys:
            self._watched.setdefault(key, self._client._versions.get(key, 0))
        return True

    def multi(self):
        self._queueing = True
        return self

    def reset(self):
        self._commands.clear()
        self._watched.clear()
        self._queueing = False

    def __getattr__(self, name: str):
        def command(*args, **kwargs):
            if self._queueing:
                self._commands.append((name, args, kwargs))
                return self
            return getattr(self._client, name)(*args, **kwargs)

        return command

    def execute(self):
        self._client._check()
        if any(
            self._client._versions.get(key, 0) != version
            for key, version in self._watched.items()
        ):
            raise FakeWatchError("watched key changed")
        results = [
            getattr(self._client, name)(*args, **kwargs)
            for name, args, kwargs in self._commands
        ]
        self._commands.clear()
        self._watched.clear()
        self._queueing = False
        return results


class _NativePipelineHooks:
    def __init__(
        self,
        client,
        *,
        pause_first_execute=False,
        pause_first_read=False,
        before_execute=None,
        namespace_reader=None,
    ):
        self.client = client
        self.pause_first_execute = pause_first_execute
        self.pause_first_read = pause_first_read
        self.before_execute = before_execute
        self.namespace_reader = namespace_reader
        self.entered = threading.Event()
        self.release = threading.Event()
        self.execute_calls = 0
        self.watch_errors = 0
        self.read_calls: list[str] = []
        self.before_abort: list[object] = []
        self.after_abort: list[object] = []

    def wrap(self, pipeline):
        hooks = self

        class WrappedPipeline:
            def __getattr__(self, name):
                method = getattr(pipeline, name)
                if name == "execute":

                    def execute(*args, **kwargs):
                        hooks.execute_calls += 1
                        attempt = hooks.execute_calls
                        if hooks.before_execute is not None:
                            hooks.before_execute(attempt)
                        if hooks.pause_first_execute and attempt == 1:
                            hooks.entered.set()
                            if not hooks.release.wait(timeout=15):
                                raise TimeoutError("native EXEC barrier timed out")
                        try:
                            return method(*args, **kwargs)
                        except Exception as exc:
                            if any(
                                base.__name__.endswith("WatchError")
                                for base in type(exc).__mro__
                            ):
                                hooks.watch_errors += 1
                                if hooks.namespace_reader is not None:
                                    hooks.after_abort.append(hooks.namespace_reader())
                            raise

                    return execute
                if name in {"get", "hgetall", "smembers", "mget"}:

                    def read(*args, **kwargs):
                        hooks.read_calls.append(name)
                        if (
                            name == "smembers"
                            and hooks.pause_first_read
                            and not hooks.entered.is_set()
                        ):
                            hooks.entered.set()
                            if not hooks.release.wait(timeout=15):
                                raise TimeoutError("native read barrier timed out")
                        return method(*args, **kwargs)

                    return read
                return method

        return WrappedPipeline()


class _NativeScanInsertClient:
    def __init__(self, client, insert_once):
        self._client = client
        self._insert_once = insert_once
        self.scan_calls = 0
        self.watch_errors = 0

    def __getattr__(self, name):
        return getattr(self._client, name)

    def scan_iter(self, *, match):
        keys = list(self._client.scan_iter(match=match))
        self.scan_calls += 1
        if self.scan_calls == 1:
            self._insert_once()
        return iter(keys)

    def pipeline(self, *, transaction):
        pipeline = self._client.pipeline(transaction=transaction)
        owner = self

        class WrappedPipeline:
            def __getattr__(self, name):
                method = getattr(pipeline, name)
                if name == "execute":

                    def execute(*args, **kwargs):
                        try:
                            return method(*args, **kwargs)
                        except Exception as exc:
                            if any(
                                base.__name__.endswith("WatchError")
                                for base in type(exc).__mro__
                            ):
                                owner.watch_errors += 1
                            raise

                    return execute
                return method

        return WrappedPipeline()


class _NativeFailingLuaClient:
    def __init__(self, client):
        self._client = client
        self.server_errors = []

    def __getattr__(self, name):
        return getattr(self._client, name)

    def pipeline(self, *, transaction):
        pipeline = self._client.pipeline(transaction=transaction)
        owner = self

        class WrappedPipeline:
            def __getattr__(self, name):
                method = getattr(pipeline, name)
                if name == "eval":

                    def eval_script(script, numkeys, *arguments):
                        keys = list(arguments[:numkeys])
                        argv = list(arguments[numkeys:])
                        operations = __import__("json").loads(argv[0])
                        operations.append(["SADD", keys[0], "injected-command-error"])
                        argv[0] = __import__("json").dumps(
                            operations, separators=(",", ":")
                        )
                        return method(script, numkeys, *keys, *argv)

                    return eval_script
                if name == "execute":

                    def execute(*args, **kwargs):
                        try:
                            return method(*args, **kwargs)
                        except Exception as exc:
                            owner.server_errors.append(exc)
                            raise

                    return execute
                return method

        return WrappedPipeline()


class _NativeHookClient:
    def __init__(self, client, hooks: _NativePipelineHooks):
        self._client = client
        self._hooks = hooks

    def __getattr__(self, name):
        return getattr(self._client, name)

    def pipeline(self, *, transaction: bool):
        return self._hooks.wrap(self._client.pipeline(transaction=transaction))


def _native_projection(store, runtime, client, *, strict=True):
    import redis

    return RedisQueryProjection(
        store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(redis.RedisError,),
        strict=strict,
    )


_DOCKER_REDIS_IMAGE = "redis:7.4-alpine"
_NATIVE_REDIS_RUN_ID = f"s01-w04-{uuid4().hex[:12]}"
_NATIVE_REDIS_LOCK = threading.Lock()
_NATIVE_REDIS_STATE: dict[str, str | None] = {"url": None, "container": None}


def _remove_native_redis_container(container_id: str, *, run=subprocess.run) -> None:
    try:
        run(
            ["docker", "rm", "-f", container_id],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _start_docker_redis(
    *,
    run=subprocess.run,
    connect=None,
    sleep=time.sleep,
    max_attempts: int = 60,
    interval: float = 0.1,
) -> tuple[str, str]:
    """Start one isolated loopback Redis container; hard-fail on any error."""
    try:
        started = run(
            [
                "docker",
                "run",
                "--rm",
                "-d",
                "--label",
                "aig.test.redis=1",
                "--label",
                f"aig.test.redis.run={_NATIVE_REDIS_RUN_ID}",
                "-p",
                "127.0.0.1::6379",
                _DOCKER_REDIS_IMAGE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Docker Redis provisioning failed: {exc}") from exc
    if started.returncode != 0:
        raise RuntimeError(
            "Docker Redis provisioning failed: " + (started.stderr or "").strip()
        )
    container_id = started.stdout.strip()
    if not container_id:
        raise RuntimeError("Docker Redis provisioning returned no container id")
    try:
        mapped = run(
            ["docker", "port", container_id, "6379/tcp"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if mapped.returncode != 0:
            raise RuntimeError(
                "Docker Redis port lookup failed: " + (mapped.stderr or "").strip()
            )
        host, port_text = mapped.stdout.strip().splitlines()[0].rsplit(":", 1)
        port = int(port_text)
    except Exception as exc:
        _remove_native_redis_container(container_id, run=run)
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(f"Docker Redis port lookup failed: {exc}") from exc
    database = secrets.randbelow(16)
    url = f"redis://{host}:{port}/{database}"
    try:
        if connect is None:
            import redis

            client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=1.0,
            )
            connect = client.ping
        for _ in range(max_attempts):
            try:
                if connect():
                    break
            except Exception:
                pass
            sleep(interval)
        else:
            raise RuntimeError(
                f"Docker Redis container {container_id} did not answer PING"
            )
    except Exception:
        _remove_native_redis_container(container_id, run=run)
        raise
    return container_id, url


def _native_redis_url() -> str:
    configured = os.getenv("AIG_REDIS_TEST_URL")
    if configured:
        return configured
    if os.name == "nt":
        pytest.skip(
            "native Redis integration requires AIG_REDIS_TEST_URL on Windows; "
            "Docker provisioning is Linux-only"
        )
    with _NATIVE_REDIS_LOCK:
        cached = _NATIVE_REDIS_STATE["url"]
        if cached is not None:
            return cached
        container_id, url = _start_docker_redis()
        _NATIVE_REDIS_STATE["container"] = container_id
        _NATIVE_REDIS_STATE["url"] = url
        print(
            f"provisioned {_DOCKER_REDIS_IMAGE} container={container_id[:12]} url={url}"
        )
        return url


def _teardown_native_redis() -> None:
    with _NATIVE_REDIS_LOCK:
        container = _NATIVE_REDIS_STATE["container"]
        _NATIVE_REDIS_STATE["container"] = None
        _NATIVE_REDIS_STATE["url"] = None
    if isinstance(container, str) and container:
        _remove_native_redis_container(container)


atexit.register(_teardown_native_redis)


@pytest.fixture(scope="module", autouse=True)
def _teardown_native_redis_on_exit():
    yield
    _teardown_native_redis()


def _native_client():
    import redis

    client = redis.Redis.from_url(
        _native_redis_url(),
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=5.0,
    )
    assert client.ping()
    return client


def _native_signed_store_pair(tmp_path):
    from aigineering.core.domain import initialize_genesis
    from aigineering.core.signing import Ed25519Signer
    from aigineering.protocol.candidate import ActorKey, create_genesis_manifest

    path = tmp_path / f"query-{uuid4().hex}.sqlite"
    source = SQLiteStore(str(path))
    signer = Ed25519Signer()
    nonce = uuid4().hex
    actor_key = ActorKey(
        f"test:query:{nonce}",
        f"key:{nonce}",
        signer.kind,
        signer.signer_id,
        (
            "actor.authorize",
            "asset.publish",
            "asset.publish.protected",
            "asset.relate",
            "contract.publish",
            "contract.publish.protected",
            "worker.register",
        ),
    )
    genesis = create_genesis_manifest(
        f"query-concurrency-{nonce}", (actor_key,), f"policy:query:{nonce}"
    )
    initialize_genesis(source, genesis)
    runtime = candidate_runtime(
        source, genesis=genesis, actor_key=actor_key, signer=signer
    )
    asset = runtime.accept_asset(
        build_control_plane_asset(name="source", content="signed source evidence")
    )
    contract = runtime.accept_contract(
        build_control_plane_contract(
            name="initial",
            description="Initial signed query fixture.",
            inputs=("source",),
            outputs=("output-initial",),
            activation="source",
        )
    )
    writer = SQLiteStore(str(path))
    writer_runtime = candidate_runtime(
        writer, genesis=genesis, actor_key=actor_key, signer=signer
    )
    writer_runtime._sequence = runtime._sequence
    return path, source, runtime, asset, contract, writer, writer_runtime


def _native_late_contracts(writer_runtime, prefix: str, count: int = 3):
    return [
        writer_runtime.accept_contract(
            build_control_plane_contract(
                name=f"{prefix}-{index}",
                description=f"Signed graph-free query Contract {prefix}-{index}.",
                inputs=("source",),
                outputs=(f"output-{prefix}-{index}",),
                activation="source",
            )
        )
        for index in range(count)
    ]


def _native_namespace(client, projection):
    result = {}
    for key in sorted(client.scan_iter(match=f"{projection._root}:*")):
        key_type = client.type(key)
        if key_type == "string":
            value = client.get(key)
        elif key_type == "hash":
            value = client.hgetall(key)
        elif key_type == "set":
            value = sorted(client.smembers(key))
        else:
            value = {"type": key_type}
        result[key] = value
    return result


def _facts(store):
    runtime = candidate_runtime(store)
    asset = runtime.accept_asset(
        build_control_plane_asset(name="source", content="evidence")
    )
    contract = runtime.accept_contract(
        build_control_plane_contract(
            name="review",
            description="Review the evidence.",
            inputs=("source",),
            outputs=("report",),
            activation="source",
        )
    )
    return runtime, asset, contract


def _projection(store, runtime, client, degraded=None):
    return RedisQueryProjection(
        store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        on_degraded=(degraded or (lambda _exc: None)),
    )


def test_snapshot_is_deterministic_and_binds_domain_and_revision(temp_sqlite_store):
    runtime, _, _ = _facts(temp_sqlite_store)

    first = build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id)
    second = build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id)

    assert first == second
    assert first.revision == temp_sqlite_store.get_runtime_revision()
    assert first.domain_id == runtime.genesis.id
    assert first.digest


def test_query_snapshot_includes_signed_commit_before_backup(temp_sqlite_store):
    runtime, first, _ = _facts(temp_sqlite_store)
    writer = SQLiteStore(temp_sqlite_store._db_path)
    writer_runtime = candidate_runtime(
        writer,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    try:
        second = writer_runtime.accept_asset(
            build_control_plane_asset(name="before-backup", content="new fact")
        )
        source_digest = temp_sqlite_store.runtime_materialization_digest()
        source_revision = temp_sqlite_store.get_runtime_revision()

        snapshot = build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id)

        assert snapshot.revision == source_revision
        assert {item[0] for item in snapshot.assets} == {first.id, second.id}
        assert temp_sqlite_store.runtime_materialization_digest() == source_digest
        assert temp_sqlite_store.get_runtime_revision() == source_revision
    finally:
        writer.close()


def test_rebuild_uses_one_closed_sqlite_snapshot_during_signed_interleave(
    temp_sqlite_store, monkeypatch
):
    runtime, first, _ = _facts(temp_sqlite_store)
    writer = SQLiteStore(temp_sqlite_store._db_path)
    writer_runtime = candidate_runtime(
        writer,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    interleaved_asset = build_control_plane_asset(
        name="after-snapshot-copy", content="signed concurrent fact"
    )
    source_revision_before = temp_sqlite_store.get_runtime_revision()
    source_digest_before = temp_sqlite_store.runtime_materialization_digest()
    captured_source_state = []
    captured_copies = []
    captured_snapshot_revisions = []
    source_snapshot = temp_sqlite_store.snapshot

    def snapshot_with_interleaved_writer():
        copied_store = source_snapshot()
        captured_copies.append(copied_store)
        captured_snapshot_revisions.append(copied_store.get_runtime_revision())
        original_get_assets = copied_store.get_all_assets
        original_close = copied_store.close
        closed = []
        captured_copies.append(closed)

        def read_assets_then_publish():
            assets = original_get_assets()
            if not captured_source_state:
                accepted = writer_runtime.accept_asset(interleaved_asset)
                captured_source_state.append(
                    (
                        accepted,
                        temp_sqlite_store.get_runtime_revision(),
                        temp_sqlite_store.runtime_materialization_digest(),
                    )
                )
            return assets

        def close_copy():
            original_close()
            closed.append(True)

        copied_store.get_all_assets = read_assets_then_publish
        copied_store.close = close_copy
        return copied_store

    monkeypatch.setattr(temp_sqlite_store, "snapshot", snapshot_with_interleaved_writer)
    try:
        snapshot = projection.rebuild()

        accepted, source_revision_after, source_digest_after = captured_source_state[0]
        assert accepted.name == interleaved_asset.name
        assert source_revision_after > source_revision_before
        assert captured_snapshot_revisions == [
            source_revision_before,
            source_revision_after,
        ]
        assert snapshot.revision == source_revision_after
        assert {item[0] for item in snapshot.assets} == {first.id, accepted.id}
        assert temp_sqlite_store.get_runtime_revision() == source_revision_after
        assert temp_sqlite_store.runtime_materialization_digest() == source_digest_after
        assert source_digest_after != source_digest_before
        with pytest.raises(sqlite3.ProgrammingError):
            captured_copies[0].get_runtime_revision()
        assert captured_copies[1] == [True]

        # The first snapshot crossed a signed append; capture retried and published
        # the second snapshot, which is bound to the latest source prefix.
        assert projection.get_assets_by_name(interleaved_asset.name) == [accepted]
        active_generation = projection._generation_root(
            client.get(projection.active_key)
        )
        assert client.smembers(
            f"{active_generation}:asset-name:{projection._index_token(interleaved_asset.name)}"
        ) == {accepted.id}
        assert client.get(f"{active_generation}:asset:{accepted.id}") is not None
        assert client.hgetall(f"{active_generation}:meta")["revision"] == str(
            source_revision_after
        )
    finally:
        writer.close()


def test_same_revision_same_query_payload_fork_has_distinct_source_certificate(
    temp_sqlite_store,
):
    from aigineering.core.worker_routing import WorkerRegistration

    runtime, _, contract = _facts(temp_sqlite_store)
    left = temp_sqlite_store.snapshot()
    right = temp_sqlite_store.snapshot()
    try:
        left_runtime = candidate_runtime(
            left,
            genesis=runtime.genesis,
            actor_key=runtime.actor_key,
            signer=runtime.signer,
        )
        right_runtime = candidate_runtime(
            right,
            genesis=runtime.genesis,
            actor_key=runtime.actor_key,
            signer=runtime.signer,
        )
        left_runtime._sequence = runtime._sequence
        right_runtime._sequence = runtime._sequence
        left_runtime.register_worker(
            WorkerRegistration(
                runtime.actor_key.actor_id,
                capabilities=("fork-left",),
                actor_id=runtime.actor_key.actor_id,
                key_id=runtime.actor_key.key_id,
            )
        )
        right_runtime.register_worker(
            WorkerRegistration(
                runtime.actor_key.actor_id,
                capabilities=("fork-right",),
                actor_id=runtime.actor_key.actor_id,
                key_id=runtime.actor_key.key_id,
            )
        )
        assert left.get_runtime_revision() == right.get_runtime_revision()
        assert build_query_snapshot(
            left, domain_id=runtime.genesis.id
        ) == build_query_snapshot(right, domain_id=runtime.genesis.id)

        client = FakeRedis()
        left_projection = _projection(left, runtime, client)
        right_projection = RedisQueryProjection(
            right,
            client,
            domain_id=runtime.genesis.id,
            redis_errors=(FakeRedisError,),
            strict=True,
        )
        left_projection.rebuild()
        assert left_projection.get_contract(contract.id) == contract
        with pytest.raises(QueryProjectionUnavailable, match="history diverged"):
            right_projection.get_contract(contract.id)
        repaired = right_projection.rebuild(fresh_store_factory=lambda: right)
        assert repaired == build_query_snapshot(right, domain_id=runtime.genesis.id)
        assert right_projection.get_contract(contract.id) == contract
    finally:
        left.close()
        right.close()


def test_explicit_routed_rebuild_recaptures_when_fresh_source_advances(
    temp_sqlite_store,
):
    runtime, first, _ = _facts(temp_sqlite_store)
    writer = SQLiteStore(temp_sqlite_store._db_path)
    writer_runtime = candidate_runtime(
        writer,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    writer_runtime._sequence = runtime._sequence
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    fresh_sources = []

    def fresh_route():
        if not fresh_sources:
            writer_runtime.accept_asset(
                build_control_plane_asset(name="routed-later", content="fresh source")
            )
        routed = writer.snapshot()
        fresh_sources.append(routed)
        return routed

    try:
        snapshot = projection.rebuild(fresh_store_factory=fresh_route)
        assert snapshot.revision == writer.get_runtime_revision()
        assert {asset_id for asset_id, _payload in snapshot.assets} == {
            first.id,
            *(
                asset.id
                for asset in writer.get_all_assets()
                if asset.name == "routed-later"
            ),
        }
        assert projection._store is fresh_sources[-1]
        generation = projection._generation_root(client.get(projection.active_key))
        metadata = client.hgetall(f"{generation}:meta")
        assert metadata["revision"] == str(snapshot.revision)
        assert metadata["source_fingerprint"] == projection._prefix_fingerprint(
            snapshot.revision
        )
    finally:
        for routed in fresh_sources:
            routed.close()
        writer.close()


def test_prefix_fingerprint_reuses_same_object_and_extends_append_only_suffix(
    temp_sqlite_store, monkeypatch
):
    runtime, _, _ = _facts(temp_sqlite_store)
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    calls = []
    scan = temp_sqlite_store.scan_runtime_records

    def counted_scan(**kwargs):
        calls.append(kwargs)
        return scan(**kwargs)

    monkeypatch.setattr(temp_sqlite_store, "scan_runtime_records", counted_scan)
    revision = temp_sqlite_store.get_runtime_revision()
    first = projection._prefix_fingerprint(revision)
    assert projection._prefix_fingerprint(revision) == first
    assert len(calls) == (revision + 255) // 256

    runtime.accept_asset(
        build_control_plane_asset(name="prefix-append", content="new signed row")
    )
    calls_before_suffix = len(calls)
    later_revision = temp_sqlite_store.get_runtime_revision()
    assert later_revision > revision
    later = projection._prefix_fingerprint(later_revision)
    assert later != first
    assert len(calls) == calls_before_suffix + 1


def test_prefix_memo_resets_after_same_store_revision_rollback(temp_sqlite_store):
    from types import SimpleNamespace

    class PrefixStore:
        revision = 512
        replaced = False
        scans = 0

        def get_runtime_revision(self):
            return self.revision

        def scan_runtime_records(self, *, after_revision, through_revision):
            self.scans += 1
            return [
                (
                    revision,
                    SimpleNamespace(
                        id=f"record:{revision}",
                        causal_parents=(),
                        payload={
                            "revision": revision,
                            "replacement": self.replaced and revision == 300,
                        },
                        record_type="test.record",
                        schema_version=1,
                    ),
                )
                for revision in range(after_revision + 1, through_revision + 1)
            ]

    runtime, _, _ = _facts(temp_sqlite_store)
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    source = PrefixStore()
    projection._store = source
    projection._reset_prefix_cache()
    original = projection._prefix_fingerprint(512)
    assert projection._prefix_tip_revision == 512

    source.revision = 256
    with pytest.raises(QueryProjectionUnavailable, match="source changed"):
        projection._prefix_fingerprint(512)
    assert projection._prefix_tip_revision == 0
    assert projection._prefix_checkpoints == {0: projection._prefix_seed()}

    source.revision = 512
    source.replaced = True
    scans_before_recovery = source.scans
    recovered = projection._prefix_fingerprint(512)
    assert recovered != original
    assert source.scans > scans_before_recovery


def test_prefix_checkpoints_never_exceed_seventeen_for_current_or_history(
    temp_sqlite_store,
):
    from types import SimpleNamespace

    class PrefixStore:
        def get_runtime_revision(self):
            return 10_000

        def scan_runtime_records(self, *, after_revision, through_revision):
            return [
                (
                    revision,
                    SimpleNamespace(
                        id=f"record:{revision}",
                        causal_parents=(),
                        payload={"revision": revision},
                        record_type="test.record",
                        schema_version=1,
                    ),
                )
                for revision in range(after_revision + 1, through_revision + 1)
            ]

    runtime, _, _ = _facts(temp_sqlite_store)
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    projection._store = PrefixStore()
    projection._reset_prefix_cache()

    projection._prefix_fingerprint(10_000)
    assert len(projection._prefix_checkpoints) <= 17
    projection._prefix_fingerprint(4_000)
    assert len(projection._prefix_checkpoints) <= 17


def test_prefix_fingerprint_requires_terminal_row_but_allows_interior_gaps(
    temp_sqlite_store,
):
    from types import SimpleNamespace

    class PrefixStore:
        revision = 256
        missing = set()

        def get_runtime_revision(self):
            return self.revision

        def scan_runtime_records(self, *, after_revision, through_revision):
            return [
                (
                    revision,
                    SimpleNamespace(
                        id=f"record:{revision}",
                        causal_parents=(),
                        payload={"revision": revision},
                        record_type="test.record",
                        schema_version=1,
                    ),
                )
                for revision in range(after_revision + 1, through_revision + 1)
                if revision not in self.missing
            ]

    runtime, _, _ = _facts(temp_sqlite_store)
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    source = PrefixStore()
    source.missing = {7}
    projection._store = source
    projection._reset_prefix_cache()
    assert projection._prefix_fingerprint(256)
    assert projection._prefix_fingerprint(256)

    source = PrefixStore()
    source.missing = {256}
    projection._store = source
    projection._reset_prefix_cache()
    with pytest.raises(QueryProjectionUnavailable, match="terminal source record"):
        projection._prefix_fingerprint(256)


def test_snapshot_projection_failure_closes_copy_without_publishing_generation(
    temp_sqlite_store, monkeypatch
):
    runtime, _, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    active = projection.rebuild().digest
    redis_state_before = (
        deepcopy(client.strings),
        deepcopy(client.hashes),
        deepcopy(client.sets),
    )
    source_revision = temp_sqlite_store.get_runtime_revision()
    source_digest = temp_sqlite_store.runtime_materialization_digest()
    source_snapshot = temp_sqlite_store.snapshot
    captured = []

    def failing_snapshot():
        copied_store = source_snapshot()
        captured.append(copied_store)
        original_close = copied_store.close
        close_count = []

        def close_copy():
            close_count.append(True)
            original_close()

        def fail_read():
            raise RuntimeError("injected query projection read failure")

        copied_store.get_all_contracts = fail_read
        copied_store.close = close_copy
        captured.append(close_count)
        return copied_store

    monkeypatch.setattr(temp_sqlite_store, "snapshot", failing_snapshot)
    with pytest.raises(RuntimeError, match="injected query projection read failure"):
        projection.rebuild()

    assert captured[1] == [True]
    with pytest.raises(sqlite3.ProgrammingError):
        captured[0].get_runtime_revision()
    assert client.get(projection.active_key) == active
    assert (
        client.strings,
        client.hashes,
        client.sets,
    ) == redis_state_before
    assert temp_sqlite_store.get_runtime_revision() == source_revision
    assert temp_sqlite_store.runtime_materialization_digest() == source_digest


def test_query_snapshot_refuses_reader_without_snapshot_capability(temp_sqlite_store):
    runtime, _, _ = _facts(temp_sqlite_store)

    class LiveReader:
        def __getattr__(self, name):
            if name == "snapshot":
                raise AttributeError(name)
            return getattr(temp_sqlite_store, name)

    with pytest.raises(TypeError, match="must provide a consistent snapshot"):
        build_query_snapshot(LiveReader(), domain_id=runtime.genesis.id)


def test_redis_projection_rebuilds_and_serves_entity_indexes(temp_sqlite_store):
    runtime, asset, contract = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)

    snapshot = projection.rebuild()

    assert client.get(projection.active_key) == snapshot.digest
    assert projection.get_asset(asset.id) == asset
    assert projection.get_assets_by_name("source") == [asset]
    assert projection.get_assets_by_definition(asset.definition_hash) == [asset]
    assert projection.get_all_assets() == [asset]
    assert projection.get_contract(contract.id) == contract
    assert projection.get_all_contracts() == [contract]


def test_current_read_applies_asset_and_legacy_graph_delta(temp_sqlite_store):
    runtime, first, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    old = projection.rebuild()
    second = runtime.accept_asset(
        build_control_plane_asset(name="second", content="new evidence")
    )

    assets = projection.get_all_assets()

    assert {asset.id for asset in assets} == {first.id, second.id}
    active = client.get(projection.active_key)
    assert active == old.digest
    generation = projection._generation_root(active)
    assert int(client.hgetall(f"{generation}:meta")["revision"]) == (
        temp_sqlite_store.get_runtime_revision()
    )


def test_nonready_active_cache_is_not_automatically_repaired(temp_sqlite_store):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    projection.rebuild()
    client.flushall()
    client.set(projection.active_key, "partial")
    partial_root = projection._generation_root("partial")
    client.hset(
        f"{partial_root}:meta",
        mapping={
            "domain_id": runtime.genesis.id,
            "revision": str(temp_sqlite_store.get_runtime_revision()),
            "schema": QUERY_PROJECTION_SCHEMA,
            "status": "building",
        },
    )

    assert projection.get_asset(asset.id) == asset
    assert client.get(projection.active_key) == "partial"
    assert projection.status()["reason"] == "projection_invalid"
    strict_projection = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=True,
    )
    with pytest.raises(QueryProjectionUnavailable):
        strict_projection.get_asset(asset.id)


def test_full_replacement_removes_surplus_payload_indexes_and_json_keys(
    temp_sqlite_store,
):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    extra_id = "asset:stale-surplus"
    client.set(f"{generation}:asset:{extra_id}", "{}")
    client.sadd(f"{generation}:assets", extra_id)
    client.sadd(
        f"{generation}:asset-name:{projection._index_token(asset.name)}", extra_id
    )
    json_key = f"{generation}:view:old-fingerprint:1:stale-view:identity"
    client.set(json_key, '{"stale":true}')

    projection.rebuild()

    assert client.sets[f"{generation}:assets"] == {asset.id}
    assert client.sets[
        f"{generation}:asset-name:{projection._index_token(asset.name)}"
    ] == {asset.id}
    assert f"{generation}:asset:{extra_id}" not in client.strings
    assert json_key not in client.strings


def test_query_namespace_upgrade_does_not_select_legacy_v2_writer_keys(
    temp_sqlite_store,
):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    legacy_root = projection._root.replace(":v3:", ":v2:")
    legacy_active = f"{legacy_root}:active"
    client.set(legacy_active, "legacy-poison")
    client.set(f"{legacy_root}:gen:legacy-poison:asset:{asset.id}", "{}")

    projection.rebuild()

    assert projection._root.startswith("aig:q:v3:")
    assert client.get(legacy_active) == "legacy-poison"
    assert projection.get_asset(asset.id) == asset
    assert (
        client.get(projection.active_key)
        == build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id).digest
    )


def test_missing_indexed_payload_triggers_complete_rebuild(temp_sqlite_store):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    client.strings.pop(f"{generation}:asset:{asset.id}")

    assert projection.get_all_assets() == [asset]
    assert client.get(f"{generation}:asset:{asset.id}") is not None


def test_hot_read_uses_current_generation_without_json_side_keys(temp_sqlite_store):
    runtime, first, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    projection.rebuild()
    keys = set(client.strings)
    assert projection.get_all_assets() == [first]
    assert projection.get_asset(first.id) == first
    assert set(client.strings) == keys
    second = runtime.accept_asset(
        build_control_plane_asset(name="second", content="new")
    )
    assert {item.id for item in projection.get_all_assets()} == {first.id, second.id}
    assert not any(":view:" in key for key in client.strings)


def test_contract_read_discards_result_when_source_advances(
    temp_sqlite_store, monkeypatch
):
    runtime, _, contract = _facts(temp_sqlite_store)
    writer = SQLiteStore(temp_sqlite_store._db_path)
    writer_runtime = candidate_runtime(
        writer,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    writer_runtime._sequence = runtime._sequence
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    projection.rebuild()
    check_source = projection._check_source
    checked = []

    def advance_once(revision, fingerprint):
        checked.append(revision)
        if len(checked) == 1:
            writer_runtime.accept_contract(
                build_control_plane_contract(
                    name="during-contract-read",
                    description="Signed concurrent read.",
                    inputs=("source",),
                    outputs=("new-output",),
                    activation="source",
                )
            )
        check_source(revision, fingerprint)

    monkeypatch.setattr(projection, "_check_source", advance_once)
    try:
        before = temp_sqlite_store.get_runtime_revision()
        result = projection.get_all_contracts()
        assert {task.name for task in result} == {contract.name, "during-contract-read"}
        assert checked == [before, temp_sqlite_store.get_runtime_revision()]
    finally:
        writer.close()


def test_compatibility_fallback_retries_source_revision_change(temp_sqlite_store):
    runtime, _, initial = _facts(temp_sqlite_store)
    writer = SQLiteStore(temp_sqlite_store._db_path)
    writer_runtime = candidate_runtime(
        writer,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    writer_runtime._sequence = runtime._sequence
    client = FakeRedis()
    degraded = []
    projection = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=False,
        on_degraded=degraded.append,
    )
    projection.rebuild()
    original = projection._fallback.get_all_contracts
    calls = 0

    def interleaved_fallback():
        nonlocal calls
        calls += 1
        result = original()
        if calls == 1:
            writer_runtime.accept_contract(
                build_control_plane_contract(
                    name="during-fallback",
                    description="Signed fallback interleave.",
                    inputs=("source",),
                    outputs=("fallback-output",),
                    activation="source",
                )
            )
        return result

    projection._fallback.get_all_contracts = interleaved_fallback
    client.fail = True
    try:
        result = projection.get_all_contracts()
        assert calls == 2
        assert {contract.name for contract in result} >= {
            initial.name,
            "during-fallback",
        }
        assert degraded
    finally:
        writer.close()


def test_unchanged_current_read_avoids_snapshot_and_full_record_scan(
    temp_sqlite_store, monkeypatch
):
    runtime, _, _ = _facts(temp_sqlite_store)
    projection = _projection(temp_sqlite_store, runtime, FakeRedis())
    projection.rebuild()

    def unexpected(*_args, **_kwargs):
        raise AssertionError("unchanged current reads must not snapshot or scan")

    monkeypatch.setattr(
        "aigineering.adapters.redis_query.build_query_snapshot", unexpected
    )
    monkeypatch.setattr(temp_sqlite_store, "scan_runtime_records", unexpected)
    assert projection.get_all_contracts()


def test_redis_graph_rebuild_and_incremental_catchup(temp_sqlite_store):
    runtime, _, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    initial = projection.rebuild()

    content = create_content_object("graph")
    definition = create_signed_definition(
        domain_id=runtime.genesis.id,
        name="graph-report",
        description="Graph report",
        content_type="text",
        source_kind="contract-output",
        source_uri="task:v3:graph",
        actor_id=runtime.actor_key.actor_id,
        key_id=runtime.actor_key.key_id,
        signer=runtime.signer,
    )
    runtime._publish(content_publication_effect(content))
    assert content.id in {value["id"] for value in projection.get_content_objects()}
    runtime._publish(definition_publication_effect(definition))
    assert definition.id in {
        value["id"] for value in projection.get_asset_definitions()
    }
    assertion = create_definition_content_assertion(
        domain_id=runtime.genesis.id,
        definition_id=definition.id,
        content_id=content.id,
        relation_type="satisfies",
        actor_id=runtime.actor_key.actor_id,
        key_id=runtime.actor_key.key_id,
        signer=runtime.signer,
    )
    runtime._publish(definition_content_assertion_effect(assertion))

    assert content.id in {value["id"] for value in projection.get_content_objects()}
    assert definition.id in {
        value["id"] for value in projection.get_asset_definitions()
    }
    assert projection.get_definition_content_assertions(
        definition_id=definition.id
    ) == temp_sqlite_store.get_definition_content_assertions(
        definition_id=definition.id
    )

    assert client.get(projection.active_key) == initial.digest
    assert projection.get_assets_by_name(
        definition.name
    ) == temp_sqlite_store.get_assets_by_name(definition.name)
    assert projection.get_definition_content_assertions(
        content_id=content.id, definition_id=definition.id
    ) == [
        next(
            item
            for item in temp_sqlite_store.get_definition_content_assertions()
            if item["id"] == assertion.id
        )
    ]
    client.flushall()
    rebuilt = projection.rebuild()
    assert (
        rebuilt.digest
        == build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id).digest
    )


def test_store_domains_use_disjoint_redis_namespaces():
    first_store = SQLiteStore(":memory:")
    second_store = SQLiteStore(":memory:")
    first_runtime = candidate_runtime(first_store)
    second_runtime = candidate_runtime(second_store)
    first = first_runtime.accept_asset(
        build_control_plane_asset(name="source", content="first")
    )
    second = second_runtime.accept_asset(
        build_control_plane_asset(name="source", content="second")
    )
    client = FakeRedis()
    first_projection = _projection(first_store, first_runtime, client)
    second_projection = _projection(second_store, second_runtime, client)

    first_projection.rebuild()
    second_projection.rebuild()

    assert first_projection.active_key != second_projection.active_key
    assert first_projection.get_assets_by_name("source") == [first]
    assert second_projection.get_assets_by_name("source") == [second]
    first_store.close()
    second_store.close()


def test_redis_outage_falls_back_without_changing_results(temp_sqlite_store):
    runtime, asset, contract = _facts(temp_sqlite_store)
    client = FakeRedis()
    failures: list[str] = []
    projection = _projection(
        temp_sqlite_store,
        runtime,
        client,
        degraded=lambda exc: failures.append(str(exc)),
    )
    client.fail = True

    assert projection.get_asset(asset.id) == asset
    assert projection.get_all_contracts() == [contract]
    assert failures == ["unavailable", "unavailable"]
    assert projection.status() == {
        "authoritative_revision": temp_sqlite_store.get_runtime_revision(),
        "available": False,
        "backend": "redis",
        "configured": True,
        "current": False,
        "reason": "unavailable",
    }


def test_real_redis_flush_rebuild_and_stale_catchup(temp_sqlite_store):
    import redis

    runtime, first, contract = _facts(temp_sqlite_store)
    client = _native_client()
    client.flushdb()
    projection = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(redis.RedisError,),
    )

    initial = projection.rebuild()
    assert projection.get_asset(first.id) == first
    assert projection.get_contract(contract.id) == contract

    client.flushdb()
    assert projection.get_assets_by_name("source") == [first]
    assert client.get(projection.active_key) == initial.digest

    second = runtime.accept_asset(
        build_control_plane_asset(name="second", content="new evidence")
    )
    assert {asset.id for asset in projection.get_all_assets()} == {
        first.id,
        second.id,
    }
    active = client.get(projection.active_key)
    assert active == initial.digest
    generation = projection._generation_root(active)
    meta = client.hgetall(f"{generation}:meta")
    assert int(meta["revision"]) == temp_sqlite_store.get_runtime_revision()


def test_real_redis_shared_readers_rebuild_convergently(tmp_path):
    import redis

    path = tmp_path / "shared.db"
    writer = SQLiteStore(str(path))
    runtime, first, contract = _facts(writer)
    reader = SQLiteStore(str(path))
    client = _native_client()
    client.flushdb()
    writer_projection = RedisQueryProjection(
        writer,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(redis.RedisError,),
    )
    reader_projection = RedisQueryProjection(
        reader,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(redis.RedisError,),
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots = tuple(
            pool.map(
                lambda projection: projection.rebuild(),
                (writer_projection, reader_projection),
            )
        )
    assert snapshots[0].digest == snapshots[1].digest
    assert reader_projection.get_asset(first.id) == first
    assert reader_projection.get_contract(contract.id) == contract

    second = runtime.accept_asset(
        build_control_plane_asset(name="second", content="shared update")
    )
    assert {asset.id for asset in reader_projection.get_all_assets()} == {
        first.id,
        second.id,
    }

    reader.close()
    reopened = SQLiteStore(str(path))
    reopened_projection = RedisQueryProjection(
        reopened,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(redis.RedisError,),
    )
    assert reopened_projection.get_assets_by_name("second") == [second]
    reopened.close()
    writer.close()


def test_native_rebuild_retries_after_active_metadata_watch_invalidation(
    tmp_path,
):
    client = _native_client()
    _, source, runtime, _, _, writer, _ = _native_signed_store_pair(tmp_path)
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        before = _native_namespace(client, projection)
        hooks = _NativePipelineHooks(
            client,
            pause_first_execute=True,
            namespace_reader=lambda: _native_namespace(client, projection),
        )
        projection._client = _NativeHookClient(client, hooks)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(projection._rebuild)
            assert hooks.entered.wait(timeout=10)
            active_meta_key = (
                f"{projection._generation_root(client.get(projection.active_key))}:meta"
            )
            client.hset(active_meta_key, mapping=client.hgetall(active_meta_key))
            hooks.release.set()
            rebuilt = future.result(timeout=15)

        assert rebuilt.revision == source.get_runtime_revision()
        assert hooks.execute_calls == 2
        assert hooks.watch_errors == 1
        assert hooks.after_abort == [before]
        assert _native_namespace(client, projection) == before
    finally:
        source.close()
        writer.close()


def test_native_legacy_view_write_during_replacement_scan_invalidates_exec(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, _ = _native_signed_store_pair(tmp_path)
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        generation = projection._generation_root(client.get(projection.active_key))
        meta_key = f"{generation}:meta"
        stale_key = f"{generation}:view:legacy"

        def insert_old_view():
            # A legacy writer updates the watched certificate in the same transaction.
            fingerprint = client.hget(meta_key, "source_fingerprint")
            with client.pipeline() as old_writer:
                old_writer.set(stale_key, "{}")
                old_writer.hset(meta_key, "source_fingerprint", fingerprint)
                old_writer.execute()
            assert client.exists(stale_key)

        hooks = _NativeScanInsertClient(client, insert_old_view)
        projection._client = hooks
        rebuilt = projection.rebuild()

        assert rebuilt.revision == source.get_runtime_revision()
        assert hooks.scan_calls >= 2
        assert hooks.watch_errors == 1
        assert not client.exists(stale_key)
        generation = projection._generation_root(client.get(projection.active_key))
        assert client.hgetall(f"{generation}:meta")["status"] == "ready"
    finally:
        source.close()
        writer.close()


def test_native_lost_watch_cannot_reuse_explicit_repair_privilege(tmp_path):
    client = _native_client()
    path, source, runtime, _, _, writer, _ = _native_signed_store_pair(tmp_path)
    fresh = None
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        generation = projection._generation_root(client.get(projection.active_key))
        meta_key = f"{generation}:meta"

        def invalidate_selected_source_certificate():
            client.hset(meta_key, "source_fingerprint", "non-prefix-certificate")

        hooks = _NativeScanInsertClient(client, invalidate_selected_source_certificate)
        projection._client = hooks
        fresh = SQLiteStore.snapshot_from_path(str(path))
        with pytest.raises(QueryProjectionUnavailable, match="source history diverged"):
            projection.rebuild(fresh_store_factory=lambda: fresh)

        assert hooks.watch_errors == 1
        assert client.get(projection.active_key) == generation.rsplit(":gen:", 1)[-1]
        assert client.hget(meta_key, "source_fingerprint") == "non-prefix-certificate"
    finally:
        if fresh is not None:
            fresh.close()
        source.close()
        writer.close()


def test_native_explicit_routed_rebuild_repairs_ahead_restore(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    restored = source.snapshot()
    high_source = None
    routed_sources = []
    try:
        ahead_asset = writer_runtime.accept_asset(
            build_control_plane_asset(name="restore-ahead", content="signed ahead")
        )
        high_source = writer.snapshot()
        high_projection = _native_projection(high_source, writer_runtime, client)
        high_snapshot = high_projection.rebuild()
        assert restored.get_runtime_revision() < high_snapshot.revision
        high_generation = high_projection._generation_root(
            client.get(high_projection.active_key)
        )
        high_meta = client.hgetall(f"{high_generation}:meta")

        projection = _native_projection(restored, runtime, client)

        def route_restored_source():
            routed = restored.snapshot()
            routed_sources.append(routed)
            return routed

        repaired = projection.rebuild(fresh_store_factory=route_restored_source)
        assert repaired.revision == restored.get_runtime_revision()
        assert repaired.revision < int(high_meta["revision"])
        assert ahead_asset.id not in {asset_id for asset_id, _ in repaired.assets}
        assert client.get(projection.active_key) == repaired.digest
        repaired_generation = projection._generation_root(repaired.digest)
        repaired_meta = client.hgetall(f"{repaired_generation}:meta")
        assert repaired_meta["status"] == "ready"
        assert repaired_meta["source_fingerprint"] == projection._prefix_fingerprint(
            repaired.revision
        )
    finally:
        for routed in routed_sources:
            routed.close()
        restored.close()
        if high_source is not None:
            high_source.close()
        source.close()
        writer.close()


def test_native_route_mismatch_validates_watch_and_preserves_routed_source(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, _writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    branch_b = source.snapshot()
    branch_c = source.snapshot()
    from aigineering.core.worker_routing import WorkerRegistration

    b_runtime = candidate_runtime(
        branch_b,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    c_runtime = candidate_runtime(
        branch_c,
        genesis=runtime.genesis,
        actor_key=runtime.actor_key,
        signer=runtime.signer,
    )
    b_runtime._sequence = runtime._sequence
    c_runtime._sequence = runtime._sequence
    b_asset = b_runtime.accept_asset(
        build_control_plane_asset(name="route-race-b", content="fresh branch B")
    )
    c_runtime.register_worker(
        WorkerRegistration(
            runtime.actor_key.actor_id,
            capabilities=("route-race-catchup",),
            actor_id=runtime.actor_key.actor_id,
            key_id=runtime.actor_key.key_id,
        )
    )
    branch_b_revision = branch_b.get_runtime_revision()
    branch_c_revision = branch_c.get_runtime_revision()
    assert branch_b_revision == 16
    assert branch_c_revision == 15

    routed = []
    calls = 0
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        active_digest_before = client.get(projection.active_key)
        active_generation = projection._generation_root(active_digest_before)
        hooks = _NativePipelineHooks(client)
        projection._client = _NativeHookClient(client, hooks)
        writer_projection = _native_projection(branch_c, c_runtime, client)

        def fresh_route_with_active_writer():
            nonlocal calls
            calls += 1
            if calls == 1:
                advanced = writer_projection.catch_up(
                    active_generation,
                    after_revision=source_revision,
                    active_bound=True,
                )
                assert advanced == branch_c_revision
                fresh = branch_b.snapshot()
                routed.append(fresh)
                source.close()
                return fresh
            fresh = branch_b.snapshot()
            routed.append(fresh)
            return fresh

        source_revision = source.get_runtime_revision()
        assert source_revision == 11
        with pytest.raises(QueryProjectionUnavailable, match="history diverged"):
            projection.rebuild(fresh_store_factory=fresh_route_with_active_writer)

        assert calls >= 2
        assert hooks.watch_errors == 1
        assert client.get(projection.active_key) == active_digest_before
        active_meta = client.hgetall(f"{active_generation}:meta")
        assert int(active_meta["revision"]) == branch_c_revision
        assert active_meta[
            "source_fingerprint"
        ] == writer_projection._prefix_fingerprint(branch_c_revision)
        assert active_meta["revision"] != str(branch_b_revision)
        assert b_asset.id not in client.smembers(f"{active_generation}:assets")
    finally:
        for item in routed:
            item.close()
        branch_b.close()
        branch_c.close()
        source.close()
        writer.close()


def test_native_explicit_ahead_repair_watches_nonactive_target_catchup(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    restored = source.snapshot()
    high_source = None
    routed_sources = []
    try:
        restored_projection = _native_projection(restored, runtime, client)
        restored_snapshot = restored_projection.rebuild()
        target_revision = restored_snapshot.revision
        target_generation = restored_projection._generation_root(
            restored_snapshot.digest
        )
        target_meta_key = f"{target_generation}:meta"
        from aigineering.core.worker_routing import WorkerRegistration

        writer_runtime.register_worker(
            WorkerRegistration(
                runtime.actor_key.actor_id,
                capabilities=("query-catchup",),
                actor_id=runtime.actor_key.actor_id,
                key_id=runtime.actor_key.key_id,
            )
        )
        high_source = writer.snapshot()
        high_projection = _native_projection(high_source, writer_runtime, client)
        high_snapshot = high_projection.rebuild()
        active_generation = high_projection._generation_root(
            client.get(high_projection.active_key)
        )
        active_before = client.get(high_projection.active_key)

        assert target_generation != active_generation

        hooks = _NativePipelineHooks(client)
        restoring_projection = _native_projection(restored, runtime, client)
        restoring_projection._client = _NativeHookClient(client, hooks)

        def route_and_catch_up_target():
            advanced = high_projection.catch_up(
                target_generation, after_revision=target_revision, active_bound=False
            )
            assert advanced == high_snapshot.revision
            routed_store = restored.snapshot()
            routed_sources.append(routed_store)
            return routed_store

        with pytest.raises(QueryProjectionUnavailable):
            restoring_projection.rebuild(fresh_store_factory=route_and_catch_up_target)

        assert hooks.watch_errors == 1
        assert client.get(restoring_projection.active_key) == active_before
        updated_meta = client.hgetall(target_meta_key)
        assert int(updated_meta["revision"]) == high_snapshot.revision
        assert updated_meta[
            "source_fingerprint"
        ] == high_projection._prefix_fingerprint(high_snapshot.revision)
    finally:
        for routed in routed_sources:
            routed.close()
        restored.close()
        if high_source is not None:
            high_source.close()
        source.close()
        writer.close()


def test_native_first_lua_invalidation_error_preserves_payload_bytes():
    from aigineering.adapters.redis_query import _PUBLISH_QUERY

    client = _native_client()
    suffix = uuid4().hex
    generation = f"aig:test:first-failure:{suffix}"
    meta_key = f"{generation}:meta"
    active_key = f"{generation}:active"
    payload_key = f"{generation}:asset:kept"
    client.set(meta_key, "wrong-type")
    client.set(active_key, "old-pointer")
    client.set(payload_key, "before")
    pipeline = client.pipeline(transaction=True)
    pipeline.watch(meta_key, active_key)
    pipeline.multi()
    pipeline.eval(
        _PUBLISH_QUERY,
        3,
        meta_key,
        active_key,
        generation,
        __import__("json").dumps([["SET", payload_key, "after"]]),
        __import__("json").dumps({"status": "ready"}),
        __import__("json").dumps([payload_key]),
        "1",
        "new-digest",
        "full",
    )
    import redis

    with pytest.raises(redis.ResponseError):
        pipeline.execute()
    assert client.get(meta_key) == "wrong-type"
    assert client.get(payload_key) == "before"
    assert client.get(active_key) == "old-pointer"
    pipeline.reset()


def test_native_lua_command_error_fences_full_replacement_and_routed_repair(tmp_path):
    client = _native_client()
    path, source, runtime, asset, _, writer, _ = _native_signed_store_pair(tmp_path)
    try:
        projection = _native_projection(source, runtime, client)
        failing = _NativeFailingLuaClient(client)
        projection._client = failing
        with pytest.raises(QueryProjectionUnavailable):
            projection.rebuild()
        assert failing.server_errors
        assert any(
            type(exc).__name__ == "ResponseError" for exc in failing.server_errors
        )
        generation = projection._generation_root(
            build_query_snapshot(source, domain_id=runtime.genesis.id).digest
        )
        assert client.hgetall(f"{generation}:meta")["status"] == "repairing"
        assert client.get(projection.active_key) is None
        with pytest.raises(QueryProjectionUnavailable):
            projection.get_asset(asset.id)

        projection._client = client
        fresh = SQLiteStore.snapshot_from_path(str(path))
        try:
            repaired = projection.rebuild(fresh_store_factory=lambda: fresh)
            assert repaired.revision == source.get_runtime_revision()
            assert client.get(projection.active_key) == repaired.digest
            assert (
                client.hgetall(f"{projection._generation_root(repaired.digest)}:meta")[
                    "status"
                ]
                == "ready"
            )
        finally:
            fresh.close()
    finally:
        source.close()
        writer.close()


def test_native_lua_command_error_fences_incremental_catchup(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        before_revision = source.get_runtime_revision()
        _native_late_contracts(writer_runtime, "lua-catchup-error", count=1)
        generation = projection._generation_root(client.get(projection.active_key))
        failing = _NativeFailingLuaClient(client)
        projection._client = failing
        with pytest.raises(Exception) as caught:
            projection.catch_up(generation, after_revision=before_revision)
        assert type(caught.value).__name__ == "ResponseError"
        assert failing.server_errors
        assert client.get(projection.active_key) == generation.rsplit(":gen:", 1)[-1]
        assert client.hgetall(f"{generation}:meta")["status"] == "repairing"
        with pytest.raises(QueryProjectionUnavailable):
            projection.get_all_contracts()
    finally:
        source.close()
        writer.close()


def test_native_read_rejects_generation_advanced_after_selection(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        initial_revision = source.get_runtime_revision()

        class FrozenRevisionStore:
            def __getattr__(self, name):
                return getattr(source, name)

            def get_runtime_revision(self):
                return initial_revision

        stale_reader = _native_projection(FrozenRevisionStore(), runtime, client)
        hooks = _NativePipelineHooks(client, pause_first_read=True)
        stale_reader._client = _NativeHookClient(client, hooks)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(stale_reader.get_all_contracts)
            assert hooks.entered.wait(timeout=10)
            later = _native_late_contracts(writer_runtime, "read-race")
            winner = _native_projection(writer, runtime, client)
            winner.catch_up(
                projection._generation_root(client.get(projection.active_key)),
                after_revision=initial_revision,
            )
            winner_namespace = _native_namespace(client, projection)
            hooks.release.set()
            with pytest.raises(QueryProjectionUnavailable):
                result = future.result(timeout=15)
                assert {contract.id for contract in result}.isdisjoint(
                    {contract.id for contract in later}
                )
        assert _native_namespace(client, projection) == winner_namespace
    finally:
        source.close()
        writer.close()


def test_native_catch_up_loser_preserves_winning_generation_bytes(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        initial_revision = source.get_runtime_revision()
        earlier = _native_late_contracts(writer_runtime, "catchup-first", count=1)
        earlier_revision = source.get_runtime_revision()

        class FrozenTargetStore:
            def __getattr__(self, name):
                return getattr(source, name)

            def get_runtime_revision(self):
                return earlier_revision

        stale = _native_projection(FrozenTargetStore(), runtime, client)
        hooks = _NativePipelineHooks(
            client,
            pause_first_execute=True,
            namespace_reader=lambda: _native_namespace(client, projection),
        )
        stale._client = _NativeHookClient(client, hooks)
        generation = projection._generation_root(client.get(projection.active_key))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                stale.catch_up, generation, after_revision=initial_revision
            )
            assert hooks.entered.wait(timeout=10)
            later = _native_late_contracts(writer_runtime, "catchup-later", count=2)
            winner = _native_projection(writer, runtime, client)
            winner.catch_up(generation, after_revision=initial_revision)
            winner_namespace = _native_namespace(client, projection)
            hooks.release.set()
            with pytest.raises(QueryProjectionUnavailable):
                future.result(timeout=15)

        assert hooks.execute_calls == 1
        assert hooks.watch_errors == 1
        assert hooks.after_abort == [winner_namespace]
        assert _native_namespace(client, projection) == winner_namespace
        active = projection._generation_root(client.get(projection.active_key))
        assert client.hgetall(f"{active}:meta")["revision"] == str(
            source.get_runtime_revision()
        )
        assert {contract.id for contract in earlier + later}.issubset(
            client.smembers(f"{active}:contracts")
        )
    finally:
        source.close()
        writer.close()


def test_native_live_read_discards_postfetch_result_and_retries(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        hooks = _NativePipelineHooks(client, pause_first_execute=True)
        projection._client = _NativeHookClient(client, hooks)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(projection.get_all_contracts)
            assert hooks.entered.wait(timeout=10)
            later = _native_late_contracts(writer_runtime, "live-read-race", count=2)
            winner = _native_projection(writer, runtime, client)
            generation = projection._generation_root(client.get(projection.active_key))
            earlier_revision = int(client.hgetall(f"{generation}:meta")["revision"])
            winner.catch_up(generation, after_revision=earlier_revision)
            hooks.release.set()
            result = future.result(timeout=15)

        assert hooks.watch_errors == 1
        assert hooks.execute_calls >= 2
        result_ids = {contract.id for contract in result}
        assert {contract.id for contract in later}.issubset(result_ids)
        assert len(result_ids) == len(result)
        active = projection._generation_root(client.get(projection.active_key))
        assert client.hgetall(f"{active}:meta")["revision"] == str(
            source.get_runtime_revision()
        )
    finally:
        source.close()
        writer.close()


def test_native_rebuild_from_frozen_source_cannot_replace_newer_winner(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    pinned = source.snapshot()
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        initial_revision = source.get_runtime_revision()

        class FrozenStore:
            def __getattr__(self, name):
                return getattr(pinned, name)

            def snapshot(self):
                return pinned.snapshot()

        frozen = _native_projection(FrozenStore(), runtime, client)
        hooks = _NativePipelineHooks(
            client,
            pause_first_execute=True,
            namespace_reader=lambda: _native_namespace(client, projection),
        )
        frozen._client = _NativeHookClient(client, hooks)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(frozen._rebuild)
            assert hooks.entered.wait(timeout=10)
            _native_late_contracts(writer_runtime, "rebuild-winner", count=2)
            winner = _native_projection(writer, runtime, client)
            winner.rebuild()
            winner_namespace = _native_namespace(client, projection)
            hooks.release.set()
            with pytest.raises(QueryProjectionUnavailable):
                future.result(timeout=15)

        assert hooks.execute_calls == 1
        assert hooks.watch_errors == 1
        assert hooks.after_abort == [winner_namespace]
        assert _native_namespace(client, projection) == winner_namespace
        active = projection._generation_root(client.get(projection.active_key))
        assert client.hgetall(f"{active}:meta")["revision"] == str(
            source.get_runtime_revision()
        )
        assert source.get_runtime_revision() > initial_revision
    finally:
        pinned.close()
        source.close()
        writer.close()


def test_native_rebuild_target_metadata_touch_aborts_before_retry(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        old_digest = client.get(projection.active_key)
        _native_late_contracts(writer_runtime, "target-meta", count=1)
        projection.rebuild()
        target_digest = client.get(projection.active_key)
        assert target_digest != old_digest
        client.set(projection.active_key, old_digest)
        before = _native_namespace(client, projection)
        target_meta_key = f"{projection._generation_root(target_digest)}:meta"
        hooks = _NativePipelineHooks(
            client,
            pause_first_execute=True,
            namespace_reader=lambda: _native_namespace(client, projection),
        )
        projection._client = _NativeHookClient(client, hooks)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(projection._rebuild)
            assert hooks.entered.wait(timeout=10)
            client.hset(target_meta_key, mapping=client.hgetall(target_meta_key))
            hooks.release.set()
            rebuilt = future.result(timeout=15)

        assert hooks.execute_calls == 2
        assert hooks.watch_errors == 1
        assert hooks.after_abort == [before]
        assert rebuilt.digest == target_digest
        assert _native_namespace(client, projection) != before
        assert client.get(projection.active_key) == target_digest
    finally:
        source.close()
        writer.close()


def test_native_catch_up_exhausts_three_metadata_conflicts_without_writes(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        initial_revision = source.get_runtime_revision()
        _native_late_contracts(writer_runtime, "exhaustion", count=1)
        generation = projection._generation_root(client.get(projection.active_key))
        meta_key = f"{generation}:meta"
        before = _native_namespace(client, projection)

        def touch_meta(attempt):
            if attempt <= 3:
                client.hset(meta_key, mapping=client.hgetall(meta_key))

        hooks = _NativePipelineHooks(
            client,
            before_execute=touch_meta,
            namespace_reader=lambda: _native_namespace(client, projection),
        )
        projection._client = _NativeHookClient(client, hooks)
        with pytest.raises(QueryProjectionUnavailable):
            projection.catch_up(generation, after_revision=initial_revision)

        assert hooks.execute_calls == 3
        assert hooks.watch_errors == 3
        assert hooks.after_abort == [before, before, before]
        assert _native_namespace(client, projection) == before
    finally:
        source.close()
        writer.close()


def test_native_live_read_rechecks_source_after_validating_exec(tmp_path):
    client = _native_client()
    _, source, runtime, _, _, writer, writer_runtime = _native_signed_store_pair(
        tmp_path
    )
    try:
        projection = _native_projection(source, runtime, client)
        projection.rebuild()
        committed = []

        def commit_before_exec(attempt):
            if attempt == 1:
                committed.extend(
                    _native_late_contracts(writer_runtime, "exec-source-race")
                )

        hooks = _NativePipelineHooks(client, before_execute=commit_before_exec)
        projection._client = _NativeHookClient(client, hooks)
        result = projection.get_all_contracts()

        assert hooks.execute_calls >= 3
        assert hooks.watch_errors == 0
        assert committed
        result_ids = {contract.id for contract in result}
        assert {contract.id for contract in committed}.issubset(result_ids)
        assert len(result_ids) == len(result)
    finally:
        source.close()
        writer.close()


def test_hot_lists_reuse_watched_metadata(temp_sqlite_store, monkeypatch):
    runtime, _, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    query = _projection(temp_sqlite_store, runtime, client)
    snapshot = query.rebuild()
    key = query._generation_root(snapshot.digest) + ":meta"
    reads = []
    hgetall = client.hgetall

    def count(name):
        reads.append(name)
        return hgetall(name)

    monkeypatch.setattr(client, "hgetall", count)
    for load in (
        query.get_all_assets,
        query.get_all_contracts,
        query.get_asset_definitions,
        query.get_content_objects,
        query.get_definition_content_assertions,
    ):
        reads.clear()
        assert load()
        # Selection and WATCH each read once. Payload decoding needs no third read.
        assert reads == [key, key]


def test_filtered_graph_read_still_detects_unrelated_missing_payload(temp_sqlite_store):
    runtime, _, _ = _facts(temp_sqlite_store)
    runtime.accept_asset(build_control_plane_asset(name="other", content="more"))
    client = FakeRedis()
    query = _projection(temp_sqlite_store, runtime, client)
    snapshot = query.rebuild()
    selected, other = temp_sqlite_store.get_definition_content_assertions()
    key = f"{query._generation_root(snapshot.digest)}:assertion:{other['id']}"
    del client.strings[key]
    assert query.get_definition_content_assertions(
        definition_id=selected["definition_id"], content_id=selected["content_id"]
    ) == [selected]
    assert key in client.strings


@pytest.mark.parametrize("damage", ["revision", "digest", "empty"])
def test_invalid_active_metadata_is_observed_without_repair(temp_sqlite_store, damage):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    query = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=True,
    )
    snapshot = query.rebuild()
    meta = client.hashes[query._generation_root(snapshot.digest) + ":meta"]
    if damage == "empty":
        meta.clear()
    else:
        del meta[damage]
    versions = client._versions.copy()
    assert query.status()["reason"] == "projection_invalid"
    with pytest.raises(QueryProjectionUnavailable):
        query.get_asset(asset.id)
    assert client._versions == versions


@pytest.mark.parametrize("count", ["bad", "01", "-1"])
def test_invalid_generation_count_rebuilds(temp_sqlite_store, count):
    runtime, asset, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    query = _projection(temp_sqlite_store, runtime, client)
    snapshot = query.rebuild()
    key = query._generation_root(snapshot.digest) + ":meta"
    client.hset(key, mapping={"asset_count": count})
    assert query.get_all_assets() == [asset]
    assert client.hgetall(key)["asset_count"] == "1"


@pytest.mark.parametrize("filtered", [True, False])
def test_broken_assertion_retries_once_then_reports_corruption(
    temp_sqlite_store, monkeypatch, filtered
):
    from aigineering.adapters.redis_query import CorruptQueryProjection

    runtime, _, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    query = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=True,
    )
    snapshot = query.rebuild()
    key = (
        query._generation_root(snapshot.digest)
        + ":assertion:"
        + snapshot.assertions[0][0]
    )
    client.set(key, "{}")
    attempts = []
    rebuild = query._rebuild

    def broken():
        result = rebuild()
        attempts.append(result.digest)
        client.set(key, '{"definition_id":"other","content_id":42}')
        return result

    monkeypatch.setattr(query, "_rebuild", broken)
    with pytest.raises(CorruptQueryProjection):
        query.get_definition_content_assertions(
            definition_id="unrelated" if filtered else ""
        )
    assert attempts == [snapshot.digest]


@pytest.mark.parametrize(
    "damage", ["missing", "swap", "unselected", "old", "primary", "wrongtype"]
)
@pytest.mark.parametrize("broad", [False, True])
def test_native_filtered_assertion_query_repairs_corruption(
    temp_sqlite_store, damage, broad, monkeypatch
):
    if broad:
        monkeypatch.setattr(
            "aigineering.adapters.redis_query._MAX_FILTER_SCRIPT_ROWS", 1
        )
    client = _native_client()
    runtime, _, _ = _facts(temp_sqlite_store)
    runtime.accept_asset(build_control_plane_asset(name="another", content="other"))
    query = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = query.rebuild()
    selected, other = temp_sqlite_store.get_definition_content_assertions()
    generation = query._generation_root(snapshot.digest)
    index = f"{generation}:assertion-definition:{query._index_token(selected['definition_id'])}"
    unrelated = f"{generation}:assertion:{other['id']}"
    original = client.get(unrelated)
    if damage == "missing":
        client.delete(index)
    elif damage == "swap":
        client.srem(index, selected["id"])
        client.sadd(index, other["id"])
    elif damage == "wrongtype":
        client.set(index, "damaged")
    elif damage == "primary":
        client.srem(f"{generation}:assertions", other["id"])
        client.sadd(f"{generation}:assertions", "substituted")
        client.set(f"{generation}:assertion:substituted", original)
    elif damage == "old":
        client.delete(f"{generation}:assertion-proofs")
    else:
        client.set(unrelated, original.replace("legacy-materialization", "incorrect"))
    assert query.get_definition_content_assertions(
        definition_id=selected["definition_id"], content_id=selected["content_id"]
    ) == [selected]
    assert client.get(unrelated) == original
    assert client.smembers(index) == {selected["id"]}
    assert client.scard(f"{generation}:assertion-proofs") == 2
    assert client.sismember(f"{generation}:assertions", other["id"])


def test_graph_delta_revisits_older_endpoints_and_preserves_overlay(temp_sqlite_store):
    from test_asset_graph_protocol import _graph_batch
    from aigineering.protocol.runtime_record import create_runtime_record
    from aigineering.protocol.wire import asset_to_dict

    runtime = candidate_runtime(temp_sqlite_store)
    decision = runtime.publisher.publish(_graph_batch(runtime), idempotency_key="graph")
    assert decision.accepted
    client = FakeRedis()
    query = _projection(temp_sqlite_store, runtime, client)
    (graph,) = temp_sqlite_store.get_assets_by_name("report")
    payload = asset_to_dict(graph)
    key = f"test:asset:{graph.id}"
    records = []
    for kind in (
        "definition-content.asserted",
        "definition.published",
        "content.published",
    ):
        # Exercise each arrival as the sole new fact at a complete source prefix.
        (row,) = temp_sqlite_store.scan_runtime_records(record_type=f"asset.{kind}")
        records.append(row)
        operations = query._incremental_operations("test", [row], client)
        assert [json.loads(v) for op, k, v in operations if k == key] == [payload]

    direct = (
        100,
        create_runtime_record(
            "asset.committed", {"asset": {**payload, "name": "shadow"}}
        ),
    )
    operations = query._incremental_operations("test", [*records, direct], client)
    assert [json.loads(v) for op, k, v in operations if k == key] == [payload]
    client.set(key, json.dumps(payload))
    assert query._incremental_operations("test", [direct], client) is None
    client.set(key, json.dumps({**payload, "name": "shadow"}))
    assert query._incremental_operations("test", records, client) is None


def test_graph_endpoint_source_advance_retries_delta(temp_sqlite_store, monkeypatch):
    from test_asset_graph_protocol import _graph_batch

    runtime = candidate_runtime(temp_sqlite_store)
    client = FakeRedis()
    query = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=True,
    )
    initial = query.rebuild()
    assert runtime.publisher.publish(
        _graph_batch(runtime), idempotency_key="batch"
    ).accepted
    original = temp_sqlite_store.read_asset_graph_values
    calls = []

    def advance_once(*args):
        calls.append(args)
        if len(calls) == 1:
            runtime.accept_asset(build_control_plane_asset(name="late", content="late"))
        return original(*args)

    monkeypatch.setattr(temp_sqlite_store, "read_asset_graph_values", advance_once)
    assert query.get_all_assets() == sorted(
        temp_sqlite_store.get_all_assets(), key=lambda value: value.id
    )
    assert len(calls) >= 2
    assert client.get(query.active_key) == initial.digest


@pytest.mark.parametrize("damage", ["proofs", "members", "count", "lost-index"])
def test_native_delta_refuses_partial_predecessor(temp_sqlite_store, damage):
    client = _native_client()
    runtime, _, _ = _facts(temp_sqlite_store)
    query = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = query.rebuild()
    generation = query._generation_root(snapshot.digest)
    if damage == "count":
        client.hset(f"{generation}:meta", "assertion_count", "0")
    elif damage == "lost-index":
        client.hdel(f"{generation}:meta", "assertion_count")
        client.delete(f"{generation}:assertions", f"{generation}:assertion-proofs")
    else:
        suffix = "assertion-proofs" if damage == "proofs" else "assertions"
        client.delete(f"{generation}:{suffix}")
    runtime.accept_asset(build_control_plane_asset(name="second", content="second"))
    assert (
        query.get_definition_content_assertions()
        == temp_sqlite_store.get_definition_content_assertions()
    )
    assert client.get(query.active_key) != snapshot.digest


def test_filtered_script_bound_and_broad_read_integrity(temp_sqlite_store, monkeypatch):
    import aigineering.adapters.redis_query as adapter

    runtime, _, _ = _facts(temp_sqlite_store)
    client = FakeRedis()
    query = _projection(temp_sqlite_store, runtime, client)
    (selected,) = temp_sqlite_store.get_definition_content_assertions()
    query.rebuild()
    calls = []
    original = client.eval

    def observe(script, *args):
        if script == _READ_ASSERTIONS:
            calls.append(args[0])
        return original(script, *args)

    monkeypatch.setattr(client, "eval", observe)
    monkeypatch.setattr(adapter, "_MAX_FILTER_SCRIPT_ROWS", 1)
    assert query.get_definition_content_assertions() == [selected]
    assert calls == []
    assert query.get_definition_content_assertions(
        content_id=selected["content_id"]
    ) == [selected]
    assert calls == [2]
    runtime.accept_asset(build_control_plane_asset(name="other", content="other"))
    (other,) = [
        a
        for a in temp_sqlite_store.get_definition_content_assertions()
        if a != selected
    ]
    assert query.get_definition_content_assertions(
        content_id=selected["content_id"]
    ) == [selected]
    generation = query._generation_root(client.get(query.active_key))
    key = f"{generation}:assertion-content:{query._index_token(other['content_id'])}"
    client.sets[key] = {selected["id"]}
    assert query.get_definition_content_assertions(
        content_id=selected["content_id"]
    ) == [selected]
    active = query._generation_root(client.get(query.active_key))
    assert client.smembers(key.replace(generation, active)) == {other["id"]}
    assert calls == [2]


def _assets_with_name(store, name, contents=("first", "second")):
    runtime = candidate_runtime(store)
    assets = [
        runtime.accept_asset(build_control_plane_asset(name=name, content=content))
        for content in contents
    ]
    return runtime, sorted(assets, key=lambda item: item.id)


def _contracts(runtime):
    return [
        runtime.accept_contract(
            build_control_plane_contract(
                name=f"review-{suffix}",
                description=f"Review {suffix}.",
                inputs=("source",),
                outputs=(f"report-{suffix}",),
                activation="source",
            )
        )
        for suffix in ("one", "two")
    ]


def _graph_facts(runtime, prefix):
    contents = [create_content_object(f"{prefix}-content-{index}") for index in (1, 2)]
    definitions = [
        create_signed_definition(
            domain_id=runtime.genesis.id,
            name=f"{prefix}-definition-{index}",
            description=f"Definition {index}",
            content_type="text",
            source_kind="contract-output",
            source_uri=f"task:v3:{prefix}-{index}",
            actor_id=runtime.actor_key.actor_id,
            key_id=runtime.actor_key.key_id,
            signer=runtime.signer,
        )
        for index in (1, 2)
    ]
    for content in contents:
        runtime._publish(content_publication_effect(content))
    for definition in definitions:
        runtime._publish(definition_publication_effect(definition))
    return contents, definitions


def _index_key(projection, generation, index_kind, value):
    name = "asset-name" if index_kind == "name" else "asset-definition"
    return f"{generation}:{name}:{projection._index_token(value)}"


def _query_indexed(projection, index_kind, value):
    if index_kind == "name":
        return projection.get_assets_by_name(value)
    return projection.get_assets_by_definition(value)


@pytest.mark.parametrize("index_kind", ["name", "definition"])
@pytest.mark.parametrize("damage_after_delta", [False, True])
def test_secondary_index_subset_triggers_rebuild(
    temp_sqlite_store, index_kind, damage_after_delta
):
    name = f"shared-{uuid4().hex[:8]}"
    runtime, assets = _assets_with_name(temp_sqlite_store, name)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    if damage_after_delta:
        extra = runtime.accept_asset(
            build_control_plane_asset(name=name, content="third")
        )
        assert {item.id for item in projection.get_assets_by_name(name)} == {
            assets[0].id,
            assets[1].id,
            extra.id,
        }
    value = name if index_kind == "name" else assets[0].definition_hash
    index_key = _index_key(projection, generation, index_kind, value)
    expected = sorted(
        temp_sqlite_store.get_assets_by_name(name), key=lambda item: item.id
    )
    assert client.smembers(index_key) == {item.id for item in expected}
    client.srem(index_key, min(client.smembers(index_key)))
    assert client.scard(index_key) == len(expected) - 1

    assert _query_indexed(projection, index_kind, value) == expected
    active_generation = projection._generation_root(client.get(projection.active_key))
    active_index_key = _index_key(projection, active_generation, index_kind, value)
    assert client.smembers(active_index_key) == {item.id for item in expected}


@pytest.mark.parametrize("index_kind", ["name", "definition"])
def test_secondary_index_missing_key_rebuilds(temp_sqlite_store, index_kind):
    name = f"shared-{uuid4().hex[:8]}"
    runtime, assets = _assets_with_name(temp_sqlite_store, name)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    value = name if index_kind == "name" else assets[0].definition_hash
    index_key = _index_key(projection, generation, index_kind, value)
    expected = sorted(
        temp_sqlite_store.get_assets_by_name(name), key=lambda item: item.id
    )
    client.delete(index_key)
    assert client.smembers(index_key) == set()

    assert _query_indexed(projection, index_kind, value) == expected
    assert client.smembers(index_key) == {item.id for item in expected}


@pytest.mark.parametrize("index_kind", ["name", "definition"])
@pytest.mark.parametrize("damage_after_delta", [False, True])
def test_native_secondary_index_subset_triggers_rebuild(
    temp_sqlite_store, index_kind, damage_after_delta
):
    client = _native_client()
    name = f"native-shared-{uuid4().hex[:8]}"
    runtime, assets = _assets_with_name(temp_sqlite_store, name)
    projection = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    if damage_after_delta:
        extra = runtime.accept_asset(
            build_control_plane_asset(name=name, content="third")
        )
        assert {item.id for item in projection.get_assets_by_name(name)} == {
            assets[0].id,
            assets[1].id,
            extra.id,
        }
    value = name if index_kind == "name" else assets[0].definition_hash
    index_key = _index_key(projection, generation, index_kind, value)
    expected = sorted(
        temp_sqlite_store.get_assets_by_name(name), key=lambda item: item.id
    )
    assert client.smembers(index_key) == {item.id for item in expected}
    client.srem(index_key, min(client.smembers(index_key)))

    assert _query_indexed(projection, index_kind, value) == expected
    active_generation = projection._generation_root(client.get(projection.active_key))
    active_index_key = _index_key(projection, active_generation, index_kind, value)
    assert client.smembers(active_index_key) == {item.id for item in expected}


def test_wrong_primary_payload_is_not_returned_as_wrong_object(temp_sqlite_store):
    runtime = candidate_runtime(temp_sqlite_store)
    first = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    second = runtime.accept_asset(build_control_plane_asset(name="beta", content="two"))
    contract_a, contract_b = _contracts(runtime)
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)

    first_key = f"{generation}:asset:{first.id}"
    client.strings[first_key] = client.strings[f"{generation}:asset:{second.id}"]
    assert projection.get_asset(first.id) == first
    assert json.loads(client.strings[first_key])["id"] == first.id

    contract_key = f"{generation}:contract:{contract_a.id}"
    client.strings[contract_key] = client.strings[
        f"{generation}:contract:{contract_b.id}"
    ]
    assert projection.get_contract(contract_a.id) == contract_a
    assert json.loads(client.strings[contract_key])["id"] == contract_a.id


def test_many_wrong_payload_is_repaired(temp_sqlite_store):
    runtime = candidate_runtime(temp_sqlite_store)
    first = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    second = runtime.accept_asset(build_control_plane_asset(name="beta", content="two"))
    contents, definitions = _graph_facts(runtime, "wrong-many")
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)

    asset_key = f"{generation}:asset:{first.id}"
    client.strings[asset_key] = client.strings[f"{generation}:asset:{second.id}"]
    assert projection.get_all_assets() == sorted(
        temp_sqlite_store.get_all_assets(), key=lambda item: item.id
    )
    assert json.loads(client.strings[asset_key])["id"] == first.id

    content_key = f"{generation}:content:{contents[0].id}"
    client.strings[content_key] = client.strings[
        f"{generation}:content:{contents[1].id}"
    ]
    assert projection.get_content_objects() == sorted(
        temp_sqlite_store.get_content_objects(), key=lambda item: item["id"]
    )
    assert json.loads(client.strings[content_key])["id"] == contents[0].id

    definition_key = f"{generation}:definition:{definitions[0].id}"
    client.strings[definition_key] = client.strings[
        f"{generation}:definition:{definitions[1].id}"
    ]
    assert projection.get_asset_definitions() == sorted(
        temp_sqlite_store.get_asset_definitions(), key=lambda item: item["id"]
    )
    assert json.loads(client.strings[definition_key])["id"] == definitions[0].id


def test_one_payload_outside_primary_index_raises_corruption(
    temp_sqlite_store, monkeypatch
):
    runtime = candidate_runtime(temp_sqlite_store)
    asset = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    client = FakeRedis()
    strict = RedisQueryProjection(
        temp_sqlite_store,
        client,
        domain_id=runtime.genesis.id,
        redis_errors=(FakeRedisError,),
        strict=True,
    )
    snapshot = strict.rebuild()
    generation = strict._generation_root(snapshot.digest)
    ghost = f"asset:ghost-{uuid4().hex}"
    ghost_key = f"{generation}:asset:{ghost}"
    client.set(ghost_key, client.get(f"{generation}:asset:{asset.id}"))
    assert not client.sismember(f"{generation}:assets", ghost)

    monkeypatch.setattr(strict, "_rebuild", lambda: snapshot)
    with pytest.raises(CorruptQueryProjection):
        strict.get_asset(ghost)


def test_one_payload_outside_primary_index_is_repaired(temp_sqlite_store):
    runtime = candidate_runtime(temp_sqlite_store)
    asset = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    ghost = f"asset:ghost-{uuid4().hex}"
    ghost_key = f"{generation}:asset:{ghost}"
    client.set(ghost_key, client.get(f"{generation}:asset:{asset.id}"))

    assert projection.get_asset(ghost) is None
    assert client.get(ghost_key) is None
    assert projection.get_asset(asset.id) == asset


def test_one_missing_payload_with_primary_membership_rebuilds(temp_sqlite_store):
    runtime = candidate_runtime(temp_sqlite_store)
    asset = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    key = f"{generation}:asset:{asset.id}"
    client.strings.pop(key)

    assert projection.get_asset(asset.id) == asset
    assert client.get(key) is not None


def test_native_wrong_payload_is_repaired(temp_sqlite_store):
    client = _native_client()
    runtime = candidate_runtime(temp_sqlite_store)
    first = runtime.accept_asset(build_control_plane_asset(name="alpha", content="one"))
    second = runtime.accept_asset(build_control_plane_asset(name="beta", content="two"))
    contract_a, contract_b = _contracts(runtime)
    projection = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)

    first_key = f"{generation}:asset:{first.id}"
    client.set(first_key, client.get(f"{generation}:asset:{second.id}"))
    assert projection.get_asset(first.id) == first
    assert json.loads(client.get(first_key))["id"] == first.id

    contract_key = f"{generation}:contract:{contract_a.id}"
    client.set(contract_key, client.get(f"{generation}:contract:{contract_b.id}"))
    assert projection.get_contract(contract_a.id) == contract_a
    assert json.loads(client.get(contract_key))["id"] == contract_a.id

    client.set(first_key, client.get(f"{generation}:asset:{second.id}"))
    assert projection.get_all_assets() == sorted(
        temp_sqlite_store.get_all_assets(), key=lambda item: item.id
    )

    ghost = f"asset:ghost-{uuid4().hex}"
    ghost_key = f"{generation}:asset:{ghost}"
    client.set(ghost_key, client.get(f"{generation}:asset:{second.id}"))
    assert projection.get_asset(ghost) is None
    assert client.get(ghost_key) is None


def test_native_many_wrong_graph_payload_is_repaired(temp_sqlite_store):
    client = _native_client()
    runtime = candidate_runtime(temp_sqlite_store)
    contents, definitions = _graph_facts(runtime, "native-wrong-many")
    projection = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)

    content_key = f"{generation}:content:{contents[0].id}"
    client.set(content_key, client.get(f"{generation}:content:{contents[1].id}"))
    assert projection.get_content_objects() == sorted(
        temp_sqlite_store.get_content_objects(), key=lambda item: item["id"]
    )
    assert json.loads(client.get(content_key))["id"] == contents[0].id

    definition_key = f"{generation}:definition:{definitions[0].id}"
    client.set(
        definition_key,
        client.get(f"{generation}:definition:{definitions[1].id}"),
    )
    assert projection.get_asset_definitions() == sorted(
        temp_sqlite_store.get_asset_definitions(), key=lambda item: item["id"]
    )
    assert json.loads(client.get(definition_key))["id"] == definitions[0].id


def test_index_token_is_exact_non_normalizing_utf8():
    nfc = "caf\u00e9"
    nfd = "cafe\u0301"
    assert nfc.encode("utf-8") != nfd.encode("utf-8")
    assert (
        RedisQueryProjection._index_token(nfc)
        == hashlib.sha256(nfc.encode("utf-8")).hexdigest()
    )
    assert (
        RedisQueryProjection._index_token(nfd)
        == hashlib.sha256(nfd.encode("utf-8")).hexdigest()
    )
    assert RedisQueryProjection._index_token(nfc) != RedisQueryProjection._index_token(
        nfd
    )
    assert compute_content_hash(nfd) == RedisQueryProjection._index_token(nfc)

    samples = ["caf\u00e9", "cafe\u0301", "cafe", "\u00e5", "a\u030a", "A", "a"]
    for left in samples:
        for right in samples:
            assert (
                RedisQueryProjection._index_token(left)
                == RedisQueryProjection._index_token(right)
            ) is (left.encode("utf-8") == right.encode("utf-8"))


@pytest.mark.parametrize(
    ("published", "queried"),
    [
        ("caf\u00e9", "cafe\u0301"),
        ("cafe\u0301", "caf\u00e9"),
        ("caf\u00e9", "caf\u00e9"),
        ("cafe\u0301", "cafe\u0301"),
    ],
)
def test_nfc_nfd_queries_match_sqlite_projection(temp_sqlite_store, published, queried):
    runtime = candidate_runtime(temp_sqlite_store)
    asset = runtime.accept_asset(
        build_control_plane_asset(name=published, content="accent evidence")
    )
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    projection.rebuild()

    expected = StoreQueryProjection(temp_sqlite_store).get_assets_by_name(queried)
    assert projection.get_assets_by_name(queried) == expected
    if published == queried:
        assert expected == [asset]
    else:
        assert expected == []


@pytest.mark.parametrize(
    ("published", "queried"),
    [("caf\u00e9", "cafe\u0301"), ("cafe\u0301", "caf\u00e9")],
)
def test_native_nfc_nfd_queries_match_sqlite_projection(
    temp_sqlite_store, published, queried
):
    client = _native_client()
    nonce = uuid4().hex[:8]
    published_name = f"{published}-{nonce}"
    queried_name = f"{queried}-{nonce}"
    runtime = candidate_runtime(temp_sqlite_store)
    asset = runtime.accept_asset(
        build_control_plane_asset(name=published_name, content="accent evidence")
    )
    projection = _native_projection(temp_sqlite_store, runtime, client)
    projection.rebuild()

    assert projection.get_assets_by_name(queried_name) == []
    assert temp_sqlite_store.get_assets_by_name(queried_name) == []
    assert projection.get_assets_by_name(published_name) == [asset]
    assert temp_sqlite_store.get_assets_by_name(published_name) == [asset]


def test_rebuild_clears_stale_normalized_index_token_and_preserves_digest(
    temp_sqlite_store,
):
    runtime = candidate_runtime(temp_sqlite_store)
    nfd = "cafe\u0301"
    asset = runtime.accept_asset(
        build_control_plane_asset(name=nfd, content="accent evidence")
    )
    client = FakeRedis()
    projection = _projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    assert (
        snapshot.digest
        == build_query_snapshot(temp_sqlite_store, domain_id=runtime.genesis.id).digest
    )
    generation = projection._generation_root(snapshot.digest)
    stale_token = compute_content_hash(nfd)
    exact_token = projection._index_token(nfd)
    assert stale_token != exact_token
    stale_key = f"{generation}:asset-name:{stale_token}"
    exact_key = f"{generation}:asset-name:{exact_token}"
    client.sadd(stale_key, asset.id)
    client.sadd(stale_key, "asset:stale")

    rebuilt = projection.rebuild()

    assert rebuilt.digest == snapshot.digest
    assert stale_key not in client.sets
    assert client.sets[exact_key] == {asset.id}
    assert projection.get_assets_by_name("caf\u00e9") == []
    assert projection.get_assets_by_name(nfd) == [asset]


def test_native_rebuild_clears_stale_normalized_index_token(temp_sqlite_store):
    client = _native_client()
    runtime = candidate_runtime(temp_sqlite_store)
    nfd = f"cafe\u0301-{uuid4().hex[:8]}"
    nfc = unicodedata.normalize("NFC", nfd)
    assert nfd != nfc
    asset = runtime.accept_asset(
        build_control_plane_asset(name=nfd, content="accent evidence")
    )
    projection = _native_projection(temp_sqlite_store, runtime, client)
    snapshot = projection.rebuild()
    generation = projection._generation_root(snapshot.digest)
    stale_token = compute_content_hash(nfd)
    exact_token = projection._index_token(nfd)
    assert stale_token != exact_token
    stale_key = f"{generation}:asset-name:{stale_token}"
    exact_key = f"{generation}:asset-name:{exact_token}"
    client.sadd(stale_key, asset.id)

    rebuilt = projection.rebuild()

    assert rebuilt.digest == snapshot.digest
    assert client.exists(stale_key) == 0
    assert client.smembers(exact_key) == {asset.id}
    assert projection.get_assets_by_name(nfc) == []
    assert temp_sqlite_store.get_assets_by_name(nfc) == []
    assert projection.get_assets_by_name(nfd) == [asset]


def test_docker_redis_provisioning_command_failure_is_hard_failure():
    calls = []

    def failing_run(command, **kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(
            command, 1, stdout="", stderr="image missing"
        )

    with pytest.raises(RuntimeError, match="Docker Redis provisioning failed"):
        _start_docker_redis(
            run=failing_run,
            connect=lambda: True,
            sleep=lambda _interval: None,
        )
    assert calls and calls[0][:4] == ["docker", "run", "--rm", "-d"]


def test_docker_redis_unavailable_is_hard_failure():
    def missing_docker(*args, **kwargs):
        raise FileNotFoundError("docker")

    with pytest.raises(RuntimeError, match="Docker Redis provisioning failed"):
        _start_docker_redis(
            run=missing_docker,
            connect=lambda: True,
            sleep=lambda _interval: None,
        )


def test_docker_redis_ping_timeout_is_hard_failure_and_removes_container():
    commands = []

    def fake_run(command, **kwargs):
        commands.append(list(command))
        if command[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="container-123\n", stderr=""
            )
        return subprocess.CompletedProcess(
            command, 0, stdout="127.0.0.1:6399\n", stderr=""
        )

    attempts = []

    def never_ready():
        attempts.append(1)
        return False

    with pytest.raises(RuntimeError, match="did not answer PING"):
        _start_docker_redis(
            run=fake_run,
            connect=never_ready,
            sleep=lambda _interval: None,
            max_attempts=3,
            interval=0,
        )
    assert len(attempts) == 3
    assert ["docker", "rm", "-f", "container-123"] in commands


def test_configured_redis_url_takes_precedence(monkeypatch):
    monkeypatch.setenv("AIG_REDIS_TEST_URL", "redis://127.0.0.1:1/0")
    assert _native_redis_url() == "redis://127.0.0.1:1/0"
