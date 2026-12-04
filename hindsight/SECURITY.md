# Historical runtime security limitations

This is a research artifact. The dependency versions reproduce the recorded
loading check; they are **not a hardened runtime recommendation**. GitHub's
advisory scan on 2026-11-11 reported the following known issues in these pins.
The successful install, `pip check` and generation checks do not establish
security. No dependency upgrade or compatibility test of newer versions is
claimed by this release.

| Dependency | Advisory | Affected feature |
|---|---|---|
| transformers 4.57.1 | [GHSA-x9r9-c232-4q39](https://github.com/advisories/GHSA-x9r9-c232-4q39) | Custom generation code downloaded before trust consent. |
| transformers 4.57.1 | [GHSA-xrqw-3rrv-vx5w](https://github.com/advisories/GHSA-xrqw-3rrv-vx5w) | Path traversal when saving attacker-controlled chat template names. |
| transformers 4.57.1 | [GHSA-fgcw-684q-jj6r](https://github.com/advisories/GHSA-fgcw-684q-jj6r) | Code execution through nested configuration in the LightGlue loading path. |
| transformers 4.57.1 | [GHSA-29pf-2h5f-8g72](https://github.com/advisories/GHSA-29pf-2h5f-8g72) | Code execution through an attacker-controlled attention implementation configuration. |
| transformers 4.57.1 | [GHSA-69w3-r845-3855](https://github.com/advisories/GHSA-69w3-r845-3855) | Unsafe Trainer checkpoint RNG deserialization with older PyTorch versions. |
| torch 2.11.0+cu128 | [GHSA-rrmf-rvhw-rf47](https://github.com/advisories/GHSA-rrmf-rvhw-rf47) | Memory corruption in `torch.jit.script`. |
| setuptools 81.0.0 (resolved environment) | [GHSA-xmj3-9gf7-h52w](https://github.com/advisories/GHSA-xmj3-9gf7-h52w) | Windows path escape during legacy wheel installation. |
| setuptools 81.0.0 (resolved environment) | [GHSA-h35f-9h28-mq5c](https://github.com/advisories/GHSA-h35f-9h28-mq5c) | Unicode-normalization exclusion bypass while building source distributions on macOS. |

## Scope of the supplied example

The loader fixes the official Spark base identity and revision and checks the
adapter configuration against them. The inspected pinned base configuration
does not specify `_attn_implementation_internal`; its generation configuration
does not request custom generation code. The example does not request LightGlue,
save tokenizers/processors, or resume Trainer checkpoints. Its public adapter is
safetensors. These observations narrow the example's exposure; they neither
patch the dependencies nor establish that every indirect call is unaffected.

Loading Spark deliberately executes the pinned publisher's custom Python code
with `trust_remote_code=True`. A commit pin gives reproducibility, not a security
sandbox. Review that code and use an isolated research environment without
credentials or sensitive files. Do not generalize this loader to arbitrary model
repositories or load untrusted training checkpoints in this environment.

Production use requires upgrading affected dependencies, reviewing custom code,
and validating compatibility and behavior again. That work is outside this
closed research attempt. The advisory snapshot is a scoped disclosure, not a
complete security audit or a promise of ongoing security maintenance.
