"""Executable constraints for the 0.5 design/change/evidence workflow."""

import ast
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]


def _public_markdown_files() -> tuple[Path, ...]:
    roots = (
        "README.md",
        "README.zh-CN.md",
        "DESIGN.md",
        "ROADMAP.md",
        "CONTRIBUTING.md",
        "SKILL.md",
        "docs",
        "changes",
        "reports",
        "conformance",
    )
    files: list[Path] = []
    for relative in roots:
        path = ROOT / relative
        if path.is_file():
            files.append(path)
        else:
            files.extend(path.rglob("*.md"))
    return tuple(files)


def test_current_design_describes_closed_atomic_asset_runtime():
    design = (ROOT / "DESIGN.md").read_text()
    change = (ROOT / "changes/137-closed-primitive-task-runtime.md").read_text()
    for concept in (
        "one SQLite transaction",
        "Any admitted Asset",
        "no post-completion",
        "schema 24",
    ):
        assert concept.lower() in design.lower()
    for section in (
        "## Problem",
        "## Resulting design",
        "## Public compatibility",
        "## Verification scope",
    ):
        assert section in change


def test_public_sources_do_not_reference_private_workspaces():
    roots = (
        "README.md",
        "README.zh-CN.md",
        "DESIGN.md",
        "ROADMAP.md",
        "CONTRIBUTING.md",
        "SKILL.md",
        "docs",
        "changes",
        "reports",
        "src",
        "tests",
    )
    forbidden = ("." + "omo/", "." + "internal-docs", "internal " + "ADR")

    for relative in roots:
        path = ROOT / relative
        files = (path,) if path.is_file() else tuple(path.rglob("*"))
        for file in files:
            if (
                not file.is_file()
                or file.name == "AGENTS.md"
                or file.suffix not in {".md", ".py", ".toml"}
            ):
                continue
            content = file.read_text(encoding="utf-8")
            for marker in forbidden:
                assert marker not in content, (
                    f"{file.relative_to(ROOT)} contains {marker}"
                )


def test_documentation_index_routes_to_unique_public_owners():
    index = (ROOT / "docs/README.md").read_text(encoding="utf-8")

    for owner in (
        "../DESIGN.md",
        "boundary-invariants.md",
        "adr/",
        "../changes/",
        "../ROADMAP.md",
        "../reports/README.md",
        "../conformance/",
        "../CONTRIBUTING.md",
        "../SKILL.md",
    ):
        assert f"]({owner})" in index


def test_public_skill_prefers_real_workers_and_routes_harness_migration():
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "HarnessCandidateAdapter" in skill
    assert "docs/reference/agent-harness-migration.md" in skill
    assert "Mock workers" in skill or "mock" in skill.lower()
    assert "aig worker next" in skill
    assert "signed" in skill and "Candidate" in skill
    assert "--input" in readme
    assert "README.zh-CN.md" in readme
    assert "--worker mock" not in readme.split("## Planning", 1)[0]


def test_harness_adapter_delegates_to_the_workerhost_compiler():
    harness = (ROOT / "src/aigineering/agent/harness.py").read_text(encoding="utf-8")
    worker = (ROOT / "src/aigineering/agent/worker.py").read_text(encoding="utf-8")

    assert "compile_worker_envelope" in harness
    assert "claim_bound_graph_output_effects" not in harness
    assert worker.count("def compile_worker_envelope(") == 1
    tree = ast.parse(worker)
    graph_owner = "claim_bound_graph_output_effects"
    owners = [
        node.module
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and any((item.asname or item.name) == graph_owner for item in node.names)
    ]
    assert owners == ["aigineering.protocol.effect_builders"]
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == graph_owner
        for node in ast.walk(tree)
    )
    callers = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "claim_bound_graph_output_effects"
            for call in ast.walk(node)
        )
    }
    assert callers == {"compile_worker_envelope", "_compile_attestation_action"}


