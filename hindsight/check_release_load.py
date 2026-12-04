"""Check a portable release in an independently installed environment.

Runs three small public examples, not a qualification suite. Run on a free GPU;
this script never stops services, trains, edits documents, or saves model weights.
"""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import sys


EXAMPLES = [
    ("location", 'Return only a JSON object with key "location". Source: The blue box is on shelf seven.', {"location": "shelf seven"}),
    ("ownership", 'Return only a JSON object with keys "owner" and "custodian". Source: Mira owns the telescope. Rowan stores it for Mira.', {"owner": "Mira", "custodian": "Rowan"}),
    ("withdrawal", 'Return only a JSON object with key "text". Current text: The lamp is brass. The lamp is insured. Withdraw only the claim that the lamp is insured. Preserve the other sentence exactly.', {"text": "The lamp is brass."}),
]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapter", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--local-files-only", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Refusing to overwrite an existing receipt")
    sys.path.insert(0, str(args.adapter.resolve()))
    import torch
    from portable_spark_adapter import load

    torch.set_num_threads(4)
    model, tokenizer = load(args.adapter, local_files_only=args.local_files_only)
    examples = []
    for name, prompt, expected in EXAMPLES:
        text = tokenizer.apply_chat_template(
            [{"role": "user", "content": prompt}], tokenize=False,
            add_generation_prompt=True, enable_thinking=False,
        )
        inputs = tokenizer(text, return_tensors="pt").to(model.device)
        with torch.inference_mode():
            forward = model(**inputs, use_cache=False)
            if not torch.isfinite(forward.logits).all():
                raise RuntimeError("Nonfinite model output")
            generated = model.generate(
                **inputs, do_sample=False, max_new_tokens=128,
                pad_token_id=tokenizer.eos_token_id,
            )
        answer_ids = generated[0, inputs.input_ids.shape[1]:]
        answer = tokenizer.decode(answer_ids, skip_special_tokens=True)
        try:
            parsed = json.loads(answer)
        except json.JSONDecodeError:
            parsed = None
        examples.append(dict(name=name, prompt=prompt, expected=expected,
                             answer=answer, generated_tokens=len(answer_ids),
                             exact_json_match=parsed == expected))
    result = dict(
        status="LOAD_AND_THREE_GENERATIONS_COMPLETED",
        scope="Installation and usability smoke test; no quality qualification.",
        python=platform.python_version(),
        versions={name: importlib.metadata.version(name) for name in
                  ["torch", "transformers", "peft", "accelerate", "huggingface_hub", "tokenizers"]},
        cuda=torch.version.cuda, gpu=torch.cuda.get_device_name(),
        inputs={name: sha(args.adapter / name) for name in
                ["adapter_model.safetensors", "adapter_config.json", "portable_spark_adapter.py", "requirements.txt"]},
        examples=examples, exact_examples=sum(x["exact_json_match"] for x in examples),
        fresh_environment=sys.prefix, script_sha256=sha(Path(__file__)),
    )
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": result["status"], "exact_examples": result["exact_examples"]}))


if __name__ == "__main__":
    main()
