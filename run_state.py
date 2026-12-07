"""Atomic checkpoint and conservative provider-reported budget accounting."""
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

BUDGET_KEYS=("max_calls","max_reported_tokens","max_reported_cost_usd")


def validate_budgets(loop):
    for key in ("max_calls","max_reported_tokens"):
        if key in loop and (type(loop[key]) is not int or loop[key]<=0):
            raise ValueError(f"loop.{key} must be a positive integer")
    if "max_reported_cost_usd" in loop:
        value=loop["max_reported_cost_usd"]
        if type(value) not in (int,float) or not math.isfinite(value) or value<=0:
            raise ValueError("loop.max_reported_cost_usd must be finite and positive")


def fingerprint(cfg,task,instructions):
    config=dict(cfg)
    config["loop"]={k:v for k,v in cfg["loop"].items() if k not in BUDGET_KEYS}
    encoded=json.dumps([config,task,instructions],sort_keys=True,ensure_ascii=False,default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def initial(identity):
    return {"version":1,"fingerprint":identity,"phase":"ready_orchestrator",
            "next_turn":1,"history":[],"orch_session":None,"worker_session":None,
            "pending":None,"usage":{"calls":0,"tokens":0,"cost_usd":0.0,
                                      "unknown_tokens":0,"unknown_cost":0}}


def save(path,state):
    fd,temp=tempfile.mkstemp(prefix=".checkpoint-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as handle:
            json.dump(state,handle,ensure_ascii=False,allow_nan=False)
            handle.flush();os.fsync(handle.fileno())
        os.replace(temp,path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load(path,identity):
    state=json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state,dict) or state.get("version")!=1 or state.get("fingerprint")!=identity:
        raise ValueError("Checkpoint does not match this task, configuration and instructions")
    if state.get("phase") not in {"ready_orchestrator","ready_worker","in_flight_orchestrator","in_flight_worker","finalized"}:
        raise ValueError("Unknown checkpoint phase")
    turn=state.get("next_turn")
    if type(turn) is not int or turn<1 or not isinstance(state.get("history"),list) or len(state["history"])!=turn-1:
        raise ValueError("Invalid checkpoint history")
    if state["phase"]=="ready_worker" and not isinstance(state.get("pending"),dict):
        raise ValueError("Missing pending worker contract")
    for key in ("orch_session","worker_session"):
        if state.get(key) is not None and not isinstance(state[key],str):
            raise ValueError("Invalid checkpoint session")
    usage=state.get("usage")
    if not isinstance(usage,dict):
        raise ValueError("Invalid checkpoint usage")
    for key in ("calls","tokens","unknown_tokens","unknown_cost"):
        if type(usage.get(key)) is not int or usage[key]<0:
            raise ValueError("Invalid checkpoint usage")
    value=usage.get("cost_usd")
    if type(value) not in (int,float) or not math.isfinite(value) or value<0:
        raise ValueError("Invalid checkpoint cost")
    return state


def record_usage(state,reported):
    usage=state["usage"]
    usage["calls"]+=1
    tokens=reported.get("tokens")
    cost=reported.get("cost_usd")
    if type(tokens) is int and tokens>=0:
        usage["tokens"]+=tokens
    else:
        usage["unknown_tokens"]+=1
    if type(cost) in (int,float) and math.isfinite(cost) and cost>=0:
        usage["cost_usd"]+=cost
    else:
        usage["unknown_cost"]+=1


def budget_block(loop,usage):
    if "max_calls" in loop and usage["calls"]>=loop["max_calls"]:
        return "Configured CLI call budget reached"
    for limit,metric,unknown in (("max_reported_tokens","tokens","unknown_tokens"),
                                 ("max_reported_cost_usd","cost_usd","unknown_cost")):
        if limit not in loop:
            continue
        if usage[unknown]:
            return f"Cannot enforce {limit}: at least one previous CLI call did not report this metric"
        if usage[metric]>=loop[limit]:
            return f"Configured {limit} reached"
    return None
