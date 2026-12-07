"""cli-orchestrator harness (Windows-native).

Runs the Orchestrator <-> Worker loop:

    task -> Orchestrator (optimize + route) -> [delegate] -> Worker (execute)
         -> inject result -> Orchestrator -> ... -> [finalize] -> done

Responsibilities:
* load config.yaml + .env, instantiate the two adapters by name,
* alternate headless CLI calls, carrying session context across turns,
* parse each agent's strict JSON contract (last fenced ```json block, with a
  fail-closed stop on malformed output),
* STOP THE WHOLE LOOP AND NOTIFY the instant either agent hits a rate/usage
  limit -- and likewise on per-call timeout, missing CLI, or auth failure,
* log everything (structured file log + colored per-turn console line + each
  agent's full raw input/output).

Exit codes:
    0  finalized OK          4  CLI not found
    1  unexpected error      5  auth error
    2  rate/usage limit      6  unparseable agent output
    3  per-call timeout      7  max_iterations reached
    8  configured usage budget reached
    130 interrupted (Ctrl+C)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import signal
import tempfile
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

import notify
import run_state
from filelock import FileLock, Timeout as FileLockTimeout
from adapters import CliNotFoundError, create_adapter
from adapters.base import CliAdapter

BASE_DIR = Path(__file__).resolve().parent

# ----- exit codes ---------------------------------------------------------- #
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_RATE_LIMIT = 2
EXIT_TIMEOUT = 3
EXIT_CLI_NOT_FOUND = 4
EXIT_AUTH = 5
EXIT_PARSE = 6
EXIT_MAX_ITERS = 7
EXIT_BUDGET = 8
EXIT_INTERRUPT = 130

logger = logging.getLogger("orchestrator.harness")


# =========================================================================== #
# Errors that stop the loop (each carries a notification + exit code)
# =========================================================================== #
class HarnessStop(Exception):
    """A condition that cleanly stops the loop and notifies the user."""

    def __init__(self, exit_code: int, title: str, message: str, log_event: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.title = title
        self.message = message
        self.log_event = log_event


class ContractParseError(Exception):
    """Raised when an agent reply cannot be reduced to the required JSON contract."""


class CliOutputLimitError(Exception):
    """Raised when combined CLI output exceeds the configured capture ceiling."""


class CliTimeoutError(Exception):
    """Raised when a single CLI call exceeds ``loop.timeout_seconds``."""


# =========================================================================== #
# Result of a single CLI call
# =========================================================================== #
@dataclass
class CallResult:
    exit_code: int
    stdout: str
    stderr: str
    latency: float
    command: list[str] = field(default_factory=list)


# =========================================================================== #
# Colored console logging
# =========================================================================== #
_COLORS = {
    "reset": "\033[0m",
    "grey": "\033[90m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "bold": "\033[1m",
}
_LEVEL_COLOR = {
    logging.DEBUG: "grey",
    logging.INFO: "reset",
    logging.WARNING: "yellow",
    logging.ERROR: "red",
    logging.CRITICAL: "red",
}


def _enable_windows_ansi() -> bool:
    """Enable ANSI/VT processing on the Windows console. Returns True on success."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # ENABLE_PROCESSED_OUTPUT(1)|ENABLE_WRAP_AT_EOL_OUTPUT(2)|VT_PROCESSING(4)
        return bool(kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7))
    except Exception:  # noqa: BLE001
        return False


class _ConsoleFormatter(logging.Formatter):
    """Colors console lines by level, or by an explicit ``color`` extra."""

    def __init__(self, use_color: bool) -> None:
        super().__init__("%(message)s")
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        if not self.use_color:
            return msg
        color = getattr(record, "color", None) or _LEVEL_COLOR.get(record.levelno, "reset")
        return f"{_COLORS.get(color, '')}{msg}{_COLORS['reset']}"


