# OpenRouter keys

Michael's OpenRouter account has one API key per application, so spend can be tracked per app on [openrouter.ai/activity](https://openrouter.ai/activity).

Keys live in the 1Password `developer` vault as items titled `OpenRouter key - <name>`, field `credential`. Never put a key value in this repo. Read keys at runtime with `op read`.

Use the `tests` reference for experiments. Never copy a key into a command or log.

| Key | Caller | How the caller gets it |
|---|---|---|
| `pi-daily` | Former personal Pi add-on | Personal Pi no longer installs the key picker. The reply checker connects to OpenRouter independently. Existing local credentials stay in place. |
| `eval-system-one` | Live checks only | The live checker reads `op://developer/OpenRouter key - eval-system-one/credential` unless the service supplies its key through the environment. |
| `tests` | Experiments, benchmarks, utility samples and case grading | The checker selects `op://developer/OpenRouter key - tests/credential` automatically for these calls, including an explicit model or a Stop message file. Unset `OPENROUTER_API_KEY` and `AGENT_CHECK_OP_REF`. |
| `hindsight-rerank` | Hindsight reranker | Unused. Hindsight reranks locally (homelab `k8s/hindsight`). The key is ready if reranking moves back to OpenRouter. |
| `budget-steward` | Deployed budget-steward service (homelab `k8s/budget-steward` sealed secret) | Not switched yet. The deployment still uses the older key until the sealed secret is regenerated. |
| `pi-coding-agent` | Old shared key, also used by the deployed budget-steward and Hindsight's sealed secret | Kept working until every caller has switched. Retiring it is Michael's call. |

The management key is item `OpenRouter management key`. It creates keys and reads `/api/v1/activity`.
