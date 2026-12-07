"""统一启动校验，各入口选择实际执行引擎。"""
import asyncio
import os

from .agent_registry import AGENTS
from .heterogeneous_engine import run_heterogeneous_loop
from .managed_runtime import AgentProfile, run_managed
from .output_paths import RUN_OUTPUT_ROOT
from .v2 import v2_scenario
from .visual_engine import run_visual_loop


def main_for(subtype: str) -> int:
    spec = AGENTS[subtype]
    if not v2_scenario():
        raise SystemExit("Set TRACECART_V2_SCENARIO to a registered task.")
    if os.environ.get("TRACECART_V2_PURPOSE", "qa").strip() != "qa":
        raise SystemExit("This entry point uses QA tickets.")
    profile = AgentProfile(subtype, spec.package, spec.perception, spec.actions, spec.topology)

    async def engine(page, case, config, gateway, recorder):
        if spec.engine == "visual":
            return await run_visual_loop(page, case, config, gateway, recorder)
        return await run_heterogeneous_loop(page, case, config, gateway, recorder, mode=spec.engine)

    results_root = RUN_OUTPUT_ROOT / spec.package
    return asyncio.run(run_managed(profile, results_root, engine))
