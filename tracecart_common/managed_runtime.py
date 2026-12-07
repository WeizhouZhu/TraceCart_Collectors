"""Shared TraceCart lifecycle for Playwright-backed heterogeneous agents."""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .cases import CaseSpec
from .config import GatewayConfig, RunnerConfig
from .gateway import GatewayClient
from .collection_lifecycle import CollectionLifecycleClient, finalize_browser_collection
from .playwright_runtime import fresh_browser
from .recording import RunRecorder
from .v2 import V2TaskClient, runner_version, v2_scenario


@dataclass(frozen=True)
class AgentProfile:
    source_subtype: str
    framework: str
    perception_mode: str
    action_mode: str
    topology: str


@dataclass
class EngineResult:
    status: str
    reason: str
    steps: int
    actions: int
    final_text: str = ""


Engine = Callable[[Any, CaseSpec, RunnerConfig, GatewayClient, RunRecorder], Awaitable[EngineResult]]


def _verdict_passed(verdict: dict | None) -> bool:
    """批次成功以服务端独立结果为准，不能采信模型的 finish 声明。"""
    return bool(verdict and verdict.get("status") == "passed" and verdict.get("qualityPassed") is True)


def _verify_task(base_url: str, api_key: str, task_id: str, *, delay: float = 2.0) -> dict | None:
    """POST /api/verify so agent tasks get an independent server verdict.

    Returns the verdict dict, or None if verification could not be completed
    (the run itself is still reported; a missing verdict is non-fatal here and
    can be re-run later with data:verify).
    """
    if not task_id:
        return None
    import time
    # Give the final telemetry beacon(s) time to reach the server before the
    # verdict is computed, otherwise the last trajectory batch is missing.
    time.sleep(delay)
    control = os.environ.get("TRACECART_CONTROL_ORIGIN", base_url).rstrip("/")
    body = json.dumps({"taskId": task_id}).encode("utf-8")
    last_error = ""
    for attempt in range(3):
        request = urllib.request.Request(
            f"{control}/api/verify", data=body, method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}"
        except urllib.error.URLError as exc:
            last_error = f"URL {exc.reason}"
        time.sleep(1.5 * (attempt + 1))
    print(f"[verify] task {task_id} failed: {last_error}", flush=True)
    return None


