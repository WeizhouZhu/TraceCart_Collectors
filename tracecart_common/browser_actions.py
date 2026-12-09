"""Validated browser action protocol for the visual Agent."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from .observations import InteractiveElement, resolve_observed_element


@dataclass(frozen=True)
class AgentAction:
    action: str
    values: dict[str, Any]

    @property
    def finished(self) -> bool:
        return self.action == "finish"


def validate_action(value: dict[str, Any], width: int, height: int) -> AgentAction:
    name = str(value.get("action", "")).strip().lower()
    allowed = {
        "click", "double_click", "type", "keypress", "scroll", "wait", "finish",
        "click_element", "hover_element", "select_element", "fill_element",
    }
    if name not in allowed:
        raise ValueError(f"unsupported action: {name or '<missing>'}")
    cleaned: dict[str, Any] = {}
    if name in {"click", "double_click"}:
        x, y = int(value.get("x", -1)), int(value.get("y", -1))
        if not 0 <= x < width or not 0 <= y < height:
            raise ValueError("click coordinate is outside the viewport")
        cleaned.update(x=x, y=y)
    elif name == "type":
        cleaned["text"] = _text(value.get("text"), 1000)
    elif name == "keypress":
        cleaned["keys"] = _text(value.get("keys"), 80)
    elif name == "scroll":
        cleaned["delta_x"] = _bounded_int(value.get("delta_x", 0), -2000, 2000)
        cleaned["delta_y"] = _bounded_int(value.get("delta_y", 0), -2000, 2000)
    elif name == "wait":
        cleaned["seconds"] = _bounded_float(value.get("seconds", 1), 0.2, 10.0)
    elif name == "finish":
        status = str(value.get("status", "failed")).strip().lower()
        if status not in {"succeeded", "failed", "blocked"}:
            raise ValueError("invalid finish status")
        cleaned.update(status=status, reason=_text(value.get("reason", ""), 300, allow_empty=True))
    elif name in {"click_element", "hover_element", "fill_element", "select_element"}:
        index = value.get("index")
        if type(index) is not int or not 1 <= index <= 90:
            raise ValueError("控件编号必须是本轮显示的 1 到 90 之间的整数")
        cleaned["index"] = index
        if name == "fill_element":
            cleaned["text"] = _text(value.get("text"), 1000)
        elif name == "select_element":
            cleaned["label"] = _text(value.get("label"), 200)
    return AgentAction(name, cleaned)


async def execute_action(
    page: Any, action: AgentAction, elements: tuple[InteractiveElement, ...] = (),
    human: Any = None,
) -> str:
    """Dispatch one validated action through the browser.

    ``human`` is an ``AsyncHumanInput`` driver.  When present, every pointer and
    keyboard action goes through the same human-shaped input layer the script
    runner uses, so agent sessions carry a sampled trajectory instead of a
    teleport-and-click.
    """
    value = action.values
    if action.action == "click":
        if human is not None:
            (await human.click_at(value["x"], value["y"])).raise_for_failure()
        else:
            await page.mouse.click(value["x"], value["y"])
    elif action.action == "double_click":
        if human is not None:
            (await human.double_click_at(value["x"], value["y"])).raise_for_failure()
        else:
            await page.mouse.dblclick(value["x"], value["y"])
    elif action.action == "type":
        if human is not None:
            await human.type_into_focused(value["text"])
        else:
            await page.keyboard.insert_text(value["text"])
    elif action.action == "keypress":
        if human is not None:
            await human.press(value["keys"])
        else:
            await page.keyboard.press(value["keys"])
    elif action.action == "scroll":
        if human is not None and not value["delta_x"]:
            await human.wheel(value["delta_y"])
        else:
            await page.mouse.wheel(value["delta_x"], value["delta_y"])
    elif action.action == "wait":
        await asyncio.sleep(value["seconds"])
    elif action.action in {"click_element", "hover_element", "fill_element", "select_element"}:
        target = _element(elements, value["index"])
        # 类型错误是工具协议问题，立即给执行者可理解反馈，不让错误控件耗尽超时。
        if action.action == "select_element" and target.role != "select":
            raise ValueError(f"当前控件是{target.role}，不是下拉选择框；请使用本轮select类型编号")
        if action.action == "fill_element" and target.role not in {"textbox", "text", "search", "tel", "number", "email", "password", "textarea"}:
            raise ValueError(f"当前控件是{target.role}，不是文本输入框；请使用本轮输入类型编号")
        element = await resolve_observed_element(page, target)
        try:
            await element.scroll_into_view_if_needed(timeout=3_000)
            if action.action == "click_element":
                if human is not None:
                    (await human.click(element)).raise_for_failure()
                else:
                    await element.click(timeout=5_000)
            elif action.action == "hover_element":
                if human is not None:
                    (await human.hover(element)).raise_for_failure()
                else:
                    await element.hover(timeout=5_000)
            elif action.action == "fill_element":
                if human is not None:
                    await human.type_text(element, value["text"])
                else:
                    await element.fill(value["text"], timeout=5_000)
            elif human is not None:
                await human.select_option(element, label=value["label"])
            else:
                try:
                    await element.select_option(label=value["label"], timeout=5_000)
                except Exception:
                    await element.select_option(value=value["label"], timeout=5_000)
        finally:
            await element.dispose()
    elif action.action != "finish":
        raise ValueError(f"unsupported action: {action.action}")
    return "OK"


def _element(elements: tuple[InteractiveElement, ...], index: int) -> InteractiveElement:
    for element in elements:
        if element.index == index:
            return element
    raise ValueError(f"interactive element E{index} is not present in the current observation")


def _text(value: Any, maximum: int, *, allow_empty: bool = False) -> str:
    result = str(value or "").strip()
    if not result and not allow_empty:
        raise ValueError("action text cannot be empty")
    if len(result) > maximum:
        raise ValueError("action text is too long")
    return result


def _bounded_int(value: Any, minimum: int, maximum: int) -> int:
    return max(minimum, min(int(value), maximum))


def _bounded_float(value: Any, minimum: float, maximum: float) -> float:
    return max(minimum, min(float(value), maximum))
