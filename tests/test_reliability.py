import sys
import pytest
import harness
from adapters.base import CliAdapter
from adapters.codex import CodexAdapter

class PythonAdapter(CliAdapter):
    name = "test-python"
    def build_command(self, prompt, model, session_id, cwd):
        return [sys.executable, "-c", prompt]

def test_codex_does_not_resume_random_uuid():
    assert CodexAdapter().parse_session_id("artifact 12345678-1234-1234-1234-123456789abc", "") is None
    assert CodexAdapter().parse_session_id("", "session id: 12345678-1234-1234-1234-123456789abc") == "12345678-1234-1234-1234-123456789abc"

def test_malformed_worker_result_is_not_replayed(tmp_path):
    sentinel = tmp_path / "count"
    code = "from pathlib import Path; p=Path(" + repr(str(sentinel)) + "); p.write_text(p.read_text()+'x' if p.exists() else 'x'); print('not JSON')"
    with pytest.raises(harness.HarnessStop):
        harness.run_agent_turn(PythonAdapter(), agent_label="worker", prompt=code,
            model=None, session_id=None, keep_session=False, cwd=tmp_path,
            role="worker", turn=1, timeout=5, run_dir=tmp_path, validator=harness.validate_worker)
    assert sentinel.read_text() == "x"
    assert not (tmp_path / "turn01-worker-attempt2.stdout.txt").exists()
