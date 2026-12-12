import pytest

from aigineering.task_acceptance import read_task_acceptance
from aigineering.protocol.types import Contract


def test_unknown_contract_is_lookup_error(temp_sqlite_store):
    with pytest.raises(LookupError):
        read_task_acceptance(temp_sqlite_store, "missing-contract")


def test_view_has_stable_empty_output_shape(temp_sqlite_store):
    store = temp_sqlite_store
    contract = Contract(id="contract-result", outputs=("result",))
    store.commit_ingress_batch([], [], contract=contract)
    view = read_task_acceptance(store, contract.id)
    assert view["contract_id"] == contract.id
    assert view["mode"] == "mechanical"
    assert view["outputs"][0]["status"] == "missing"
    assert "candidates" in view["outputs"][0]
