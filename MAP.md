# yut — Simple Map (ASD / ADHD friendly)

This repo is a stash of chat templates, system prompts, configs, datasets and code for local AI models (Spark, Qwen, LFM, Davidau / Sharp-Spark style).

**How to use**  
Open the folder that matches what you need. One folder at a time. No need to look everywhere.

---

## Top folders

| Folder | What is inside | Open when |
|--------|----------------|-----------|
| `templates/` | All chat templates (.jinja) | You need a chat format |
| `templates/archive/` | By model family (qwen, spark, glm, mistral, gemma, deepseek, misc) | Looking for a specific model version |
| `templates/active/` | Currently used / working templates | The ones you are actively using |
| `templates/skinny/` | Short / simplified templates | Need something light |
| `configs/` | Adapter, generation, loop, omni, tokenizer, order profile, gates | Model loading or training settings |
| `datasets/` | Personas, identities, modes, preference & training data | Fine-tuning or persona work |
| `docs/` | Notes, handoffs, specs, drift | Understanding history |
| `sources/` | Upstream / HF copies | Checking originals |
| `model/` | Model-specific code & configs (`spark`, `qwen3_5`, `lfm`) | Loading / training that model |
| `scripts/` | Helper scripts | Running checks |

---

## By model

### Spark / Sharp-Spark / Hindsight
- Templates: `templates/archive/spark/` + `templates/active/`
- Configs: `configs/` + `model/spark/`
- Code: `model/spark/` (`modeling_spark-2.py`, `portable_spark_adapter.py`, etc.) + active `spark_*.py` serving/training scripts in root
- Serving docs: `SERVING.md`, `SECURITY.md`, `PROVENANCE.md`
- Results: `CHAINED_WORKFLOW_RESULTS.json`, `V14_VS_1_1_COMPARISON.json`

### Qwen family
- Templates: `templates/archive/qwen/` + `templates/active/`
- Configs: `model/qwen3_5/` + `configs/` (`config-7.json`) + `configuration_qwen_dense_v17.py` (root)

### LFM / LFM3
- Code: `model/lfm/` (`configuration_lfm3*.py`, `modeling_lfm3*.py`, `lfm3_conv.py`)
- Configs: `configs/` (`config.json`, `config-6.json`)

### Davidau / Hellfire / Protium / Turbo
- Templates: mostly in `templates/archive/` and `sources/hf/`
- Big one still in root: `Hellfire-agi.jinja`

### System instructions (DAU)
- `sources/hf/more/`

---

## What was cleaned

- Exact byte-for-byte duplicates removed from root.
- Working templates moved into `templates/active/` and Qwen variants into `templates/archive/qwen/`.
- Configs (`config*.json`, `adapter_config*.json`, `generation_config*.json`, `loop_config*.json`, `omni_config*.json`, `order_profile.json`, `completion_gates.json`, `special_tokens_map.json`, `tokenizer_config.json`) moved into `configs/`.
- LFM3 files moved into `model/lfm/`.
- Extra Spark files (`modeling_spark-2.py`, `portable_spark_adapter.py`) moved into `model/spark/`.
- Preference dataset (`preference_dataset_filthy_v2.jsonl`) moved into `datasets/`.
- MAP added so you always know where to look.

**Left in root on purpose:**
- Active Spark serving / training scripts (`spark_*.py`, `sparkx_*.py`, `hindsight_*.py`, `engine.py`, etc.)
- Very large unique files (`Hellfire-agi.jinja`, `chat_template-4/5/6.jinja`, `modeling_qwen_dense_v17.py`, `hindsight_verifiers.py`)
- Files needing a manual diff check before moving (`chat_template.jinja`, `tokenizer_config-2.json`, colliding `configuration_spark.py` / `modeling_spark.py`)

---

## Quick start

1. Chat template → `templates/archive/` or `templates/active/`
2. Config / adapter → `configs/`
3. Model code → `model/spark/`, `model/qwen3_5/`, or `model/lfm/`
4. Persona / data → `datasets/`
5. Run Hindsight Spark → `SERVING.md` + long `README.md`
6. Lost? → this `MAP.md`

One folder. One purpose. Done.
