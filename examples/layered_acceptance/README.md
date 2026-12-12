# When a valid number is wrong

An explicit mock Worker submits 55 for the sum of 12, 18 and 24. A numeric
shape admits that assertion for review. A human checks the arithmetic against
the exact source, rejects the first Asset, and signs the corrected one.
The local verifier has a distinct signing identity. This demonstration uses
one operator and makes no claim about separate human custody of keys.

Use an installed `aig` and Python 3 in a new directory. No provider or Redis
service is needed. The first cycle exits 1 because the Contract still needs
review. Its `submission_status` must be `accepted`.

```bash
set -eu
cd "$(mktemp -d)"
export AIGINEERING_COLLABORATION=local
export AIG_ACTOR_KEY_FILE="$PWD/owner.key"
field() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
aig domain init
source_id=$(aig asset add --name samples --content '[12,18,24]' --json | field id)
policy='{"mode":"independent","policy_version":"sum-v1","verifier_capabilities":["verify.human"],"evidence_asset_ids":["'"$source_id"'"],"output_shapes":{"report":{"total":"number"}}}'
task=$(aig task create --name total --input samples --output report \
  --acceptance-policy "$policy" --json | field contract_id)
rc=0
aig run --once --worker mock --mock-output '/exec {"outputs":{"report":"{\"total\":55}"}}' \
  --json > cycle.json || rc=$?
test "$rc" = 1
test "$(field submission_status < cycle.json)" = accepted
aig task acceptance "$task" --json
first=$(aig asset show report --json | field id)
aig asset show --id "$source_id" --json
aig asset show --id "$first" --json
```

Check the proposed value against the displayed samples. The expected sum
is 54. Continue in the same shell to submit the two human decisions.
The correction is a new signed Asset. The rejected version stays inspectable.

```bash
aig verify attest --contract "$task" --output report --asset "$first" \
  --evidence-asset "$source_id" --verdict rejected --json
aig task acceptance "$task" --json
second=$(aig asset add --name report --content '{"total":54}' --json | field id)
aig asset show --id "$second" --json
aig verify attest --contract "$task" --output report --asset "$second" \
  --evidence-asset "$source_id" --verdict accepted --json
aig task acceptance "$task" --json
aig task status "$task" --json
```

Both signed reviews have `accepted` set to true because the actions were
admitted. Compare their `verdict`, `attestation_id` and `qualification_id`
against the two `candidates` in the final acceptance view. Both pass `shape_matches`. Only the second has a
`qualification_id` and is selected as the output's `asset_id`. Verification
binds the evidence IDs and signer to this policy. The reviewer remains
responsible for checking the calculation. Omitting `--evidence-asset` returns
`evidence_mismatch` and the required IDs before signing. A different authorized reviewer may still assess a
previously rejected Asset.
