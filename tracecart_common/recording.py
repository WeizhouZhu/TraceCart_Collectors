"""External run metadata with URL-fragment and secret-safe serialization."""

from __future__ import annotations

import json
import base64
import hashlib
import platform
import re
import uuid
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_SECRET_FIELDS = re.compile(r"^(api.?key|authorization|cookie|set-cookie|token|access.?token|refresh.?token)$", re.IGNORECASE)
_URL_FRAGMENT = re.compile(r"(https?://[^\s#]+)#[^\s]+", re.IGNORECASE)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_url(value: str) -> str:
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def sanitize(value: Any, key: str = "") -> Any:
    if _SECRET_FIELDS.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            return safe_url(value)
        return _URL_FRAGMENT.sub(r"\1#[REDACTED]", value)
    return value


class RunRecorder:
    def __init__(self, results_root: Path, framework: str, model: str) -> None:
        self.run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:10]}"
        self.directory = results_root / self.run_id
        self.directory.mkdir(parents=True, exist_ok=False)
        self._events = self.directory / "events.jsonl"
        self.live_steps = 0
        self.live_actions = 0
        self._lock = threading.RLock()
        self._secrets: set[str] = set()
        self._artifacts: dict[str, dict[str, Any]] = {}
        self.phase = "preflight"
        self.summary: dict[str, Any] = {
            "run_id": self.run_id,
            "framework": framework,
            "model": model,
            "started_at": utc_now(),
            "host_os": platform.platform(),
        }

    def event(self, event: str, **data: Any) -> None:
        self._append(self._events, {"at": utc_now(), "phase": self.phase, "event": event, **data})

    def protect(self, *secrets: str) -> None:
        self._secrets.update(value for value in secrets if value)

    def _append(self, target: Path, data: dict[str, Any]) -> None:
        serialized = json.dumps(self._clean(data), ensure_ascii=False)
        with self._lock, target.open("a", encoding="utf-8") as stream:
            stream.write(serialized + "\n")

    def _clean(self, value: Any) -> Any:
        value = sanitize(value)
        if isinstance(value, dict):
            return {key: self._clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._clean(item) for item in value]
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "[REDACTED]")
        return value

    def artifact(self, image: bytes) -> dict[str, Any]:
        digest = hashlib.sha256(image).hexdigest()
        relative = f"images/{digest}.png"
        target = self.directory / relative
        with self._lock:
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(image)
            self._artifacts[relative] = {"path": relative, "sha256": digest, "mimeType": "image/png"}
        return dict(self._artifacts[relative])

    def context(self, kind: str, **data: Any) -> None:
        self._append(self.directory / "context.jsonl", {"at": utc_now(), "phase": self.phase, "kind": kind, **data})

    def observation(self, observation: Any, step: int) -> None:
        image = self.artifact(observation.screenshot) if observation.screenshot else None
        self.context("observation", step=step, title=observation.title, url=observation.url,
                     visibleText=observation.visible_text,
                     elements=[{key: value for key, value in vars(item).items() if key != "snapshot"}
                               for item in observation.elements], image=image)

    def export_context(self) -> dict[str, Any]:
        def rows(path: Path) -> list[dict[str, Any]]:
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        with self._lock:
            archive = {"schemaVersion": 1, "runId": self.run_id, "summary": sanitize(self.summary),
                       "events": rows(self._events), "context": rows(self.directory / "context.jsonl"),
                       "artifacts": [{**item, "base64": base64.b64encode((self.directory / item["path"]).read_bytes()).decode("ascii")}
                                     for item in self._artifacts.values()]}
            serialized = json.dumps(self._clean(archive), ensure_ascii=False)
            (self.directory / "context-archive.json").write_text(serialized, encoding="utf-8")
            return json.loads(serialized)

    def progress(self, steps: int, actions: int) -> None:
        self.live_steps = max(self.live_steps, int(steps))
        self.live_actions = max(self.live_actions, int(actions))

    def checkpoint(self) -> None:
        """前置阶段落盘任务关联，运行被中断也能追溯，不伪造结束时间。"""
        (self.directory / "summary.json").write_text(
            json.dumps(self._clean(self.summary), ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )

    def finish(self, **data: Any) -> None:
        self.summary.update(self._clean(data))
        self.summary["ended_at"] = utc_now()
        target = self.directory / "summary.json"
        target.write_text(
            json.dumps(self._clean(self.summary), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    async def capture(self, page: Any, filename: str) -> None:
        target = self.directory / filename
        try:
            image = await page.screenshot(type="png")
        except TypeError:  # browser-use actor uses format instead of type
            image = await page.screenshot(format="png")
        if isinstance(image, str):
            import base64

            image = base64.b64decode(image)
        target.write_bytes(image)
        self.artifact(image)

