"""One exact Asset, including the historical package and optional review target."""

import json

import pytest
from click.testing import CliRunner

from aigineering.cli.main import cli
from aigineering.core.sqlite_store import SQLiteStore


@pytest.fixture
def run(tmp_path, monkeypatch):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AIGINEERING_COLLABORATION", "local")
    monkeypatch.setenv("AIG_ACTOR_KEY_FILE", str(tmp_path / "key"))

    def invoke(*args, code=0):
        result = runner.invoke(cli, [*args, "--json"])
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.stdout)

    invoke("domain", "init")
    return invoke


def test_trace_recovers_original_disclosure_after_same_name_and_rebuild(
    run, monkeypatch
):
    def add(text):
        return run("asset", "add", "--name", "samples", "--content", text)["id"]

    first = add("PRIVATE_VALUE")
    task = run(
        "task",
        "create",
        "--name",
        "measure",
        "--input",
        "samples",
        "--output",
        "report",
    )["contract_id"]
    run(
        "run",
        "--once",
        "--worker",
        "mock",
        "--mock-output",
        '/exec {"outputs":{"report":"PRIVATE_OUTPUT"}}',
    )
    second = add("NEWER_VALUE")
    with SQLiteStore(".aig/store.db") as store:
        output = store.get_assets_by_name("report")[0]
        claim = store.get_claim(task)
        before = store.runtime_materialization_digest()
        assert store.rebuild_runtime_materializations(strict=True) == before
        revision = store.get_runtime_revision()
    trace = run("asset", "trace", output.id, "--contract-id", task)
    assert trace["revision"] == revision
    assert trace["acceptance"]["status"] == "satisfied"
    producer = trace["producer"]
    assert producer["contract_id"] == task
    assert producer["claim_id"] == claim["claim_id"]
    assert producer["package_id"] == claim["package_id"]
    assert producer["package_status"] == "verified"
    assert [
        (item["asset_id"], item["role"]) for item in producer["disclosed_assets"]
    ] == [(first, "input")]
    for forbidden in (second, "PRIVATE_VALUE", "PRIVATE_OUTPUT", "NEWER_VALUE"):
        assert forbidden not in json.dumps(trace)
    from aigineering.asset_trace import read_asset_trace

    with (
        SQLiteStore(".aig/store.db", read_only=True) as store,
        store.read_transaction(),
    ):

        def forbidden_scan(*args, **kwargs):
            raise AssertionError("must not scan unrelated history")

        monkeypatch.setattr(store, "scan_runtime_records", forbidden_scan)
        assert read_asset_trace(store, output.id)["producer"] == producer
        get_asset = store.get_asset
        monkeypatch.setattr(store, "get_assets_by_ids", lambda ids: [get_asset(second)])
        failed = read_asset_trace(store, output.id)["producer"]
        assert failed["package_status"] == "unavailable"
        assert failed["disclosed_assets"] == []
        assert store.get_runtime_revision() == revision


def test_trace_distinguishes_exact_quote_slice_and_assertion(run):
    source = run(
        "asset",
        "add",
        "--name",
        "obs",
        "--content",
        '{"n":60.0}',
        "--source-uri",
        "task:v3:invented",
    )["id"]
    assert run("asset", "trace", source)["producer"]["contract_id"] is None
    result = CliRunner().invoke(
        cli, ["artifact", "cite", source, "--name", "value", "--pointer", "/n"]
    )
    assert result.exit_code == 0, result.output
    ev = json.loads(result.stdout)["id"]
    view = run("asset", "trace", ev)
    assert view["artifact"]["verification"] == "exact_quote"
    assert view["artifact"]["parents"] == [source]
    assert view["semantic_support"] == "not_evaluated"
    payload = json.loads(run("asset", "show", "--id", ev)["content"])
    payload["payload"]["quote"] = "61.0"
    bad = run("asset", "add", "--name", "wrong", "--content", json.dumps(payload))["id"]
    assert run("asset", "trace", bad)["artifact"]["verification"] == "invalid"
    sliced = run(
        "asset", "slice", "obs", "--slice-name", "part", "--range", "chars:5-9"
    )
    (edge,) = run("asset", "trace", sliced["id"])["slices"]
    assert edge["valid"] and edge["source_asset_id"] == source
    assert run("asset", "trace", "missing", code=1)["error"] == "asset_not_found"


