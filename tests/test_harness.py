import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

import harness
from adapters.base import CliAdapter


class PythonAdapter(CliAdapter):
    name = "test-python"
    def build_command(self, prompt, model, session_id, cwd):
        return [sys.executable, "-c", prompt]


def call(tmp_path, code, timeout=5, ceiling=16*1024*1024):
    return harness.call_cli(
        PythonAdapter(), prompt=code, model=None, session_id=None,
        cwd=tmp_path, role="worker", turn=1, attempt=1, timeout=timeout,
        run_dir=tmp_path, max_output_bytes=ceiling,
    )


def test_capture_unicode_and_exit(tmp_path):
    result = call(tmp_path, "import sys; print('سلام'); print('error',file=sys.stderr); sys.exit(8)")
    assert result.exit_code == 8
    assert "سلام" in result.stdout
    assert "error" in result.stderr


def test_timeout_kills_inherited_output_descendant(tmp_path):
    sentinel = tmp_path / "should-not-exist"
    child = "import time; from pathlib import Path; time.sleep(2); Path(" + repr(str(sentinel)) + ").write_text('escaped')"
    code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); time.sleep(30)"
    start = time.monotonic()
    with pytest.raises(harness.CliTimeoutError):
        call(tmp_path, code, timeout=0.7)
    assert time.monotonic() - start < 12
    time.sleep(2.2)
    assert not sentinel.exists()


def test_output_ceiling(tmp_path):
    with pytest.raises(harness.CliOutputLimitError):
        call(tmp_path, "print('x' * 100000)", ceiling=4096)
    assert (tmp_path/"turn01-worker-attempt1.stdout.txt").stat().st_size <= 4096


def test_failed_exit_not_accepted_as_valid_contract(tmp_path):
    with pytest.raises(harness.HarnessStop) as caught:
        harness.run_agent_turn(
            PythonAdapter(), agent_label="worker", prompt="import sys; print('{\"status\":\"ok\",\"result\":\"x\"}'); sys.exit(9)",
            model=None, session_id=None, keep_session=False, cwd=tmp_path,
            role="worker", turn=1, timeout=5, run_dir=tmp_path, validator=harness.validate_worker,
        )
    assert caught.value.exit_code == harness.EXIT_ERROR


@pytest.mark.parametrize("value", [123, [], {}, True, None, " "])
def test_malformed_contract_raises_expected_error(value):
    with pytest.raises(harness.ContractParseError):
        harness.validate_orchestrator({"action":"delegate","worker_prompt":value})


@pytest.mark.parametrize("value", [-1, 0, "3", True, 1.5])
def test_invalid_config_limits(tmp_path, value):
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({"orchestrator":{"cli":"codex"},"worker":{"cli":"codex"},"loop":{"timeout_seconds":value}}))
    with pytest.raises(ValueError):
        harness.load_config(path)


@pytest.mark.parametrize("name, expected", [("config.mock.yaml",0),("config.mock.ratelimit.yaml",2)])
def test_mock_loop_end_to_end(tmp_path, monkeypatch, name, expected):
    cfg = harness.load_config(harness.BASE_DIR / name)
    # Prevent any notification even if the config changes in the future.
    assert cfg["notifications"]["telegram"]["enabled"] is False
    assert not cfg["notifications"]["toast"] and not cfg["notifications"]["sound"]
    if expected == 0:
        assert harness.run(cfg, "offline test", tmp_path) == 0
        assert (tmp_path/"final_answer.txt").is_file()
    else:
        with pytest.raises(harness.HarnessStop) as caught:
            harness.run(cfg,"offline test",tmp_path)
        assert caught.value.exit_code == expected
