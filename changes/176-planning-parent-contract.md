# 176. Require a matching parent for plan expansion

Implemented on dev. The Python helper `contracts_from_plan_asset` now requires
the parent Contract. Direct callers that passed only an ID must supply the
same Contract that defines the child's scope and allowance.

```python
children, findings = contracts_from_plan_asset(asset, parent.id, parent_contract=parent)
```

Omitting `parent_contract` raises `TypeError`. Passing `None`, a non-Contract,
a blank or non-string ID, or a mismatched ID raises `ValueError` before
the helper parses the plan. The child builder takes its parent ID directly
from that Contract.

The planning plugin already supplies the parent, allowed input names and
remaining allowance. Candidate admission still checks the proposed children
against the claimed parent. Historical replay and standalone scaffold
validation are unchanged.
