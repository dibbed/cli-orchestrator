# Start here: CLI Orchestrator

## Who this is for

Developers who already have coding CLIs and want a small, inspectable two-role orchestration harness.

## Three practical use cases

1. Try the zero-quota mock to observe two delegation rounds and finalization.
2. Assign planning and implementation to separate CLI roles using local configuration.
3. Exercise the rate-limit mock before spending real provider quota.

## First experience

From the repository root, install requirements and run `python harness.py --config config.mock.yaml --task 'offline check' --no-color`. See [recorded output](media/mock-run.txt) and [full configuration reference](../README-reference.md).

## Where it fits

Choose this harness for subprocess-based orchestration of existing CLIs rather than building a general agent framework. Separation is not an OS sandbox, provider costs are not estimated from mocks, and the repository does not currently grant an open-source license.

| Reference project | Scope stated in its documentation |
| --- | --- |
| [AutoGen AgentChat](https://github.com/microsoft/autogen/tree/main/python/packages/autogen-agentchat) | High-level API for building multi-agent applications |

Documentation-based comparison, reviewed 2026-12-07; no comparative latency, quality or security tests were run.

## Inspectable evidence

[Mock transcript](media/mock-run.txt), [process regression tests](../tests/test_harness.py).

## Feedback

[Report installation friction or a reproducible issue](https://github.com/dibbed/cli-orchestrator/issues/new/choose). Include OS, version, minimal reproduction and expected versus actual behavior. Never include API keys, personal data or production backups.


## Verified first step (2026-12-07)

```sh
python harness.py --config config.mock.yaml --task 'Review a fictional log' --no-color
```

Exited successfully in a fresh Python 3.12 environment. This verifies only CLI startup or the offline mock; it does not verify a real external service.
