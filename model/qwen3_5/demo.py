"""Greedy generation with CED prefill (encoder over the whole prompt, decoder over only the last `replay` tokens).
merges the LoRA into the weights before the CED run.
usage: demo.py <path to Spark-X2.6-4B snapshot> <ced_weights.safetensors> [--replay 1024] [--compare] [--device xpu|cuda|cpu] [prompt words...]"""
import argparse, sys, time, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import torch
from tokenizers import Tokenizer
import spark_ced as sc

ap = argparse.ArgumentParser()
ap.add_argument("spark"); ap.add_argument("weights")
ap.add_argument("--replay", type=int, default=1024); ap.add_argument("--compare", action="store_true")
ap.add_argument("--device", default="xpu"); ap.add_argument("--new", type=int, default=100)
ap.add_argument("prompt", nargs="*", default=["Explain", "how", "a", "causal", "encoder-decoder", "speeds", "up", "prefill."])
a = ap.parse_args()
dev = torch.device(a.device)
tok = Tokenizer.from_file(os.path.join(a.spark, "tokenizer.json"))
from safetensors import safe_open
with safe_open(a.weights, "pt") as f:                       # v2 weights carry their split point (v1: 18)
    split = int((f.metadata() or {}).get("ced_split", 18))
S = sc.Spark(dev, split=split, path=a.spark)
proj, lora = sc.load_ced_weights(a.weights, dev)
text = "<｜start▁of▁sentence｜><|User|>" + " ".join(a.prompt) + "<｜end▁of▁sentence｜><｜start▁of▁sentence｜><|Bot|></think>"
ids = torch.tensor([tok.encode(text).ids], device=dev)
n = ids.shape[1]

def gen(mode):
    with torch.no_grad():
        if mode == "ced":
            c = S.ced_caches(n + a.new + 2, max(0, n - a.replay)); lg = S.ced_prefill(ids, proj, c, tail=a.replay, lora=lora)
        else:
            c = S.new_caches(n + a.new + 2); lg = S.orig_prefill(ids, c)
        out = []
        for j in range(a.new):
            t = lg[0, -1].argmax(); out.append(t.item())
            if t.item() == 1: break
            lg = S.ced_step(t, n + j, proj, c, lora=lora) if mode == "ced" else S.orig_step(t, n + j, c)
    return tok.decode(out)

if a.compare:  # the original must run before merge_lora (the merge overwrites the layer weights in place)
    print("ORIG:", gen("orig"))
if lora:
    S.merge_lora(lora)  # fold the LoRA into the weights: decode speed equals the original's
lora = None
print("CED :", gen("ced"))
