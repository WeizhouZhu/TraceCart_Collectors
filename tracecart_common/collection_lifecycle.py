"""可信编排的采集前后置接口，绝不提供给模型动作层。"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from typing import Any, Callable


class CollectionLifecycleClient:
    def __init__(self, origin: str, api_key: str, *, opener: Callable = urllib.request.urlopen):
        self.origin = origin.rstrip("/")
        self.api_key = api_key
        self.opener = opener

    def _post(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.origin}/api/collection/{action}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with self.opener(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"collection {action} returned HTTP {exc.code}") from None
        if not isinstance(result, dict):
            raise RuntimeError(f"collection {action} returned invalid JSON")
        return result

    def start(self, task_id: str) -> dict[str, Any]:
        return self._post("start", {"taskId": task_id})

    def end(self, task_id: str, documents: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("end", {"taskId": task_id, "documents": documents})

    def archive(self, task_id: str, context: dict[str, Any]) -> dict[str, Any]:
        content = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        raw = content.encode("utf-8")
        if len(raw) > 128 * 1024 * 1024:
            raise ValueError("context archive exceeds 128 MiB")
        digest = hashlib.sha256(raw).hexdigest()
        # 服务端JS字符串长度按UTF-16码元计数；Python按码点切片会让emoji跨界超限。
        parts = []
        offset = 0
        while offset < len(content):
            end = min(offset + 256_000, len(content))
            while True:
                units = len(content[offset:end].encode("utf-16-le")) // 2
                if units <= 256_000:
                    break
                end -= max(1, (units - 256_000 + 1) // 2)
            parts.append(content[offset:end])
            offset = end
        if len(parts) > 512:
            raise ValueError("context archive exceeds 512 parts")
        result: dict[str, Any] = {}
        for index, part in enumerate(parts):
            result = self._post("context", {"taskId": task_id, "runId": context["runId"],
                                           "partIndex": index, "partCount": len(parts),
                                           "sha256": digest, "content": part})
            if result.get("committed") is not True:
                raise RuntimeError("context part was not committed")
        if result.get("archived") is not True:
            raise RuntimeError("context archive was not finalized")
        return result


async def finalize_browser_collection(page: Any) -> list[dict[str, Any]]:
    """后置通过扩展后台收尾，不在商城页面暴露或调用采集全局函数。"""
    from .browser_extension import finalize_extension
    return await finalize_extension(page)
