"""Pinned BF16 research-preview loader. No service, database or deletion actions.

Requires the separately downloaded upstream base and this adapter directory.
This code executes the pinned publisher's custom model implementation. Review
that implementation before enabling trust_remote_code in your environment.
"""
from pathlib import Path
import sys
import torch
from transformers import AutoModelForCausalLM,AutoTokenizer
from peft import PeftModel

BASE_ID='XHToken/Spark-X2.6-4B'
REVISION='64ca8f2a295b8ceb2757b9d4749a6558c4759e5b'


def sdpa_attention(module,query,key,value,attention_mask=None,scaling=None,dropout=0.0,**kwargs):
    """Keep publisher mask/gate construction; replace its attention math only."""
    groups=module.num_key_value_groups
    if groups!=1:
        key=key[:,:,None].expand(-1,-1,groups,-1,-1).reshape(key.shape[0],key.shape[1]*groups,key.shape[2],key.shape[3])
        value=value[:,:,None].expand(-1,-1,groups,-1,-1).reshape(value.shape[0],value.shape[1]*groups,value.shape[2],value.shape[3])
    mask=attention_mask[:,:,:,:key.shape[-2]].to(query.dtype) if attention_mask is not None else None
    return torch.nn.functional.scaled_dot_product_attention(query,key,value,attn_mask=mask,dropout_p=dropout,scale=scaling),None


def load(adapter_dir,device='cuda',merge_in_memory=True,local_files_only=False):
    """Load pinned official BF16 base and separate adapter; never save merged weights.

    This loader is for inspection and research. It does not include Hindsight's
    native prompts, constrained decoder, schema validation or document engine.
    Historical evaluation scores do not establish free-form generation quality.
    """
    adapter_dir=Path(adapter_dir)
    import json
    cfg=json.loads((adapter_dir/'adapter_config.json').read_text(encoding='utf-8'))
    if cfg['base_model_name_or_path']!=BASE_ID or cfg['revision']!=REVISION:
        raise ValueError('Unexpected base identity or revision')
    tokenizer=AutoTokenizer.from_pretrained(BASE_ID,revision=REVISION,local_files_only=local_files_only)
    base=AutoModelForCausalLM.from_pretrained(BASE_ID,revision=REVISION,
        trust_remote_code=True,local_files_only=local_files_only,dtype=torch.bfloat16,device_map={'':device})
    implementation=sys.modules[type(base.model.layers[0].self_attn).__module__]
    if not hasattr(implementation,'eager_attention_forward'):
        raise ValueError('Publisher attention entry point changed')
    implementation.eager_attention_forward=sdpa_attention
    model=PeftModel.from_pretrained(base,adapter_dir,is_trainable=False,local_files_only=True)
    if merge_in_memory:model=model.merge_and_unload(safe_merge=True)
    model.eval();model.config.use_cache=True
    return model,tokenizer


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('adapter_dir',type=Path);parser.add_argument('--local-files-only',action='store_true')
    args=parser.parse_args();model,tokenizer=load(args.adapter_dir,local_files_only=args.local_files_only)
    print('Loaded pinned BF16 base and adapter for research. No generation performed.')
