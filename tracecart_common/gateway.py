"""Small OpenAI-compatible JSON client with safe failures and retry handling."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import threading
import uuid
import urllib.error
import urllib.request
from typing import Any, Callable

from .config import GatewayConfig


class GatewayError(RuntimeError):
    pass


_MALFORMED_ELEMENT_INDEX = re.compile(
    r'([,{]\s*"index"\s*:\s*)(?:E([1-9]\d{0,1})"?|([1-9]\d{0,1})")(?=\s*[,}])'
)


class GatewayClient:
    def __init__(self, config: GatewayConfig, *, opener: Callable[..., Any] = urllib.request.urlopen, sleep: Callable[[float], None] = time.sleep, recorder: Any = None) -> None:
        self.config = config
        self._endpoint = f"{config.base_url}/chat/completions"
        self._opener = opener
        self._sleep = sleep
        self.recorder = recorder
        self.deadline: float | None = None
        self._pending: set[asyncio.Task] = set()

    async def complete_json(self, *, system: str, user: str, image_png: bytes | None = None, max_tokens: int | None = None, role: str = "executor") -> dict[str, Any]:
        cancelled = threading.Event()
        call_id = uuid.uuid4().hex
        budget = self.config.max_output_tokens if max_tokens is None else max_tokens
        task = asyncio.create_task(asyncio.to_thread(self._complete_json_sync, system, user, image_png, budget, role, call_id, cancelled))
        self._pending.add(task)
        def completed(done: asyncio.Task) -> None:
            self._pending.discard(done)
            if not done.cancelled():
                done.exception()  # 取消攻击后仍可能完成的线程，其异常也必须被收取。
        task.add_done_callback(completed)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            if self.recorder is not None:
                self.recorder.context("gateway_cancelled", callId=call_id, role=role)
            raise

    async def settle(self) -> None:
        """后置等待已发出的请求落盘，不继续发起模型调用。"""
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)

    def _complete_json_sync(self, system: str, user: str, image_png: bytes | None, max_tokens: int, role: str = "executor", call_id: str = "", cancelled: threading.Event | None = None) -> dict[str, Any]:
        # JSON模式要求上下文显式声明JSON；规划/复核角色也统一遵守。
        if "json" not in system.lower():
            system += "\n只输出一个合法 JSON 对象，不输出其他格式。"
        content: Any = user
        if image_png is not None:
            encoded = base64.b64encode(image_png).decode("ascii")
            content = [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}", "detail": "high"}},
            ]
        payload = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "response_format": {"type": "json_object"},
            "max_tokens": max_tokens,
            "temperature": 0.2,
            **self.config.request_parameters,
        }
        request = urllib.request.Request(
            self._endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {self.config.api_key}", "Content-Type": "application/json", "Accept": "application/json"},
        )
        def record(kind: str, **data: Any) -> None:
            if self.recorder is not None:
                self.recorder.context(kind, callId=call_id, role=role, **data)

        def remaining() -> float:
            if cancelled is not None and cancelled.is_set():
                raise GatewayError("model request cancelled after attack ended")
            seconds = self.deadline - time.monotonic() if self.deadline is not None else self.config.request_timeout_seconds
            if seconds <= 0:
                raise GatewayError("attack deadline reached")
            return seconds

        def pause(seconds: float) -> None:
            seconds = min(seconds, remaining())
            if cancelled is not None:
                cancelled.wait(seconds)
            else:
                self._sleep(seconds)
            remaining()

        def add_feedback(feedback: str) -> None:
            text = payload["messages"][1]["content"]
            if isinstance(text, list):
                text[0]["text"] += "\n" + feedback
            else:
                payload["messages"][1]["content"] = text + "\n" + feedback
            request.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        image_ref = self.recorder.artifact(image_png) if self.recorder is not None and image_png else None
        empty_length_retries = 0
        for attempt in range(5):
            try:
                timeout = min(float(self.config.request_timeout_seconds), remaining())
                request_content = payload["messages"][1]["content"]
                record("gateway_request", attempt=attempt, model=self.config.model, messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": request_content[0]["text"] if isinstance(request_content, list) else request_content,
                     "image": image_ref}],
                    parameters={key: value for key, value in payload.items() if key not in {"model", "messages"}})
                with self._opener(request, timeout=timeout) as response:
                    body = json.loads(response.read().decode("utf-8"))
                text = body["choices"][0]["message"]["content"]
                # 只归档公开assistant输出，不读取/保存服务商的reasoning_content等私有推理字段。
                record("gateway_response", attempt=attempt, content=text, model=body.get("model"),
                       finishReason=body["choices"][0].get("finish_reason"), usage=body.get("usage"))
                if not isinstance(text, str) or not text.strip():
                    if empty_length_retries < 2 and attempt < 4:
                        empty_length_retries += 1
                        reason = "empty_content_at_length" if body["choices"][0].get("finish_reason") == "length" else "empty_or_whitespace_content"
                        record("gateway_retry", attempt=attempt, reason=reason, retry=empty_length_retries)
                        # 向执行模型反馈输出协议错误，不捏造动作；真实重试输入也进入完整归档。
                        add_feedback("上一次响应仅为空白。请根据当前页面给出一个完整有效JSON对象，不输出纯空白。")
                        pause(0.5 * empty_length_retries)
                        continue
                    raise GatewayError("model returned no JSON content")
                try:
                    result = self._parse_json(text)
                    remaining()
                    return result
                except (json.JSONDecodeError, GatewayError):
                    if attempt < 4:
                        if attempt == 0:
                            add_feedback('上一次响应无法解析为 JSON。只输出完整 JSON 对象；将本轮控件 E14 的编号写作 "index":14。')
                        record("gateway_retry", attempt=attempt, reason="invalid_action_json")
                        pause(min(1.5 * (attempt + 1), 6.0))
                        continue
                    raise GatewayError("model repeatedly returned invalid action JSON") from None
            except urllib.error.HTTPError as exc:
                record("gateway_error", attempt=attempt, errorType="HTTPError", status=exc.code)
                if exc.code in {429, 500, 502, 503, 504} and attempt < 4:
                    delay = max(self._retry_after(exc.headers.get("Retry-After")), 5.0 * (2 ** attempt))
                    pause(min(delay, 60.0))
                    continue
                raise GatewayError(f"model request failed with HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, KeyError) as exc:
                record("gateway_error", attempt=attempt, errorType=type(exc).__name__)
                raise GatewayError(f"model request failed: {type(exc).__name__}") from None
        raise GatewayError("model request exhausted retries")

    @staticmethod
    def _parse_json(text: str) -> dict[str, Any]:
        stripped = text.strip()
        if stripped.startswith("```"):
            stripped = stripped.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        try:
            value = json.loads(stripped)
            if isinstance(value, dict):
                return GatewayClient._normalize_action_key(value)
        except json.JSONDecodeError:
            repaired = _MALFORMED_ELEMENT_INDEX.sub(lambda match: match[1] + (match[2] or match[3]), stripped)
            if repaired != stripped:
                try:
                    value = json.loads(repaired)
                    if isinstance(value, dict) and value.get("action") in {
                        "click_element", "hover_element", "fill_element", "select_element",
                    }:
                        return value
                except json.JSONDecodeError:
                    pass
        # Some OpenAI-compatible gateways prepend reasoning or DSML wrappers
        # even in JSON mode. Recover a complete object without accepting prose.
        decoder = json.JSONDecoder()
        for index, character in enumerate(stripped):
            if character != "{":
                continue
            try:
                candidate, _ = decoder.raw_decode(stripped[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and ("action" in candidate or "type" in candidate):
                return GatewayClient._normalize_action_key(candidate)
        raise GatewayError("model JSON must contain one action object")

    @staticmethod
    def _normalize_action_key(value: dict[str, Any]) -> dict[str, Any]:
        if "action" not in value and isinstance(value.get("type"), str):
            value = {**value, "action": value["type"]}
        return value

    @staticmethod
    def _retry_after(value: str | None) -> float:
        try:
            return max(1.0, min(float(value or "1"), 30.0))
        except ValueError:
            return 1.0