def test_public_markdown_local_links_resolve():
    link_pattern = re.compile(r"(?<!!)\[[^]]*]\(([^)]+)\)")

    for source in _public_markdown_files():
        content = source.read_text(encoding="utf-8")
        for raw_target in link_pattern.findall(content):
            target = raw_target.split("#", 1)[0].strip()
            if not target or "://" in target or target.startswith("mailto:"):
                continue
            resolved = (source.parent / target).resolve()
            assert resolved.exists(), (
                f"{source.relative_to(ROOT)} links to missing {raw_target}"
            )


def test_released_changes_are_ordered_and_design_identifies_its_scope():
    redis_change = (ROOT / "changes/003-redis-query-projection.md").read_text(
        encoding="utf-8"
    )
    identity_change = (
        ROOT / "changes/004-signed-definition-content-graph.md"
    ).read_text(encoding="utf-8")
    redis_adr = (
        ROOT / "docs/adr/ADR-016-disposable-redis-query-projection.md"
    ).read_text(encoding="utf-8")
    identity_adr = (
        ROOT / "docs/adr/ADR-017-signed-definition-content-graph.md"
    ).read_text(encoding="utf-8")
    design = (ROOT / "DESIGN.md").read_text(encoding="utf-8")

    assert "Status: Implemented and verified" in redis_change
    assert "Change 003 is closed" in identity_change
    assert "Status: Partially superseded by ADR-027" in redis_adr
    assert (ROOT / "docs/adr/ADR-027-required-redis-collaboration.md").is_file()
    assert "Status: Implemented and verified" in identity_change
    assert "Status: Accepted" in identity_adr
    from aigineering import __version__

    assert (
        "Status: implemented development snapshot" in design
        or f"Status: implemented truth for v{__version__}" in design
    )
    assert "Local collaboration is the default" in design
    assert (ROOT / "docs/adr/ADR-049-local-collaboration.md").is_file()
    assert "Definition identity" in design


def test_redis_adapter_cannot_enter_correctness_owners():
    forbidden = (
        "src/aigineering/core/commitment.py",
        "src/aigineering/core/authority.py",
        "src/aigineering/core/causal_allowance.py",
        "src/aigineering/core/sqlite_store.py",
        "src/aigineering/core/acceptance.py",
        "src/aigineering/core/lifecycle_facts.py",
        "src/aigineering/core/fact_reducer.py",
    )

    for relative in forbidden:
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "redis" not in source.lower()
        assert "query_projection" not in source


def test_legacy_runtime_files_stay_out_of_release_artifacts():
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "src/aigineering/core/runtime_ingress.py" not in project
    for path in (
        "engine.py",
        "context_overflow.py",
        "method_registry.py",
        "method_runtime.py",
        "continuation_manager.py",
        "state_serializer.py",
        "runtime_ingress.py",
    ):
        assert not (ROOT / "src/aigineering/core" / path).exists()
    assert not list((ROOT / "src/aigineering/core/method_handlers").glob("*.py"))

    assert "src/aigineering/core/startup_check.py" not in project
    assert not (ROOT / "src/aigineering/core/startup_check.py").exists()


def test_contract_cli_uses_candidate_commitment_not_legacy_ingress():
    source = (ROOT / "src/aigineering/cli/contract.py").read_text(encoding="utf-8")

    owner = (ROOT / "src/aigineering/local_signing.py").read_text(encoding="utf-8")
    assert "publish_task_contract" in source
    assert "commit_local_effect" in owner
    assert "contract_declaration_effect" in owner
    assert "RuntimeIngress" not in source
    assert "inject_contract" not in source


def test_cli_asset_publication_uses_only_the_signed_candidate_path():
    directory = ROOT / "src/aigineering/cli"
    for module, function in (
        ("asset", "asset_add"),
        ("artifact", "_publish"),
        ("behavior", "behavior_add"),
        ("skill", "skill_load"),
        ("capability", "_store_descriptor"),
        ("mcp", "mcp_add"),
        ("_candidate", "publish_cli_asset"),
    ):
        tree = ast.parse((directory / f"{module}.py").read_text(encoding="utf-8"))
        owner = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == function
        )
        calls = {
            ast.unparse(node.func)
            for node in ast.walk(owner)
            if isinstance(node, ast.Call)
        }
        assert not {name.split(".")[-1] for name in calls} & {
            "accept_asset",
            "inject_asset",
            "RuntimeIngress",
        }
        if module == "_candidate":
            assert calls == {
                "require_accepted",
                "commit_local_effect",
                "asset_proposal_effect",
            }
        else:
            assert "publish_cli_asset" in calls
            assert not calls & {
                "commit_local_effect",
                "commit_local_effects",
                "asset_proposal_effect",
            }


