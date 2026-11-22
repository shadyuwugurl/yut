# Reproducible Serving & Hindsight 1.2.0 Gateway Guide

This package bundles the complete OpenAI-compatible serving runtime (`spark_prod_server.py`, `hindsight_writer_gateway.py`, `hindsight_verifiers.py`, `order_profile.json`, and helper modules) for `samartomar/spark-x2.6-4b-hindsight-1.1-research-preview`.

> **Research Preview Notice**: `samartomar/spark-x2.6-4b-hindsight-1.1-research-preview` is released as a research preview (`STEPS_1_TO_3_REMEDIATED_PENDING_STEPS_4_5`). `passed_checks` means JSON schema validation succeeded and no implemented deterministic check fired — review [`README.md`](README.md) for known model and checker misses.

## 1. Environment Setup (CUDA 12.8 / Python 3.12)

Review [`SECURITY.md`](SECURITY.md) before running: loading `XHToken/Spark-X2.6-4B` executes custom model code (`trust_remote_code=True`) pinned to commit `64ca8f2a295b8ceb2757b9d4749a6558c4759e5b`.

```bash
python3 -m venv .venv-server
source .venv-server/bin/activate
python -m pip install --upgrade pip
python -m pip install --extra-index-url https://download.pytorch.org/whl/cu128 -r requirements-server.txt
```

## 2. Download Pinned Upstream Base Model

```bash
python - <<'PY'
from huggingface_hub import snapshot_download
snapshot_download(
    repo_id="XHToken/Spark-X2.6-4B",
    revision="64ca8f2a295b8ceb2757b9d4749a6558c4759e5b",
    local_dir="./base-spark-x2.6-4b",
)
PY
```

## 3. Standalone Smoke Verification (No Gateway Required)

```bash
python check_release_load.py . --output ./my-smoke-check.json
```

## 4. Launch Production Writer Gateway (`spark_prod_server.py`)

`spark_prod_server.py` merges the pure-BF16 `r=128` rsLoRA adapter safely in GPU memory (`merge_and_unload(safe_merge=True)`), installs grouped-view GQA decode + capacity KV caching, auto-loads `./order_profile.json` for XGrammar property-order enforcement, enables `HindsightWriterGateway` (`--thinking-policy role_gated --gateway-mode enabled --critic-retries 1`), and writes all non-`passed_checks` gateway turns (`uncertain_review`, `rejected_confirmed_violation`, `rejected_schema`) to `./server-logs/review_queue.jsonl`:

```bash
python spark_prod_server.py \
  --model-dir ./base-spark-x2.6-4b \
  --adapter . \
  --grammar-order-profile ./order_profile.json \
  --thinking-policy role_gated \
  --gateway-mode enabled \
  --critic-retries 1 \
  --host 127.0.0.1 \
  --port 8099 \
  --model-ids samartomar/spark-x2.6-4b-hindsight-1.1-research-preview,samartomar/spark-x2.6-4b-hindsight-1.1 \
  --output ./server-logs
```

