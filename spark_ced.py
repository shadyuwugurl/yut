"""Spark-X2.6-4B forward pass (re-implemented, memory-bounded) plus an exact-CED variant.

CED follows DeepSeek-V4.1-Flash (arXiv 2609.19969, sec. 2.2 + 3.2.2):
  * layers [0, split) are the causal encoder and are unchanged,
  * the global-attention K/V of every decoder layer are projected from the encoder's last hidden state
    with layer-dependent weights, C_l = H_split W_l,
  * sliding-window K/V stay layer-wise; decoder SWA is rebuilt by bounded replay of the last n_win prompt tokens.
All attention is query-chunked so that peak memory is bounded (no N x N materialisation).
"""
import json
import math
import os

import torch
import torch.nn.functional as F
from safetensors import safe_open

ORIG = "/mnt/ssd/spark-ced/orig"
BF = torch.bfloat16


class Cfg:
    def __init__(self, path=ORIG):
        c = json.load(open(os.path.join(path, "config.json")))
        self.hidden = c["hidden_size"]
        self.inter = c["intermediate_size"]
        self.n_layers = c["num_hidden_layers"]
        self.n_heads = c["num_attention_heads"]
        self.n_kv = c["num_key_value_heads"]
        self.hd = c["head_dim"]
        self.eps = c["rms_norm_eps"]
        self.window = c["sliding_window"]
        self.vocab = c["vocab_size"]
        self.layer_types = c["layer_types"]
        self.rope = c["rope_parameters"]
        self.q_dim = self.n_heads * self.hd
        self.kv_dim = self.n_kv * self.hd
        self.groups = self.n_heads // self.n_kv


def load_weights(dev, path=ORIG):
    """Returns (embed, final_norm, layers) with bf16 weights on `dev`."""
    idx = json.load(open(os.path.join(path, "model.safetensors.index.json")))["weight_map"]
    files = sorted(set(idx.values()))
    t = {}
    for f in files:
        with safe_open(os.path.join(path, f), "pt", device="cpu") as sf:
            for k in sf.keys():
                t[k] = sf.get_tensor(k).to(dev)
    cfg = Cfg(path)
    layers = []
    for i in range(cfg.n_layers):
        p = f"model.layers.{i}."
        layers.append(dict(
            in_norm=t[p + "input_layernorm.weight"].float(), post_norm=t[p + "post_attention_layernorm.weight"].float(),
            qkv=t[p + "self_attn.q_k_v_proj.weight"], g=t[p + "self_attn.g_proj.weight"], out=t[p + "self_attn.out_proj.weight"],
            gate=t[p + "mlp.gate_proj.weight"], up=t[p + "mlp.up_proj.weight"], down=t[p + "mlp.down_proj.weight"]))
    return t["model.embedding.weight"], t["model.norm.weight"].float(), layers


def rmsnorm(x, w, eps):
    x = x.float()
    x = x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + eps)
    return x if w is None else w * x


def rope_cs(cfg, lt, pos, dev):
    prm = cfg.rope[lt]
    rd = int(cfg.hd * prm.get("partial_rotary_factor", 1.0))
    inv = 1.0 / (prm["rope_theta"] ** (torch.arange(0, rd, 2, dtype=torch.float32) / rd))
    fr = torch.outer(pos.float().cpu(), inv).to(dev)
    fr = torch.cat([fr, fr], -1)
    return fr.cos(), fr.sin()


def rot(x, cos, sin):
    """x [B,H,L,D] -> rope on the first cos.shape[-1] dims (HF rotate_half convention)."""
    rd = cos.shape[-1]
    xf = x.float()
    xr, xp = xf[..., :rd], xf[..., rd:]
    h = rd // 2
    rh = torch.cat([-xr[..., h:], xr[..., :h]], -1)
    xr = xr * cos[None, None] + rh * sin[None, None]
    return torch.cat([xr, xp], -1).to(x.dtype)


