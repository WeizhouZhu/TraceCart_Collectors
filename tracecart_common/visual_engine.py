"""Reusable screenshot/action loop used by visual agent variants."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from .browser_actions import AgentAction, execute_action, validate_action
from .cases import CaseSpec
from .config import RunnerConfig
from .gateway import GatewayClient
from .managed_runtime import EngineResult
from .gateway import GatewayError
from .human_input import create_async_humanized_input
from .observations import observation_prompt, observe_page
from .prompts import (
    SYSTEM_POLICY, VISUAL_ACTION_PROTOCOL, stage_guidance, task_prompt,
)
from .recording import RunRecorder
from .goal_progress import CompareProgress


async def run_visual_loop(
    page: Any,
    case: CaseSpec,
    config: RunnerConfig,
    gateway: GatewayClient,
    recorder: RunRecorder,
) -> EngineResult:
    """Drive one page from bounded visible observations and validated actions."""

    history: list[str] = []
    comparison = CompareProgress()
    actions = 0
    repeated: dict[tuple[str, str], int] = {}
    no_progress = 0
    visited_products: list[str] = []
    gateway_failures = 0
    cart_adds = 0
    working_memory = ""
    protocol = VISUAL_ACTION_PROTOCOL
    system = f"{SYSTEM_POLICY}\n\n{protocol}"
    goal = task_prompt(case, config.discovery_preference, curious_browsing=config.curious_browsing)
    # Every agent pointer action goes through the same human-shaped input layer
    # as the script runner, so agent sessions also produce a sampled trajectory.
    human = await create_async_humanized_input(
        page, profile=config.humanization_profile, seed=config.humanization_seed,
    )
    try:
        size = await page.evaluate("() => ({ w: window.innerWidth, h: window.innerHeight })")
        viewport_width, viewport_height = int(size["w"]), int(size["h"])
    except Exception:
        viewport_width, viewport_height = config.viewport_width, config.viewport_height
    for step in range(1, config.max_steps + 1):
        recorder.progress(step, actions)
        observation = await observe_page(
            page,
            include_text=False,
            include_interactables=False,
            annotate_screenshot=True,
        )
        recorder.observation(observation, step)
        if case.task_type == "compare":
            comparison.observe(observation)
        if "/cart" in observation.url and any(
            marker in observation.visible_text for marker in ("购物车还是空的", "0 种商品")
        ):
            cart_adds = 0
        if "/product/" in observation.url and observation.url not in visited_products:
            visited_products.append(observation.url)
        recovery = ""
        if no_progress >= 2:
            recovery = (
                f"\n\n警告：最近连续 {no_progress} 次没有产生可见进展。"
                "先检查加载或错误提示；临时故障可合理重试，无效动作则换路径。只选择有助于当前目标的操作。"
            )
        stage = stage_guidance(case, observation.url, observation.visible_text, visited_products, cart_adds)
        extra = stage
        if case.task_type == "compare":
            extra += "\n" + comparison.describe()
        if working_memory:
            extra += f"\n你的工作笔记（自己的先前观察，需以新截图核对）：{working_memory}"
        user = f"{goal}\n\n{observation_prompt(observation, history, extra)}{recovery}"
        try:
            raw = await gateway.complete_json(system=system, user=user, image_png=observation.screenshot, role="executor")
            gateway_failures = 0
        except GatewayError as exc:
            message = str(exc)
            if any(f"HTTP {status}" in message for status in (401, 402, 403)) or gateway_failures >= 3:
                raise
            gateway_failures += 1
            recorder.event("gateway_retry_in_run", step=step, attempt=gateway_failures)
            history.append(f"步骤 {step}: 模型网关短暂失败，保持当前页面并重试")
            await asyncio.sleep(min(2 * gateway_failures, 6))
            continue
        try:
            action = validate_action(
                raw, viewport_width, viewport_height
            )
        except (TypeError, ValueError) as exc:
            history.append(f"步骤 {step}: 模型动作无效（{type(exc).__name__}），请重新观察")
            recorder.event("invalid_model_action", step=step, error_type=type(exc).__name__)
            continue
        note = raw.get("memory")
        if isinstance(note, str) and note.strip():
            # 纯视觉臂只能用自己从截图形成的笔记，不读取商品 API 或 DOM 真值补记忆。
            working_memory = note.strip()[:3000]
        recorder.event("agent_action", step=step, action=action.action, values=action.values)
        if action.finished:
            if case.task_type == "compare" and action.values["status"] == "succeeded":
                comparison.observe(observation)
                rejected = comparison.rejection()
                if rejected:
                    history.append(rejected)
                    recorder.event("goal_self_check", step=step, accepted=False)
                    continue
            return EngineResult(
                action.values["status"], action.values["reason"] or "model_finished",
                step, actions, action.values["reason"],
            )
        action_key = json.dumps({"action": action.action, **action.values}, ensure_ascii=False, sort_keys=True)
        target_name = _target_name(action, observation.elements)
        is_cart_add = any(marker in target_name for marker in ("加入购物车", "快速加入"))
        # 购物路径交给执行者决策；不能用本地加购次数阻断查看购物车或缺货替代。
        page_key = _observation_key(observation)
        repetition_key = (page_key, action_key)
        repeated[repetition_key] = repeated.get(repetition_key, 0) + 1
        if repeated[repetition_key] > 2:
            no_progress += 1
            history.append(f"步骤 {step}: 已阻止重复点击无进展的{target_name or action.action}，请重新观察当前编号并换路径")
            recorder.event("repeated_action_blocked", step=step, action=action.action)
            continue
        try:
            before = await _page_signature(page)
            await execute_action(page, action, observation.elements, human)
            await page.wait_for_timeout(350)
            after = await _page_signature(page)
            actions += 1
            recorder.progress(step, actions)
            if before == after and action.action not in {"wait"}:
                no_progress += 1
                history.append(f"步骤 {step}: {action.action} {target_name} -> 页面无可见变化，勿重复；历史编号不适用")
                recorder.event("action_no_effect", step=step, action=action.action)
            else:
                if is_cart_add:
                    cart_adds += 1
                no_progress = 0
                history.append(f"步骤 {step}: {action.action} {target_name} -> 已执行，页面已变化；历史编号不适用")
        except Exception as exc:
            no_progress += 1
            history.append(f"步骤 {step}: {action.action} -> {str(exc)[:180] if isinstance(exc, ValueError) else type(exc).__name__}，按当前控件类型重新选择")
            recorder.event("action_error", step=step, action=action.action, error_type=type(exc).__name__)
    return EngineResult("failed", "max_steps", config.max_steps, actions)


def _observation_key(observation: Any) -> str:
    material = f"{observation.url}\n{observation.visible_text}".encode("utf-8", errors="replace")
    if not observation.visible_text:
        material += observation.screenshot
    return hashlib.sha256(material).hexdigest()[:20]


async def _page_signature(page: Any) -> str:
    screenshot = await page.screenshot(type="png")
    material = f"{page.url}\n".encode() + screenshot
    return hashlib.sha256(material).hexdigest()[:20]


def _target_name(action: AgentAction, elements: tuple[Any, ...]) -> str:
    if action.action == "click_element":
        index = action.values.get("index")
        return next((item.name for item in elements if item.index == index), "")
    return ""
