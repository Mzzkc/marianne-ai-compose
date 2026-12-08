#!/usr/bin/env python3
"""Environment command line for the Marianne-driven arms of the orchestration bench.

A worker sheet cannot hold a long-lived process: the supervisor reaps any helper
a sheet disowns. So the tau2 environment is rebuilt for every command and its
state is replayed from an append-only log in the task directory. The worker talks
to the customer and the tools only through this command; the benchmark's own
environment, user simulator and evaluator do the work, so the reward is the same
deterministic one arm (a) gets.

Runs under the benchmark's own Python 3.12 environment. Every command prints one
JSON object on stdout.

    open    --bench-dir D --task-id T --workdir W [--seed S --user-model M]
            builds the task, writes the policy and tool list and the scripted
            greeting. Calls no model, so a deterministic sheet can run it.
    start   --workdir W                 the customer's first message (one model call)
    tools   --workdir W                 policy and tool list again
    call    --workdir W --tool NAME --args JSON
            one agent tool call; returns the tool's output
    say     --workdir W --text TEXT     the agent's message to the customer;
            returns the customer's reply, or ended=true when the customer stops
    finish  --workdir W                 end the conversation (if still open),
            grade it, write result.json; returns the verdict fields
    history --workdir W                 the conversation so far, one line per message
    tickets --workdir W                 review mode: the held-back write calls
    decide  --workdir W --ticket N --verdict approve|reject [--note TEXT]
            review mode: a reviewer's decision; approve executes the held call

In review mode (open --review) a call to a state-changing tool is not executed:
it becomes a ticket, because the benchmark grades final state and a wrong write
cannot be undone by a later correction. Reads run at once.

State files in W: meta.json, transcript.jsonl (every message, in order),
calls.jsonl (tool calls, replayed to rebuild state), result.json (after finish).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import tau2_adapter as T  # noqa: E402

GREETING = T.SCRIPTED_GREETING


def _load_meta(w: Path) -> dict:
    return json.loads((w / "meta.json").read_text())


def _append(path: Path, obj: dict) -> None:
    with path.open("a") as f:
        f.write(json.dumps(obj) + "\n")


def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def _build(meta: dict):
    """Fresh orchestrator pieces for this task: environment, user simulator, task."""
    T.check_pin(Path(meta["bench_dir"]))
    T._tau2()
    from tau2.data_model.simulation import TextRunConfig
    from tau2.run import get_tasks
    from tau2.runner.build import build_text_orchestrator

    cfg = TextRunConfig(
        domain=T.DOMAIN, agent="llm_agent", user="user_simulator",
        llm_agent=meta["agent_model"], llm_args_agent={"temperature": T.TEMPERATURE},
        llm_user=meta["user_model"], llm_args_user={"temperature": T.TEMPERATURE},
        retrieval_config=T.RETRIEVER, num_trials=1, task_ids=[meta["task_id"]],
        seed=int(meta["seed"]), auto_review=False,
    )
    task = get_tasks(T.DOMAIN, task_ids=[meta["task_id"]])[0]
    orch = build_text_orchestrator(cfg, task, seed=int(meta["seed"]))
    return cfg, task, orch


def _msg_from_dict(d: dict):
    from tau2.data_model.message import AssistantMessage, ToolMessage, UserMessage
    cls = {"assistant": AssistantMessage, "user": UserMessage, "tool": ToolMessage}[d["role"]]
    return cls.model_validate(d)


def _replay(orch, calls: list[dict]) -> None:
    """Re-apply the state-changing tool calls to a fresh environment, in order."""
    from tau2.data_model.message import ToolCall
    env = orch.environment
    for c in calls:
        if not env._has_tool(c["tool"]) or not env._is_mutating_tool(c["tool"]):
            continue
        env.get_response(ToolCall(id=c["id"], name=c["tool"], arguments=c["args"],
                                  requestor=c["requestor"]))
    env.sync_tools()


def _tool_list(env) -> list[dict]:
    out = []
    for t in env.get_tools():
        s = t.openai_schema["function"]
        out.append({"name": s["name"], "description": s.get("description", ""),
                    "parameters": s.get("parameters", {})})
    return out


def _user_turn(orch, meta: dict, w: Path, incoming) -> dict:
    """Send `incoming` (an agent message) to the simulated customer. The customer may
    call its own tools first; those run against the same environment."""
    from tau2.data_model.message import MultiToolMessage
    from tau2.data_model.message import ToolCall as _TC  # noqa: F401
    from tau2.user.user_simulator import UserSimulator

    transcript = _read_lines(w / "transcript.jsonl")
    hist = [m for m in (_msg_from_dict(d) for d in transcript)
            if _valid_for_user(m)]
    # The incoming message is already in the transcript; the user state is rebuilt
    # from everything before it and the message is passed as the new input.
    state = orch.user.get_init_state(message_history=hist[:-1] if hist else [])
    msg = incoming
    while True:
        user_msg, state = orch.user.generate_next_message(msg, state)
        _append(w / "transcript.jsonl", user_msg.model_dump(mode="json"))
        if UserSimulator.is_stop(user_msg):
            return {"text": user_msg.content, "ended": True, "termination": "user_stop"}
        if not user_msg.is_tool_call():
            return {"text": user_msg.content, "ended": False}
        results = []
        for tc in user_msg.tool_calls:
            r = orch.environment.get_response(tc)
            _append(w / "calls.jsonl", {"id": tc.id, "tool": tc.name, "args": tc.arguments,
                                        "requestor": "user"})
            _append(w / "transcript.jsonl", r.model_dump(mode="json"))
            results.append(r)
        msg = results[0] if len(results) == 1 else MultiToolMessage(role="tool", tool_messages=results)
        if _count_errors(w) > int(meta["max_errors"]):
            return {"text": "", "ended": True, "termination": "too_many_errors"}


def _valid_for_user(m) -> bool:
    from tau2.user.user_simulator_base import is_valid_user_history_message
    return is_valid_user_history_message(m)


def _count_errors(w: Path) -> int:
    return sum(1 for d in _read_lines(w / "transcript.jsonl") if d["role"] == "tool" and d.get("error"))


def _ended(meta: dict, w: Path) -> str | None:
    if (w / "ended.json").exists():
        return json.loads((w / "ended.json").read_text())["termination"]
    return None


def _mark_ended(w: Path, termination: str) -> None:
    (w / "ended.json").write_text(json.dumps({"termination": termination}))


def _budget_check(meta: dict, w: Path) -> str | None:
    n = len(_read_lines(w / "transcript.jsonl"))
    if n >= int(meta["max_steps"]):
        return "max_steps"
    if _count_errors(w) > int(meta["max_errors"]):
        return "too_many_errors"
    return None


def cmd_open(a) -> dict:
    w = Path(a.workdir)
    w.mkdir(parents=True, exist_ok=True)
    if (w / "meta.json").exists():
        raise SystemExit("workdir already holds a task; refusing to reopen it")
    from tau2.config import DEFAULT_MAX_ERRORS  # noqa: F401  (import proves tau2 is the pinned one)
    meta = {"bench_dir": str(Path(a.bench_dir).resolve()), "task_id": a.task_id, "seed": a.seed,
            "agent_model": a.agent_model, "user_model": a.user_model,
            "max_steps": 200, "max_errors": 10, "review": bool(getattr(a, "review", False))}
    T.check_pin(Path(meta["bench_dir"]))
    t0 = time.monotonic()
    (w / "meta.json").write_text(json.dumps(meta))
    cfg, task, orch = _build(meta)
    from tau2.data_model.message import AssistantMessage
    greeting = AssistantMessage(role="assistant", content=GREETING, cost=0.0)
    _append(w / "transcript.jsonl", greeting.model_dump(mode="json"))
    (w / "policy.md").write_text(orch.environment.get_policy())
    tools = _tool_list(orch.environment)
    (w / "tools.json").write_text(json.dumps(tools, indent=1))
    meta["setup_seconds"] = time.monotonic() - t0
    (w / "meta.json").write_text(json.dumps(meta))
    return {"task_id": a.task_id, "policy_file": "policy.md", "tools_file": "tools.json",
            "tool_count": len(tools), "started": False}


def cmd_start(a) -> dict:
    w = Path(a.workdir)
    meta = _load_meta(w)
    lines = _read_lines(w / "transcript.jsonl")
    if len(lines) != 1:
        return {"error": "already started; run history to read the conversation"}
    cfg, task, orch = _build(meta)
    out = _user_turn(orch, meta, w, _msg_from_dict(lines[0]))
    if out["ended"]:
        _mark_ended(w, out["termination"])
    return {"customer": out["text"], "ended": out["ended"]}


def cmd_tools(a) -> dict:
    w = Path(a.workdir)
    return {"policy_file": "policy.md", "tools": json.loads((w / "tools.json").read_text())}


def cmd_call(a) -> dict:
    w = Path(a.workdir)
    meta = _load_meta(w)
    if _ended(meta, w):
        return {"error": f"conversation already ended ({_ended(meta, w)})"}
    t0 = time.monotonic()
    cfg, task, orch = _build(meta)
    calls = _read_lines(w / "calls.jsonl")
    _replay(orch, calls)
    replay_s = time.monotonic() - t0
    from tau2.data_model.message import AssistantMessage, ToolCall
    if meta.get("review") and orch.environment._has_tool(a.tool) and orch.environment._is_mutating_tool(a.tool):
        tk = _read_lines(w / "tickets.jsonl")
        ticket = {"ticket": len(tk) + 1, "tool": a.tool, "args": json.loads(a.args), "status": "PENDING_REVIEW"}
        _append(w / "tickets.jsonl", ticket)
        return {"held_for_review": ticket["ticket"], "status": "PENDING_REVIEW",
                "note": "state-changing call not executed; end your turn so the reviewer can decide"}
    n = len(calls) + 1
    tc = ToolCall(id=f"bx2_{n}", name=a.tool, arguments=json.loads(a.args), requestor="assistant")
    am = AssistantMessage(role="assistant", content=None, tool_calls=[tc])
    _append(w / "transcript.jsonl", am.model_dump(mode="json"))
    r = orch.environment.get_response(tc)
    _append(w / "calls.jsonl", {"id": tc.id, "tool": tc.name, "args": tc.arguments, "requestor": "assistant"})
    _append(w / "transcript.jsonl", r.model_dump(mode="json"))
    over = _budget_check(meta, w)
    if over:
        _mark_ended(w, over)
    _append(w / "timing.jsonl", {"op": "call", "tool": a.tool, "replay_s": round(replay_s, 3),
                                 "total_s": round(time.monotonic() - t0, 3)})
    return {"output": r.content, "error": bool(r.error), "ended": over is not None, "termination": over}


def cmd_history(a) -> dict:
    lines = []
    for d in _read_lines(Path(a.workdir) / "transcript.jsonl"):
        if d.get("tool_calls"):
            for tc in d["tool_calls"]:
                lines.append(f"{d['role']} CALL {tc['name']} {json.dumps(tc['arguments'])}")
        elif d["role"] == "tool":
            lines.append(f"tool RESULT {'ERROR ' if d.get('error') else ''}{(d.get('content') or '')[:600]}")
        else:
            lines.append(f"{d['role']}: {d.get('content')}")
    return {"messages": len(lines), "history": lines}


def _tickets(w: Path) -> list[dict]:
    """Latest state per ticket: decisions are appended, the last line for a number wins."""
    latest: dict[int, dict] = {}
    for d in _read_lines(w / "tickets.jsonl"):
        latest[d["ticket"]] = {**latest.get(d["ticket"], {}), **d}
    return [latest[k] for k in sorted(latest)]


def cmd_tickets(a) -> dict:
    return {"tickets": _tickets(Path(a.workdir))}


def cmd_decide(a) -> dict:
    w = Path(a.workdir)
    meta = _load_meta(w)
    tk = {t["ticket"]: t for t in _tickets(w)}
    if a.ticket not in tk:
        return {"error": f"no ticket {a.ticket}"}
    if tk[a.ticket]["status"] != "PENDING_REVIEW":
        return {"error": f"ticket {a.ticket} already decided: {tk[a.ticket]['status']}"}
    if a.verdict == "reject":
        _append(w / "tickets.jsonl", {"ticket": a.ticket, "status": "REJECTED", "note": a.note or ""})
        return {"ticket": a.ticket, "status": "REJECTED"}
    cfg, task, orch = _build(meta)
    calls = _read_lines(w / "calls.jsonl")
    _replay(orch, calls)
    from tau2.data_model.message import AssistantMessage, ToolCall
    t = tk[a.ticket]
    tc = ToolCall(id=f"bx2_{len(calls) + 1}", name=t["tool"], arguments=t["args"], requestor="assistant")
    _append(w / "transcript.jsonl", AssistantMessage(role="assistant", content=None, tool_calls=[tc]).model_dump(mode="json"))
    r = orch.environment.get_response(tc)
    _append(w / "calls.jsonl", {"id": tc.id, "tool": tc.name, "args": tc.arguments, "requestor": "assistant"})
    _append(w / "transcript.jsonl", r.model_dump(mode="json"))
    _append(w / "tickets.jsonl", {"ticket": a.ticket, "status": "APPROVED_EXECUTED", "note": a.note or ""})
    return {"ticket": a.ticket, "status": "APPROVED_EXECUTED", "output": r.content, "error": bool(r.error)}


def cmd_say(a) -> dict:
    w = Path(a.workdir)
    meta = _load_meta(w)
    if _ended(meta, w):
        return {"error": f"conversation already ended ({_ended(meta, w)})"}
    t0 = time.monotonic()
    cfg, task, orch = _build(meta)
    _replay(orch, _read_lines(w / "calls.jsonl"))
    from tau2.data_model.message import AssistantMessage
    am = AssistantMessage(role="assistant", content=a.text)
    _append(w / "transcript.jsonl", am.model_dump(mode="json"))
    over = _budget_check(meta, w)
    if over:
        _mark_ended(w, over)
        return {"customer": "", "ended": True, "termination": over}
    out = _user_turn(orch, meta, w, am)
    if out["ended"]:
        _mark_ended(w, out["termination"])
    _append(w / "timing.jsonl", {"op": "say", "total_s": round(time.monotonic() - t0, 3)})
    return {"customer": out["text"], "ended": out["ended"], "termination": out.get("termination")}


def cmd_finish(a) -> dict:
    w = Path(a.workdir)
    meta = _load_meta(w)
    termination = _ended(meta, w)
    if termination is None:
        termination = "agent_stop"
        _mark_ended(w, termination)
    cfg, task, orch = _build(meta)
    from tau2.data_model.simulation import SimulationRun, TerminationReason
    from tau2.evaluator.evaluator import EvaluationType, evaluate_simulation
    from tau2.runner.build import _build_env_kwargs
    msgs = [_msg_from_dict(d) for d in _read_lines(w / "transcript.jsonl")]
    if msgs and msgs[-1].role == "assistant" and msgs[-1].is_tool_call():
        msgs = msgs[:-1]  # a trailing tool call with no result is not part of a grade
    sim = SimulationRun(
        id="bx2-" + meta["task_id"], task_id=meta["task_id"], start_time="1970-01-01T00:00:00",
        end_time="1970-01-01T00:00:00", duration=0.0,
        termination_reason=TerminationReason(termination), messages=msgs, seed=int(meta["seed"]),
    )
    env_kwargs = _build_env_kwargs(cfg, task, language_context=orch.call_context.language) or None
    ri = evaluate_simulation(
        simulation=sim, task=task, evaluation_type=EvaluationType.ALL, solo_mode=False,
        domain=T.DOMAIN, env_kwargs=env_kwargs, communicate_scoring=orch.call_context.communicate_scoring,
    )
    users = T._usage_from_messages(
        msgs, lambda m: {"user": "user_sim"}.get(getattr(m, "role", None)))
    u = users.get("user_sim")
    reported = u is not None and u["calls"] > 0 and u["missing"] == 0
    timing = _read_lines(w / "timing.jsonl")
    res = {
        "task_id": meta["task_id"], "reward": ri.reward, "termination": termination,
        "verdict": None if ri.reward is None else ("solved" if ri.reward >= 1.0 else "failed"),
        "reward_basis": [str(b) for b in (ri.reward_basis or [])],
        "messages": len(msgs), "tool_calls": sum(1 for m in msgs if m.role == "assistant" and m.is_tool_call()),
        "user_sim": {"model": meta["user_model"], "calls": u["calls"] if u else None,
                     "input_tokens": u["input"] if reported else None,
                     "output_tokens": u["output"] if reported else None},
        "median_call_replay_s": _median([t["replay_s"] for t in timing if t["op"] == "call"]),
    }
    (w / "result.json").write_text(json.dumps(res, indent=1))
    return res


def _median(xs):
    xs = sorted(xs)
    return None if not xs else xs[len(xs) // 2]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("open")
    p.add_argument("--bench-dir", required=True)
    p.add_argument("--task-id", required=True)
    p.add_argument("--workdir", required=True)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--agent-model", default=T.DEFAULT_AGENT_MODEL)
    p.add_argument("--user-model", default=T.DEFAULT_USER_MODEL)
    p.add_argument("--review", action="store_true", help="hold state-changing calls for a reviewer")
    for n in ("tools", "start", "call", "say", "finish", "history", "tickets", "decide"):
        q = sub.add_parser(n)
        q.add_argument("--workdir", required=True)
        if n == "call":
            q.add_argument("--tool", required=True)
            q.add_argument("--args", default="{}")
        if n == "say":
            q.add_argument("--text", required=True)
        if n == "decide":
            q.add_argument("--ticket", type=int, required=True)
            q.add_argument("--verdict", choices=("approve", "reject"), required=True)
            q.add_argument("--note", default="")
    a = ap.parse_args(argv)
    out = {"open": cmd_open, "tools": cmd_tools, "start": cmd_start, "call": cmd_call, "say": cmd_say, "finish": cmd_finish,
           "history": cmd_history, "tickets": cmd_tickets, "decide": cmd_decide}[a.cmd](a)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
