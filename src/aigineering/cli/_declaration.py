"""Click options shared by task creation and contract injection."""

import click


POLICY_OPTIONS = (
    ("sensitive_input_policy", "--sensitive-input-policy"),
    ("acceptance_policy", "--acceptance-policy"),
)


def declaration_options(*, task: bool):
    """Bind option names directly to the application Contract fields."""

    def repeat(flag, field, task_help, contract_help=None):
        return click.option(
            flag, field, multiple=True, help=task_help if task else contract_help
        )

    options = (
        repeat(
            "--input", "inputs", "Input asset names.", "Input asset names (repeatable)."
        ),
        click.option(
            "--output",
            "outputs",
            multiple=True,
            help="Required output asset name (repeatable).",
        ),
        click.option(
            "--activation",
            default="",
            help="Asset-name expression using uppercase AND/OR and parentheses; no NOT."
            if task
            else "Activation expression.",
        ),
        click.option(
            "--budget",
            type=int,
            default=5,
            show_default=task,
            help="Causal task allowance for work; not a token or currency limit."
            if task
            else "Budget (default 5).",
        ),
        repeat(
            "--label",
            "labels",
            "Select frozen label-to-Asset context; grants no capability or authority.",
            "Labels (repeatable).",
        ),
        repeat(
            "--tool", "tool_scope", "Allowed tool scope.", "Tool scope (repeatable)."
        ),
        repeat(
            "--requires-capability",
            "worker_capabilities",
            "Worker capability required to execute this task.",
        ),
        repeat("--worker-pool", "worker_pools", "Eligible worker pool."),
        repeat(
            "--delegate-capability",
            "delegation_capabilities",
            "Capability descendants may require.",
        ),
        repeat(
            "--delegate-pool",
            "delegation_pools",
            "Worker pool descendants may select.",
        ),
        click.option(
            "--sensitive-input-policy",
            default=None,
            help="Sensitive input policy as a JSON object."
            if task
            else """Sensitive input policy as JSON string (e.g. '{"required_trust_tier":"verified"}').""",
        ),
        click.option(
            "--acceptance-policy",
            default=None,
            help="Output acceptance policy as a JSON object."
            if task
            else 'Output acceptance policy as JSON, for example {"mode":"independent","policy_version":"review-v1","verifier_capabilities":["verify.human"]}.',
        ),
        click.option("--json", "as_json", is_flag=True, help="Output as JSON."),
    )

    def decorate(callback):
        for option in reversed(options):
            callback = option(callback)
        return callback

    return decorate
