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
| `datasets/` | Personas, identities, modes, training data | Fine-tuning or persona work |
| `docs/` | Notes, handoffs, specs, drift | Understanding history |
| `sources/` | Upstream / HF copies | Checking originals |
| `model/` | Model-specific code & configs (spark, qwen3_5) | Loading / training that model |
| `scripts/` | Helper scripts | Running checks |

---

## By model

### Spark / Sharp-Spark / Hindsight
- Templates: `templates/archive/spark/` + some in `templates/active/`
- Code: `model/spark/` + many `spark_*.py` still in root (serving/training)
- Serving docs: `SERVING.md`, `SECURITY.md`
- Results: `CHAINED_WORKFLOW_RESULTS.json`, `V14_VS_1_1_COMPARISON.json`

### Qwen family
- Templates: `templates/archive/qwen/`
- Configs: `model/qwen3_5/` + `configuration_qwen_dense_v17.py`

### LFM / LFM3
- Code: `configuration_lfm3*.py`, `modeling_lfm3*.py`, `lfm3_conv.py` (root for now)

### Davidau / Hellfire / Protium / Turbo
- Templates: mostly in `templates/archive/` and `sources/hf/`
- Big one still in root: `Hellfire-agi.jinja` (will move next)

### System instructions (DAU)
- `sources/hf/more/`

---

## What was cleaned

- Exact byte-for-byte duplicates removed from root.
- Some active templates moved into `templates/active/`.
- MAP added so you always know where to look.

Root still has the main Spark serving / training scripts and a few large unique templates. Further moves continue on this branch.

---

## Quick start

1. Chat template → `templates/archive/` or `templates/active/`
2. Persona / data → `datasets/`
3. Run Hindsight Spark → `SERVING.md` + long `README.md`
4. Lost? → this MAP.md

One folder. One purpose. Done.
