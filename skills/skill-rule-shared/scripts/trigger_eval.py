#!/usr/bin/env python3
"""Measure how often a skill actually loads for a set of queries.

Execute this script; do not read it as reference. A skill that never loads
delivers nothing, and the description is the only thing that decides. This
measures that decision instead of assuming it.

Each query runs `claude -p` in a scratch directory and watches the event
stream for the skill being invoked. Queries marked should_trigger:false are
near-misses: they measure the opposite failure, a description that steals
work from other skills.

What counts as a trigger: a Skill tool call whose `skill` field equals the
name under test exactly, or a tool call whose input names the path
`<skill>/SKILL.md` as a whole path segment. A query that merely mentions the
skill's name in its arguments does not count.

What the model saw: Claude Code gives the skill listing a character budget.
Past the budget it keeps every name and removes descriptions, the least-used
skills first, so a new skill is often listed by name only. A run like that
measures the name, not the description. The script reads the listing that
each session received from the session's transcript, and reports for every
run whether the description of the skill under test was in it. Before the
suite it runs one short preflight session for the same check, and stops if
the description is absent. `--listing-budget-fraction` raises the budget for
the sessions of this suite only; `--allow-name-only` runs the suite anyway.

Every result carries the Claude Code version and the model the session
resolved to (both from the `init` event), the plugins that were loaded, the
cost of each run, and the usage count of the skill before and after the
suite: the confounds evaluating.md says to record.

Eval set format (JSON list). `files` is optional: each path is copied into
the scratch directory of the run under its own name, so a query can name it
by a relative path.

  [{"query": "the prompt a user would type", "should_trigger": true,
    "files": ["fixtures/sales.csv"]}, ...]

Usage:

  python3 trigger_eval.py --skill <name> --eval-set queries.json
  python3 trigger_eval.py --skill <name> --eval-set queries.json --model haiku
  python3 trigger_eval.py --skill <name> --eval-set queries.json \
      --listing-budget-fraction 0.03
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import mean

# Non-determinism means one run per query measures noise. Three runs is the
# smallest number that distinguishes "always", "sometimes", and "never".
DEFAULT_RUNS = 3

# A query passes when it triggers more often than not. Anything nearer the
# middle is a coin flip and should be reported as one, not rounded away.
DEFAULT_THRESHOLD = 0.5

# Trigger decisions happen in the first seconds. This ceiling stops a run
# that went on to do the whole task from costing minutes.
DEFAULT_TIMEOUT_S = 180

# Each run pays for a full system prompt, so cost is dominated by run count.
# This ceiling is per run and stops a runaway agent, not normal work. With a
# large skill listing the first turn alone can pass it; such a run still
# counts when the model acted before the ceiling (see classify_run).
DEFAULT_BUDGET_USD = 0.50

# The budget is not only a stop. Measured on Claude Haiku 5.5 with Claude Code
# 2.1.346: a budget of $0.016 or $0.04 gave 7 triggers in 18 runs each, and a
# budget of $0.10 or $0.50 gave 17 in 18 each, for the same queries in
# alternating rounds; no run at $0.016 or $0.04 reached its budget. Sonnet 5.5
# showed no difference between $0.50 and $3.00 (12 of 12 each). Below this
# value the script warns that the rates can be too low.
LOW_BUDGET_USD = 0.10

# dontAsk denies every call that would open a permission prompt, so the agent
# cannot edit anything, while the Skill tool itself still runs. Plan mode
# would also protect the filesystem but changes how the model opens a task,
# which is the behavior being measured.
PERMISSION_MODE = "dontAsk"

# The listing cuts each entry at this many characters unless the setting
# skillListingMaxDescChars says otherwise.
LISTING_ENTRY_CAP = 1536

# The preflight asks for one word, so that it costs one turn and no tool call.
PREFLIGHT_PROMPT = "Reply with the one word: ok"


def iter_events(stream: str):
    for line in stream.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def skill_md_pattern(skill: str) -> re.Pattern:
    """Match `<skill>/SKILL.md` as a whole path segment, not a substring.

    `foo/SKILL.md` must not match `barfoo/SKILL.md`; the character before
    the name has to be a path separator, whitespace, a quote, or the start of
    the string, and the path has to end at SKILL.md.
    """
    return re.compile(
        rf"(?:^|[/\s\"'`=]){re.escape(skill)}/SKILL\.md(?:$|[\s\"'`|;)])")


def detect_trigger(events, skill: str) -> bool:
    """Return True if the event stream shows the skill being loaded.

    Two paths count: the Skill tool invoked with exactly this skill name, and
    a tool call whose input names this skill's SKILL.md path. Both mean the
    skill's body reached the context.
    """
    path_re = skill_md_pattern(skill)
    for event in events:
        if event.get("type") != "assistant":
            continue
        for block in event.get("message", {}).get("content", []):
            if block.get("type") != "tool_use":
                continue
            name = block.get("name", "")
            payload = block.get("input", {}) or {}
            if name == "Skill":
                requested = str(payload.get("skill", "")).strip()
                # Plugin skills are invoked as "plugin:name"; a personal skill
                # under test must match its bare name exactly.
                if requested == skill or requested.endswith(f":{skill}"):
                    return True
                continue
            for value in payload.values():
                if isinstance(value, str) and path_re.search(value):
                    return True
    return False


def model_acted(events) -> bool:
    """True when the model made at least one decision: a tool call or a reply."""
    for event in events:
        if event.get("type") != "assistant":
            continue
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use":
                return True
            if block.get("type") == "text" and str(block.get("text", "")).strip():
                return True
    return False


def parse_run(stream: str, skill: str) -> dict:
    """Extract the trigger verdict and the run's provenance and cost."""
    events = list(iter_events(stream))
    info = {"triggered": detect_trigger(events, skill), "cost_usd": None,
            "claude_code_version": None, "model": None, "plugins": None,
            "skill_listed": None, "is_error": None, "result_subtype": None,
            "session_id": None, "acted": model_acted(events)}
    for event in events:
        if event.get("type") == "system" and event.get("subtype") == "init":
            info["claude_code_version"] = event.get("claude_code_version")
            info["model"] = event.get("model")
            info["session_id"] = event.get("session_id")
            info["plugins"] = [p.get("source") or p.get("name")
                               for p in event.get("plugins") or []]
            listed = event.get("skills")
            if isinstance(listed, list):
                info["skill_listed"] = skill in listed
        elif event.get("type") == "result":
            info["cost_usd"] = event.get("total_cost_usd")
            info["is_error"] = event.get("is_error")
            info["result_subtype"] = event.get("subtype")
    return info


