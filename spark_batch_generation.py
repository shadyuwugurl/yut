"""Per-row grammar, budget, disconnect and completion for a fixed HF batch.

Completed/cancelled rows stay physically present in the KV cache, but their
matchers never consume subsequent padding. No prompt or output is truncated.
"""
import torch
from transformers import StoppingCriteria
import xgrammar as xgr


class BatchRows(StoppingCriteria):
    def __init__(self, *, width, eos_token_id, budgets, cancelled, completed):
        self.width, self.eos = width, eos_token_id
        self.budgets, self.cancelled, self.completed = budgets, cancelled, completed
        self.done = [False] * len(budgets)

    def __call__(self, input_ids, scores, **kwargs):
        step = input_ids.shape[1] - self.width
        last = input_ids[:, -1].tolist()
        for i, token in enumerate(last):
            if self.done[i]:
                continue
            cancelled = self.cancelled[i]()
            if cancelled or token == self.eos or step >= self.budgets[i]:
                self.done[i] = True
                ids = input_ids[i, self.width:].tolist()
                self.completed(i, ids, 'stop' if token == self.eos else 'length', cancelled)
        return torch.tensor(self.done, dtype=torch.bool, device=input_ids.device)


class BatchGrammar:
    """XGrammar's pinned HF algorithm with explicit inactive-row handling.

None means unrestricted text for that row. Finished rows receive an EOS-only
distribution; importantly, it is *not* advanced through an incomplete matcher.
The EOS is padding, never included in the completion delivered by BatchRows.
"""
    def __init__(self, grammars, rows, vocab_size):
        self.rows = rows
        self.matchers = [xgr.GrammarMatcher(g) if g is not None else None for g in grammars]
        self.bitmask = xgr.allocate_token_bitmask(len(grammars), vocab_size)
        self.prefilled = False

    def __call__(self, input_ids, scores):
        if input_ids.shape[0] != len(self.matchers):
            raise RuntimeError('Fixed batch membership changed')
        # All bits allowed for plain text and inactive rows; overwritten for
        # each live grammar row. Stale masks must never leak across steps.
        self.bitmask.fill_(-1)
        last = input_ids[:, -1].tolist() if self.prefilled else None
        for i, matcher in enumerate(self.matchers):
            if self.rows.done[i] or matcher is None:
                continue
            if last is not None and not matcher.is_terminated():
                if not matcher.accept_token(last[i]):
                    raise RuntimeError('Generated token rejected by grammar')
            if not matcher.is_terminated():
                matcher.fill_next_token_bitmask(self.bitmask, i)
        self.prefilled = True
        xgr.apply_token_bitmask_inplace(scores, self.bitmask.to(scores.device))
        for i, done in enumerate(self.rows.done):
            if done:
                scores[i].fill_(-float('inf'))
                scores[i, self.rows.eos] = 0
        return scores