def attn(q, q0, k, v, k0, window, groups, cq=1024):
    """Causal (optionally sliding) attention. q [1,H,Lq,D] at abs positions q0.., k/v [1,Hk,Lk,D] at abs positions k0..
    Query-chunked: peak extra memory ~ H * cq * (cq + window or Lk). `window`: key j visible to query i iff i-j < window."""
    B, H, Lq, D = q.shape
    kx = k.repeat_interleave(groups, 1) if groups > 1 else k
    vx = v.repeat_interleave(groups, 1) if groups > 1 else v
    Lk = k.shape[2]
    outs = []
    scale = 1.0 / math.sqrt(D)
    dev = q.device
    for s in range(0, Lq, cq):
        e = min(Lq, s + cq)
        qa, qb = q0 + s, q0 + e - 1
        ks = k0 if window is None else max(k0, qa - window + 1)
        ke = min(qb + 1, k0 + Lk)
        kk, vv = kx[:, :, ks - k0:ke - k0], vx[:, :, ks - k0:ke - k0]
        qp = torch.arange(qa, qb + 1, device=dev)[:, None]
        kp = torch.arange(ks, ke, device=dev)[None, :]
        m = kp <= qp
        if window is not None:
            m = m & ((qp - kp) < window)
        outs.append(F.scaled_dot_product_attention(q[:, :, s:e], kk, vv, attn_mask=m, scale=scale))
    return outs[0] if len(outs) == 1 else torch.cat(outs, 2)


class KVBuf:
    """Preallocated K/V store for one layer; entries cover absolute positions k0 .. k0+n-1."""

    def __init__(self, cfg, lmax, dev, k0=0):
        self.k = torch.empty(1, cfg.n_kv, lmax, cfg.hd, dtype=BF, device=dev)
        self.v = torch.empty_like(self.k)
        self.n, self.k0 = 0, k0

    def append(self, k, v):
        L = k.shape[2]
        self.k[:, :, self.n:self.n + L] = k
        self.v[:, :, self.n:self.n + L] = v
        self.n += L

    def view(self):
        return self.k[:, :, :self.n], self.v[:, :, :self.n]


def lin(x, W, lo=None):
    """Linear with an optional LoRA delta lo=(A [r,in], B [out,r])."""
    y = F.linear(x, W)
    if lo is not None:
        y = y + F.linear(F.linear(x, lo[0].to(x.dtype)), lo[1].to(x.dtype))
    return y


def layer_fwd(cfg, Li, lt, x, pos0, cache=None, kv_new=None, kv_all=None, cq=1024, lora=None):
    """One Spark decoder layer. x fp32 [1,L,hidden] at absolute positions pos0..pos0+L-1.
    kv_new=(k,v): rope'd K/V of the new block to use instead of this layer's own (CED decoder global, with cache).
    kv_all=(K,V,k0): complete key set override (training), no cache involved."""
    dev = x.device
    lora = lora or {}
    L = x.shape[1]
    h = rmsnorm(x, Li["in_norm"], cfg.eps).to(BF)
    pos = torch.arange(pos0, pos0 + L)
    cos, sin = rope_cs(cfg, lt, pos, dev)
    if kv_new is None and kv_all is None:
        qkv = F.linear(h, Li["qkv"])
        q, k, v = qkv.split([cfg.q_dim, cfg.kv_dim, cfg.kv_dim], -1)
        if "q" in lora:
            q = q + F.linear(F.linear(h, lora["q"][0].to(h.dtype)), lora["q"][1].to(h.dtype))
    else:
        q = lin(h, Li["qkv"][:cfg.q_dim], lora.get("q"))
        k = v = None
    gate = F.linear(h, Li["g"])
    q = q.view(1, L, cfg.n_heads, cfg.hd).transpose(1, 2)
    q = rot(q, cos, sin)
    window = cfg.window if lt == "sliding_attention" else None
    if kv_all is not None:
        K, V, k0 = kv_all
    else:
        if kv_new is None:
            k = k.view(1, L, cfg.n_kv, cfg.hd).transpose(1, 2)
            v = v.view(1, L, cfg.n_kv, cfg.hd).transpose(1, 2)
            k = rot(k, cos, sin)
        else:
            k, v = kv_new
        if cache is not None:
            cache.append(k, v)
            K, V = cache.view()
            k0 = cache.k0
        else:
            K, V, k0 = k, v, pos0
    a = attn(q, pos0, K, V, k0, window, cfg.groups, cq)
    a = a * torch.sigmoid(gate.float().view(1, L, cfg.n_heads, 1).transpose(1, 2)).to(a.dtype)
    a = a.transpose(1, 2).reshape(1, L, cfg.q_dim)
    x = x + lin(a, Li["out"], lora.get("out"))
    h = rmsnorm(x, Li["post_norm"], cfg.eps).to(BF)
    x = x + lin(F.gelu(lin(h, Li["gate"], lora.get("gate"))) * lin(h, Li["up"], lora.get("up")), Li["down"], lora.get("down"))
    return x


