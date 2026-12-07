"""Run one TraceCart QA batch against a local or online target."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import urlopen

from tracecart_common.agent_registry import AGENTS
from tracecart_common.browser_extension import EXTENSION_DIST
from tracecart_common.output_paths import BATCH_OUTPUT_ROOT

ROOT = Path(__file__).resolve().parent

# The two runners use different argument spellings for the recovery cases.
SCRIPT_SCENARIOS = ("compare", "purchase", "coupon", "recovery-network", "recovery-stock")
AGENT_SCENARIOS = ("compare", "purchase", "coupon", "recovery_network", "recovery_stock")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_cases(scripts: int, agents: int, script_subtype: str,
                agent_subtype: str = "ai.visual_gui") -> list[dict[str, Any]]:
    """Deterministically spread tasks over five scenarios."""
    if agent_subtype not in AGENTS:
        raise ValueError("Unknown Agent subtype")
    cases: list[dict[str, Any]] = []

    counts = [scripts // len(SCRIPT_SCENARIOS)] * len(SCRIPT_SCENARIOS)
    for index in range(scripts % len(SCRIPT_SCENARIOS)):
        counts[index] += 1
    for scenario, count in zip(SCRIPT_SCENARIOS, counts):
        for replicate in range(count):
            cases.append({
                "case_id": f"script-{scenario}-{replicate:04d}",
                "kind": "script",
                "scenario": scenario,
                "subtype": script_subtype,
                "replicate": replicate,
            })

    counts = [agents // len(AGENT_SCENARIOS)] * len(AGENT_SCENARIOS)
    for index in range(agents % len(AGENT_SCENARIOS)):
        counts[index] += 1
    for scenario, count in zip(AGENT_SCENARIOS, counts):
        for replicate in range(count):
            cases.append({
                "case_id": (f"agent-{scenario}-{replicate:04d}" if agent_subtype == "ai.visual_gui"
                            else f"agent-{agent_subtype.removeprefix('ai.')}-{scenario}-{replicate:04d}"),
                "kind": "agent",
                "scenario": scenario,
                "subtype": agent_subtype,
                "replicate": replicate,
            })
    return cases


def completed_case_ids(events_path: Path) -> set[str]:
    if not events_path.exists():
        return set()
    completed: set[str] = set()
    with events_path.open("r", encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("event") == "finished" and event.get("return_code") == 0 and not event.get("retryable"):
                completed.add(str(event["case_id"]))
    return completed


def failed_case_ids(batch_dir: Path) -> set[str]:
    """Return cases whose latest attempt failed."""
    events_path = batch_dir / "events.jsonl"
    if not events_path.exists():
        return set()
    failed: set[str] = set()
    with events_path.open("r", encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("event") == "finished":
                case_id = str(event["case_id"])
                if event.get("return_code") == 0 and not event.get("retryable"):
                    failed.discard(case_id)
                else:
                    failed.add(case_id)
    return failed


class StartLimiter:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.lock = asyncio.Lock()
        self.last_started = 0.0

    async def wait(self) -> None:
        async with self.lock:
            loop = asyncio.get_running_loop()
            delay = self.seconds - (loop.time() - self.last_started)
            if delay > 0:
                await asyncio.sleep(delay)
            self.last_started = loop.time()


def script_command(case: dict[str, Any], batch_id: str, output: Path) -> list[str]:
    return [
        sys.executable, "-m", "script_playwright.run", case["scenario"],
        "--subtype", case["subtype"],
        "--batch", batch_id,
        "--output", str(output),
    ]


def agent_environment(base: dict[str, str], case: dict[str, Any], batch_id: str,
                      agent_max_steps: int, agent_timeout: int) -> dict[str, str]:
    env = base.copy()
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "TRACECART_V2_SCENARIO": case["scenario"],
        "TRACECART_V2_PURPOSE": "qa",
        "TRACECART_V2_BATCH_ID": batch_id,
        "TRACECART_BROWSER_CHANNEL": env.get("TRACECART_BROWSER_CHANNEL", "chromium"),
        "AGENT_MAX_STEPS": str(agent_max_steps),
        "AGENT_TIMEOUT_SECONDS": str(agent_timeout),
    })
    return env


def select_cases(args: argparse.Namespace) -> list[dict[str, Any]]:
    cases = build_cases(args.scripts, 0, args.script_subtype)
    for subtype in args.agent_subtype:
        cases.extend(build_cases(0, args.agents, args.script_subtype, subtype))
    if args.retry_failed is not None:
        wanted = set(failed_case_ids(args.retry_failed))
        cases = [case for case in cases if case["case_id"] in wanted]
        if not cases:
            raise RuntimeError(f"no failed cases found in {args.retry_failed}")
    if args.case_id:
        wanted = set(args.case_id)
        cases = [case for case in cases if case["case_id"] in wanted]
    if args.limit is not None:
        cases = cases[: args.limit]
    if not cases:
        raise RuntimeError("no cases selected")
    return cases


def check_target(args: argparse.Namespace, cases: list[dict[str, Any]]) -> tuple[int, dict[str, str]]:
    environment = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
                       TRACECART_BASE_URL=args.origin, TRACECART_CONTROL_ORIGIN=args.control_origin,
                       TRACECART_BROWSER_CHANNEL="chromium", TRACECART_V2_PURPOSE="qa")
    if args.local:
        data = Path(os.environ.get("TRACECART_LOCAL_DATA_DIR", ROOT.parent / "local-test-data")).resolve()
        credentials = json.loads((data / "local-credentials.json").read_text(encoding="utf-8"))
        environment.update(TRACECART_EXTENSION_DIST=str(data / "extension"),
                           TRACECART_SCRIPT_API_KEY=credentials["scriptKey"],
                           TRACECART_AGENT_API_KEY=credentials["agentKey"])
    versions = []
    for origin in (args.origin, args.control_origin):
        with urlopen(origin + "/api/health", timeout=10) as response:
            health = json.load(response)
        version = health.get("dataVersion")
        if health.get("status") != "ok" or type(version) is not int or version < 1:
            raise RuntimeError(f"invalid health response from {origin}")
        revision = health.get("collectionRevision")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise RuntimeError(f"invalid collection revision from {origin}")
        versions.append((version, revision))
    if versions[0] != versions[1]:
        raise RuntimeError("storefront and control collection versions differ")
    version, revision = versions[0]

    extension = Path(environment.get("TRACECART_EXTENSION_DIST", str(EXTENSION_DIST))).resolve()
    config = (extension / "config.js").read_text(encoding="utf-8")
    origin_match = re.search(r'COLLECTOR_ORIGIN\s*=\s*("[^"]+")', config)
    runtime_version = re.search(r'\bTRACECART_RUNTIME_DATA_VERSION\s*=\s*true\b', config)
    static_version = re.search(r'const DATA_VERSION\s*=\s*(\d+)', config)
    compatible = (runtime_version is not None if revision is not None else
                  runtime_version is None and static_version is not None and int(static_version[1]) == version)
    if (not (extension / "manifest.json").is_file() or not origin_match or
            json.loads(origin_match[1]) != args.origin or not compatible):
        raise RuntimeError("use a browser extension built for the target origin and collection version mode")
    environment.pop("TRACECART_EXPECTED_COLLECTION_REVISION", None)
    if revision is not None:
        environment["TRACECART_EXPECTED_COLLECTION_REVISION"] = str(revision)
    environment["TRACECART_EXTENSION_DIST"] = str(extension)
    for kind in {case["kind"] for case in cases}:
        key = f"TRACECART_{kind.upper()}_API_KEY"
        if not environment.get(key, "").strip():
            raise RuntimeError(f"set {key} before starting the batch")
    return version, environment


async def main_async(args: argparse.Namespace) -> int:
    cases = select_cases(args)
    if args.plan:
        print(json.dumps(cases, ensure_ascii=False, indent=2))
        return 0
    data_version, environment = check_target(args, cases)
    batch_id = args.batch_id or f"collect-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    batch_dir = args.output_root / batch_id
    events_path = batch_dir / "events.jsonl"
    plan = {"origin": args.origin, "control_origin": args.control_origin,
            "data_version": data_version, "cases": cases}
    revision = environment.get("TRACECART_EXPECTED_COLLECTION_REVISION")
    if revision is not None:
        plan["collection_revision"] = int(revision)
    manifest_path = batch_dir / "manifest.json"
    if args.resume:
        recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
        if recorded.get("plan") != plan:
            raise RuntimeError("resume requires the original target, collection version activation and cases")
    else:
        batch_dir.mkdir(parents=True)
        manifest_path.write_text(json.dumps({"batch_id": batch_id, "created_at": now(), "plan": plan},
                                            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    done = completed_case_ids(events_path) if args.resume else set()
    pending = [case for case in cases if case["case_id"] not in done]

    manifest = {
        "batch_id": batch_id,
        "created_at": now(),
        "scripts": args.scripts,
        "agents": args.agents,
        "script_subtype": args.script_subtype,
        "agent_subtypes": args.agent_subtype,
        "data_version": data_version,
        "selected_case_ids": [case["case_id"] for case in cases],
        "skipped_completed": len(done.intersection({case["case_id"] for case in cases})),
    }
    write_lock = asyncio.Lock()
    limiter = StartLimiter(args.start_interval)

    async def record(event: dict[str, Any]) -> None:
        async with write_lock:
            with events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")

    async def run_attempt(case: dict[str, Any], attempt: int) -> int:
        await limiter.wait()
        await record({"event": "started", "at": now(), "case_id": case["case_id"],
                      "kind": case["kind"], "scenario": case["scenario"],
                      "subtype": case["subtype"], "attempt": attempt})
        stem = f"{case['case_id']}-attempt-{attempt}-{uuid.uuid4().hex[:8]}"
        output = batch_dir / f"{stem}.json"
        log = batch_dir / f"{stem}.log"
        if case["kind"] == "script":
            command = script_command(case, batch_id, output)
            module_desc = "script_playwright.run " + case["scenario"]
            env = environment
        else:
            module = AGENTS[case["subtype"]].package + ".run"
            command = [sys.executable, "-m", module]
            module_desc = module + " " + case["scenario"]
            env = agent_environment(environment, case, batch_id,
                                    args.agent_max_steps, args.agent_timeout)
        process = await asyncio.create_subprocess_exec(
            *command, cwd=ROOT, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=args.process_timeout)
        except TimeoutError:
            timed_out = True
            process.kill()
            stdout, stderr = await process.communicate()
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        log.write_text(f"STDOUT\n{out_text}\n\nSTDERR\n{err_text}\n", encoding="utf-8")
        # A runner that produced a verifier verdict is durable; a missing run
        # directory (agent) or empty stdout means the process died early and
        # should be retried.
        retryable = timed_out or not out_text.strip()
        if case["kind"] == "agent":
            run_directory = out_text.splitlines()[-1] if out_text else ""
            if run_directory and Path(run_directory).is_dir():
                summary_path = Path(run_directory) / "summary.json"
                if summary_path.exists():
                    summary = json.loads(summary_path.read_text(encoding="utf-8"))
                    retryable = retryable or summary.get("outcome") == "infrastructure_error"
            else:
                retryable = True
        result = 124 if timed_out else (process.returncode or int(retryable))
        await record({
            "event": "finished", "at": now(), "case_id": case["case_id"],
            "kind": case["kind"], "scenario": case["scenario"],
            "return_code": result, "process_timeout": timed_out, "attempt": attempt,
            "retryable": retryable, "log": str(log.resolve()),
        })
        print(f"[{case['case_id']}] {module_desc}: rc={result} timeout={timed_out}", flush=True)
        return result

    async def run_case(case: dict[str, Any]) -> int:
        for attempt in range(1, args.attempts + 1):
            result = await run_attempt(case, attempt)
            if result == 0:
                return 0
        return result

    return_codes = []
    for case in pending:
        return_codes.append(await run_case(case))
    executed_codes = [code for code in return_codes if code is not None]
    summary = {
        **manifest,
        "ended_at": now(),
        "selected": len(cases),
        "executed": len(executed_codes),
        "succeeded": sum(code == 0 for code in executed_codes),
        "failed": sum(code != 0 for code in executed_codes),
        "remaining": sum(code != 0 for code in executed_codes),
    }
    (batch_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(batch_dir.resolve())
    return 0 if all(code == 0 for code in executed_codes) else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", help="show cases without contacting the service")
    parser.add_argument("--local", action="store_true", help="use the local service and its isolated credentials")
    parser.add_argument("--origin", default=os.getenv("TRACECART_BASE_URL"))
    parser.add_argument("--control-origin", default=os.getenv("TRACECART_CONTROL_ORIGIN"))
    parser.add_argument("--scripts", type=int, default=0, help="number of script tasks")
    parser.add_argument("--agents", type=int, default=0, help="number of tasks per selected Agent")
    parser.add_argument("--script-subtype", choices=("script.playwright", "script.playwright_human"),
                        default="script.playwright_human")
    parser.add_argument("--agent-subtype", choices=(*AGENTS, "all"), action="append",
                        help="repeat to select several Agent subtypes, or use all")
    parser.add_argument("--output-root", type=Path, default=BATCH_OUTPUT_ROOT)
    parser.add_argument("--batch-id")
    parser.add_argument("--start-interval", type=float, default=5.2,
                        help="seconds between task starts; default respects the 12 links/minute agent key limit")
    parser.add_argument("--case-id", action="append", help="restrict to specific case ids")
    parser.add_argument("--retry-failed", type=Path, default=None,
                        help="path to a previous batch dir; retry its unresolved failed cases")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--attempts", type=int, choices=range(1, 4), default=1)
    parser.add_argument("--agent-max-steps", type=int, default=120,
                        help="higher ceiling: compare/coupon need more visual-agent steps")
    parser.add_argument("--agent-timeout", type=int, default=300)
    parser.add_argument("--process-timeout", type=int, default=1080)
    args = parser.parse_args()
    subtypes = args.agent_subtype or ["ai.visual_gui"]
    args.agent_subtype = list(AGENTS) if "all" in subtypes else list(dict.fromkeys(subtypes))
    if min(args.scripts, args.agents) < 0 or not (args.scripts or args.agents):
        parser.error("specify nonnegative counts and at least one task")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.batch_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", args.batch_id):
        parser.error("invalid --batch-id")
    if args.resume and not args.batch_id:
        parser.error("--resume requires --batch-id")
    if args.local:
        args.origin = "http://127.0.0.1:3100"
        args.control_origin = "http://127.0.0.1:3102"
    if not args.plan:
        for name in ("origin", "control_origin"):
            value = (getattr(args, name) or "").rstrip("/")
            parsed = urlsplit(value)
            allowed = parsed.scheme == "https" or (parsed.scheme == "http" and
                                                     parsed.hostname in {"127.0.0.1", "localhost"})
            if not allowed or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment:
                parser.error(f"--{name.replace('_', '-')} requires an HTTPS or loopback HTTP origin")
            setattr(args, name, value)
    if args.start_interval < 5.0:
        parser.error("--start-interval must be at least 5 seconds for the agent key limit")
    if args.process_timeout <= args.agent_timeout:
        parser.error("--process-timeout must be greater than --agent-timeout")
    return args


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))
