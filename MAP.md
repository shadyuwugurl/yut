# Repo Map — Start Here

**Need something fast?** Use this table first. Every folder is grouped by **model** or **file type**, and every config/template uses `(model)_(variant)_(what_it_is).(ext)`.

| What are you looking for? | Open this folder |
| :--- | :--- |
| **Chat templates you are using now** | `templates/active/` |
| **Old / saved chat templates (by model)** | `templates/archive/` |
| **Minimal "skinny" templates** | `templates/skinny/` |
| **Model, LoRA, tokenizer, omni & loop configs** | `configs/` |
| **Hindsight gateway, verifiers & eval results** | `hindsight/` |
| **Spark / Spark2.5 / SparkX model code** | `model/spark/` |
| **Qwen 3.5 / V17 memory engine & SGLang patches** | `model/qwen3_5/` |
| **LFM3 / LFM3-RD model code** | `model/lfm/` |
| **Lucet harness** | `model/lucet/` |
| **Training & preference datasets** | `datasets/` |
| **Design notes, specs & taxonomy** | `docs/` |
| **Build & verification scripts** | `scripts/` |
| **Upstream HuggingFace snapshots** | `sources/` |
| **Original Hindsight model card** | `README.md` (at root) |

---

## 1. `templates/` — Chat Templates

### `templates/active/` (Currently Used)
| File | Model | Info / Description |
| :--- | :--- | :--- |
| `spark_bot-system-high-effort_chat_template.jinja` | Spark | Active bot/system template with high reasoning effort |
| `spark_bot-system-low-effort_chat_template.jinja` | Spark | Active bot/system template with low reasoning effort |
| `qwen3-5_vision-xml-tools_chat_template.jinja` | Qwen 3.5 | Vision + XML tool-calling chat template |

### `templates/archive/` (By Model Family)
Folders: `deepseek/`, `gemma/`, `glm/`, `llama/`, `misc/`, `mistral/`, `qwen/`, `spark/`

Renamed in `templates/archive/qwen/`:
| File | Model | Info / Description |
| :--- | :--- | :--- |
| `qwen3-5_tools-thinking_chat_template.jinja` | Qwen 3.5 | Tools + thinking mode template (old `chat_template-8.jinja`) |
| `qwen_chatml-variant-2_chat_template.jinja` | Qwen | ChatML variant 2 (old `chat_template-2.jinja`) |
| `qwen_direct-nothink_chat_template.jinja` | Qwen | Direct mode, thinking disabled (old `chat_template_direct.jinja`) |
| `qwen_visible-thinking_chat_template.jinja` | Qwen | Visible `<think>` blocks enabled (old `chat_template_visible.jinja`) |

---

## 2. `configs/` — All JSON Configs

Every file follows `(model)_(variant)_(what_it_is).json`.

| File | Model | What it is | Description |
| :--- | :--- | :--- | :--- |
| `hindsight_xgrammar-property-order_order_profile.json` | Hindsight | Order profile | XGrammar property-order profile |
| `lfm3_rd-24L-bf16_model_config.json` | LFM3-RD | Model config | 24-layer LFM3-RD config (bfloat16) |
| `lfm3_standard-24L-bf16_model_config.json` | LFM3 | Model config | 24-layer standard LFM3 config (bfloat16) |
| `lfm3_temp01-topk50_generation_config.json` | LFM3 | Generation config | `temperature=0.1`, `top_k=50` |
| `lucet-4b-omega_7senses_omni_config.json` | Lucet 4B Omega | Omni config | 7-senses multimodal omni configuration |
| `qwen3-5_v17-dense-memory_model_config.json` | Qwen 3.5 | Model config | V17 dense episodic memory model config |
| `spark-omni_siglip-whisper_omni_config.json` | Spark Omni | Omni config | SigLIP + Whisper multimodal omni config |
| `spark-x2-6-4b_loop-mhc-r24-v02_loop_config.json` | Spark X2.6 4B | Loop config | Loop mHC r24 v02 configuration |
| `spark-x2-6-4b_r128-rslora-hindsight11_adapter_config.json` | Spark X2.6 4B | Adapter config | r128 rsLoRA adapter (Hindsight 1.1) |
| `spark-x2-6-4b_r32-lora-v14_adapter_config.json` | Spark X2.6 4B | Adapter config | r32 LoRA adapter (V14) |
| `spark-x2-6-4b_recursive72-mhc-v2_loop_config.json` | Spark X2.6 4B | Loop config | Recursive72 mHC v2 loop config & metrics |
| `spark2-5_bf16-tf457_model_config.json` | Spark 2.5 | Model config | bfloat16, transformers 4.57 |
| `spark2-5_bf16-tf522_model_config.json` | Spark 2.5 | Model config | bfloat16, transformers 5.22 |
| `spark2-5_fp16-tf457_model_config.json` | Spark 2.5 | Model config | float16, transformers 4.57 |
| `spark2-5_fp16-tf516_model_config.json` | Spark 2.5 | Model config | float16, transformers 5.16 |
| `spark2-5_temp06-topk50_generation_config.json` | Spark 2.5 | Generation config | `temperature=0.6`, `top_k=50` |
| `spark2-5_temp10-topp095_generation_config.json` | Spark 2.5 | Generation config | `temperature=1.0`, `top_p=0.95` |
| `spark_bos-eos-pad-unk_special_tokens_map.json` | Spark | Special tokens map | BOS / EOS / PAD / UNK token mapping |
| `spark_tokenizers-backend-131k_tokenizer_config.json` | Spark | Tokenizer config | 131k context tokenizer backend config |
| `sparkx_release-gates-7of7_completion_gates.json` | SparkX | Completion gates | 7-of-7 release completion gates |