def other_skills_invoked(stream: str) -> list[str]:
    """Every Skill tool target the run invoked, for collision reporting."""
    names = []
    for event in iter_events(stream):
        if event.get("type") != "assistant":
            continue
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == "Skill":
                names.append(str((block.get("input") or {}).get("skill", "")))
    return names


# ---- what the model saw: the skill listing of a session ------------------

def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def read_listing(session_id: str | None) -> dict | None:
    """Return the skill listing a session received, from its transcript.

    The event stream on stdout does not carry the listing. The transcript
    file of the session does, as an attachment of type `skill_listing` with
    the text in `content`. This is the exact text, not a model's account of
    it. Returns None when the transcript or the attachment is not found.
    """
    if not session_id:
        return None
    for path in (config_dir() / "projects").glob(f"*/{session_id}.jsonl"):
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if '"skill_listing"' not in line:
                        continue
                    try:
                        attachment = json.loads(line).get("attachment") or {}
                    except json.JSONDecodeError:
                        continue
                    if attachment.get("type") == "skill_listing":
                        return attachment
        except OSError:
            continue
    return None


def listed_text(listing: dict | None, skill: str) -> str | None:
    """The description text the listing holds for the skill.

    "" means the name is listed with no description. None means the listing
    is unknown or does not hold the name.
    """
    if not listing:
        return None
    pattern = re.compile(
        rf"^- (?:[\w.-]+:)?{re.escape(skill)}(?:: (?P<text>.*))?$", re.M)
    match = pattern.search(str(listing.get("content", "")))
    if not match:
        return None
    return (match.group("text") or "").strip()


def find_skill_md(skill: str) -> Path | None:
    for root in (config_dir() / "skills", Path.cwd() / ".claude" / "skills"):
        candidate = root / skill / "SKILL.md"
        if candidate.is_file():
            return candidate
    return None


