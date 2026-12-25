"""New work is validated at projection, never while decoding old identities."""

from aigineering import configured_run, run_config
from aigineering.app import task_ops as task_publication
from aigineering.core import contract_admission, effect_projectors


def test_fresh_declarations_share_the_admission_rule():
    for owner in (task_publication, run_config, configured_run, effect_projectors):
        assert (
            owner.validate_task_declaration
            is contract_admission.validate_task_declaration
        )