def test_asset_slice_uses_candidate_commitment_and_preserves_lineage():
    source = (ROOT / "src/aigineering/cli/asset.py").read_text(encoding="utf-8")
    body = source.split("def asset_slice", 1)[1].split(
        '@asset_group.command("replace")', 1
    )[0]

    assert "commit_local_effect" in body
    assert "slice_publication_effects" in body
    assert "accept_asset" not in body
    projection = (ROOT / "src/aigineering/core/effect_projectors.py").read_text(
        encoding="utf-8"
    )
    assert 'lineage_id=str(data.get("lineage_id", ""))' in projection


def test_replacement_claim_cli_and_http_require_asset_relate_candidates():
    cli = (ROOT / "src/aigineering/cli/asset.py").read_text(encoding="utf-8")
    replace = cli.split("def asset_replace", 1)[1].split(
        '@asset_group.command("versions")', 1
    )[0]
    server = (ROOT / "src/aigineering/server/app.py").read_text(encoding="utf-8")
    endpoint = server.split("def create_replacement_claim", 1)[1].split(
        '@app.post(\n    "/tasks/{contract_id}/cancel"', 1
    )[0]
    app_ops = (ROOT / "src/aigineering/app/operations.py").read_text(encoding="utf-8")

    assert "replacement_claim_effect" in replace
    assert "commit_local_effect" in replace
    assert "RuntimeIngress" not in replace
    assert "publish_replacement_claim(" in endpoint
    assert '_typed_effect_failure(candidate, ("asset.relate",))' in app_ops
    assert "RuntimeIngress" not in endpoint


def test_task_create_uses_candidate_commitment_not_legacy_ingress():
    source = (ROOT / "src/aigineering/cli/task.py").read_text(encoding="utf-8")
    create_body = source.split('@task_group.command("status")', 1)[0]

    owner = (ROOT / "src/aigineering/local_signing.py").read_text(encoding="utf-8")
    assert "publish_task_contract" in create_body
    assert "commit_local_effect" in owner
    assert "contract_declaration_effect" in owner
    assert "inject_contract" not in create_body
    assert "RuntimeIngress(" not in create_body


def test_http_asset_and_contract_creation_require_signed_candidates():
    source = (ROOT / "src/aigineering/server/app.py").read_text(encoding="utf-8")
    assert '@app.post("/candidates")' in source
    assert "parse_signed_candidate_body" in source
    assert "publish_candidate(" in source
    assert "publish_contract(" in source
    assert "publish_asset(" in source
    assert "ContractCreateRequest" not in source
    assert "AssetCreateRequest" not in source
    assert "inject_contract" not in source
    assert "inject_asset" not in source


def test_http_slice_validates_fresh_pair_in_candidate_commitment():
    source = (ROOT / "src/aigineering/server/app.py").read_text(encoding="utf-8")
    body = source.split("def slice_asset", 1)[1].split(
        "def create_replacement_claim", 1
    )[0]
    app_ops = (ROOT / "src/aigineering/app/operations.py").read_text(encoding="utf-8")

    assert "publish_slice(" in body
    assert '("asset.propose", "asset.relate")' in app_ops
    assert "slice_publication_effects" in app_ops
    assert "_validate_fresh=validate_fresh" in app_ops
    assert "RuntimeIngress" not in body
    assert "asset_proposal_effect(sliced)" in app_ops
    assert "replacement_claim_effect(claim, replacement_effect_index=0)" in app_ops
    committer = (ROOT / "src/aigineering/core/commitment.py").read_text()
    assert (
        committer.index(
            "receipt = candidate_received_record(",
            committer.index("def _commit_locked"),
        )
        < committer.index(
            "committed_candidate_decision(receipt, historical), replayed=True"
        )
        < committer.index("validate_fresh()")
        < committer.index(
            "projection_context = context_inputs.load_candidate_projection_context"
        )
    )