---

## 3. `hindsight/` — Gateway, Verifiers & Eval Results

| File | What it is |
| :--- | :--- |
| `hindsight_writer_gateway.py` | Production writer gateway, critic retry seam & durable review ledger |
| `run_native_consumer_db_probes.py` | 9 end-to-end PostgreSQL & fault-injection probes |
| `retain_guard.py` | Source-bound actor/date review & non-destructive repair proposals |
| `native_postcheck.py` | Post-generation deterministic checks |
| `ordered_grammar.py` | XGrammar property-order enforcement |
| `schema_contract.py` | JSON schema contract validation |
| `qualification_activity.py` | Qualification activity tracking |
| `reasoning_traces.py` | Role-gated `<think>` reasoning trace helpers |
| `check_release_load.py` | Release load verification script |
| `CHAINED_WORKFLOW_RESULTS.json` | 30-scenario 8-stage chained workflow benchmark results |
| `PROVENANCE.md` | Model & data provenance notes |
| `SECURITY.md` | Security & durability boundaries |
| `SERVING.md` | Serving & deployment instructions |
| `requirements-tested.txt` | Tested Python package versions |

---

## 4. `model/` — Architecture Code & Patches

| Folder | Contents |
| :--- | :--- |
| `model/spark/` | `configuration_spark.py`, `configuration_spark-root.py`, `modeling_spark.py`, `modeling_spark-2.py`, `modeling_spark-root.py`, `portable_spark_adapter.py`, `spark_batch_cache.py`, `spark_batch_generation.py`, `llama.cpp-ced.patch`, `model.safetensors.index.json`, plus Spark `config.json` / `generation_config.json` / `tokenizer_config.json` / `special_tokens_map.json` |
| `model/qwen3_5/` | V17 episodic memory engine (`engine.py`, `hooks.py`, `host.py`, `host_memory.py`, `control.py`, `demo.py`, `parts.py`, `pooled_recall.py`, `profile.py`, `sleep.py`, `merge_kernels.py`, `safety_guards.py`, `backbones.py`, `configuration_qwen_dense_v17.py`, `SOURCE.json`), SGLang patches (`sglang_core_hooks.patch`, `sglang_v16_to_v17.patch`), and Qwen3.5/3.6 configs |
| `model/lfm/` | `configuration_lfm3.py`, `configuration_lfm3_rd.py`, `lfm3_conv.py`, `modeling_lfm3.py`, `modeling_lfm3_rd.py` |
| `model/lucet/` | `lucet_harness.py` |

---

## 5. `datasets/`, `docs/`, `scripts/`, `sources/`

| Folder | Contents |
| :--- | :--- |
| `datasets/` | `preference_dataset_filthy_v2.jsonl`, `constructs_personas/`, `identities_themes/`, `modes_pathways/`, `README.md` |
| `docs/` | `DRIFT_NOTES.md`, `HANDOFF.md`, `ORBIT_LAYER.txt`, `SKINNY.md`, `SPARK_OMNI_MASTER_PLAN_v1.3.md`, `sharp-spark-specs.txt`, `taxonomy.json`, `taxonomy_skinny.json`, `notes/` |
| `scripts/` | `build_omni_template.py`, `extract_taxonomy.py`, `make_synth.py`, `probe_frames.py`, `verify_skinny.py`, `verify_template.py` |
| `sources/` | `hf/` upstream HuggingFace snapshot files |

---

## 6. Still at Root `/` (Intentionally Kept or Oversized)

Standard root files kept at `/`:
- `MAP.md` (this guide), `README.md` (original Hindsight model card), `LICENSE`, `LICENSE.hindsight`, `NOTICE`, `NOTICE-2`

Large / unmoved files still at `/` (too large for GitHub MCP single-commit streaming, left safely untouched so nothing breaks):
- **Large templates:** `Hellfire-agi.jinja` (243 KB), `chat_template.jinja` (13 KB), `chat_template-4.jinja` (252 KB), `chat_template-5.jinja` (252 KB), `chat_template-6.jinja` (365 KB)
- **Large Hindsight files:** `hindsight_verifiers.py` (319 KB), `V14_VS_1_1_COMPARISON.json` (91 KB), `spark_prod_server.py` (57 KB)
- **Large Qwen V17 files:** `modeling_qwen_dense_v17.py` (412 KB), `memory.py` (108 KB), `step_merge.py` (16 KB)
- **Large Spark / SparkX files:** `spark_bf16_runtime.py`, `spark_cached_norm.py`, `spark_capacity_cache.py`, `spark_ced.py`, `sparkx_*.py` (9 files), `train_spark_dlsa.py`, `train_spark_mhc.py`, `training_manifest.json` (93 KB)
- **Tokenizer config:** `tokenizer_config-2.json` (6 KB)
