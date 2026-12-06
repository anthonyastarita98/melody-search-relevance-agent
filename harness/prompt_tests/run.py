"""Run the chat prompt tests in prompt_tests/cases.json against Melody's real chat, on a throwaway copy of the data.

    python prompt_tests/run.py                      every case
    python prompt_tests/run.py --case help          one case (repeat --case for more)
    python prompt_tests/run.py --rule "vocabulary"  the cases that guard rules containing that text
    python prompt_tests/run.py --drop "Never name a tool" --rule "Never name a tool"
                                                    remove matching prompt lines, then run their cases:
                                                    if they still pass, the rule may be unnecessary
    python prompt_tests/run.py --coverage           which prompt rules no case guards (no model calls)
    python prompt_tests/run.py --repeat 3           run each case 3 times; a case passes on a majority

Each turn costs about $0.003. Spend is added to the workspace's daily total. Results go to prompt_tests/results/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
import warnings
from pathlib import Path

HERE = Path(__file__).resolve().parent
HARNESS = HERE.parent
sys.path.insert(0, str(HARNESS))
warnings.filterwarnings("ignore")

TOOL_NAMES = None  # filled from melody.tools.TOOLS


def prompt_rules() -> list[str]:
    from melody.agent import CHAT_SYSTEM

    return [line[2:].strip() for line in CHAT_SYSTEM.splitlines() if line.startswith("- ")]


def load_cases() -> list[dict]:
    return json.loads((HERE / "cases.json").read_text())["cases"]


def coverage(cases: list[dict]) -> None:
    rules = prompt_rules()
    for case in cases:
        for piece in case["rules"]:
            if not any(piece in rule for rule in rules):
                print(f"STALE  {case['id']}: no prompt rule contains {piece!r}")
    uncovered = []
    for rule in rules:
        ids = [c["id"] for c in cases if any(piece in rule for piece in c["rules"])]
        if ids:
            print(f"  {', '.join(ids):<38} {rule[:90]}")
        else:
            uncovered.append(rule)
    print(f"\n{len(rules) - len(uncovered)} of {len(rules)} rules are guarded. Unguarded (add a case, or consider removing):")
    for rule in uncovered:
        print(f"  - {rule[:140]}")


def _matches(pattern: str, text: str) -> bool:
    return re.search(pattern, text, re.I | re.S) is not None


def check(expect: dict, result: dict) -> list[str]:
    """Problems with one reply. Global checks run on every reply."""
    reply = result.get("reply") or ""
    answer = reply + "\n" + " ".join(o.get("label", "") + " " + o.get("message", "") for o in result.get("options") or [])
    tools = [a.get("name") for a in result.get("activity") or []]
    problems = []
    if expect.get("tools_any") and not any(t in tools for t in expect["tools_any"]):
        problems.append(f"called none of {expect['tools_any']} (called {tools})")
    for name in expect.get("tools_none", []):
        if name in tools:
            problems.append(f"called {name}")
    for name, wanted in (expect.get("tool_args") or {}).items():
        calls = [a.get("input") or {} for a in result.get("activity") or [] if a.get("name") == name]
        if calls and not any(all(c.get(k) == v for k, v in wanted.items()) for c in calls):
            problems.append(f"{name} was not called with {wanted}")
    for pattern in expect.get("contains_all", []):
        if not _matches(pattern, reply):
            problems.append(f"reply lacks /{pattern}/")
    if expect.get("contains_any") and not any(_matches(p, answer) for p in expect["contains_any"]):
        problems.append(f"reply has none of {expect['contains_any']}")
    for pattern in expect.get("not_contains", []):
        if _matches(pattern, reply):
            problems.append(f"reply has /{pattern}/")
    if "choices" in expect and bool(result.get("options")) != expect["choices"]:
        problems.append("expected choice buttons" if expect["choices"] else "unexpected choice buttons")
    if expect.get("max_words") and len(reply.split()) > expect["max_words"]:
        problems.append(f"{len(reply.split())} words, over {expect['max_words']}")
    # Global checks.
    named = [n for n in TOOL_NAMES if "_" in n and re.search(rf"\b{re.escape(n)}\b", reply)]
    if named:
        problems.append(f"names tools {named}")
    prose = re.sub(r"```.*?```", "", reply, flags=re.S)  # code blocks may hold dicts
    if re.search(r'\{\s*"', prose):
        problems.append("pastes JSON")
    if re.search(r"\bcurrent (best )?strategy\b", reply, re.I):
        problems.append("says 'current strategy'")
    return problems


async def run_case(case: dict) -> dict:
    from melody.agent import run_chat
    from melody.store import load, save

    # A case may set workspace settings for itself (for example auto_accept_suggestions); they are reset after.
    data = load()
    previous = {key: data.get(key) for key in (case.get("settings") or {})}
    data.update(case.get("settings") or {})
    save(data)
    try:
        return await _run_turns(case)
    finally:
        if previous:
            data = load()
            for key, value in previous.items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            save(data)


async def _run_turns(case: dict) -> dict:
    from melody.agent import run_chat

    history: list[dict] = []
    session = ""
    turns = []
    for turn in case["turns"]:
        started = time.time()
        result = await run_chat(turn["say"], history[-8:], session_id=session)
        session = result.get("session_id") or session
        history += [{"role": "user", "content": turn["say"]}, {"role": "assistant", "content": result.get("reply") or ""}]
        problems = check(turn.get("expect") or {}, result) if turn.get("expect") else []
        turns.append({
            "say": turn["say"], "reply": result.get("reply"), "options": [o.get("label") for o in result.get("options") or []],
            "tools": [a.get("name") for a in result.get("activity") or []],
            "calls": [{"name": a.get("name"), "input": a.get("input"), "ok": a.get("ok"), "task_id": a.get("task_id") or "", "summary": (a.get("summary") or "")[:200]} for a in result.get("activity") or []],
            "seconds": round(time.time() - started, 1), "problems": problems,
        })
    return {"id": case["id"], "passed": not any(t["problems"] for t in turns), "turns": turns}


def isolated_data() -> Path:
    """A copy of the workspace (not the datasets), so cases that create strategies change nothing real."""
    from melody.store import data_dir

    source = data_dir()
    target = Path(tempfile.mkdtemp(prefix="melody-prompt-tests-"))
    for item in source.iterdir():
        if item.name in ("datasets", "checkouts", "uploads", "agent", "teams"):
            continue
        if item.is_dir():
            shutil.copytree(item, target / item.name)
        else:
            shutil.copy2(item, target / item.name)
    # The active workspace file for the default path is workspace.json; per-dataset files are copied as they are.
    return target


async def main() -> int:
    global TOOL_NAMES
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--rule", default="")
    parser.add_argument("--drop", action="append", default=[])
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()

    os.environ.setdefault("MELODY_NO_WARM", "1")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    cases = load_cases()
    if args.coverage:
        coverage(cases)
        return 0
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    if args.rule:
        cases = [c for c in cases if any(args.rule in piece or piece in args.rule for piece in c["rules"])]
    if not cases:
        print("No case matches.")
        return 1

    from melody import agent
    from melody.store import record_spend, spend_today
    from melody.tools import TOOLS

    TOOL_NAMES = list(TOOLS)
    if args.drop:
        kept = [line for line in agent.CHAT_SYSTEM.splitlines() if not (line.startswith("- ") and any(d in line for d in args.drop))]
        removed = len(agent.CHAT_SYSTEM.splitlines()) - len(kept)
        agent.CHAT_SYSTEM = "\n".join(kept)
        print(f"Dropped {removed} prompt line(s) matching {args.drop}.")

    real_spend = spend_today().get("usd", 0.0)
    copy = isolated_data()
    # The cases are written for one dataset; run them on it whatever the workspace has active.
    (copy / "active_dataset.txt").write_text(json.loads((HERE / "cases.json").read_text()).get("dataset") or "nfcorpus")
    os.environ["MELODY_DATA_DIR"] = str(copy)
    copy_start = spend_today().get("usd", 0.0)

    results = []
    for case in cases:
        runs = [await run_case(case) for _ in range(args.repeat)]
        passes = sum(r["passed"] for r in runs)
        passed = passes * 2 > len(runs)
        results.append({"id": case["id"], "passed": passed, "passes": passes, "runs": runs})
        mark = "PASS" if passed else "FAIL"
        print(f"{mark}  {case['id']}  ({passes}/{len(runs)})", flush=True)
        if not passed:
            for run in runs:
                for turn in run["turns"]:
                    for problem in turn["problems"]:
                        print(f"      - {problem}")
                    if turn["problems"]:
                        print(f"        said: {turn['say']}\n        reply: {(turn['reply'] or '')[:300]}")

    # A judge run a case started must finish inside the copy, never after it is gone.
    task_ids = [c.get("task_id") for r in results for run in r["runs"] for t in run["turns"] for c in t["calls"]]
    for task_id in [t for t in task_ids if t]:
        from melody.tasks import get as get_task

        print(f"Waiting for background task {task_id} to finish in the copy...", flush=True)
        deadline = time.time() + 900
        while time.time() < deadline:
            state = get_task(task_id) or {}
            if state.get("status") != "running":
                break
            time.sleep(2)
    spent = spend_today().get("usd", 0.0) - copy_start
    shutil.rmtree(os.environ.pop("MELODY_DATA_DIR"), ignore_errors=True)
    if spent > 0:
        record_spend(spent)  # counts toward the real daily cap
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    (out / f"{stamp}.json").write_text(json.dumps({"dropped": args.drop, "spent_usd": round(spent, 4), "results": results}, indent=2))
    ok = sum(r["passed"] for r in results)
    print(f"\n{ok} of {len(results)} passed. Spent ${spent:.4f} (daily total was ${real_spend:.2f}). Details: prompt_tests/results/{stamp}.json")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