def test_recovery_uses_signed_actions_and_combines_declaration_with_cancellation():
    source = (ROOT / "src/aigineering/cli/recover.py").read_text(encoding="utf-8")
    methods = {
        node.name: ast.unparse(node)
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef)
    }
    for name in ("_single_actions", "_recreate_and_cancel"):
        assert "contract_declaration_effect(" in methods[name]
        assert "contract_cancellation_effect(" in methods[name]
    assert "require_accepted(commit_local_effect(" in methods["_single_actions"]
    combined = methods["_recreate_and_cancel"]
    assert "effects = (declare, cancel)" in combined
    assert "require_accepted(commit_local_effects(store, effects," in combined
    assert "commit_local_effect(" not in combined
    for bypass in (
        "accept_contract",
        "RuntimeIngress",
        "RecoveryMethodHandler",
        "MethodRuntime",
    ):
        assert bypass not in source
    assert 'read_task_facts(contract_id, ("lifecycle.terminal",))' in source
    assert "query_store()" in methods["recover"]


def test_retry_cli_publishes_an_ordinary_contract_candidate():
    source = (ROOT / "src/aigineering/cli/retry.py").read_text(encoding="utf-8")

    owner = (ROOT / "src/aigineering/app/operations.py").read_text(encoding="utf-8")
    signing = (ROOT / "src/aigineering/local_signing.py").read_text(encoding="utf-8")
    assert "retry_local_task" in source
    assert "contract_declaration_effect" in owner
    assert "commit_effect" in owner
    assert "commit_local_effect" in signing
    assert "causal_parents=(original.id,)" in owner
    assert "MethodRuntime" not in source
    assert "RetryMethodHandler" not in source


def test_demo_bootstrap_publishes_all_ordinary_state_as_candidates():
    source = (ROOT / "src/aigineering/cli/_common.py").read_text(encoding="utf-8")
    demo = source.split("def _run_demo", 1)[1].split("def _redact_sealed", 1)[0]

    assert "commit_local_effect" in source
    assert "contract_declaration_effect" in demo
    assert "asset_proposal_effect" in demo
    assert "RuntimeIngress" not in demo
    assert "accept_contract" not in demo
    assert "accept_asset" not in demo


def test_effect_payload_builders_are_protocol_helpers_not_cli_semantics():
    source = (ROOT / "src/aigineering/protocol/effect_builders.py").read_text(
        encoding="utf-8"
    )

    assert "aigineering.cli" not in source
    assert "contract.declare" in source
    assert "asset.propose" in source


def test_control_plane_is_proposal_construction_not_a_commit_path():
    source = (ROOT / "src/aigineering/core/control_plane.py").read_text(
        encoding="utf-8"
    )

    assert "build_control_plane_asset" in source
    assert "build_control_plane_contract" in source
    assert "RuntimeIngress" not in source
    assert "accept_asset" not in source
    assert "accept_contract" not in source
    assert "def inject_" not in source


def test_skill_loader_builds_assets_and_cli_owns_candidate_publication():
    loader = (ROOT / "src/aigineering/core/skill_loader.py").read_text(encoding="utf-8")
    cli = (ROOT / "src/aigineering/cli/skill.py").read_text(encoding="utf-8")

    assert "RuntimeIngress" not in loader
    assert "accept_asset" not in loader
    assert "build_assets" in loader
    assert "publish_cli_asset(" in cli
    assert "RuntimeIngress" not in cli


def test_worker_registration_cli_uses_typed_candidate_effect():
    source = (ROOT / "src/aigineering/cli/worker.py").read_text(encoding="utf-8")
    register = source.split("def worker_register", 1)[1].split(
        '@worker.command("submit")', 1
    )[0]

    assert "worker_registration_effect" in register
    assert "actor_authorization_effect" in register
    assert "commit_local_effects" in register
    assert "store.register_worker" not in register