def test_research_cross_task_trace_and_operator_audit(tmp_path, monkeypatch):
    from examples.cli_research.audit import audit
    from test_cli_research import _configured_workspace, _run_configured

    workspace, config, *_ = _configured_workspace(
        tmp_path, monkeypatch, fail_once=False
    )
    result = _run_configured(workspace, config)
    assert result.exit_code == 0, result.output
    root_id = json.loads(result.output)["contract_id"]
    with (
        SQLiteStore(workspace / ".aig" / "store.db", read_only=True) as store,
        store.read_transaction(),
    ):
        before = store.get_runtime_revision()
        (report,) = store.get_assets_by_name("measurement_report")
        result = CliRunner().invoke(
            cli,
            [
                "-C",
                str(workspace),
                "asset",
                "trace",
                report.id,
                "--contract-id",
                root_id,
                "--json",
            ],
        )
        assert result.exit_code == 0, (result.output, result.exception)
        view = json.loads(result.stdout)
        assert view["producer"]["contract_id"] != root_id
        assert view["acceptance"]["cross_root"] is False
        assert view["acceptance"]["producer_root_contract_id"] == root_id
        reviewer = view["acceptance"]["reviews"][0]["reviewer"]
        assert reviewer["package_status"] == "verified"
        assert reviewer["actor_id"] != view["producer"]["actor_id"]
        assert {
            a["name"] for a in reviewer["disclosed_assets"] if a["exact_binding"]
        } == {"sample"}
        assert (
            len(
                [
                    d
                    for d in view["producer"]["disclosed_assets"]
                    if d["role"] == "context"
                ]
            )
            > 0
        )
        checked = audit(store, root_id, report.id)
        assert (
            checked["matching_observation_ids"]
            == json.loads(report.content)["observation_asset_ids"]
        )
        assert checked["reviewer_disclosed_observation_ids"] == []
        assert store.get_runtime_revision() == before


def test_legacy_grant_only_recovers_matching_package(run, monkeypatch):
    original = SQLiteStore.claim_contract

    def legacy(store, *args, **kwargs):
        kwargs.pop("package")
        return original(store, *args, **kwargs)

    monkeypatch.setattr(SQLiteStore, "claim_contract", legacy)
    run("asset", "add", "--name", "sample", "--content", "original")
    run("task", "create", "--name", "legacy", "--input", "sample", "--output", "result")
    run(
        "run",
        "--once",
        "--worker",
        "mock",
        "--mock-output",
        '/exec {"outputs":{"result":"ok"}}',
    )
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        (output,) = store.get_assets_by_name("result")
    assert run("asset", "trace", output.id)["producer"]["package_status"] == "verified"
    run("asset", "add", "--name", "sample", "--content", "later")
    producer = run("asset", "trace", output.id)["producer"]
    assert producer["package_status"] == "unavailable"
    assert not producer["disclosed_assets"]


def test_incoming_slice_lookup_uses_index_after_reopen(tmp_path):
    import sqlite3

    path = tmp_path / "claims.db"
    with SQLiteStore(path):
        pass
    with SQLiteStore(path):
        with sqlite3.connect(path) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM claims WHERE replacement_asset_id = ?",
                ("asset",),
            ).fetchall()
    assert "idx_claims_replacement_asset" in str(plan)


@pytest.mark.parametrize("original", ['{"ok":1}', '{"ok":false,"ok":true}'])
def test_audit_requires_unambiguous_typed_observation(original):
    from examples.cli_research.audit import check_original

    with pytest.raises(ValueError):
        check_original(original, {"ok": True})