- `--model-ids` must include the name Hindsight sends (section 6 uses this repository's name). The default list
  contains only built-in aliases such as `samartomar/spark-x2.6-4b-hindsight-1.1`; any other name gets HTTP 400 `Unknown model`.
- For a Hindsight container on another machine, set `--host` to this machine's LAN address. `--loopback-only` is then not usable.

- Health check: `curl -s http://127.0.0.1:8099/health`
- Metadata & durable review queue counters: `curl -s http://127.0.0.1:8099/qualification/metadata`
- Add `--archive-response-bodies` when running qualification audits so `requests.jsonl` archives raw/repaired response text alongside verification metadata.
- Pass `--loopback-only` to reject non-loopback clients even when bound to all interfaces.
- **Output cap:** the server sets no output cap of its own. A request without `max_tokens` / `max_completion_tokens`
  may generate up to the remaining context; stock Hindsight `1.2.0` sends none for consolidation, mental-model and
  reflect calls. In a 14 November 2026 workflow test one such page-update call looped and ran past Hindsight's
  120-second client timeout three times; with `max_tokens` 1500 the same request returned in 69 seconds. Put a proxy
  in front that adds `max_tokens` (1,500 covers every answer seen on the 495 development cases) when you serve Hindsight.
- **Gateway refusals:** the published gateway refuses 68 of the 495 development cases with HTTP 422, 64 of them scored
  correct by the checker (mainly the quantity rule: a source's `1.2%` is not read as a quantity, so `1.2 percent` is
  called ungrounded). See [`README.md`](README.md). `--gateway-mode passthrough` returns every output unchecked
  (`X-Spark-Verification-Status: passthrough_unverified`), apart from JSON-schema validation (HTTP 502 on failure).

## 5. Gateway Verification, Stock Hindsight `1.2.0` Consumer Behavior & Durable Review Queue

Every `/v1/chat/completions` turn through `HindsightWriterGateway` classifies all 11 Hindsight roles plus native `reflect_tool_call` (`{"call": ...}` tool-via-schema envelopes), runs deterministic repairs (`native_postcheck`, `retain_guard`, duplicate `retain` fact deduplication, proper-noun typo repair), runs event-bound semantic & retraction-preservation checks (`runtime_critic_check`) with up to `1` targeted Critic Retry, and enforces the following HTTP contract:

| Outcome Tier | HTTP Status | `X-Spark-Verification-Status` | `X-Spark-Persist-Allowed` | Stock Hindsight `1.2.0` Consumer Effect & Review Contract |
|---|---:|---|---|---|
| Passed implemented gateway checks (Attempt 1 or Retry) | `200` | `passed_checks` | `true` | Schema valid and no implemented schema, event-slot binding, citation, clock/timezone, currency/unit, modality/aspect, spatial/directional, or retraction-preservation check fired (bounded rule-based checks, not an omniscient semantic oracle). Committed by Hindsight. |
| Uncertain heuristic signal only (no confirmed violation) | `200` | `uncertain_review` | `true` | **Important stock consumer note**: unmodified Hindsight `1.2.0` (`openai_compatible_llm.py`) returns `LLMCallResult(content, usage)` and **discards `spark_verification` and HTTP headers**. Before returning HTTP `200`, the gateway commits an `os.fsync`-durable `pending_review` entry (including POSIX parent-directory `fsync`, `record_id`, correlation hashes, prior/post structured documents, and `uncertain_issues`) to `review_queue.jsonl`. |
| Durable review ledger I/O or `fsync` failure on uncertain turn | `503` | `rejected_ledger_persistence_failure` | `false` | **Fail-closed durability guard**: if `review_queue.jsonl` cannot be written, replaced, and `fsync`ed, the gateway refuses persistence (`HTTP 503`) so unreviewed `uncertain_review` content is never silently committed without an audit trail. |
| Unresolved confirmed fidelity or preservation violation after retry | `422` | `rejected_confirmed_violation` | `false` | **Never returned as HTTP 200** (includes lingering retracted claims on empty operations and valid-claim over-deletion in mixed blocks). Stock Hindsight `1.2.0` raises an API error, aborts the write, preserves prior `mental_models.content`, and **leaves `reflect_response.based_on` retracted grounding unpruned** so subsequent refreshes retry cleanly. Logged to `review_queue.jsonl`. |
| Invalid JSON or JSON Schema mismatch after retry | `502` | `rejected_schema` | `false` | Stock Hindsight `1.2.0` raises an API error and aborts the write. Logged to `review_queue.jsonl`. |

### Reviewing & Resolving `review_queue.jsonl` Entries

State-validated CAS rules prevent stale `approved_as_persisted` calls from closing an active `applying_amendment`, and require `amended_downstream` / `rolled_back_downstream` to follow `applying_amendment` with bound target IDs, `amendment_id`, and `pg_content_sha256` matching `--corrected-content`:

```bash
python hindsight_writer_gateway.py list --ledger ./server-logs/review_queue.jsonl
python hindsight_writer_gateway.py inspect --ledger ./server-logs/review_queue.jsonl --record-id rev-...
python hindsight_writer_gateway.py resolve --ledger ./server-logs/review_queue.jsonl \
  --record-id rev-... --action approved_as_persisted --reviewer ops --notes "Verified full retained assertions"
# For downstream amendments: record non-terminal applying_amendment BEFORE mutating Hindsight,
# then commit amended_downstream ONLY AFTER verifying downstream PostgreSQL/API readback + SHA-256:
python hindsight_writer_gateway.py resolve --ledger ./server-logs/review_queue.jsonl \
  --record-id rev-... --action applying_amendment --reviewer ops --target-id <mm_id> --notes "Applying amendment"
python hindsight_writer_gateway.py resolve --ledger ./server-logs/review_queue.jsonl \
  --record-id rev-... --action amended_downstream --reviewer ops --target-id <mm_id> --amendment-id <amd_id> \
  --corrected-content "<amended_markdown>" \
  --readback-json '{"verified":true,"target_id":"<mm_id>","amendment_id":"<amd_id>","pg_content_sha256":"<sha256_hex>"}' \
  --notes "Readback verified"
```

## 6. Unmodified Stock Hindsight `v1.2.0` Container Configuration

The image this package was tested with is `ghcr.io/vectorize-io/hindsight@sha256:60fcc7b8134723e83b2caa2b6feeb98fdefa99aa4265e3c483011a31657207b9`; its version label and installed `hindsight-api-slim` package say `1.2.0` (revision `34a13868`). Earlier project records called it `1.2.1`.

The image this package was tested with is `ghcr.io/vectorize-io/hindsight@sha256:60fcc7b8134723e83b2caa2b6feeb98fdefa99aa4265e3c483011a31657207b9`; its version label and installed `hindsight-api-slim` package say `1.2.0` (revision `34a13868`). Earlier project records called it `1.2.1`.

Stock Hindsight `v1.2.0` defaults to `HINDSIGHT_API_LLM_MAX_RETRIES=3` (or `10` in older configs) and `HINDSIGHT_API_WORKER_MAX_RETRIES=3` (`HINDSIGHT_API_WORKER_TASK_RETRY_BACKOFF_SECONDS=60`). Always set bounded LLM and async worker retries and explicit schema/decision-model settings when pointing an unmodified Hindsight `v1.2.0` container at the gateway:

```bash
HINDSIGHT_API_LLM_PROVIDER=openai
HINDSIGHT_API_LLM_BASE_URL=http://<GATEWAY_HOST>:8099/v1
HINDSIGHT_API_LLM_API_KEY=local-gateway
HINDSIGHT_API_LLM_MODEL=samartomar/spark-x2.6-4b-hindsight-1.1-research-preview
HINDSIGHT_API_LLM_STRICT_SCHEMA=true
HINDSIGHT_API_LLM_MAX_RETRIES=1
HINDSIGHT_API_LLM_INITIAL_BACKOFF=0.1
HINDSIGHT_API_LLM_MAX_BACKOFF=0.5
HINDSIGHT_API_WORKER_MAX_RETRIES=1
HINDSIGHT_API_WORKER_TASK_RETRY_BACKOFF_SECONDS=5

# For 100% local zero-external-API operation (disables external decision-model calls):
HINDSIGHT_API_CONSOLIDATION_USE_DECISION_MODEL=false
HINDSIGHT_API_REFLECT_USE_DECISION_MODEL=false
HINDSIGHT_API_MENTAL_MODEL_REFRESH_USE_DECISION_MODEL=false
HINDSIGHT_API_MENTAL_MODEL_DELTA_USE_DECISION_MODEL=false
HINDSIGHT_API_RECALL_DECISION_MODEL_PRUNE=false
HINDSIGHT_API_RECALL_DECISION_MODEL_DEDUP=false
```

*(Note: Historical live E2E persistence runs enabled hosted `typesafe/jev-1.14` as `HINDSIGHT_API_DECISION_MODEL_MODEL`, incurring `$0.003672312` across `34` decision calls; the flags above disable external decision calls completely.)*

## 7. Serving the Bundled GGUF Exports with `llama.cpp`

Four merged GGUF files (`BF16`, `Q8_0`, `Q6_K`, `Q4_K_M`) are distributed in `samartomar/spark-x2.6-4b-hindsight-1.1-research-preview`:

```bash
llama-server \
  -m ./Spark-X2.6-4B-Hindsight-1.1-Q8_0.gguf \
  -c 16384 \
  --temp 0 \
  --host 127.0.0.1 \
  --port 8080
```

- When calling `llama-server` directly without `spark_prod_server.py`, `llama.cpp` GBNF enforces JSON Schema syntax
  (placing `required` keys before optional keys) without `order_profile.json` property ordering or
  `HindsightWriterGateway` deterministic repairs, `HTTP 422` refusals, and `review_queue.jsonl` logging.
- You can apply `hindsight_verifiers.runtime_critic_check` and `hindsight_writer_gateway.resolve_gateway_turn` directly
  in Python around any `llama-server` completion client using the bundled modules in this repository.