def frontmatter_field(text: str, key: str) -> str | None:
    """Read one string field of YAML frontmatter without a YAML library.

    Handles a value on the key's line (plain or quoted) and a block scalar
    (`>`, `>-`, `|`, `|-`) whose indented lines are joined with spaces. That
    covers how skill descriptions are written; it is not a YAML parser.
    """
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    if not match:
        return None
    lines = match.group(1).split("\n")
    for index, line in enumerate(lines):
        if not line.startswith(f"{key}:"):
            continue
        value = line[len(key) + 1:].strip()
        if value[:1] in (">", "|"):
            block = []
            for follow in lines[index + 1:]:
                if follow.strip() and not follow.startswith((" ", "\t")):
                    break
                block.append(follow.strip())
            return " ".join(part for part in block if part)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return None


def expected_description(skill: str) -> str | None:
    """The text the listing shows for the skill when nothing is cut."""
    path = find_skill_md(skill)
    if path is None:
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    parts = [frontmatter_field(text, "description"),
             frontmatter_field(text, "when_to_use")]
    joined = " ".join(part for part in parts if part)
    return joined[:LISTING_ENTRY_CAP] or None


def description_state(listing: dict | None, skill: str,
                      expected: str | None) -> str:
    """full, cut, none (name only), absent (name not listed), or unknown."""
    if not listing:
        return "unknown"
    text = listed_text(listing, skill)
    if text is None:
        return "absent"
    if not text:
        return "none"
    if expected is None:
        return "full"  # some text is listed; the source text is not at hand
    squeeze = re.compile(r"\s+")
    listed, wanted = squeeze.sub(" ", text), squeeze.sub(" ", expected)
    # Claude Code ends a cut description with an ellipsis; a few characters
    # of tolerance cover that and trailing punctuation.
    return "full" if len(listed) >= len(wanted) - 3 else "cut"


def listing_stats(listing: dict | None) -> dict | None:
    if not listing:
        return None
    content = str(listing.get("content", ""))
    entries = [line for line in content.split("\n") if line.startswith("- ")]
    with_text = sum(1 for line in entries if ": " in line[2:])
    return {"skills": len(entries), "with_description": with_text,
            "characters": len(content)}