def test_acceptance_distinguishes_source_from_target_and_missing_proofs(
    run, monkeypatch
):
    from aigineering.task_acceptance import read_task_acceptance

    def create(name, *extra):
        return run("task", "create", "--name", name, "--output", "report", *extra)[
            "contract_id"
        ]

    producer = create("write")
    run(
        "run",
        "--once",
        "--worker",
        "mock",
        "--mock-output",
        '/exec {"outputs":{"report":"private-version"}}',
    )
    with SQLiteStore(".aig/store.db", read_only=True) as store:
        (output,) = store.get_assets_by_name("report")

    # A direct publisher can point its source URI at a real Task.
    other = run(
        "asset",
        "add",
        "--name",
        "report",
        "--content",
        "other-version",
        "--source-uri",
        producer,
    )["id"]
    policy = {
        "mode": "mechanical",
        "output_requirements": {"report": {"content_id": output.content_hash}},
    }
    target = create("consume", "--acceptance-policy", json.dumps(policy))
    view = run("task", "acceptance", target)
    assert view["root_contract_id"] == target
    assert view["domain_id"]
    (slot,) = view["outputs"]
    assert slot["asset_id"] == output.id
    candidates = {item["asset_id"]: item for item in slot["candidates"]}
    claimed, direct = candidates[output.id], candidates[other]
    assert claimed["source"] == "claim"
    assert (
        claimed["producer_contract_id"]
        == claimed["producer_root_contract_id"]
        == producer
    )
    assert (
        claimed["producer_domain_id"]
        == direct["producer_domain_id"]
        == view["domain_id"]
    )
    assert claimed["cross_root"] is True
    assert direct["status"] == "ineligible"
    assert direct["source"] == "unclaimed"
    assert (
        direct["producer_contract_id"]
        is direct["producer_root_contract_id"]
        is direct["cross_root"]
        is None
    )
    assert "private-version" not in json.dumps(view)
    assert "other-version" not in json.dumps(view)
    trace = run("asset", "trace", output.id, "--contract-id", target)
    assert trace["acceptance"]["cross_root"] is True
    assert trace["acceptance"]["root_contract_id"] == target
    assert trace["producer"]["contract_id"] == claimed["producer_contract_id"]
    text = CliRunner().invoke(cli, ["task", "acceptance", target])
    assert "cross-root" in text.output and producer in text.output

    with (
        SQLiteStore(".aig/store.db", read_only=True) as store,
        store.read_transaction(),
    ):

        def no_scan(*args, **kwargs):
            raise AssertionError("do not scan unrelated history for provenance")

        for name in ("scan_runtime_records", "get_all_contracts", "get_all_assets"):
            monkeypatch.setattr(store, name, no_scan)
        assert read_task_acceptance(store, target) == view
        with monkeypatch.context() as patch:
            from aigineering.asset_trace import read_asset_trace

            reads = []
            committed = store.read_asset_commit_facts

            def record_read(key):
                reads.append(key)
                return committed(key)

            patch.setattr(store, "read_asset_commit_facts", record_read)
            assert read_asset_trace(store, output.id, contract_id=target) == trace
            assert reads == [output.id]
        with monkeypatch.context() as patch:
            read_facts = store.read_task_facts
            patch.setattr(
                store,
                "read_task_facts",
                lambda cid, kinds: (
                    ()
                    if cid == producer and "contract.declared" in kinds
                    else read_facts(cid, kinds)
                ),
            )
            item = next(
                c
                for c in read_task_acceptance(store, target)["outputs"][0]["candidates"]
                if c["asset_id"] == output.id
            )
            assert item["producer_root_contract_id"] is item["cross_root"] is None

        monkeypatch.setattr(store, "get_claim_grant_record_id", lambda _: None)
        incomplete = read_task_acceptance(store, target)["outputs"][0]
        assert incomplete["asset_id"] == output.id
        unknown = next(
            c for c in incomplete["candidates"] if c["asset_id"] == output.id
        )
        assert unknown["source"] == "unavailable"
        assert unknown["producer_contract_id"] is unknown["cross_root"] is None
        assert store.get_runtime_revision() == view["revision"]
