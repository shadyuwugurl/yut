import math

import torch


def grow_index_tensor(tensor, needed, most=None):
    """Keep persistent paging metadata and arenas writable across serving threads and modes."""
    current = tensor.shape[0]
    if current >= needed:
        return tensor
    capacity = max(needed, 2 * current, 64)
    if most is not None:
        capacity = max(needed, min(capacity, most))
    with torch.inference_mode(False), torch.no_grad():
        grown = tensor.new_zeros((capacity, *tensor.shape[1:]))
        grown[:current].copy_(tensor)
    return grown


@torch.no_grad()
def pooled_estimates(runtime, row, events, estimate_tokens, summary_slots, work_elements):
    """Score all candidate events against the same denominator using bounded device scratch."""
    index = runtime.store.index
    device = index.device
    events = events.cpu()
    votes = torch.zeros(events.numel(), dtype=torch.float32, device='cpu')
    plain = runtime._plain_on(device) if runtime.plain is not None else None
    layers = []
    totals = []
    # Include the complete row fetched from disk (BF16), as well as FP32 scoring scratch.
    per_event = max(1, (math.prod(index.shapes['keys']) + math.prod(index.shapes['bounds']) + 1) // 2)
    for layer, (q, lse, _, scale) in runtime._asked(row).items():
        stride = max(1, math.ceil(q.shape[1] / estimate_tokens))
        picked = torch.arange(q.shape[1] - 1, -1, -stride, device=q.device)
        queries = runtime._grouped(q[:, picked]).to(device, torch.float32)
        if plain is not None:
            queries = queries.index_select(-1, plain)
        local = lse[:, :, picked.to(lse.device)].reshape(runtime.kv_heads, -1).to(device)
        layers.append((runtime.store.slot[layer], scale, queries))
        totals.append(local)
        # Keys arrive at their full head width even when only the unrotated dimensions vote.
        per_event = max(per_event, runtime.kv_heads * summary_slots *
                        (2 * q.shape[-1] + 3 * queries.shape[1]))
    if not layers or not events.numel():
        return votes

    step = min(index.piece(), max(1, work_elements // per_event))
    single = events.numel() <= step

    def mass_for(rows, size, layer):
        slot, scale, queries = layer
        keys = index._key_rows[rows, slot]
        if plain is not None:
            keys = keys.index_select(-1, plain)
        logits = torch.einsum('hqd,ehsd->ehqs', queries, keys.float())
        return logits.mul_(scale).logsumexp(-1).add_(size)

    # In the one-page case each layer can be normalized and scored immediately.
    # For several pages, include local context exactly once and visit resident rows first
    # on both passes. The index can evict a different set of rows after each visit.
    for score in ((True,) if single else (False, True)):
        order = index.held_first(events, keys=True)
        for start in range(0, events.numel(), step):
            positions = order[start:start + step]
            members = events[positions]
            size = ((index.end[members] - index.start[members]).float() / summary_slots).clamp_min_(1).log_()
            size = size.to(device)[:, None, None]
            rows = index.rows_for(members, keys=True).to(device)
            if score:
                page_votes = torch.zeros(members.numel(), dtype=torch.float32, device=device)
            for i, layer in enumerate(layers):
                mass = mass_for(rows, size, layer)
                if single or not score:
                    totals[i] = torch.logaddexp(totals[i], mass.logsumexp(0))
                if score:
                    page_votes.add_(mass.sub_(totals[i]).exp_().mean(-1).sum(1))
                del mass
            if score:
                votes[positions] = page_votes.cpu()
    return votes


@torch.no_grad()
def paged_key_votes(runtime, row, events, vote_masses, vote_queries, work_elements):
    """Vote with stored KV on the unrestricted candidate list, using a global denominator."""
    index = runtime.store.index
    members = events.cpu().tolist()
    lengths = (index.end[events.cpu()] - index.start[events.cpu()]).tolist()
    votes = torch.zeros(len(members), dtype=torch.float32, device='cpu')
    wrapping = ~index.wrapping(row.observed_tokens)

    def standing(shares):
        peak = shares.topk(min(vote_queries, shares.shape[-1]), dim=-1).values.mean(-1)
        return (peak - shares.median(-1).values).clamp_min_(0)

    for layer, (q, lse, native, scale) in row.observed.items():
        device = q.device
        lse, native = lse.to(device), native.to(device)
        asks = wrapping if wrapping.numel() == q.shape[1] else torch.ones(q.shape[1], dtype=torch.bool)
        if bool(asks.all()) and layer in row.wrapping:
            wrap_q, wrap_lse, wrap_native = row.wrapping[layer]
            q, lse = torch.cat((q, wrap_q), 1), torch.cat((lse, wrap_lse), 2)
            native = torch.cat((native, wrap_native), 1)
            asks = torch.cat((asks, torch.zeros(wrap_q.shape[1], dtype=torch.bool)))
        elif not bool(asks.all()):
            where = (~asks).to(device)
            row.wrapping[layer] = (q[:, where], lse[:, :, where], native[:, where])
        count = q.shape[1]
        dims = runtime._plain_on(device) if runtime.plain is not None else None
        queries = (runtime._grouped(q)[..., dims] if dims is not None
                   else runtime._grouped(runtime.model.memory_rotate(q, native))).float()
        total = lse.reshape(runtime.kv_heads, -1)
        plain_vote = bool(asks.all()) or not bool(asks.any())
        where = asks.to(device)
        per_token = runtime.kv_heads * (2 * q.shape[-1] + 2 * queries.shape[1])
        rows_limit = max(1, work_elements // per_token)
        for score in (False, True):
            first = 0
            while first < len(members):
                end = first + 1
                longest = max(1, lengths[first])
                while end < len(members) and (end - first + 1) * max(longest, lengths[end]) <= rows_limit:
                    longest = max(longest, lengths[end])
                    end += 1
                stored = []
                for event in members[first:end]:
                    pair = runtime.store.event_kv(event, layer, device, q.dtype, values=False)
                    keys = pair[0] if pair is not None else None
                    if keys is not None and dims is None:
                        placed = index.native(event, runtime.axes).to(device)
                        keys = runtime.model.memory_rotate(keys, placed + (int(native.min()) - 1 - int(placed.max())))
                    stored.append(keys)
                mass = vote_masses(queries, stored, scale, dims)
                if score:
                    shares = mass.sub_(total).exp_().view(end - first, runtime.kv_heads, runtime.groups, count)
                    by_head = (standing(shares.flatten(2)) if plain_vote else
                               (standing(shares[..., where].flatten(2)) - standing(shares[..., ~where].flatten(2))).clamp_min_(0))
                    votes[first:end] += by_head.sum(1).cpu()
                else:
                    total = torch.logaddexp(total, mass.logsumexp(0))
                first = end
    return votes
