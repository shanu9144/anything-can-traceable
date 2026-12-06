# Prototype status — 2026-12-06

## Submission summary

Phase 4's standalone, read-only semantic audit layer is implemented. The genuine positive-fixture model audit ran
through the configured local Ollama endpoint, but `qwen3.5:4b` returned invalid dimension IDs twice. The audited
fixture therefore remains `PENDING_AUDIT`; it is not accepted or presented as a semantic pass. The negative fixture
was rejected before any model request, and the incomplete Phase 3 run remains pending because it has no mechanical
verdict. No mechanical gate was weakened.

Phase 3's final acceptance criterion remains unmet: no automatically generated task has achieved `MECHANICAL_PASS`.
The prototype is ready to demonstrate baseline verification, deterministic repository intelligence, generation
infrastructure, mechanical rejection, and the new audit workflow. It is not ready to claim completion of autonomous
generation or semantic acceptance.

## Implemented in Phase 4

- `[auditor]` TOML configuration supports enablement, provider, model, endpoint, credential environment variable,
  timeout, retries, context budget, and a distinct-model requirement. The existing LLM client is reused.
- A mechanical eligibility check verifies the source run manifest, verdict, G01–G18, frozen package digest,
  task/baseline identity, baseline evidence, NOP/Oracle reconciliation, and generation revision references when
  present. Explicit mechanical failures are rejected; absent or incomplete evidence stays pending. Neither case
  constructs an LLM client.
- A bounded audit context uses the existing verified repository intelligence retrieval, plus task and verification
  evidence. The model receives no tools. Responses must contain A01–A10 exactly once; findings must cite known
  artifact, evidence, test, requirement, or gate references.
- Audit requests, redacted call records, context, result, source/package hashes, and final decision are stored in a
  separate sealed evidence run. Source manifests and package digests are checked again after the call.
- The generation state machine has an orchestrator-owned `apply_audit_result` integration hook. The current CLI is
  standalone; Phase 3 orchestration does not yet run the audit stage automatically.
- Development fixtures remain auditable demonstrations but are excluded from generated-task submission counts.

## Recorded execution results

| Evidence | Result |
|---|---|
| Baseline `runs/20261206T074828Z-ecaf5279` | Click 8.5.1, SHA `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` |
| Positive fixture `runs/20261206T082832Z-2d5a4750` | `MECHANICAL_PASS`, NOP 0.0, Oracle 1.0, all G01–G18 PASS |
| Positive audit `runs/20261206T173207Z-e0c84e47` | Real Ollama call; `PENDING_AUDIT`, `INCONCLUSIVE`, `SAME_MODEL`, 2 requests, source unchanged. The model returned `TASK01` instead of required `A01`–`A10` IDs on both attempts. |
| Negative fixture `runs/20261206T083026Z-77c14cd8` | `MECHANICAL_FAIL`, Oracle 2/3, G12 and G13 FAIL |
| Negative audit `runs/20261206T174323Z-48398d5f` | `REJECTED_MECHANICAL`, skipped before model call, 0 requests, source unchanged |
| Latest Phase 3 run `runs/20261206T162714Z-21e9cc35` | Incomplete, 0 of 1 requested tasks; no task verdict exists |
| Phase 3 audit `runs/20261206T174326Z-82bebf1e` | `PENDING_AUDIT`, no verdict found, 0 model requests, source unchanged |
| Phase 2 repository index `runs/20261206T092649Z-e8853638` | Sealed index evidence reused by audit retrieval |

The configured audit and generation model identities are both `qwen3.5:4b`, so the real audit is explicitly
`SAME_MODEL` with a fresh context. It is not cross-model review. The attempted WSL access is denied in the current
Windows execution environment; the positive real audit used the reachable Windows-local Ollama endpoint.

## Decision policy

- Explicit mechanical failure → `REJECTED_MECHANICAL` without a model request.
- Missing or incomplete mechanical evidence → `PENDING_AUDIT` without a model request.
- Mechanical pass + semantic `FAIL` → `REJECTED_SEMANTIC`.
- Mechanical pass + unavailable, malformed, inconclusive, incomplete dimensions, or high/medium concern →
  `PENDING_AUDIT`.
- Mechanical pass + valid semantic `PASS`, all ten dimensions `PASS`, and no high/medium finding → `VERIFIED`.

`VERIFIED` is an orchestrator decision, not publication. Semantic novelty is a review signal, never conclusive proof.

## Reproduction

From the project root, using the configured Python environment:

```bash
python -m anything_can_traceable audit --config configs/click-8.5.1.toml --run 20261206T082832Z-2d5a4750
python -m anything_can_traceable audit --config configs/click-8.5.1.toml --run 20261206T083026Z-77c14cd8
python -m anything_can_traceable audit --config configs/click-8.5.1.toml --run 20261206T162714Z-21e9cc35
```

The first command makes a real configured model request and may return `PENDING_AUDIT` if the model response is
invalid or inconclusive. The other two demonstrate pre-model blocking. Focused tests:

```bash
python -m pytest -q -p no:cacheprovider tests/test_audit.py
```

## Verification and remaining work

Focused Phase 4 tests pass. The complete local suite ran with **301 passed, 2 skipped, 2 failed**. Both failures are
existing Harbor package-validation tests (`test_built_package_validates` and `test_unknown_harbor_field_rejected`):
the Harbor package is not importable in this Windows test environment. The tests were not weakened. Phase 3 needs a
generated candidate that passes the existing feature tests, the complete 2,434-test pass-to-pass inventory, and real
Harbor NOP/Oracle gates G01–G18. Five valid generated tasks remain the submission target. The observed `qwen3.5:4b`
generation limitation remains: it has produced inconsistent or malformed implementations and has not yet passed a
candidate through Harbor. Phase 4 does not attempt to improve it. A stronger or different auditor model can be
configured for actual cross-model review without changing the verdict policy.

## Architecture and limitations

The auditor consumes only sealed source evidence and frozen task files, through verified intelligence snippets and
a bounded JSON context. It cannot write files, run commands, override a gate, or publish a task. Same-model review
shares model-family failure modes even with a fresh context. The small local model's invalid JSON/schema output has
now been observed in a real audit. Generation-pipeline orchestration, real cross-model audit, complete-suite test
execution, and the five-task acceptance target remain open.
