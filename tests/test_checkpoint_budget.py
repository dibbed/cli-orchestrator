import json
import pytest
import harness

def test_call_budget_stops_before_extra_cli_dispatch(tmp_path):
    cfg=harness.load_config(harness.BASE_DIR/"config.mock.yaml")
    cfg["loop"]["max_calls"]=1
    with pytest.raises(harness.HarnessStop) as caught:
        harness.run(cfg,"synthetic budget test",tmp_path)
    assert caught.value.log_event=="BUDGET_LIMIT"
    assert (tmp_path/"turn01-orchestrator-attempt1.stdout.txt").is_file()
    assert not (tmp_path/"turn01-worker-attempt1.stdout.txt").exists()
    state=json.loads((tmp_path/"checkpoint.json").read_text())
    assert state["phase"]=="ready_worker"
    assert state["usage"]["calls"]==1
    cfg["loop"]["max_calls"]=5
    assert harness.run(cfg,"synthetic budget test",tmp_path,resume=True)==0
    assert state["usage"]["calls"]==1
    final=json.loads((tmp_path/"checkpoint.json").read_text())
    assert final["phase"]=="finalized"
    assert final["usage"]["calls"]==5

def test_resume_refuses_uncertain_dispatch(tmp_path,monkeypatch):
    cfg=harness.load_config(harness.BASE_DIR/"config.mock.yaml")
    real=harness.run_agent_turn
    def crash(*args,**kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(harness,"run_agent_turn",crash)
    with pytest.raises(KeyboardInterrupt):
        harness.run(cfg,"synthetic crash",tmp_path)
    monkeypatch.setattr(harness,"run_agent_turn",real)
    with pytest.raises(harness.HarnessStop) as caught:
        harness.run(cfg,"synthetic crash",tmp_path,resume=True)
    assert caught.value.log_event=="UNCERTAIN_RESUME"
    assert not (tmp_path/"turn01-orchestrator-attempt1.stdout.txt").exists()

def test_resume_rejects_different_task(tmp_path):
    cfg=harness.load_config(harness.BASE_DIR/"config.mock.yaml")
    cfg["loop"]["max_calls"]=1
    with pytest.raises(harness.HarnessStop):
        harness.run(cfg,"first task",tmp_path)
    with pytest.raises((ValueError,harness.HarnessStop)):
        harness.run(cfg,"different task",tmp_path,resume=True)
