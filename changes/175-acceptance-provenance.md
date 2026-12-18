# 175. Show where each candidate output came from

Implemented on dev. Run `aig task acceptance CONTRACT_ID --json` or read
`GET /contracts/{contract_id}/acceptance`. The target now includes
`domain_id` and `root_contract_id`. Each candidate identifies its exact
Asset and distinguishes the assertion signer (`producer_actor_id`) from
the actor that submitted it (`publisher_actor_id`).

| `source` | Evidence |
| --- | --- |
| `claim` | A committed publication and submitted claim identify the producing Contract. |
| `unclaimed` | The publication has no claim binding. A source URI cannot establish one. |
| `unavailable` | The reader could not prove the publication or its claim binding. |

Compare `producer_domain_id`, `producer_contract_id` and
`producer_root_contract_id` with the target. The reader follows published
parent declarations in the pinned snapshot. Within a proven common domain,
`cross_root` is true for different roots and false for the same root.
It is null when the roots cannot be compared, including direct publications
and incomplete ancestry. Check the slot's selected `asset_id` before
concluding that the target used a particular candidate.

The [acceptance view](152-task-acceptance.md) and
[Asset trace](154-asset-trace.md) share exact publication checks.
Use `aig asset trace ASSET_ID --contract-id CONTRACT_ID --json` for
execution package evidence. A proven claim alone cannot establish package
availability. Root grouping and provenance remain descriptive. Selection,
qualification, disclosure and execution rules are unchanged.
