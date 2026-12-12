# Bounded measurement research

Work only from the disclosed synthetic Celsius sample. Its limitations belong
in the report. Follow the current Contract's declared outputs and capabilities.

## Planning

The root requests `/plan`. Planning stages produce only their declared
documents and compile blueprint. Plan how to calculate and report the sample
mean in Celsius and Fahrenheit, then independently verify it. Allocate enough
allowance for two tool calls, continuations and possible recovery.

Every child producing calculations, evidence or reports must require
`capability_needs=["measurement.research"]`, `pool_needs=["research"]` and
`labels=["_skill_content_cli_research"]`. Include `sample` in its inputs.
Keep the Skill label for procedures. Explicit routing keeps the verifier
separate from production.

Create a dedicated local verification task with these exact bindings.

- Set `capability_needs=["measurement.verify"]`, `pool_needs=["verification"]`,
  `tool_scope=[]` and `labels=[]`.
- Set `inputs=["sample","measurement_report","measurement_evidence"]` and
  `outputs=["verification_receipt"]`.
- Its description must be a JSON string containing only the root ID binding
  `{"parent_contract_id":"ROOT_CONTRACT_ID"}`. Substitute the planning compiler's
  **Parent Contract ID**, keeping the JSON encoded inside the description string.
  The local verifier handles the attestation and frozen sample ID itself.

## Calculation and evidence

1. Call `summarize_sample` with exactly `{"values":[the disclosed numbers]}`.
2. After the committed observation, decode its `result` JSON string and call
   `convert_mean` with that complete object under `summary`. A continuation
   that can perform the pending conversion must request it next.
3. Read both committed observations from the continuation's disclosed context.
   Keep context-only names out of new task inputs and activation expressions.

Publish `measurement_evidence` as serialized JSON. Replace placeholders with
the disclosed IDs and the two complete observation objects, in tool order.

```json
{
  "sample_asset_id": "SAMPLE_ID",
  "observations": [
    {"asset_id": "SUMMARY_ID", "observation": "REPLACE_WITH_SUMMARY_OBJECT"},
    {"asset_id": "CONVERSION_ID", "observation": "REPLACE_WITH_CONVERSION_OBJECT"}
  ]
}
```

Each `observation` must be an object with `ok`, `tool`, `result`, `error`,
`error_type` and `retryable`. Keep `result` as its complete JSON string.
The summary includes `success`, `count`, `total_c`, `mean_c` and `digest`.
The conversion includes `success`, `mean_f` and the same `digest`.

## Report

Publish `measurement_report` as serialized JSON with exactly `dataset`,
`sample_asset_id`, `count`, `mean_c`, `mean_f`, `observation_asset_ids` and
`limitations`. Copy the source dataset and limitations exactly. Use the
disclosed sample ID and list the two observation IDs in the same order as
the evidence. Both tool results must be available before publishing evidence
or the report. If no authorized path or allowance remains, use `/fail` with a
concrete reason. A scheduled recovery still needs to execute.
