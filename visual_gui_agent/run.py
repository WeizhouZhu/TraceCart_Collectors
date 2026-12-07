"""Run the screenshot-driven Agent against the TraceCart QA storefront.

The Agent receives the shared humanized input driver automatically.  Select a
calibrated preset with ``TRACECART_INPUT_PROFILE`` (balanced, careful or fast),
then optionally override individual ``TRACECART_INPUT_*`` values such as
``MOVEMENT_SPEED``, ``TYPING_SPEED`` or ``SCROLL_SPEED``.
``TRACECART_INPUT_SEED`` makes a QA run reproducible without changing the
Agent's action API.
"""

import asyncio
import os

from tracecart_common.managed_runtime import AgentProfile, run_managed
from tracecart_common.output_paths import RUN_OUTPUT_ROOT
from tracecart_common.v2 import v2_scenario
from tracecart_common.visual_engine import run_visual_loop


PROFILE = AgentProfile(
    source_subtype="ai.visual_gui",
    framework="visual_gui_agent",
    perception_mode="screenshot",
    action_mode="browser_pointer_and_keyboard",
    topology="single_agent",
)


async def run_engine(page, case, config, gateway, recorder):
    return await run_visual_loop(
        page, case, config, gateway, recorder,
    )


def main() -> int:
    if not v2_scenario():
        raise SystemExit("Set TRACECART_V2_SCENARIO to a TraceCart v2 scenario.")
    if os.environ.get("TRACECART_V2_PURPOSE", "qa").strip() != "qa":
        raise SystemExit("This entry point uses TraceCart QA tickets.")
    results_root = RUN_OUTPUT_ROOT / PROFILE.framework
    return asyncio.run(run_managed(PROFILE, results_root, run_engine))


if __name__ == "__main__":
    raise SystemExit(main())
