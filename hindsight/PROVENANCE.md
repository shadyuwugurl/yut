# Release Provenance

- **Release Package**: `samartomar/spark-x2.6-4b-hindsight-1.1-research-preview`
- **Upstream Base Model**: `XHToken/Spark-X2.6-4B` pinned at commit `64ca8f2a295b8ceb2757b9d4749a6558c4759e5b`
- **Adapter File**: `adapter_model.safetensors` (`SHA-256: e45e06616c123495da727e5672939426e6312154a59699c361be9c2d6ca7645f`)
- **Adapter Configuration**: Rank-128 rsLoRA (`r=128`, `lora_alpha=128`, `use_rslora=True`, `bfloat16`) targeting `q_k_v_proj`, `g_proj`, `out_proj`, `gate_proj`, `up_proj`, `down_proj`.

## Exact Reconstructed Weight Lineage (`F07`)

This adapter was trained **100% from scratch in pure `bfloat16`** starting from `XHToken/Spark-X2.6-4B` at revision `64ca8f2a295b8ceb2757b9d4749a6558c4759e5b`:
1. **Stage A (Domain Specialists)**: Four separate pure-BF16 `r=64` rsLoRA specialists (`E1` Extraction, `E2` Consolidation & Grounded Synthesis, `E3` Page Maintenance & Retraction, `E4` Decisions & Generic JSON Editing) trained with prompt-masked token cross-entropy.
2. **Stage B (Unified Multi-Teacher Distillation)**: Fresh `r=128` rsLoRA student (`3,000` instances, `413` optimizer steps) trained via cross-entropy plus temperature-`1.5` Top-64 teacher logit distillation (`alpha_ce=0.4`) from the Stage A specialists.
3. **Stage B2 (`v1.0` Shipped Checkpoint)**: Initialized directly from **Stage B** (`7,606` instances, `769` optimizer steps), producing preserved `v1.0` adapter `e4d54150202b30f1b179c8b4e3f8390d5fb6e735fc920b093fc8e6ee5006c339`.
   - *Excluded / Zero-Step RL Branches*: `Stage C` (`3` Dr. GRPO steps from Stage B) was **not** an ancestor of `Stage B2` / `v1.0`. `Stage C2` (`80/80` rollout groups skipped as perfect, **`0` optimizer steps**) performed no weight updates over `Stage B2`.
4. **Stage C3 `r2` (Supervised Pure-BF16 Refinement)**: Initialized from `v1.0` (`e4d54150202b30f1b179c8b4e3f8390d5fb6e735fc920b093fc8e6ee5006c339`), trained for `297` optimizer steps on `1,298` refinement rows (`SHA-256: 9e97e443...`, observable-only `followup_call` pivots, mixed timed + date-only `retain`, and replay) with selected-target-token K3-form reference regularization (`default kl_beta=0.35` in `train_stage_c3_v1_1.py`) anchored to `v1.0`, yielding `7c3d65d577b55ff21caedacca50211174bcaeddbe100833d163eb07ef34700b2`. *(An earlier `197`-step C3 attempt `3390a173...` was discarded and is not in the parent chain.)*
5. **Stage C3 `r3` (`v1.1` Shipped Checkpoint)**: Initialized from **Stage C3 `r2`** (`7c3d65d577b55ff21caedacca50211174bcaeddbe100833d163eb07ef34700b2`), trained for `61` optimizer steps on the `273`-row balance set (`SHA-256: c076e638...`) with selected-target-token reference regularization computed against **`r2`** (the invocation's initial adapter), producing final `v1.1` adapter `e45e06616c123495da727e5672939426e6312154a59699c361be9c2d6ca7645f`.

Historical Spark 2.5 checkpoints and prior research adapters (`V9`–`V17`) are **not** weight ancestors of this model.

## Training Data, Disjointness & API Spend Disclosures (`F05, F10`)

- **Synthetic Training Corpus**: Locally authored deterministic `Corpus-v2` (`7807` unique base prompts / `10802` expanded dual-view supervision instances) plus `Stage C3` refinement datasets (`1,298` + `273` rows).
- **External API Spend**: **$0.00** commercial/third-party LLM outputs were used in training data or rewards. Live Hindsight `1.2.1` E2E persistence runs invoked hosted `typesafe/jev-1.14` via OpenRouter (`34` decision calls, `$0.003672312` provider-reported cost); Step 2's disposable native DB probes ran with decision-model calls disabled (`$0.00`).
- **Prompt Disjointness vs Template Reuse**: Exact and normalized prompt overlap across `train_v2`, `Dev-v2` (`380`), `Full-495` (`495`), `Qual-v2-300` (`660`), and `Qual-v3-300` (`660`) is `0%`. However, `Dev-v2` and `Full-495` are exposed development/selection sets, and `Qual-v3-300` shares `19` structural generator templates (`390/660` rows) with training and executes independent role calls rather than chained bank lifecycles. Only schema property-ordering rules (`order_profile.json`) are distributed here; no training prompts, corpus documents, or database dumps are included.

## Merged GGUF Exports

The four distributed GGUF files (`Spark-X2.6-4B-Hindsight-1.1-BF16.gguf`, `Q8_0.gguf`, `Q6_K.gguf`, `Q4_K_M.gguf`) were exported by merging `adapter_model.safetensors` (`e45e0661...`) into `XHToken/Spark-X2.6-4B@64ca8f2a295b8ceb2757b9d4749a6558c4759e5b` in `bfloat16` (`290` tensors) and quantizing via `llama.cpp` using a 512-prompt activation `imatrix` while keeping attention-gate tensors in `bfloat16`. The intermediate `imatrix` calibration file is excluded from the public bundle.

## Attribution

- **Spark-X2.6-4B Base Model & Custom Architecture Code**: Copyright 2026 XHToken, Apache License 2.0 ([pinned upstream license](https://huggingface.co/XHToken/Spark-X2.6-4B/blob/64ca8f2a295b8ceb2757b9d4749a6558c4759e5b/LICENSE)).
- **Hindsight Prompt Templates & Schema Contracts**: Copyright (c) 2025 Vectorize AI, Inc., MIT License (see [`LICENSE.hindsight`](LICENSE.hindsight)).
- **Adapter Weights, Training Pipeline, Portable Loader & Writer Gateway**: Copyright 2026 Samarjeet Singh Tomar, Apache License 2.0 (see [`LICENSE`](LICENSE)).

No affiliation with or endorsement by XHToken or Vectorize AI, Inc. is implied.
