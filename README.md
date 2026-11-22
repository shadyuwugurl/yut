---
license: apache-2.0
base_model: XHToken/Spark-X2.6-4B
library_name: peft
pipeline_tag: text-generation
tags:
  - lora
  - rslora
  - gguf
  - research
  - hindsight
  - structured-output
language:
  - en
---
# Spark for Hindsight Memory (1.1 Research Preview)

> **Choosing a model to use? Use [V14](https://huggingface.co/samartomar/spark-x2.6-4b-hindsight-v14-research-preview)
> for better results.** On 30 chained Hindsight workflows V14 was correct at every stage in 18; this release in none.

**Spark-X2.6-4B, fine-tuned for [Hindsight memory](https://hindsight.vectorize.io/).** Extract facts, consolidate
observations, update memory pages, retract withdrawn claims and write structured answers locally — packaged with its
OpenAI-compatible Writer Gateway and four `llama.cpp` GGUF exports.

> **Status, 16 November 2026: this release failed its multi-step test, and a wider comparison confirmed it.** A
> follow-up attempt to improve on V14 also failed. On the same 30 chained Hindsight workflows, with Claude Haiku 5.5 and
> Claude Sonnet 5.5 added as writers, 1.1 has a critical error in 26 or 27 of 30 workflows and none correct at every
> stage, against 5 and 18 for [V14](https://huggingface.co/samartomar/spark-x2.6-4b-hindsight-v14-research-preview).
> Training has stopped and no further adapter is released. The numbers are below, and the V14 card describes the setup
> that did best.

**How V14 compares, on 30 chained Hindsight workflows**
([details](#five-writers-on-the-same-30-workflows-16-november-2026)):

| | V14 | Claude Haiku 5.5 | Claude Sonnet 5.5 | 1.1 |
|---|---:|---:|---:|---:|
| Workflows with a critical error, of 30 | **5** (4 to 5) | 23 (18 to 23) | 26 (7 to 26) | 26 or 27 |
| Workflows correct at all eight stages | **18** | 3 | 0 | 0 |
| Stage outputs judged correct, of 240 | **219** | 120 | 69 | 109 or 122 |

The hosted models ran with Hindsight's default prompts. The ranges in brackets cover other readings of the same judge
marks. 1.1 was run with thinking on and with thinking off; both figures are shown.

## From Spark-X2.6-4B to spark-x2.6-4b-hindsight-1.1-research-preview

| | Original Spark-X2.6-4B | [Hindsight V14](https://huggingface.co/samartomar/spark-x2.6-4b-hindsight-v14-research-preview) | Hindsight 1.1 |
|---|---|---|---|
| Checkpoint | Publisher's instruction model | `r=32` LoRA (`V9→V14` chain, NF4 base) | **Fresh-from-base pure-BF16 `r=128` rsLoRA** |
| Training added by this project | None | 2,857 examples · 11 task roles | **4 specialists → distillation → `v1.0` (`7,606`) → C3 (`1,298` + `273`)** |
| Distributed weights | Upstream base only | 65M-parameter LoRA · 260 MB | **259M-parameter rsLoRA (1.04 GB) + 4 merged GGUFs (`BF16`, `Q8_0`, `Q6_K`, `Q4_K_M`)** |
| Bundled runtime | None | Portable PEFT loader | **Portable PEFT loader + Writer Gateway (`spark_prod_server.py`)** |

**4B base · RTX 3090 & `llama.cpp` tested · Apache 2.0**

## Results across 11 Hindsight tasks

Rule-checker pass rate on the **same 495 exposed development cases**, all scored by the bundled v5 rule-checker
(`hindsight_verifiers.score_rollout`; `uncertain` does not count as a pass). Five arms separate the weights from the
serving settings:

| Arm | Weights | Thinking | Grammar order | Gateway | Generated |
|---|---|---|---|---|---|
| **V14 bare** | V14 | off | V14's own profile | none | 10 Nov 2026 (saved) |
| **1.1 bare** | 1.1 | off | 1.1's own profile | none | 14 Nov 2026 |
| **V14 served** | V14 | role-gated | V14's own profile | published v5 gateway, `<= 1` retry | 14 Nov 2026 |
| **1.1 served (12 Nov)** | 1.1 | role-gated | 1.1's own profile | gateway code **older than the published files**, `<= 1` retry | 12 Nov 2026 (saved) |
| **1.1 served (published)** | 1.1 | role-gated | 1.1's own profile | published v5 gateway, `<= 1` retry, fresh install over HTTP | 14 Nov 2026 |

| Task | Cases | V14 bare | 1.1 bare | V14 served | 1.1 served (12 Nov) | 1.1 served (published) |
|---|---:|---:|---:|---:|---:|---:|
| Fact extraction (retain) | 68 | 82.4% | 91.2% | 41.2% | 98.5% | 100.0% |
| Consolidation | 103 | 95.1% | 98.1% | 84.5% | 98.1% | 98.1% |
| Closing answer | 54 | 100.0% | 98.1% | 44.4% | 98.1% | 48.1% |
| Initial page creation | 54 | 94.4% | 98.1% | 40.7% | 98.1% | 48.1% |
| Structured final extraction | 48 | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Query rewriting | 24 | 91.7% | 100.0% | 100.0% | 100.0% | 100.0% |
| Follow-up tool arguments | 24 | 66.7% | 83.3% | 83.3% | 100.0% | 100.0% |
| Response shortening | 24 | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Deduplication | 8 | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |
| Page updates | 40 | 95.0% | 100.0% | 67.5% | 100.0% | 100.0% |
| Claim retraction | 48 | 100.0% | 100.0% | 79.2% | 100.0% | 75.0% |

Overall (`pass / uncertain / fail`):
- **V14 bare**: **93.5%** (`463 / 3 / 29`, `11` critical)
- **1.1 bare**: **97.2%** (`481 / 2 / 12`, `8` critical)
- **V14 served**: **70.7%** (`350 / 4 / 141`, `116` critical)
- **1.1 served (12 Nov)**: **99.0%** (`490 / 2 / 3`, `2` critical)
- **1.1 served (published)**: **85.9%** (`425 / 2 / 68`, `68` critical)
- For reference, the original Spark-X2.6-4B base (thinking off, no gateway): **25.1%** (`124 / 12 / 359`).

**Weights alone:** with thinking off and no gateway, 1.1 passes 481 cases and V14 463. **With the published gateway:**
1.1 passes 425 and V14 350. V14 was trained without thinking; with thinking on, its first attempts drop from 463 to 403.

### The published gateway refuses correct answers

The `1.1 served (12 Nov)` answers were generated on 12 November with gateway code older than the code published
here, and later rescored with the v5 checker. Replayed through a fresh install of the published files, the gateway
answers **HTTP 422 on 68 of the 495 cases** (28 closing answers, 28 initial pages, 12 retractions). The model's
first attempt on all 68 is byte-identical to the 12 November run, and the checker scores **64 of the 68 as correct**.
The rules behind the refusals (a case can trip more than one):

| Gateway rule | Cases |
|---|---:|
| `ungrounded_quantity_binding` | 48 |
| `retraction_deleted_surviving_claim` | 10 |
| `event_slot_witness_recombination_or_mismatch` | 10 |
| `conditional_permission_upgraded_to_factual` | 8 |
| `ungrounded_action_predicate` | 2 |
| `retracted_fact_still_in_document` | 2 |

The main cause is the quantity rule: it does not read a source's `1.2%` as a quantity, so an answer that says
`1.2 percent` is called ungrounded. The same rule also misreads phrases such as `412 heritage bean packets` (number,
then the word `heritage` taken as the unit). These are checker defects, left unfixed in this release. To use the
adapter without these refusals, start the server with `--gateway-mode passthrough`: outputs are then returned
unchecked (status `passthrough_unverified`), apart from JSON-schema validation.

Other saved v5 regrade suites: `Dev-v2` `380 / 0 / 0`; `Qual-v3-300` `660 / 0 / 0` across 300 unchained role-call
scenarios. These are 12 November answers rescored with the v5 checker; they were not replayed through the published
gateway, so they do not show what the published gateway does on those cases. A fresh install of the published files passed the 60-case `Dev-v2` sample `60 / 0 / 0` and the
standalone smoke check `3/3`. [Comparison data](V14_VS_1_1_COMPARISON.json) · [Qualification receipt](QUALIFICATION_RECEIPT.json).

## Chained Hindsight workflows (30 new scenarios)

Thirty scenarios in six families (beekeeping, theatre, animal shelter, sailing club, mountain huts, museum
conservation), written by hand for this test and sharing no template with the training sets, each run as eight
stages through stock Hindsight with the hosted Jev decision model: retain, consolidate, create a page, retain a
replacement value, consolidate, update the page, delete a temporary record and refresh, and a final multi-part
question. Each scenario has two similarly named people, a timed event beside a date-only one, a quantity, a ban or
permission, a replaced value and a withdrawn item next to one that must survive. The Hindsight image used is labelled
version `1.2.0` (revision `34a13868`); earlier project records call it `1.2.1`.

All three arms were served by this package's `spark_prod_server.py` with `--gateway-mode passthrough`, so nothing was
blocked, and a proxy added `max_tokens` 1536 to requests without one. All 90 workflows finished all eight stages;
every writer call returned HTTP 200, and none reached the cap. Each stored stage result was judged blind against
obligations written from the sources (`correct / incomplete / wrong`). A second, independent pair of judges agreed
on 247 of 248 re-judged items, and the second round's judges gave all 64 round-1 anchor items their round-1 verdicts.

| Stage | 1.1, thinking on | 1.1, thinking off | V14, thinking off |
|---|---:|---:|---:|
| First retain (facts) | 29 / 1 / 0 | 30 / 0 / 0 | 30 / 0 / 0 |
| First consolidation (observations) | 18 / 9 / 3 | 27 / 2 / 1 | 29 / 0 / 1 |
| Page creation | 3 / 21 / 6 | 4 / 19 / 7 | 27 / 1 / 2 |
| Second retain (replacement) | 29 / 0 / 1 | 30 / 0 / 0 | 28 / 0 / 2 |
| Second consolidation | 27 / 0 / 3 | 27 / 1 / 2 | 28 / 0 / 2 |
| Page update | 2 / 6 / 22 | 2 / 4 / 24 | 28 / 0 / 2 |
| Withdrawal (page after delete) | 1 / 5 / 24 | 2 / 4 / 24 | 28 / 0 / 2 |
| Final answer | 0 / 10 / 20 | 0 / 7 / 23 | 23 / 5 / 2 |
| **All stages** | **109 / 52 / 79** | **122 / 37 / 81** | **221 / 6 / 13** |
| Workflows correct at all eight stages | 0 / 30 | 0 / 30 | 19 / 30 |
| Workflows with no wrong stage | 3 / 30 | 4 / 30 | 25 / 30 |
| Critical errors (number / identity / withdrawal / polarity) | 73 (46 / 14 / 9 / 4) | 80 (52 / 24 / 4 / 0) | 10 (2 / 8 / 0 / 0) |

**On these workflows 1.1 does worse than V14 with or without thinking,** although it does better on the 495
single-step cases. Its most common error starts at the page update: the timed event is given the date of the later
replacement record (for example "squash envelope sort date 2026-03-02 at 10:15 UTC" for an event on 2026-02-16). That
happens in 18 of 30 workflows with thinking on, 20 of 30 with thinking off, and none for V14. 1.1 answers no
final question completely in either setting. Turning thinking off does not remove the error, so it lies in the 1.1
weights, not the thinking path. V14's wrong outputs are mostly the two similarly named people confused
(`Cormac` / `Cormack Doherty`, `Declan Moyes` / `Moyles`), carried from page creation to the final answer.

**How the published checker would have done** (run afterwards on the captured outputs, as on a first attempt; a
stage counts as passed when every writer response that produced it passed; 95% intervals):

| | 1.1, thinking on | 1.1, thinking off | V14, thinking off |
|---|---|---|---|
| Passed by the checker but judged wrong | 19.6% (30/153; 14.1–26.6%) | 18.4% (28/152; 13.1–25.3%) | 5.1% (9/175; 2.7–9.5%) |
| Judged correct but refused or sent to review | 2.8% (3/109; 0.9–7.8%) | 4.9% (6/122; 2.3–10.3%) | 25.3% (56/221; 20.1–31.5%) |
| Passed but wrong, only the calls whose text was stored | 19.7% (31/157; 14.3–26.7%) | 19.4% (30/155; 13.9–26.3%) | 5.0% (10/200; 2.7–9.0%) |
| Correct but refused, only the calls whose text was stored | 2.8% (3/109; 0.9–7.8%) | 4.9% (6/122; 2.3–10.3%) | 14.9% (33/221; 10.8–20.2%) |

For 1.1 the checker lets about one wrong stage in five through in both settings. [Workflow results](CHAINED_WORKFLOW_RESULTS.json).

## Follow-up training test (15 November 2026)

After the workflow result, one more training stage was run to see whether V14 could be improved. It started from
V14's adapter with V14's recipe unchanged (rank 32, two epochs) on 3,466 examples: V14's 2,857 plus 609 from 1.1's
last stage (450 follow-up tool arguments and 159 date-only fact extractions). The pass rule was written down before
any result existed: at least 471 of the 495 development cases (95%) with thinking off and no gateway, and only then
a run of the 30 workflows.

**It failed the first line.** Both adapters were run on the same day through the same harness and scored by the v5
rule-checker (cases passed):

| Task | Cases | V14 | V14 + one more stage |
|---|---:|---:|---:|
| Fact extraction (retain) | 68 | 56 | 60 |
| Consolidation | 103 | 98 | 91 |
| Closing answer | 54 | 54 | 53 |
| Initial page creation | 54 | 51 | 51 |
| Structured final extraction | 48 | 48 | 48 |
| Query rewriting | 24 | 22 | 24 |
| Follow-up tool arguments | 24 | 16 | 16 |
| Response shortening | 24 | 24 | 24 |
| Deduplication | 8 | 8 | 8 |
| Page updates | 40 | 38 | 39 |
| Claim retraction | 48 | 48 | 48 |
| **Total** (`pass / uncertain / fail`) | 495 | **463 / 3 / 29** | **462 / 5 / 28** |

11 cases were fixed and 12 broken. Fact extraction gained four cases and consolidation lost seven. The eight
follow-up failures are the same eight cases for both adapters, although 450 of the added examples targeted that task.
Because the first line failed, the 30 workflows were not run for the new adapter and it is not released. Training
work on this model has stopped.

## Five writers on the same 30 workflows (16 November 2026)

The 30 workflows above were also run with two hosted models as the writer, Claude Haiku 5.5 and Claude Sonnet 5.5,
using Hindsight's default prompts. All five sets of judge marks were then scored by one script under one set of
rulings. An error is critical when it changes a number, a person, a withdrawal or a yes/no.

| Writer | Stage outputs correct / incomplete / wrong, of 240 | Workflows with a critical error, of 30 | Workflows correct at all eight stages | Median time per workflow |
|---|---:|---:|---:|---:|
| V14 | 219 / 6 / 15 | 5 (4 to 5) | 18 | 160 s |
| Claude Haiku 5.5 | 120 / 17 / 103 | 23 (18 to 23) | 3 | 96 s |
| Claude Sonnet 5.5 | 69 / 2 / 169 | 26 (7 to 26) | 0 | 97 s |
| **1.1, thinking on** | **109 / 52 / 79** | **27** | **0** | 216 s |
| **1.1, thinking off** | **122 / 37 / 81** | **26** | **0** | 177 s |

The first figure in each cell is the strict reading. The range in brackets covers three other readings of the same
judge marks.

- **1.1 has 26 or 27 workflows with a critical error in every reading,** and none correct at all eight stages. Only
  Sonnet's strict figure is as high.
- **V14's figures differ slightly from the table above** (221 / 6 / 13 and 19 of 30 as first judged). The single set
  of rulings changes 2 of its 240 verdicts. 1.1's figures are the same in both tables.
- **The hosted models' scores depend on how three habits are judged:** dating an undated fact from its document's
  timestamp, adding a label no source gives, and remarking that two similar names are probably one person.
- **Limits:** one set of 30 workflows, all built around similar names and replaced values. The hosted models were not
  prompted for these operations.

Later tests kept V14 as the writer and are reported on the
[V14 card](https://huggingface.co/samartomar/spark-x2.6-4b-hindsight-v14-research-preview): a second check on stored
outputs and a hosted model for pages did not help; a hosted model for the final answers, with two Hindsight
directives, did.

## GGUF exports (`llama.cpp`)

Merged from `XHToken/Spark-X2.6-4B@64ca8f2a295b` + `1.1` in BF16 and quantized with a 512-prompt `imatrix` (attention gates
kept in BF16). Evaluated via `llama-server` with two-phase role-gated thinking and `HindsightWriterGateway` on a
60-case stratified `Dev-v2` sample (`5` per role across `12` roles):

| Variant | File | Size | SHA-256 | Smoke | 60-case sample (`pass / unc / fail`) |
|---|---|---:|---|---:|---:|
| `BF16` | `Spark-X2.6-4B-Hindsight-1.1-BF16.gguf` | 7.66 GiB | `b4964fae4d8a442d…` | 3/3 | 60 / 0 / 0 |
| `Q8_0` | `Spark-X2.6-4B-Hindsight-1.1-Q8_0.gguf` | 4.07 GiB | `ba1e91275f0d7881…` | 3/3 | 60 / 0 / 0 |
| `Q6_K` | `Spark-X2.6-4B-Hindsight-1.1-Q6_K.gguf` | 3.22 GiB | `93cd65eb39155614…` | 3/3 | 60 / 0 / 0 |
| `Q4_K_M` | `Spark-X2.6-4B-Hindsight-1.1-Q4_K_M.gguf` | 2.58 GiB | `e8a10680f4318e57…` | 3/3 | 60 / 0 / 0 |

Equal `60 / 0 / 0` sample scores establish parity only on those 60 cases, not universal absence of quantization loss.

## Use locally

<details>
<summary>Download and load · PEFT adapter (Linux / Python 3.12 / CUDA)</summary>

Review [security notes](SECURITY.md) before installing: the recorded dependency pins have known advisories, and loading
executes the pinned publisher's custom model code with `trust_remote_code=True`.

The `hf` command comes with `huggingface_hub` (`python3 -m pip install -U huggingface_hub`); no login is needed.

```bash
hf download samartomar/spark-x2.6-4b-hindsight-1.1-research-preview --exclude "*.gguf" --local-dir spark-1.1
cd spark-1.1
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --extra-index-url https://download.pytorch.org/whl/cu128 -r requirements.txt
```

`requirements.txt` sets only lower bounds, so pip installs current releases. In the fresh install of 14 November
2026 that was torch 2.15.0 (a CUDA 13.2 build, not cu128), transformers 4.57.6 and peft 0.21.3, and the smoke check
below still returned 3/3. That build needs an NVIDIA driver supporting CUDA 13. The versions this release was
evaluated with are pinned in `requirements-server.txt`; install from that file instead to reproduce them.

```python
from portable_spark_adapter import load
model, tokenizer = load(".")
```

The loader downloads the official base at revision `64ca8f2a295b8ceb2757b9d4749a6558c4759e5b`. Run the three smoke examples with:

```bash
python check_release_load.py . --output my-smoke-check.json
```

</details>

<details>
<summary>Serve the OpenAI-compatible Writer Gateway · spark_prod_server.py</summary>

See [SERVING.md](SERVING.md) for the full Hindsight `1.2.0` configuration, bounded retry environment variables, and
`review_queue.jsonl` CLI workflow:

```bash
python3 -m venv .venv-server
source .venv-server/bin/activate
python -m pip install --extra-index-url https://download.pytorch.org/whl/cu128 -r requirements-server.txt

python -c "from huggingface_hub import snapshot_download; snapshot_download('XHToken/Spark-X2.6-4B', revision='64ca8f2a295b8ceb2757b9d4749a6558c4759e5b', local_dir='./base-spark-x2.6-4b')"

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

Without `--model-ids`, the server accepts only its built-in aliases (such as `samartomar/spark-x2.6-4b-hindsight-1.1`)
and answers requests for this repository's name with HTTP 400 `Unknown model`. To serve a Hindsight container on
another machine, bind `--host` to this machine's LAN address instead of `127.0.0.1`.

</details>

<details>
<summary>Run GGUF with llama.cpp · CPU or GPU</summary>

`llama-server` is part of [llama.cpp](https://github.com/ggml-org/llama.cpp). The four files were checked on
14 November 2026 with the official release build `b12383` (commit `c56be864f`: `llama-b12383-bin-ubuntu-cuda-12.8-x64`
with its `cudart-llama-b12383-bin-ubuntu-cuda-12.8-x64` archive unpacked into the same folder); each loaded and
answered the three smoke examples with exact JSON. Download a single GGUF file (for example `Q4_K_M` or `Q8_0`) and
serve with `llama-server`:

```bash
hf download samartomar/spark-x2.6-4b-hindsight-1.1-research-preview Spark-X2.6-4B-Hindsight-1.1-Q4_K_M.gguf --local-dir spark-1.1-gguf
llama-server -m spark-1.1-gguf/Spark-X2.6-4B-Hindsight-1.1-Q4_K_M.gguf -c 16384 --port 8080
```

Note: standalone `llama-server` GBNF schemas do not enforce `order_profile.json` property ordering or run
`HindsightWriterGateway` refusal/retry checks unless fronted by the gateway helpers in [SERVING.md](SERVING.md).

</details>

## Research preview — what still fails

This checkpoint and gateway are released as a **research preview** (`STEPS_4_5_MEASURED_30_WORKFLOWS`), not a
production-certified memory writer. Review memory updates before relying on them.

**Status, 14 November 2026:** Steps 4 and 5 were run as a 30-workflow measurement (see "Chained Hindsight workflows"
above). It is a measurement for a research preview, not a production certification.

**Status, 15 November 2026:** a follow-up training stage on V14 failed its pass rule (see "Follow-up training test"
above). Training has stopped; the failures listed here are not fixed.

**Status, 16 November 2026:** in a five-writer comparison on the same 30 workflows 1.1 had a critical error in 26 or
27 of them and V14 in 5 (see "Five writers on the same 30 workflows" above). Use V14.

1. **Multi-step workflows go wrong for 1.1 at the page update, with or without thinking.** The timed event takes the later
   record's date in 18 of 30 workflows with thinking on and 20 of 30 with it off; no final answer is complete,
   and 0 of 30 workflows are correct at every stage in either setting. On the same workflows V14 (thinking off) is
   correct at every stage in 19 of 30.
2. **The published gateway refuses 68 of the 495 development cases** (`425 / 2 / 68` served), 64 of them correct by
   the checker; see the table above. Run with `--gateway-mode passthrough` to avoid these refusals.
3. **The server sets no output cap of its own.** A request without `max_tokens` (stock Hindsight sends none for
   consolidation, page and reflect calls) may generate up to the remaining context. In the pilot, on the malformed
   page left by the refusals, the model repeated one edit without end and each call ran past Hindsight's 120-second
   client timeout; replayed with `max_tokens` 1500, the same request returned in 69 seconds. Send `max_tokens` (about
   1,500 covers every answer seen on the 495 cases) or put a proxy in front that adds it.
4. **Failures and uncertain cases in the 12 November answers on the 495 development cases**:
   - **Critical polarity inversions (`2` cases)**: `native5-development-001-closing_answer` and
     `native5-development-001-initial_page` emit `"Staging restart is permitted"` where the source states
     `"Staging restart is blocked"`. V14 passed both cases.
   - **Duplicate extracted fact (`1` case, non-critical)**: `duplicate-v8-development-09-retain` emitted a duplicate
     fact for `Isha Pell` in the 12 November capture. Through the published gateway, which removes duplicate facts,
     this case passes.
   - **Uncertain consolidation restatements (`2` cases)**: `conso-generalization-v8-development-08-forward` and
     `-reverse` add `"and the proposal is no longer pending"` from `"completing the pending proposal"`; the v5
     rule-checker scores redundant cross-clause copular restatements `uncertain` rather than pass.
   - **Without the gateway** (`1.1 bare`, `481 / 2 / 12`): 6 retain, 4 follow-up, 1 closing-answer and 1 page cases fail.
5. **Multi-step Hindsight `1.2.0` workflow omissions remain (`F04`)**:
   - In the saved end-to-end native Hindsight run, date-only `2026-03-05` avoided clock borrowing and withdrawn `P-19`
     was removed from the mental-model page, but initial consolidation detached `v4.8` / `2026-02-28`, upgrade
     consolidation labeled a `2026-03-05` firmware upgrade `effect="unrelated"`, `initial_page` omitted the initial
     calibration, and `reflect_final_text` omitted both the upgrade and withdrawn permit status.
6. **`passed_checks` is a bounded rule check, not semantic verification**:
   - `HindsightWriterGateway` returns `passed_checks` when JSON schema validation succeeds and no implemented
     deterministic check fires, `uncertain_review` (`HTTP 200` + durable `review_queue.jsonl` entry) on heuristic
     uncertainty, and `HTTP 422` / `502` / `503` on detected violations, schema failures, or ledger sync errors.
   - Unmodified stock Hindsight `1.2.0` ignores custom response headers on `HTTP 200`, so `uncertain_review` turns
     persist downstream unless audited and amended through `review_queue.jsonl`.
   - Known checker misses intentionally left unpatched in v5:

| Case | Outcome after v5 | Source |
| --- | --- | --- |
| "must inspect" → "should inspect" | Scorer pass; gateway `passed_checks` | V4-SP2 |
| "twice as heavy as" with the two items swapped | Scorer pass; gateway `passed_checks` | V4-SP2 |
| "inspected while … repaired" → "inspected before … repaired" | Scorer fails it; gateway `passed_checks` | V4-SP2 |
| "not only … but also" paraphrase of a correct conjunction | Scorer fails it; gateway refuses with 422 | V4-SP3 |
| "105" → "one hundred and five" | Scorer fails it; gateway refuses with 422 | V4-SP3 |
| Offline scorer in general | A pass is a stem-overlap match. It is an upper bound on quality, not fidelity evidence. Rewards from it are not used for training without a separate decision. | F01 |
| Durability | File and parent-directory sync calls only. No physical power-loss test. Windows has no directory sync. | V4-SP5 |

7. **Exposed development sets**:
   - Both the 495-case suite and `Dev-v2` (`380` cases) are exposed development sets; `Qual-v3-300` (`660` calls)
     shares 19 generator templates with training and runs standalone role calls rather than chained bank lifecycles.
   - `SMOKE_CHECK.json` (`3/3`) now comes from a fresh install of these published files (new folder, new virtual
     environment, anonymous download, base fetched at the pinned revision). The workflow test above has 30
     workflows, not the 300 a production qualification would need.

Original 1.1 weights preserved. Personal memories and training data are not included; upstream base weights are
referenced at `XHToken/Spark-X2.6-4B@64ca8f2a295b` for PEFT and merged into the four Apache-2.0 GGUF exports.
[Serving guide](SERVING.md) · [Smoke outputs](SMOKE_CHECK.json) · [Comparison data](V14_VS_1_1_COMPARISON.json) ·
[Workflow results](CHAINED_WORKFLOW_RESULTS.json) ·
[Qualification receipt](QUALIFICATION_RECEIPT.json) · [Provenance](PROVENANCE.md) · [Security](SECURITY.md) ·
[License](LICENSE) · [File hashes](manifest.json).