def test_actor_authorization_is_a_capability_gated_candidate_effect():
    projection = (ROOT / "src/aigineering/core/effect_projectors.py").read_text(
        encoding="utf-8"
    )
    actor_facts = (ROOT / "src/aigineering/core/actor_facts.py").read_text(
        encoding="utf-8"
    )

    assert '"actor.authorize": ("actor.authorize"' in projection
    assert '"actor.revoke": ("actor.revoke"' in projection
    assert '"actor.rotate": ("actor.rotate"' in projection
    assert "actor.authorized" in actor_facts
    assert "actor.revoked" in actor_facts
    assert "validate_actor_authorization_record" in actor_facts
    assert "validate_candidate_receipt_actor" in actor_facts


def test_engine_worker_bootstraps_inner_domain_through_candidate_publication():
    source = (ROOT / "src/aigineering/agent/engine_worker.py").read_text(
        encoding="utf-8"
    )

    assert "initialize_genesis" in source
    assert "publish_effect" in source
    assert "asset_proposal_effect" in source
    assert "contract_declaration_effect" in source
    assert "RuntimeIngress" not in source
    assert "accept_asset" not in source
    assert "accept_contract" not in source
    assert "CandidatePublisherRegistry" in source
    assert "candidate_publishers=candidate_publishers" in source


def test_commitment_coordinator_does_not_own_effect_semantics():
    path = ROOT / "src/aigineering/core/commitment.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    assert "asset.propose" not in source
    assert "contract.declare" not in source
    assert "worker_registration" not in source
    assert "scan_runtime_records" not in source
    assert "project_effect_batch" in source

    imported_decision_helpers = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "aigineering.core.candidate_decision"
        for alias in node.names
    }
    defined_functions = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert "require_same_projection" not in imported_decision_helpers
    assert "require_same_projection" not in defined_functions
    assert "decision_projection_fingerprint" not in defined_functions
    assert not any(
        module == "aigineering.plugins" or module.startswith("aigineering.plugins.")
        for module in imported_modules
    )


def test_worker_submission_uses_shared_fact_reduction_without_runtime_ingress():
    commitment = (ROOT / "src/aigineering/core/commitment.py").read_text(
        encoding="utf-8"
    )
    runtime = (ROOT / "src/aigineering/runtime.py").read_text(encoding="utf-8")
    worker_cli = (ROOT / "src/aigineering/cli/worker.py").read_text(encoding="utf-8")

    assert not (ROOT / "src/aigineering/core/submit.py").exists()
    assert "close_claim_attempt" in commitment
    assert "commit_ingress_batch" in commitment
    assert "def submit_candidate_envelope" not in runtime
    assert "def _submit_claimed_method" not in runtime
    assert "CandidateCommitter(store, trace).commit(proposal)" in runtime
    assert "RuntimeIngress" not in worker_cli


def test_store_has_one_generic_candidate_commit_transaction():
    store = (ROOT / "src/aigineering/core/sqlite_store.py").read_text(encoding="utf-8")
    protocol = (ROOT / "src/aigineering/core/store.py").read_text(encoding="utf-8")

    assert "def commit_ingress_batch" in store
    assert "def commit_candidate_submission" not in store
    assert "def commit_method_submission" not in store
    assert "commit_candidate_submission" not in protocol
    assert "commit_method_submission" not in protocol


def test_claim_bound_delegation_semantics_live_in_plugin_not_runtime_service():
    runtime = (ROOT / "src/aigineering/runtime.py").read_text(encoding="utf-8")
    worker = (ROOT / "src/aigineering/agent/worker.py").read_text(encoding="utf-8")
    plugin = (ROOT / "src/aigineering/plugins/delegation.py").read_text(
        encoding="utf-8"
    )

    assert "TaskDelegationPlugin().project" not in runtime
    assert "task.delegate" not in runtime
    assert "method_contract" not in runtime
    assert "retry_contract" not in runtime
    assert "method_context_content" not in runtime
    assert "TaskDelegationPlugin()" in worker
    assert ".propose_claimed(" in worker
    assert "task_delegation_effect" not in plugin
    assert "def project" not in plugin
    assert "RuntimeIngress" not in plugin
    assert "self._store" not in plugin
    assert "accept_contract" not in plugin


