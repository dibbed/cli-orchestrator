# CLI Orchestrator

Coordinate two AI coding agents from a Python harness. One delegates work, another executes in a separate workspace, and JSON contracts carry results between them. The harness stops on rate limits, timeouts, failed exits and oversized output.

[![CI](https://github.com/dibbed/cli-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/dibbed/cli-orchestrator/actions/workflows/ci.yml)

## Try the offline mock first

Python 3.11+ is recommended; the mock runs without model credentials or API calls.

```sh
git clone https://github.com/dibbed/cli-orchestrator.git
cd cli-orchestrator
python -m pip install -r requirements.txt
python harness.py --config config.mock.yaml --task "Summarize a fictional error log" --no-color
```

![Recorded mock execution transcript](docs/media/mock-transcript.png)

[Actual transcript](docs/media/mock-run.txt) from a successful local run on 2026-12-07. Model responses and token counts are simulated by the mock, not real provider usage.

## Why this harness?

- Keep planning context separate from worker rules and files.
- Select adapters for supported coding CLIs and preserve session context.
- Validate JSON messages and stop rather than accept failed child processes.
- Capture output within configured limits and attempt bounded process-tree cleanup.

```mermaid
flowchart LR
  Task --> Planner[Orchestrator CLI]
  Planner --> Worker[Worker CLI]
  Worker --> Contract[Structured result]
  Contract --> Planner
  Planner --> Final[Final answer]
```

## Next steps

- Run the rate-limit mock: `python harness.py --config config.mock.ratelimit.yaml --task "offline check" --no-color`.
- Read [configuration, adapters, notifications and troubleshooting](README-reference.md) before selecting real authenticated CLIs.
- Review [use cases and limits](docs/START_HERE.md).
- Run `python -m pip install pytest` and `python -m pytest -q`.

The harness is not an OS sandbox, strict disk quota or guarantee against detached descendants. Real CLI compatibility depends on the installed version, account permissions and provider behavior. The repository has no explicit open-source license; ask the owner before reuse or redistribution.

[Report a problem](https://github.com/dibbed/cli-orchestrator/issues/new/choose).

## Checkpoints and usage limits

Optional YAML settings under `loop`: `max_calls` (positive integer), `max_reported_tokens` (positive integer), and `max_reported_cost_usd` (positive number). Calls stop before another dispatch if the configured limits are reached or required previous usage telemetry is missing. Only the call count is a hard pre-dispatch cap: usage and costs are provider-reported after calls, and one call can exceed a limit. They are not guaranteed billing limits.

Each run saves an atomic checkpoint. Resume a safe boundary using `python harness.py --config config.yaml --task "same task" --resume-run logs/run-...`. Task, configuration and instructions must match the checkpoint, except usage limits may be adjusted explicitly. An interrupted or uncertain in-flight action is not automatically replayed. Reconcile its effects manually. Invalid JSON now stops instead of retrying the agent. The existing adapters can bypass permission checks; use only trusted, isolated workspaces and review flags before authenticated runs.

See [local validation evidence](docs/VALIDATION_20261207.md).
