# yut — Simple Map

This repo is a stash of chat templates, system prompts, configs, datasets and code for local AI models (especially Spark, Qwen, LFM, Davidau / Sharp-Spark style).

**How to use this map**  
Look at the folder name. That is the category. Open only what you need.

---

## Top folders (start here)

| Folder | What is inside | When to open |
|--------|----------------|--------------|
| `templates/` | All `.jinja` chat templates | You want a chat format for a model |
| `templates/archive/` | Older / model-family versions | Looking for specific model (qwen, spark, glm, etc) |
| `templates/skinny/` | Smaller / simplified templates | Need a short one |
| `datasets/` | Training data (personas, identities, modes) | Building or fine-tuning data |
| `docs/` | Notes, handoffs, specs, drift notes | Understanding history or rules |
| `sources/` | Upstream copies from Hugging Face etc | Checking original files |
| `model/` | Model-specific config & code (spark, qwen) | Loading or training that model |
| `scripts/` | Helper Python scripts | Running checks or builds |

---

## By model family

### Spark / Sharp-Spark
- Templates: `templates/archive/spark/`
- Code & configs: root has many `spark_*.py`, `configuration_spark.py`, `modeling_spark.py`, `adapter_config*.json`
- Serving: `spark_prod_server.py`, `SERVING.md`, `SECURITY.md`
- Results: `CHAINED_WORKFLOW_RESULTS.json`, `V14_VS_1_1_COMPARISON.json`

### Qwen family
- Templates: `templates/archive/qwen/`
- Configs: `configuration_qwen_dense_v17.py`, some `config-*.json`

### LFM / LFM3
- Code: `configuration_lfm3*.py`, `modeling_lfm3*.py`, `lfm3_conv.py`

### Davidau / Turbo-Brilliance / Hellfire / Protium
- Templates in root and `sources/hf/` and `templates/archive/`
- Examples: `Hellfire-agi.jinja`, `davidau-turbo-brilliance-*.jinja`, `protium-*.jinja`

### System instructions (DAU style)
- Kept in `sources/hf/more/` (root copies removed as exact duplicates)

---

## Root clutter cleaned

Exact byte-for-byte duplicates that already lived in organised folders were removed from root.

Remaining root files are mostly:
- Active Spark serving / training code
- Current configs
- Big unique templates still being used
- License / notice files

---

## Quick start for most people

1. Want a **chat template**? → `templates/archive/` then pick model folder.
2. Want **persona / identity data**? → `datasets/`
3. Want to **run the Hindsight Spark stuff**? → read `SERVING.md` and the original long README.
4. Confused? Open `docs/` first.

Keep it simple. One folder at a time.