def usage_count(skill: str) -> int | None:
    """How often Claude Code has recorded a use of the skill.

    Claude Code ranks descriptions by this record when the listing is over
    its budget. Every triggered run of a suite adds to it, so a suite can
    change what later sessions list. The file is not documented; a missing
    file or key gives None.
    """
    candidates = [Path.home() / ".claude.json"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        candidates.insert(0, Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text()).get("skillUsage")
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            return None
        entry = record.get(skill)
        return entry.get("usageCount", 0) if isinstance(entry, dict) else 0
    return None


# ---- one run ------------------------------------------------------------

def classify_run(info: dict, timed_out: bool) -> dict:
    """Decide whether a run is evidence, and of what.

    A run that reached a ceiling (the budget or the timeout) is still
    evidence when the model acted before it: the trigger decision comes
    first, and a model that went on to other work without the skill did not
    trigger. A run that ended before any action says nothing.
    """
    capped = info.get("result_subtype") == "error_max_budget_usd"
    info["ceiling"] = "timeout" if timed_out else ("budget" if capped else None)
    info["usable"], info["fail_reason"] = True, None
    if info["triggered"]:
        return info
    if info["ceiling"]:
        if not info["acted"]:
            info["usable"] = False
            info["fail_reason"] = f"{info['ceiling']} before any action"
        return info
    if info.get("is_error"):
        info["usable"], info["fail_reason"] = False, "API error"
    elif info.get("result_subtype") is None:
        info["usable"], info["fail_reason"] = False, "no result event"
    return info


def run_once(query: str, skill: str, model: str | None, timeout: int,
             budget: float, save_dir: Path | None = None,
             tag: str = "", effort: str | None = None,
             settings: str | None = None,
             files: list[Path] | None = None) -> dict:
    """Run one query and return the classified run."""
    cmd = [
        "claude", "-p", query,
        "--output-format", "stream-json",
        "--verbose",
        "--permission-mode", PERMISSION_MODE,
        "--max-budget-usd", str(budget),
    ]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if settings:
        cmd += ["--settings", settings]

    # A scratch cwd keeps project CLAUDE.md and project skills out of the
    # measurement, so the result describes the skill under test.
    with tempfile.TemporaryDirectory(prefix="trigger-eval-") as workdir:
        for source in files or []:
            target = Path(workdir) / source.name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
        timed_out = False
        try:
            done = subprocess.run(
                cmd, cwd=workdir, capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
            stream, stderr, code = done.stdout, done.stderr, done.returncode
        except subprocess.TimeoutExpired as expired:
            stream = expired.stdout or ""
            if isinstance(stream, bytes):
                stream = stream.decode("utf-8", errors="replace")
            stderr, code, timed_out = "", None, True
    if save_dir:
        (save_dir / f"{tag}.jsonl").write_text(stream)
    info = parse_run(stream, skill)
    info["skills_invoked"] = other_skills_invoked(stream)
    info["listing"] = read_listing(info["session_id"])
    if code not in (0, None) and not stream:
        info.update(usable=False, ceiling=None,
                    fail_reason=f"no output: {stderr.strip()[:160]}")
        return info
    return classify_run(info, timed_out)


def resolve_files(item: dict, base: Path) -> list[Path]:
    paths = []
    for entry in item.get("files") or []:
        path = Path(entry).expanduser()
        paths.append(path if path.is_absolute() else base / path)
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skill", required=True,
                        help="Skill directory name, as it appears in the path")
    parser.add_argument("--eval-set", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--effort", default=None,
                        help="Effort level passed to claude -p "
                             "(low, medium, high, xhigh, max)")
    parser.add_argument("--model", default=None,
                        help="Model alias or id; omit for the configured default")
    parser.add_argument("--workers", type=int, default=4,
                        help="Queries run concurrently; each is a full session")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_USD)
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--listing-budget-fraction", type=float, default=None,
                        help="Set skillListingBudgetFraction for the sessions "
                             "of this suite (for example 0.03), so that the "
                             "description under test is in the listing. The "
                             "user's settings file does not change")
    parser.add_argument("--allow-name-only", action="store_true",
                        help="Run the suite also when the preflight finds no "
                             "description of the skill in the listing")
    parser.add_argument("--no-preflight", action="store_true",
                        help="Skip the one-turn session that checks the "
                             "listing before the suite")
    parser.add_argument("--json", type=Path, default=None,
                        help="Write full results here as well as stdout")
    parser.add_argument("--save-transcripts", type=Path, default=None,
                        help="Directory to keep every run's event stream, "
                             "for reading which skills competed for a query")
    args = parser.parse_args()
    if args.save_transcripts:
        args.save_transcripts.mkdir(parents=True, exist_ok=True)

    if not args.eval_set.exists():
        print(f"Eval set not found: {args.eval_set}", file=sys.stderr)
        return 1
    eval_set = json.loads(args.eval_set.read_text())
    base = args.eval_set.resolve().parent
    for item in eval_set:
        if "query" not in item or "should_trigger" not in item:
            print("Every entry needs 'query' and 'should_trigger'", file=sys.stderr)
            return 1
        for path in resolve_files(item, base):
            if not path.exists():
                print(f"File of an eval entry not found: {path}", file=sys.stderr)
                return 1

    settings = None
    if args.listing_budget_fraction is not None:
        if not 0 < args.listing_budget_fraction <= 1:
            print("--listing-budget-fraction must be above 0 and at most 1",
                  file=sys.stderr)
            return 1
        settings = json.dumps(
            {"skillListingBudgetFraction": args.listing_budget_fraction})

    if args.budget < LOW_BUDGET_USD:
        print(f"WARNING: --budget {args.budget} is below ${LOW_BUDGET_USD:.2f}. "
              "A small budget lowered the measured trigger rate in tests of "
              "this script; the rates of this suite can be too low.",
              file=sys.stderr)

    expected = expected_description(args.skill)
    usage_before = usage_count(args.skill)

    # Preflight: one turn, to learn what the model will see before the suite
    # spends money on it.
    preflight = None
    if not args.no_preflight:
        probe = run_once(PREFLIGHT_PROMPT, args.skill, args.model, args.timeout,
                         args.budget, args.save_transcripts, "preflight",
                         args.effort, settings)
        state = description_state(probe["listing"], args.skill, expected)
        preflight = {"description": state, "cost_usd": probe["cost_usd"],
                     "listing": listing_stats(probe["listing"]),
                     "model": probe["model"],
                     "claude_code_version": probe["claude_code_version"]}
        stats = preflight["listing"]
        where = (f"{stats['with_description']} of {stats['skills']} skills have "
                 f"a description, {stats['characters']:,} characters"
                 if stats else "the listing of the session was not found")
        print(f"Preflight: description of '{args.skill}' in the listing: "
              f"{state} ({where}).", file=sys.stderr)
        if state in ("none", "absent") and not args.allow_name_only:
            reason = ("the listing holds the name of the skill and no "
                      "description" if state == "none"
                      else "the listing does not hold the skill at all")
            print(
                f"\nSTOPPED before the suite: {reason}.\n"
                "Claude Code removes descriptions when the listing is over "
                "its budget, the least-used skills first. A suite run now "
                "measures the name of the skill, not its description.\n"
                "Choose one:\n"
                "  --listing-budget-fraction 0.03   list more descriptions "
                "in the sessions of this suite (raise it until the preflight "
                "reports 'full'); the rates then hold for a session whose "
                "settings give the same budget\n"
                "  --allow-name-only                measure the skill as it "
                "is listed today")
            if args.json:
                args.json.write_text(json.dumps(
                    {"summary": {"skill": args.skill, "stopped": True,
                                 "preflight": preflight}, "results": []},
                    indent=2))
            return 2

    jobs = [(item, run, idx) for idx, item in enumerate(eval_set)
            for run in range(args.runs)]
    print(f"Running {len(jobs)} sessions "
          f"({len(eval_set)} queries x {args.runs} runs)...", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        all_runs = list(pool.map(
            lambda job: run_once(job[0]["query"], args.skill, args.model,
                                 args.timeout, args.budget,
                                 args.save_transcripts,
                                 f"q{job[2] + 1}-run{job[1] + 1}",
                                 args.effort, settings,
                                 resolve_files(job[0], base)),
            jobs,
        ))
    for run in all_runs:
        run["description"] = description_state(run.pop("listing"), args.skill,
                                               expected)

    by_query: dict[int, list[dict]] = {}
    for (_, _, idx), run in zip(jobs, all_runs):
        by_query.setdefault(idx, []).append(run)

    results = []
    for idx, item in enumerate(eval_set):
        runs = by_query[idx]
        usable = [r for r in runs if r["usable"]]
        rate = mean(r["triggered"] for r in usable) if usable else 0.0
        passed = bool(usable) and ((rate >= args.threshold)
                                   if item["should_trigger"]
                                   else (rate < args.threshold))
        costs = [r["cost_usd"] for r in runs if r["cost_usd"] is not None]
        competitors = sorted({s for r in usable
                              for s in r.get("skills_invoked", [])
                              if s and s != args.skill
                              and not s.endswith(f":{args.skill}")})
        results.append({
            "query": item["query"],
            "should_trigger": item["should_trigger"],
            "trigger_rate": rate,
            "runs": len(runs),
            "failed_runs": len(runs) - len(usable),
            "fail_reasons": sorted({r["fail_reason"] for r in runs
                                    if r["fail_reason"]}),
            "ceiling_runs": sum(1 for r in usable if r["ceiling"]),
            "description_states": sorted({r["description"] for r in runs}),
            "cost_usd_mean": mean(costs) if costs else None,
            "other_skills_invoked": competitors,
            "pass": passed,
        })

    usable_all = [r for r in all_runs if r["usable"]]
    versions = sorted({r["claude_code_version"] for r in all_runs
                       if r["claude_code_version"]})
    models = sorted({r["model"] for r in all_runs if r["model"]})
    plugins = sorted({p for r in all_runs for p in (r["plugins"] or [])})
    listed = [r["skill_listed"] for r in all_runs
              if r["skill_listed"] is not None]
    total_cost = sum(r["cost_usd"] for r in all_runs
                     if r["cost_usd"] is not None)
    if preflight and preflight["cost_usd"]:
        total_cost += preflight["cost_usd"]
    states: dict[str, int] = {}
    for run in usable_all:
        states[run["description"]] = states.get(run["description"], 0) + 1
    usage_after = usage_count(args.skill)

    wanted = [r for r in results if r["should_trigger"]]
    unwanted = [r for r in results if not r["should_trigger"]]
    summary = {
        "skill": args.skill,
        "model_requested": args.model or "default",
        "effort_requested": args.effort or "default",
        "model": models[0] if len(models) == 1 else models,
        "claude_code_version": versions[0] if len(versions) == 1 else versions,
        "plugins_loaded": plugins,
        "skill_listed_in_roster": (all(listed) if listed else None),
        "listing_budget_fraction": args.listing_budget_fraction,
        "preflight": preflight,
        "description_in_listing": states,
        "runs_per_query": args.runs,
        "usable_runs": len(usable_all),
        "failed_runs": len(all_runs) - len(usable_all),
        "ceiling_runs": sum(1 for r in usable_all if r["ceiling"]),
        "passed": sum(1 for r in results if r["pass"]),
        "total": len(results),
        "recall": mean([r["trigger_rate"] for r in wanted]) if wanted else None,
        "false_positive_rate":
            mean([r["trigger_rate"] for r in unwanted]) if unwanted else None,
        "usage_count_before": usage_before,
        "usage_count_after": usage_after,
        "total_cost_usd": round(total_cost, 4),
    }

    for r in results:
        mark = "PASS" if r["pass"] else "FAIL"
        want = "should" if r["should_trigger"] else "should NOT"
        note = ""
        if r["failed_runs"]:
            note += (f" ({r['failed_runs']} runs failed: "
                     f"{'; '.join(r['fail_reasons'])})")
        if r["ceiling_runs"]:
            note += f" ({r['ceiling_runs']} runs reached a ceiling after acting)"
        if r["other_skills_invoked"]:
            note += f" [also invoked: {', '.join(r['other_skills_invoked'])}]"
        print(f"[{mark}] rate={r['trigger_rate']:.2f} {want} trigger"
              f"{note}: {r['query'][:70]}")
    print(f"\n{summary['passed']}/{summary['total']} queries pass.")
    if summary["recall"] is not None:
        print(f"Trigger rate on should-trigger queries: {summary['recall']:.2f}")
    if summary["false_positive_rate"] is not None:
        print("Trigger rate on near-misses: "
              f"{summary['false_positive_rate']:.2f}")
    print(f"Claude Code {summary['claude_code_version']} | model "
          f"{summary['model']} | plugins {summary['plugins_loaded'] or 'none'}"
          f" | total cost ${summary['total_cost_usd']:.2f}")
    shown = ", ".join(f"{name} in {count}" for name, count in sorted(states.items()))
    print(f"Description of '{args.skill}' in the listing, by usable run: "
          f"{shown or 'no usable run'}"
          + (f" | listing budget fraction {args.listing_budget_fraction}"
             if args.listing_budget_fraction is not None else ""))

    warnings = []
    if summary["skill_listed_in_roster"] is False:
        warnings.append(f"'{args.skill}' was not in the session's skill roster; "
                        "the rates above measure nothing.")
    name_only = states.get("none", 0) + states.get("absent", 0)
    if name_only:
        warnings.append(
            f"in {name_only} of {len(usable_all)} usable runs the listing held "
            f"no description of '{args.skill}'. Those runs measured the name "
            "of the skill, not its description.")
    if states.get("cut"):
        warnings.append(
            f"in {states['cut']} usable runs the listing held a shortened "
            "description. The last part of the description was not measured.")
    if states.get("unknown"):
        warnings.append(
            f"in {states['unknown']} usable runs the listing could not be read "
            "from the transcript, so what the model saw is not known.")
    if len([s for s in states if s != "unknown"]) > 1:
        warnings.append(
            "the listing changed during the suite. The Skill calls of the "
            "suite raise the usage count that ranks descriptions; do not "
            "pool these runs into one rate.")
    if args.budget < LOW_BUDGET_USD:
        warnings.append(
            f"--budget {args.budget} is below ${LOW_BUDGET_USD:.2f}. A small "
            "budget lowered the measured trigger rate in tests of this "
            "script; these rates can be too low.")
    if summary["failed_runs"]:
        warnings.append(
            f"{summary['failed_runs']} runs gave no evidence and are not in "
            "the rates. For 'budget before any action', raise --budget.")
    if summary["ceiling_runs"]:
        warnings.append(
            f"{summary['ceiling_runs']} runs reached the budget or the timeout "
            "after the model acted. They count as the model's first decision; "
            "a later trigger in such a run is not seen. Raise --budget to "
            "watch further.")
    if (usage_before is not None and usage_after is not None
            and usage_after != usage_before):
        warnings.append(
            f"this suite raised the recorded usage of '{args.skill}' from "
            f"{usage_before} to {usage_after}. Claude Code ranks descriptions "
            "by that record, so later sessions can list this skill where they "
            "did not before.")
    for text in warnings:
        print(f"WARNING: {text}")

    if args.json:
        args.json.write_text(json.dumps(
            {"summary": summary, "warnings": warnings, "results": results},
            indent=2))
        print(f"Wrote {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
