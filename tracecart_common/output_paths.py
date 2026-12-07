"""Default local output locations for the runners and batch scheduler."""

from pathlib import Path

RUN_OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "tmp_runs"
BATCH_OUTPUT_ROOT = RUN_OUTPUT_ROOT / "batch_runs"