def kv_project(cfg, Wk, Wv, H, pos0, dev):
    """CED decoder global K/V from the encoder's last hidden state H [1,L,hidden] fp32 (RMS-normalised, no gain)."""
    L = H.shape[1]
    h = rmsnorm(H, None, cfg.eps).to(BF)
    k = F.linear(h, Wk.to(BF)).view(1, L, cfg.n_kv, cfg.hd).transpose(1, 2)
    v = F.linear(h, Wv.to(BF)).view(1, L, cfg.n_kv, cfg.hd).transpose(1, 2)
    cos, sin = rope_cs(cfg, "full_attention", torch.arange(pos0, pos0 + L), dev)
    return rot(k, cos, sin), v


def lm_logits(cfg, embed, fnorm, x):
    return F.linear(rmsnorm(x, fnorm, cfg.eps).to(BF), embed)


class Spark:
    """Holds weights; original (teacher) and CED code paths."""

    def __init__(self, dev, split=18, n_win=512, path=ORIG):
        self.dev = dev
        self.cfg = Cfg(path)
        self.embed, self.fnorm, self.L = load_weights(dev, path)
        self.split, self.n_win = split, n_win
        self.glob = [i for i in range(self.split, self.cfg.n_layers) if self.cfg.layer_types[i] == "full_attention"]

    @torch.no_grad()
    def merge_lora(self, lora):
        """Fold the LoRA deltas into the layer weights (W += B@A, summed in fp32, stored bf16). Irreversible: self.L no longer holds the original weights."""
        for i, d in lora.items():
            Li = self.L[i]
            for nm, (A, B) in d.items():
                delta = B.float() @ A.float()
                if nm == "q":
                    W = Li["qkv"].float()
                    W[:self.cfg.q_dim] += delta
                    Li["qkv"] = W.to(BF)
                else:
                    Li[nm] = (Li[nm].float() + delta).to(BF)

    def run(self, x, pos0, lo, hi, caches=None, ced_kv=None, collect=None, cq=1024, lora=None):
        """Run layers lo..hi-1 of the ORIGINAL model (optionally with LoRA deltas, used for the adapted CED encoder)."""
        for i in range(lo, hi):
            x = layer_fwd(self.cfg, self.L[i], self.cfg.layer_types[i], x, pos0, None if caches is None else caches[i], cq=cq, lora=(lora or {}).get(i))
            if collect is not None:
                collect[i] = x
        return x

    # ---------------------------------------------------------------- original model
    @torch.no_grad()
    def orig_hidden(self, ids, lo=0, hi=None, caches=None, collect=None, cq=1024):
        x = F.embedding(ids, self.embed).float()
        return self.run(x, 0, 0, hi or self.cfg.n_layers, caches, collect=collect, cq=cq)

    def new_caches(self, lmax):
        return [KVBuf(self.cfg, lmax, self.dev) for _ in range(self.cfg.n_layers)]

    @torch.no_grad()
    def orig_prefill(self, ids, caches):
        x = F.embedding(ids, self.embed).float()
        x = self.run(x, 0, 0, self.cfg.n_layers, caches)
        return lm_logits(self.cfg, self.embed, self.fnorm, x[:, -1:])

    @torch.no_grad()
    def orig_step(self, tok, p, caches):
        x = F.embedding(tok.view(1, 1), self.embed).float()
        x = self.run(x, p, 0, self.cfg.n_layers, caches)
        return lm_logits(self.cfg, self.embed, self.fnorm, x)

    # ---------------------------------------------------------------- CED
    def ced_caches(self, lmax, s):
        """Encoder layers: full-position caches. Decoder global: projected K/V from pos 0. Decoder sliding: from tail start s."""
        cs = []
        for i in range(self.cfg.n_layers):
            if i < self.split or i in self.glob:
                cs.append(KVBuf(self.cfg, lmax, self.dev, 0))
            else:
                cs.append(KVBuf(self.cfg, lmax - s + 1, self.dev, s))
        return cs

    @torch.no_grad()
    def ced_prefill(self, ids, proj, caches, tail=None, lora=None):
        """Encoder over all N tokens, decoder over the last `tail` (default n_win) tokens only. Returns last-position logits."""
        N = ids.shape[1]
        tail = min(N, self.n_win if tail is None else tail)
        s = N - tail
        x = F.embedding(ids, self.embed).float()
        H = self.run(x, 0, 0, self.split, caches, lora=lora)
        for i in self.glob:
            k, v = kv_project(self.cfg, *proj[i], H, 0, self.dev)
            caches[i].append(k, v)
        xd = H[:, s:]
        for i in range(self.split, self.cfg.n_layers):
            lt = self.cfg.layer_types[i]
            if i in self.glob:
                kb = caches[i]
                xd = layer_fwd(self.cfg, self.L[i], lt, xd, s, kv_all=(*kb.view(), 0), lora=(lora or {}).get(i))
            else:
                xd = layer_fwd(self.cfg, self.L[i], lt, xd, s, caches[i], lora=(lora or {}).get(i))
        return lm_logits(self.cfg, self.embed, self.fnorm, xd[:, -1:])

    @torch.no_grad()
    def ced_step(self, tok, p, proj, caches, lora=None):
        x = F.embedding(tok.view(1, 1), self.embed).float()
        H = self.run(x, p, 0, self.split, caches, lora=lora)
        xd = H
        for i in range(self.split, self.cfg.n_layers):
            lt = self.cfg.layer_types[i]
            if i in self.glob:
                k, v = kv_project(self.cfg, *proj[i], H, p, self.dev)
                xd = layer_fwd(self.cfg, self.L[i], lt, xd, p, caches[i], kv_new=(k, v), lora=(lora or {}).get(i))
            else:
                xd = layer_fwd(self.cfg, self.L[i], lt, xd, p, caches[i], lora=(lora or {}).get(i))
        return lm_logits(self.cfg, self.embed, self.fnorm, xd)

    def ced_tail_x(self, ids, s, proj, collect=None, H=None, ckpt=False, lora=None):
        """Training/consistency path: encoder over all N tokens (no grad), decoder over tail positions s..N-1 only.
        proj: {layer: (Wk, Wv)} may require grad. Returns the decoder's final hidden state for the tail (fp32 [1,N-s,hidden]).
        Pass H to reuse an encoder output. ckpt=True recomputes each decoder layer in backward (bounds activation memory)."""
        from torch.utils.checkpoint import checkpoint
        if H is None:
            with torch.no_grad():
                H = self.run(F.embedding(ids, self.embed).float(), 0, 0, self.split, lora=lora)
        xd = H[:, s:]
        for i in range(self.split, self.cfg.n_layers):
            lt = self.cfg.layer_types[i]
            if i in self.glob:
                k, v = kv_project(self.cfg, *proj[i], H, 0, self.dev)
                fn = lambda x_, k_, v_, i=i, lt=lt: layer_fwd(self.cfg, self.L[i], lt, x_, s, kv_all=(k_, v_, 0), lora=(lora or {}).get(i))
                xd = checkpoint(fn, xd, k, v, use_reentrant=False) if ckpt else fn(xd, k, v)
            else:
                fn = lambda x_, i=i, lt=lt: layer_fwd(self.cfg, self.L[i], lt, x_, s, lora=(lora or {}).get(i))
                xd = checkpoint(fn, xd, use_reentrant=False) if ckpt else fn(xd)
            if collect is not None:
                collect[i] = xd
        return xd

    # ---------------------------------------------------------------- init projections
    def naive_proj(self):
        """Zero-training baseline: the decoder layer's own K/V weights applied to RMS-normalised H_split."""
        out = {}
        for i in self.glob:
            W = self.L[i]["qkv"]
            gain = self.L[i]["in_norm"]
            Wk = W[self.cfg.q_dim:self.cfg.q_dim + self.cfg.kv_dim].float() * gain[None]
            Wv = W[self.cfg.q_dim + self.cfg.kv_dim:].float() * gain[None]
            out[i] = (Wk, Wv)
        return out


def load_ced_weights(path, dev):
    """Load ced_weights.safetensors -> (proj, lora) for Spark.ced_prefill/ced_step (lora=None if the file has none)."""
    proj, lora = {}, {}
    with safe_open(path, "pt", device="cpu") as f:
        for k in f.keys():
            t = f.get_tensor(k).to(dev).float()
            parts = k.split(".")
            if parts[0] == "proj":
                proj.setdefault(int(parts[1]), [None, None])[0 if parts[2] == "k" else 1] = t
            else:  # lora.{layer}.{name}.{A|B}
                lora.setdefault(int(parts[1]), {}).setdefault(parts[2], [None, None])[0 if parts[3] == "A" else 1] = t
    proj = {l: tuple(v) for l, v in proj.items()}
    lora = {l: {nm: tuple(ab) for nm, ab in d.items()} for l, d in lora.items()}
    return proj, (lora or None)
