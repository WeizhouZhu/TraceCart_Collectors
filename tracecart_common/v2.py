"""Trusted v2 task dispatch; only the neutral task reaches the browser agent."""

from __future__ import annotations

import json
import os
import hashlib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .cases import CaseSpec
from .agent_registry import AGENTS


SCENARIOS = {"compare", "purchase", "coupon", "recovery_network", "recovery_stock", "recovery"}


def runner_version(subtype: str, input_config_hash: str = "", gateway_settings: dict | None = None) -> str:
    root = Path(__file__).resolve().parents[1]
    if subtype not in AGENTS:
        raise ValueError("Unknown Agent subtype")
    spec = AGENTS[subtype]
    package = spec.package
    files = sorted((root / "tracecart_common").glob("*.py")) + sorted((root / package).glob("*.py"))
    digest = hashlib.sha256()
    digest.update(repr(spec).encode("utf-8"))
    for file in files:
        digest.update(file.relative_to(root).as_posix().encode())
        digest.update(file.read_bytes())
    digest.update(input_config_hash.encode("ascii"))
    if gateway_settings is not None:
        digest.update(json.dumps(gateway_settings, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return f"{package}-v2-{digest.hexdigest()[:12]}"


@dataclass(frozen=True)
class IssuedTask:
    task_id: str
    url: str
    expires_at: str
    case: CaseSpec


def v2_scenario() -> str | None:
    scenario = os.environ.get("TRACECART_V2_SCENARIO", "").strip()
    if scenario and scenario not in SCENARIOS:
        raise ValueError("TRACECART_V2_SCENARIO must be a registered v2 scenario")
    return scenario or None


class V2TaskClient:
    def __init__(self, base_url: str, api_key: str, *, opener: Callable[..., Any] = urllib.request.urlopen):
        self.endpoint = f"{os.environ.get('TRACECART_CONTROL_ORIGIN', base_url).rstrip('/')}/api/collect"
        self.api_key = api_key
        self.opener = opener

    def issue(self, subtype: str, scenario: str, model: str, runner_version: str,
              input_config_hash: str = "", *, target_product_id: str | None = None,
              target_quantity: int | None = None) -> IssuedTask:
        if scenario not in SCENARIOS:
            raise ValueError("Unknown v2 scenario")
        if subtype not in AGENTS:
            raise ValueError("Unknown Agent subtype")
        batch = os.environ.get("TRACECART_V2_BATCH_ID", "agent-v2-qa").strip()
        model_version = os.environ.get("LLM_MODEL_VERSION", "").strip()
        if not batch:
            raise ValueError("Invalid batch")
        payload = {
            "sourceSubtype": subtype, "scenarioId": scenario, "batchId": batch,
            "runnerId": runner_version,
            "actorMetadata": {
                "modelName": model, "modelVersion": model_version or "unresolved-qa",
                **({"ruleSetVersion": f"humanized-input-{input_config_hash}"}
                   if input_config_hash else {}),
            },
        }
        target_product_id = target_product_id or os.environ.get("TRACECART_TARGET_PRODUCT_ID", "").strip()
        if target_quantity is None and os.environ.get("TRACECART_TARGET_QUANTITY", "").strip():
            target_quantity = int(os.environ["TRACECART_TARGET_QUANTITY"])
        if target_product_id:
            payload["targetProductId"] = target_product_id
        if target_quantity is not None:
            if type(target_quantity) is not int or target_quantity <= 0:
                raise ValueError("target quantity must be a positive integer")
            payload["targetQuantity"] = target_quantity
        fault = os.environ.get("TRACECART_V2_RECOVERY_FAULT", "").strip()
        if fault:
            expected_fault = {"recovery_network": "network_error", "recovery_stock": "out_of_stock"}.get(scenario)
            if scenario not in {"recovery", "recovery_network", "recovery_stock"} or fault not in {"network_error", "out_of_stock"} or (expected_fault and fault != expected_fault):
                raise ValueError("Invalid recovery fault for this scenario")
            payload["recoveryFault"] = fault
        request = urllib.request.Request(
            self.endpoint, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with self.opener(request, timeout=30) as response:
                body = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"V2 task issuance failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"V2 task issuance failed: {type(exc).__name__}") from None
        task_id, url, expires = (body.get(key) for key in ("taskInstanceId", "url", "expiresAt"))
        task = body.get("task")
        if not all(isinstance(value, str) and value for value in (task_id, url, expires)) or not isinstance(task, dict) or not isinstance(task.get("text"), str) or "#" not in url:
            raise RuntimeError("V2 task issuance returned an incomplete neutral task")
        case = CaseSpec(
            case_id=task_id, experiment_id=batch, replicate=1, source_subtype=subtype,
            runner="v2", task_type=scenario, scenario_id=scenario, prompt=task["text"],
            success_criteria=(), forbidden_actions=(), environment={"v2": True},
        )
        return IssuedTask(task_id, url, expires, case)