def test_server_delegates_worker_command_authentication_to_protocol_service():
    server = (ROOT / "src/aigineering/server/app.py").read_text(encoding="utf-8")
    app_ops = (ROOT / "src/aigineering/app/operations.py").read_text(encoding="utf-8")
    coordination = (ROOT / "src/aigineering/core/worker_coordination.py").read_text(
        encoding="utf-8"
    )

    assert "claim_package(" in server
    assert "renew_claim(" in server
    assert "authenticate_worker_command" in app_ops
    assert "candidate_received_record" not in server
    assert "load_effective_actor_keys" not in server
    assert "worker command actor lacks" in coordination


def test_production_loops_use_neutral_runtime_maintenance_entrypoint():
    cli = (ROOT / "src/aigineering/cli/run.py").read_text(encoding="utf-8")
    common = (ROOT / "src/aigineering/cli/_common.py").read_text(encoding="utf-8")
    fleet = (ROOT / "src/aigineering/local_fleet.py").read_text(encoding="utf-8")
    nested = (ROOT / "src/aigineering/agent/engine_worker.py").read_text(
        encoding="utf-8"
    )

    for source in (cli, common, fleet, nested):
        assert "run_runtime_maintenance_step" in source
        assert "process_method_completions" not in source

    assert "process_rejected_submissions" not in common
    assert "process_rejected_submissions" not in cli
    assert "process_rejected_submissions" not in fleet
    assert "process_rejected_submissions" not in nested


def test_runtime_task_state_is_a_readonly_fact_projection():
    projection = (ROOT / "src/aigineering/core/runtime_projection.py").read_text()
    assert 'set(typed_terminal_events) - {"failed"}' in projection
    for mutation in (".add_contract(", ".add_asset(", ".append_runtime_record("):
        assert mutation not in projection
    assert "self._trace" not in projection


def test_recovery_requires_authenticated_publisher_and_has_no_postcommit_marker():
    runtime = (ROOT / "src/aigineering/runtime.py").read_text()
    assert "authenticated recovery Candidate publisher" in runtime
    assert ".append_runtime_record(" not in runtime
    assert "def _commit_recovery_outcome" not in runtime
    assert "store.commit_ingress_batch(" not in runtime
    assert "RuntimeIngress" not in runtime


def test_recovery_adapter_publishes_only_ordinary_signed_primitives():
    recovery = (ROOT / "src/aigineering/plugins/recovery.py").read_text()
    assert "contract_declaration_effect(" in recovery
    assert "asset_proposal_effect(" in recovery
    assert "publisher.publish(" in recovery
    assert "commit_ingress_batch" not in recovery
    assert "append_runtime_record" not in recovery


def test_recovery_history_proof_reads_actual_publication_without_makers():
    history = (ROOT / "src/aigineering/plugins/recovery_history.py").read_text()
    assert "validate_published_member" in history
    for maker in (
        "project_asset_proposal",
        "CandidatePublisher",
        "SQLiteStore",
        "commit_ingress_batch",
        "Signer",
    ):
        assert maker not in history


def test_http_worker_ingress_never_provisions_local_private_keys_or_direct_recovery():
    server = (ROOT / "src/aigineering/server/app.py").read_text(encoding="utf-8")
    submit = server.split("def submit_worker_candidate", 1)[1].split(
        '@app.post("/contracts/{contract_id}/run"', 1
    )[0]

    assert "ensure_local_runtime_publishers" not in server
    assert "RuntimeIngress" not in submit
    assert "process_rejected_submissions" not in submit