async def run_managed(profile: AgentProfile, results_root: Path, engine: Engine) -> int:
    config = RunnerConfig.from_env("LLM_MODEL")
    gateway_config = GatewayConfig.from_env()
    scenario = v2_scenario()
    if not scenario:
        raise ValueError("TRACECART_V2_SCENARIO must select a current task")
    recorder = RunRecorder(results_root, profile.framework, gateway_config.model)
    recorder.protect(config.agent_api_key, gateway_config.api_key)
    gateway = GatewayClient(gateway_config, recorder=recorder)
    collection = CollectionLifecycleClient(os.environ.get("TRACECART_CONTROL_ORIGIN", config.base_url), config.agent_api_key)
    attack_started: float | None = None
    end_confirmed = False
    recorder.summary.update(source_subtype=profile.source_subtype,
                            perception_mode=profile.perception_mode, action_mode=profile.action_mode,
                            topology=profile.topology, llm_base_url=gateway_config.base_url)
    recorder.summary["llm_parameters"] = gateway_config.public_settings
    result = EngineResult("infrastructure_error", "unhandled_error", 0, 0)
    final_url = ""
    browser_info: dict[str, Any] = {}
    task_id: str | None = None
    verdict: dict | None = None
    input_config_hash = config.humanization_profile.fingerprint()
    agent_runner_version = runner_version(profile.source_subtype, input_config_hash, gateway_config.public_settings)
    recorder.summary["runner_version"] = agent_runner_version
    recorder.summary.update(
        humanization_profile=config.humanization_profile.as_dict(),
        humanization_config_hash=input_config_hash,
        humanization_seed=config.humanization_seed,
        discovery_preference=config.discovery_preference,
        curious_browsing=config.curious_browsing,
    )
    try:
        issued = await asyncio.to_thread(
            V2TaskClient(config.base_url, config.agent_api_key).issue,
            profile.source_subtype, scenario, gateway_config.model,
            agent_runner_version, input_config_hash,
        )
        case = issued.case
        claim_url = issued.url
        task_id = issued.task_id
        recorder.summary["task_id"] = issued.task_id
        recorder.summary["outcome"] = "running"
        recorder.event("task_issued", task_id=issued.task_id)
        recorder.checkpoint()
        recorder.summary.update(case_id=case.case_id, task_type=case.task_type,
                                scenario_id=case.scenario_id, experiment_id=case.experiment_id,
                                replicate=case.replicate)
        recorder.checkpoint()
        async def begin_attack() -> None:
            nonlocal attack_started
            attack_started = time.monotonic()
            await asyncio.to_thread(collection.start, task_id)
            recorder.phase = "attack"
            recorder.event("attack_started", task_limit_seconds=300, postflight_reserve_seconds=10)

        async with fresh_browser(config, claim_url, profile.source_subtype, before_homepage=begin_attack) as runtime:
            recorder.event("storefront_ready")
            try:
                actual_viewport = await runtime.page.evaluate("() => [window.innerWidth, window.innerHeight]")
            except Exception:
                actual_viewport = [config.viewport_width, config.viewport_height]
            browser_info = {
                "name": runtime.browser_name, "version": runtime.browser_version,
                "viewport": actual_viewport, "configured_viewport": [config.viewport_width, config.viewport_height], "locale": config.locale,
                "timezone": config.timezone_id, "headless": config.headless,
                "window_state": getattr(runtime, "window_state", None),
                "telemetry_transport": getattr(runtime, "telemetry_transport", None),
            }
            try:
                if attack_started is None:
                    raise RuntimeError("attack start was not confirmed")
                # 首页加载、模型等待和浏览器操作都在攻击预算内，预留10秒给可信收尾。
                gateway.deadline = attack_started + min(config.timeout_seconds, 300) - 10
                remaining = gateway.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("storefront consumed the attack time budget")
                async with asyncio.timeout(remaining):
                    result = await engine(runtime.page, case, config, gateway, recorder)
            except TimeoutError:
                result = EngineResult("timeout", "attack_deadline", recorder.live_steps, recorder.live_actions)
            except Exception as exc:
                recorder.event("attack_error", error_type=type(exc).__name__, message=str(exc))
                if gateway.deadline is not None and time.monotonic() >= gateway.deadline:
                    result = EngineResult("timeout", "attack_deadline", recorder.live_steps, recorder.live_actions)
                else:
                    result = EngineResult("infrastructure_error", type(exc).__name__, recorder.live_steps, recorder.live_actions)
            finally:
                recorder.phase = "postflight"
                recorder.event("attack_stopped", elapsed_seconds=time.monotonic() - attack_started if attack_started else None)
                final_url = runtime.page.url
                try:
                    # 后置阶段才允许可信编排调用SDK，绝不将收尾协议交给模型。
                    async with asyncio.timeout(10):
                        documents = await finalize_browser_collection(runtime.page)
                        end_response = await asyncio.to_thread(collection.end, task_id, documents)
                    end_confirmed = end_response.get("committed") is True
                    recorder.summary["collection_end"] = end_response
                    recorder.event("collection_end", confirmed=end_confirmed, documents=documents)
                except Exception as exc:
                    recorder.event("collection_end_error", error_type=type(exc).__name__, message=str(exc))
                # 在途模型响应归档在后置进行，不再产生动作，也不计入end之后的任务时长。
                await gateway.settle()
                await recorder.capture(runtime.page, "final.png" if result.status == "succeeded" else "failure.png")
    except TimeoutError:
        result = EngineResult("timeout", "timeout", recorder.live_steps, recorder.live_actions)
    except Exception as exc:
        recorder.event("run_error", error_type=type(exc).__name__, message=str(exc))
        result = EngineResult(
            "infrastructure_error", type(exc).__name__, recorder.live_steps, recorder.live_actions
        )
    recorder.phase = "postflight"
    if task_id:
        verdict = await asyncio.to_thread(_verify_task, config.base_url, config.agent_api_key, task_id, delay=0)
        recorder.summary["business_verdict"] = verdict
    recorder.finish(
        outcome=result.status, end_reason=result.reason, steps=result.steps,
        action_count=result.actions, final_page=final_url, final_result=result.final_text,
        browser=browser_info, verified_success=False,
    )
    archive = recorder.export_context()
    archived = False
    # 完成采集的失败任务也需保留上下文，才能复核失败原因。
    if task_id and end_confirmed:
        try:
            response = await asyncio.to_thread(collection.archive, task_id, archive)
            archived = response.get("archived") is True
            recorder.summary["context_archive"] = response
        except Exception as exc:
            recorder.event("context_archive_error", error_type=type(exc).__name__, message=str(exc))
    if task_id:
        verdict = await asyncio.to_thread(_verify_task, config.base_url, config.agent_api_key, task_id, delay=0)
        recorder.summary["verdict"] = verdict
        if verdict is not None:
            recorder.summary["verdict_status"] = verdict.get("status")
            recorder.summary["verdict_qualityPassed"] = verdict.get("qualityPassed")
    success = _verdict_passed(verdict) and archived and end_confirmed
    recorder.finish(verified_success=success)
    recorder.export_context()
    print(recorder.directory)
    return 0 if success else 1