def setup_logging(run_dir: Path, use_color: bool) -> None:
    """Attach a plain file handler and a colored console handler to the root logger."""
    root = logging.getLogger("orchestrator")
    root.setLevel(logging.DEBUG)
    root.handlers.clear()

    file_handler = logging.FileHandler(run_dir / "harness.log", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    root.addHandler(file_handler)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(_ConsoleFormatter(use_color))
    root.addHandler(console)


def progress(message: str, color: str = "reset") -> None:
    """Emit a colored per-turn progress line (console) that is also logged to file."""
    logger.info(message, extra={"color": color})


# =========================================================================== #
# Config
# =========================================================================== #
def load_config(path: Path) -> dict:
    """Load and lightly validate config.yaml."""
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    if not isinstance(cfg, dict):
        raise ValueError("config must be a mapping")
    for role in ("orchestrator", "worker"):
        if not isinstance(cfg.get(role), dict) or not isinstance(cfg[role].get("cli"), str) or not cfg[role]["cli"].strip():
            raise ValueError(f"config: '{role}.cli' is required.")
    cfg.setdefault("loop", {})
    cfg.setdefault("run", {})
    cfg.setdefault("adapters", {})
    cfg.setdefault("notifications", {})
    for section in ("loop", "run", "adapters", "notifications"):
        if not isinstance(cfg[section], dict):
            raise ValueError(f"config: {section} must be a mapping")
    for key, default in (("max_iterations", 12), ("timeout_seconds", 600), ("max_output_bytes", 16 * 1024 * 1024)):
        value = cfg["loop"].get(key, default)
        if type(value) is not int or value <= 0:
            raise ValueError(f"config: loop.{key} must be a positive integer")
    run_state.validate_budgets(cfg['loop'])
    return cfg


def build_adapter(cfg: dict, role: str) -> CliAdapter:
    """Instantiate the adapter for ``role`` ('orchestrator' | 'worker')."""
    role_cfg = cfg[role]
    name = role_cfg["cli"]
    adapter_cfg = (cfg.get("adapters") or {}).get(name, {}) or {}
    return create_adapter(
        name,
        ratelimit_patterns=adapter_cfg.get("ratelimit_patterns", []),
        auth_error_patterns=adapter_cfg.get("auth_error_patterns", []),
        executable=role_cfg.get("executable"),
        extra_args=role_cfg.get("extra_args"),
    )


def resolve_cwd(cfg_value: str | None) -> Path:
    """Resolve a config cwd (relative to the repo root) to an absolute Path."""
    if not cfg_value:
        return BASE_DIR
    p = Path(cfg_value)
    return p if p.is_absolute() else (BASE_DIR / p).resolve()


# =========================================================================== #
# JSON contract extraction
# =========================================================================== #
_FENCED_JSON_RE = re.compile(r"```json\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _iter_balanced_objects(text: str) -> list[str]:
    """Return every top-level ``{...}`` span in ``text`` (string-aware)."""
    spans: list[str] = []
    depth = 0
    start: int | None = None
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    spans.append(text[start : i + 1])
                    start = None
    return spans


def extract_contract(text: str) -> dict:
    """Extract the agent's JSON contract object from a noisy reply.

    Strategy (spec step 7): prefer the **last** fenced ```json block; fall back
    to the last balanced ``{...}`` object. First candidate that ``json.loads``
    into a dict wins.

    Raises:
        ContractParseError: if no candidate parses to a JSON object.
    """
    candidates: list[str] = []
    candidates.extend(reversed(_FENCED_JSON_RE.findall(text)))
    candidates.extend(reversed(_iter_balanced_objects(text)))
    for cand in candidates:
        cand = cand.strip()
        if not cand:
            continue
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ContractParseError("No valid JSON contract object found in reply.")


def validate_orchestrator(obj: dict) -> dict:
    """Validate the Orchestrator contract shape."""
    action = obj.get("action")
    if action not in ("delegate", "finalize"):
        raise ContractParseError(f"Orchestrator: bad action {action!r}.")
    if action == "delegate" and (not isinstance(obj.get("worker_prompt"), str) or not obj["worker_prompt"].strip()):
        raise ContractParseError("Orchestrator: delegate requires a non-empty worker_prompt.")
    if action == "finalize" and (not isinstance(obj.get("final_answer"), str) or not obj["final_answer"].strip()):
        raise ContractParseError("Orchestrator: finalize requires a non-empty final_answer.")
    if obj.get("worker_model") is not None and not isinstance(obj["worker_model"], str):
        raise ContractParseError("Orchestrator: worker_model must be a string or null.")
    return obj


def validate_worker(obj: dict) -> dict:
    """Validate the Worker contract shape."""
    if obj.get("status") not in ("ok", "needs_clarification", "error"):
        raise ContractParseError(f"Worker: bad status {obj.get('status')!r}.")
    if "result" not in obj:
        raise ContractParseError("Worker: missing 'result'.")
    return obj


# =========================================================================== #
# Subprocess execution
# =========================================================================== #
_PYTHON_ALIASES = {"python", "python3", "py"}


def _stop_process_tree(proc: subprocess.Popen) -> None:
    """Best-effort bounded cleanup of the launched process group/tree."""
    if os.name == "nt":
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                logger.warning("Process-tree termination failed for PID %s", proc.pid)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            logger.warning("Process-group termination failed for PID %s", proc.pid)
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.error("Child did not exit after bounded termination: PID %s", proc.pid)


def _read_capture(handle, limit: int) -> str:
    handle.seek(0)
    return handle.read(limit).decode("utf-8", errors="replace")


def call_cli(
    adapter: CliAdapter,
    *,
    prompt: str,
    model: str | None,
    session_id: str | None,
    cwd: Path,
    role: str,
    turn: int,
    attempt: int,
    timeout: int,
    run_dir: Path,
    max_output_bytes: int = 16 * 1024 * 1024,
) -> CallResult:
    """Run one headless CLI call and capture its output.

    Forces UTF-8 in the child (so Persian/Unicode never corrupts on Windows),
    feeds empty stdin to headless CLIs, enforces the per-call timeout by killing
    the child, and saves the full input/stdout/stderr to ``run_dir``.

    Raises:
        CliNotFoundError: if the executable is missing.
        CliTimeoutError: if the call exceeds ``timeout``.
    """
    command = adapter.build_command(prompt, model, session_id, str(cwd))
    # Normalize a "python" override to the exact interpreter running the harness
    # (used by the mock dry-run configs).
    if command and command[0].lower() in _PYTHON_ALIASES:
        command[0] = sys.executable

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["HARNESS_ROLE"] = role
    env["HARNESS_CLI"] = adapter.name
    env["HARNESS_TURN"] = str(turn)

    # Persist the exact input for debugging.
    stem = f"turn{turn:02d}-{role}-attempt{attempt}"
    (run_dir / f"{stem}.input.txt").write_text(prompt, encoding="utf-8")

    printable = command[:2] + (["<prompt>"] if len(command) > 2 else [])
    logger.debug("exec %s (cwd=%s) prompt=%r", printable, cwd, _truncate(prompt, 200))

    if timeout <= 0 or max_output_bytes <= 0:
        raise ValueError("Timeout and capture ceiling must be positive")
    stdin = subprocess.DEVNULL if adapter.wants_devnull_stdin else None
    start = time.monotonic()
    process_options = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    # Files prevent inherited pipe handles from hanging communicate() and
    # keep large CLI output out of the parent process's memory.
    with tempfile.TemporaryFile(dir=run_dir) as out, tempfile.TemporaryFile(dir=run_dir) as err:
        try:
            proc = subprocess.Popen(
                command, stdout=out, stderr=err, stdin=stdin,
                cwd=str(cwd), env=env, **process_options,
            )
        except FileNotFoundError as exc:
            raise CliNotFoundError(f"Could not launch {command[0]!r}: {exc}") from exc
        failure = None
        try:
            while True:
                size = os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size
                if size > max_output_bytes:
                    failure = CliOutputLimitError(f"{adapter.name} exceeded capture ceiling")
                    break
                if proc.poll() is not None:
                    # Recheck after poll: the final output may have arrived
                    # between the size sample and process exit.
                    size = os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size
                    if size > max_output_bytes:
                        failure = CliOutputLimitError(f"{adapter.name} exceeded capture ceiling")
                    break
                if time.monotonic() - start >= timeout:
                    failure = CliTimeoutError(f"{adapter.name} call exceeded {timeout}s")
                    break
                time.sleep(0.05)
        except BaseException:
            _stop_process_tree(proc)
            raise
        if failure is not None:
            _stop_process_tree(proc)
        # Limit the total materialized output even if a child writes faster
        # than the polling interval. The ceiling is not a disk quota.
        out_size = min(os.fstat(out.fileno()).st_size, max_output_bytes)
        stdout = _read_capture(out, out_size)
        stderr = _read_capture(err, max_output_bytes - out_size)
    _dump_raw(run_dir, stem, stdout, stderr)
    if failure is not None:
        raise failure
    return CallResult(proc.returncode, stdout, stderr, time.monotonic() - start, command)


def _dump_raw(run_dir: Path, stem: str, stdout: str, stderr: str) -> None:
    (run_dir / f"{stem}.stdout.txt").write_text(stdout or "", encoding="utf-8")
    (run_dir / f"{stem}.stderr.txt").write_text(stderr or "", encoding="utf-8")


def _truncate(text: str, limit: int) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "..."


# =========================================================================== #
# One agent turn (call + limit checks + parse, without replaying malformed agent output)
# =========================================================================== #
def run_agent_turn(
    adapter: CliAdapter,
    *,
    agent_label: str,
    prompt: str,
    model: str | None,
    session_id: str | None,
    keep_session: bool,
    cwd: Path,
    role: str,
    turn: int,
    timeout: int,
    run_dir: Path,
    validator,
    max_output_bytes: int = 16 * 1024 * 1024,
) -> tuple[dict, str | None, CallResult]:
    """Run an agent, detect stop conditions, and parse its contract.

    Returns ``(parsed_contract, new_session_id, last_call_result)``.
    Raises :class:`HarnessStop` on any stop condition.
    """
    last_result: CallResult | None = None
    for attempt in (1,):
        ask = prompt
        try:
            result = call_cli(
                adapter,
                prompt=ask,
                model=model,
                session_id=session_id,
                cwd=cwd,
                role=role,
                turn=turn,
                attempt=attempt,
                timeout=timeout,
                run_dir=run_dir,
                max_output_bytes=max_output_bytes,
            )
        except CliNotFoundError as exc:
            raise HarnessStop(
                EXIT_CLI_NOT_FOUND,
                "cli-orchestrator: CLI NOT FOUND",
                f"{agent_label} ({adapter.name}) could not be launched: {exc}",
                "CLI_NOT_FOUND",
            ) from exc
        except CliOutputLimitError as exc:
            raise HarnessStop(EXIT_ERROR, "cli-orchestrator: OUTPUT LIMIT", str(exc), "OUTPUT_LIMIT") from exc
        except CliTimeoutError as exc:
            raise HarnessStop(
                EXIT_TIMEOUT,
                "cli-orchestrator: TIMEOUT",
                f"{agent_label} ({adapter.name}) timed out after {timeout}s on turn {turn}.",
                "TIMEOUT",
            ) from exc

        last_result = result
        snippet = _truncate((result.stderr or result.stdout or "").strip(), 300)

        # --- stop-and-notify checks (order matters) --------------------- #
        if adapter.is_rate_limited(result.exit_code, result.stdout, result.stderr):
            raise HarnessStop(
                EXIT_RATE_LIMIT,
                "cli-orchestrator: RATE LIMIT hit",
                f"{agent_label} ({adapter.name}) hit a rate/usage limit on turn "
                f"{turn} (exit={result.exit_code}). Snippet: {snippet}",
                "RATE_LIMIT",
            )
        if adapter.is_auth_error(result.exit_code, result.stdout, result.stderr):
            raise HarnessStop(
                EXIT_AUTH,
                "cli-orchestrator: AUTH ERROR",
                f"{agent_label} ({adapter.name}) is not authenticated (turn {turn}). "
                f"Snippet: {snippet}",
                "AUTH_ERROR",
            )

        if result.exit_code != 0:
            raise HarnessStop(
                EXIT_ERROR, "cli-orchestrator: CLI ERROR",
                f"{agent_label} ({adapter.name}) exited with code {result.exit_code}. See local logs.",
                "CLI_ERROR",
            )

        # capture a resumable session id (best-effort; only when keeping session)
        new_sid = session_id
        if keep_session:
            parsed_sid = adapter.parse_session_id(result.stdout, result.stderr)
            if parsed_sid:
                new_sid = parsed_sid

        # --- parse the contract ---------------------------------------- #
        text = adapter.extract_text(result.stdout, result.stderr)
        try:
            contract = validator(extract_contract(text))
            return contract, new_sid, result
        except ContractParseError as exc:
            # A malformed reply does not prove that the CLI had no side
            # effects. Replaying a prompt can duplicate a completed action.
            logger.error("%s produced invalid JSON; reconcile effects before retrying.", agent_label)
            logger.error("%s", _truncate(text, 800))
            raise HarnessStop(
                EXIT_PARSE,
                "cli-orchestrator: stopped (unparseable output)",
                f"{agent_label} ({adapter.name}) did not return the JSON contract "
                f"on turn {turn}. Reconcile effects before retrying; see logs.",
                "PARSE_FAILURE",
            ) from exc

    # Unreachable, but keeps type-checkers happy.
    raise HarnessStop(
        EXIT_ERROR, "cli-orchestrator: internal error", "agent loop fell through", "INTERNAL"
    )


# =========================================================================== #
# Prompt assembly
# =========================================================================== #
def worker_display(entry: dict) -> str:
    """Render a stored worker result for injection into the Orchestrator prompt."""
    parts = [str(entry.get("result", "")).strip()]
    status = entry.get("status")
    if status and status != "ok":
        parts.append(f"[worker status: {status}]")
    if entry.get("message"):
        parts.append(f"[worker message: {entry['message']}]")
    return "\n".join(p for p in parts if p)


def build_orchestrator_input(
    system_md: str, task: str, history: list[dict], resuming: bool
) -> str:
    """Assemble the Orchestrator prompt for this turn.

    When resuming a live session, send only the latest worker result (spec step
    5). Otherwise send the full self-contained context so ANY CLI -- even one
    without session support -- has everything it needs.
    """
    if resuming and history:
        return (
            f"Previous worker result:\n{worker_display(history[-1])}\n\n"
            "Decide the next action (delegate or finalize) and respond with the "
            "Orchestrator JSON contract."
        )
    parts = [system_md, f"\n\n# TASK\n{task}\n"]
    if history:
        parts.append("\n# PRIOR WORKER RESULTS (most recent last)\n")
        for i, entry in enumerate(history, 1):
            parts.append(f"\n## Delegation {i}\n{worker_display(entry)}\n")
    parts.append(
        "\n# YOUR TURN\nReturn exactly one Orchestrator JSON contract block "
        "(action = delegate or finalize)."
    )
    return "".join(parts)


# =========================================================================== #
# Task input
# =========================================================================== #
def read_task(args_task: str | None, cfg: dict) -> str:
    """Resolve the task from the CLI arg, else the configured task file."""
    if args_task:
        return args_task.strip()
    task_file = (cfg.get("run") or {}).get("task_file", "task.txt")
    path = resolve_cwd(task_file)
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text
    raise HarnessStop(
        EXIT_ERROR,
        "cli-orchestrator: no task",
        f"No task provided. Pass one on the command line or create {path}.",
        "NO_TASK",
    )


# =========================================================================== #
# Main loop
# =========================================================================== #
def run(cfg: dict, task: str, run_dir: Path, *, resume: bool = False) -> int:
    """Run or explicitly resume only a previously acknowledged safe boundary."""
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(run_dir / ".run.lock"), timeout=0):
            return _run_checkpointed(cfg, task, run_dir, resume=resume)
    except FileLockTimeout as exc:
        raise HarnessStop(EXIT_ERROR, "Run busy", "Another process owns this run.", "RUN_BUSY") from exc


def _run_checkpointed(cfg, task, run_dir, *, resume):
    loop_cfg = cfg["loop"]
    run_state.validate_budgets(loop_cfg)
    max_iters = int(loop_cfg.get("max_iterations", 12))
    timeout = int(loop_cfg.get("timeout_seconds", 600))
    max_output_bytes = int(loop_cfg.get("max_output_bytes", 16 * 1024 * 1024))
    system_md = (BASE_DIR / "orchestrator.system.md").read_text(encoding="utf-8")
    identity = run_state.fingerprint(cfg, task, system_md)
    path = run_dir / "checkpoint.json"
    if resume:
        state = run_state.load(path, identity)
        if state["phase"].startswith("in_flight"):
            raise HarnessStop(EXIT_ERROR, "Uncertain previous action",
                "A CLI call was not acknowledged. Reconcile its effects manually; automatic replay is disabled.",
                "UNCERTAIN_RESUME")
        if state["phase"] == "finalized":
            if not (run_dir / "final_answer.txt").is_file():
                raise ValueError("Finalized checkpoint is missing final answer")
            return EXIT_OK
    else:
        if path.exists():
            raise ValueError("Run directory already contains a checkpoint; use --resume-run explicitly")
        state = run_state.initial(identity)
        run_state.save(path,state)

    orch, worker = build_adapter(cfg,"orchestrator"), build_adapter(cfg,"worker")
    orch_cfg, worker_cfg = cfg["orchestrator"], cfg["worker"]
    orch_cwd = resolve_cwd(orch_cfg.get("cwd","."))
    worker_cwd = resolve_cwd(worker_cfg.get("cwd","./worker_dir"))
    orch_keep = bool(orch_cfg.get("keep_session",True))
    worker_keep = bool(worker_cfg.get("keep_session",True))

    def dispatch(adapter,role,**kwargs):
        blocked=run_state.budget_block(loop_cfg,state["usage"])
        if blocked:
            raise HarnessStop(EXIT_BUDGET,"CLI budget reached",blocked,"BUDGET_LIMIT")
        state["phase"]="in_flight_"+role
        run_state.save(path,state)
        contract,sid,result=run_agent_turn(adapter,role=role,timeout=timeout,run_dir=run_dir,
                  max_output_bytes=max_output_bytes,**kwargs)
        run_state.record_usage(state,adapter.usage_summary(result.stdout,result.stderr))
        return contract,sid,result

    progress(f"Orchestrator = {orch.name} | Worker = {worker.name} | max_iterations = {max_iters} | timeout = {timeout}s","bold")
    while state["next_turn"]<=max_iters:
        turn=state["next_turn"]
        if state["phase"]=="ready_orchestrator":
            orch_input=build_orchestrator_input(system_md,task,state["history"],orch_keep and state["orch_session"] is not None)
            contract,sid,res=dispatch(orch,"orchestrator",agent_label="ORCHESTRATOR",prompt=orch_input,
                model=orch_cfg.get("model"),session_id=state["orch_session"],keep_session=orch_keep,
                cwd=orch_cwd,turn=turn,validator=validate_orchestrator)
            state["orch_session"]=sid
            action=contract["action"]
            progress(f"[turn {turn}] ORCHESTRATOR ({orch.name}) -> {action} ({res.latency:.2f}s){_usage_str(orch,res)}","cyan")
            if action=="finalize":
                final=str(contract.get("final_answer","")).strip()
                (run_dir/"final_answer.txt").write_text(final,encoding="utf-8")
                state["phase"]="finalized"
                run_state.save(path,state)
                print("\n"+"="*70+"\nFINAL ANSWER\n"+"="*70+"\n"+final+"\n"+"="*70)
                return EXIT_OK
            state["pending"]=contract
            state["phase"]="ready_worker"
            run_state.save(path,state)
        contract=state["pending"]
        w_contract,sid,res=dispatch(worker,"worker",agent_label="WORKER",prompt=str(contract["worker_prompt"]),
            model=contract.get("worker_model") or worker_cfg.get("model"),
            session_id=state["worker_session"] if worker_keep else None,keep_session=worker_keep,
            cwd=worker_cwd,turn=turn,validator=validate_worker)
        state["worker_session"]=sid
        status=w_contract.get("status")
        state["history"].append({"status":status,"result":w_contract.get("result",""),
             "message":w_contract.get("message",""),"artifacts":w_contract.get("artifacts") or []})
        state["next_turn"]=turn+1
        state["pending"]=None
        state["phase"]="ready_orchestrator"
        run_state.save(path,state)
        progress(f"[turn {turn}] WORKER ({worker.name}) -> status={status} ({res.latency:.2f}s){_usage_str(worker,res)}","magenta")
    raise HarnessStop(EXIT_MAX_ITERS,"Max iterations reached",f"Reached max_iterations ({max_iters}). See {run_dir}.","MAX_ITERATIONS")


def _usage_str(adapter: CliAdapter, res: CallResult) -> str:
    """Format tokens/cost for the progress line, if the CLI reported them."""
    usage = adapter.usage_summary(res.stdout, res.stderr)
    bits = []
    if "cost_usd" in usage:
        bits.append(f"${usage['cost_usd']:.4f}")
    if "tokens" in usage:
        bits.append(f"{usage['tokens']} tok")
    return "  " + " / ".join(bits) if bits else ""


# =========================================================================== #
# Entry point
# =========================================================================== #
def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Two-agent CLI orchestrator (Orchestrator <-> Worker loop)."
    )
    parser.add_argument("task", nargs="*", help="the task (overrides run.task_file)")
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("--task", dest="task_opt", default=None, help="the task, as an option")
    parser.add_argument("--no-color", action="store_true", help="disable colored console output")
    parser.add_argument("--resume-run", help="Explicit path to a run with a safe checkpoint; task/config must match")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    # .env for secrets (Telegram, API keys).
    try:
        from dotenv import load_dotenv

        load_dotenv(BASE_DIR / ".env")
    except Exception:  # noqa: BLE001
        pass

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_root = BASE_DIR / "logs"
    log_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(args.resume_run).resolve() if args.resume_run else Path(tempfile.mkdtemp(prefix=f"run-{timestamp}-", dir=log_root))
    if args.resume_run and not (run_dir / "checkpoint.json").is_file():
        print("Resume checkpoint not found",file=sys.stderr)
        return EXIT_ERROR

    use_color = not args.no_color and _enable_windows_ansi()
    setup_logging(run_dir, use_color)

    config_path = resolve_cwd(args.config)
    logger.info("cli-orchestrator run %s", timestamp)
    logger.info("config=%s  logs=%s", config_path, run_dir)

    cfg: dict = {}
    try:
        cfg = load_config(config_path)
        task_arg = args.task_opt or (" ".join(args.task).strip() or None)
        task = read_task(task_arg, cfg)
        return run(cfg, task, run_dir, resume=bool(args.resume_run))
    except HarnessStop as stop:
        logger.error("%s | %s", stop.log_event, stop.message)
        notify.notify_all(cfg.get("notifications", {}), stop.title, stop.message)
        return stop.exit_code
    except KeyboardInterrupt:
        logger.warning("Interrupted by user (Ctrl+C). Child process cleanup requested.")
        return EXIT_INTERRUPT
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error: %s", exc)
        try:
            notify.notify_all(
                cfg.get("notifications", {}),
                "cli-orchestrator: crashed",
                f"Unexpected error: {exc}",
            )
        except Exception:  # noqa: BLE001
            pass
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