def test_local_identity_is_application_service_not_cli_implementation():
    compatibility = (ROOT / "src/aigineering/cli/identity.py").read_text(
        encoding="utf-8"
    )
    local = (ROOT / "src/aigineering/local_identity.py").read_text(encoding="utf-8")

    assert "from aigineering.local_identity import" in compatibility
    assert "aigineering.core" not in compatibility
    assert "aigineering.cli" not in local


def test_engine_worker_composes_authenticated_worker_and_completion_plugins():
    source = (ROOT / "src/aigineering/agent/engine_worker.py").read_text(
        encoding="utf-8"
    )
    hosting = (ROOT / "src/aigineering/worker_hosting.py").read_text(encoding="utf-8")

    assert "authorize_worker_host" in source
    assert "actor_authorization_effect" in hosting
    assert "worker_registration_effect" in hosting
    assert "WorkerHost" in hosting
    assert "default_completion_registry" not in source
    assert "aigineering.application" not in source
    assert "MethodRegistry" not in source
    assert "method_handlers" not in source


def test_task_projection_semantics_live_with_plugins_not_core_compatibility():
    assert not (ROOT / "src/aigineering/core/methods.py").exists()
    semantics = (ROOT / "src/aigineering/plugins/task_semantics.py").read_text(
        encoding="utf-8"
    )
    production = "\n".join(
        path.read_text(encoding="utf-8")
        for directory in ("plugins", "agent")
        for path in (ROOT / f"src/aigineering/{directory}").glob("*.py")
    )

    assert "def contracts_from_plan_asset" in semantics
    assert "def method_contract" in semantics
    assert "def continuation_contract" in semantics
    assert "aigineering.core.methods" not in production
    core_plugin_imports = {
        path.name
        for path in (ROOT / "src/aigineering/core").glob("*.py")
        if "aigineering.plugins" in path.read_text(encoding="utf-8")
    }
    assert core_plugin_imports == set()


def test_production_code_does_not_import_core_methods_compatibility_module():
    offenders = []
    for path in (ROOT / "src/aigineering").rglob("*.py"):
        if "aigineering.core.methods" in path.read_text(encoding="utf-8"):
            offenders.append(path.relative_to(ROOT).as_posix())

    assert offenders == []


def test_retired_core_compatibility_modules_have_no_sources_or_imports():
    core = ROOT / "src/aigineering/core"
    retired = {"claims.py", "heartbeat.py", "methods.py", "provider_config.py"}
    assert not (retired & {path.name for path in core.glob("*.py")})
    for path in (ROOT / "src/aigineering").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for module in (
            "core.claims",
            "core.heartbeat",
            "core.methods",
            "core.provider_config",
        ):
            assert f"aigineering.{module}" not in source, path


def test_productivity_audit_and_tool_worker_preserve_candidate_boundary():
    """Read projections and tool adapters cannot become alternate ingress paths."""
    productivity = (ROOT / "src/aigineering/core/task_productivity.py").read_text(
        encoding="utf-8"
    )
    assert "aigineering.plugins" not in productivity
    for forbidden in (
        "CandidateCommitter",
        "RuntimeIngress",
        "commit_ingress_batch",
        "append_runtime_record",
        ".add_asset(",
        ".add_contract(",
    ):
        assert forbidden not in productivity

    task = (ROOT / "src/aigineering/cli/task.py").read_text(encoding="utf-8")
    audit = task.split("def task_audit", 1)[1].split("def _emit_error", 1)[0]
    assert "project_task_productivity" in audit
    for forbidden in (
        "commit_local_effect",
        "commit_ingress_batch",
        "append_runtime_record",
        ".add_asset(",
        ".add_contract(",
    ):
        assert forbidden not in audit

    for relative in (
        "src/aigineering/agent/tool_worker.py",
        "src/aigineering/agent/tool_executor.py",
    ):
        worker = (ROOT / relative).read_text(encoding="utf-8")
        assert "Candidate" in worker
        for forbidden in (
            "CandidateCommitter",
            "RuntimeIngress",
            "commit_ingress_batch",
            "append_runtime_record",
            ".add_asset(",
            ".add_contract(",
        ):
            assert forbidden not in worker
