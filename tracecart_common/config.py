"""Environment-only configuration for TraceCart agents."""

from __future__ import annotations

import os
import random
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .human_input import HumanizationProfile


CURIOUS_BROWSING_PROBABILITY = 0.20


def _value(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value or os.name != "nt":
        return value
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            stored, _ = winreg.QueryValueEx(key, name)
        return str(stored).strip()
    except (FileNotFoundError, OSError):
        return ""


def _required(name: str) -> str:
    value = _value(name)
    if not value:
        raise RuntimeError(f"Required environment variable {name} is not set")
    return value


def _boolean(name: str, default: bool) -> bool:
    raw = _value(name)
    if not raw:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be true or false")


def _integer(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = _value(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class RunnerConfig:
    base_url: str
    agent_api_key: str
    model: str
    headless: bool = False
    max_steps: int = 80
    timeout_seconds: int = 300
    viewport_width: int = 1440
    viewport_height: int = 900
    locale: str = "zh-CN"
    timezone_id: str = "Asia/Shanghai"
    asset_hosts: tuple[str, ...] = ("images.unsplash.com",)
    browser_channel: str = "chromium"
    humanization_profile: HumanizationProfile = field(default_factory=HumanizationProfile)
    humanization_seed: int | None = None
    discovery_preference: str = "browse"
    curious_browsing: bool = False

    @classmethod
    def from_env(cls, model_variable: str) -> "RunnerConfig":
        base_url = _required("TRACECART_BASE_URL").rstrip("/")
        parsed = urlsplit(base_url)
        loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
        if (parsed.scheme != "https" and not loopback) or not parsed.netloc or parsed.path:
            raise RuntimeError("TRACECART_BASE_URL must be an HTTPS origin or a loopback test origin")
        channel = os.environ.get("TRACECART_BROWSER_CHANNEL", "chromium").strip()
        if channel not in {"chromium", "chrome", "msedge"}:
            raise RuntimeError("TRACECART_BROWSER_CHANNEL must be chromium, chrome, or msedge")
        seed_raw = _value("TRACECART_INPUT_SEED")
        try:
            input_profile = HumanizationProfile.from_env()
            input_seed = int(seed_raw) if seed_raw else None
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        discovery = _value("TRACECART_DISCOVERY_MODE") or "auto"
        if discovery not in {"auto", "browse", "search"}:
            raise RuntimeError("TRACECART_DISCOVERY_MODE must be auto, browse, or search")
        if discovery == "auto":
            discovery = random.Random(input_seed).choice(("browse", "browse", "search"))
        curiosity_rng = random.Random(f"agent-curiosity:{input_seed}" if input_seed is not None else None)
        return cls(
            base_url=base_url,
            agent_api_key=_required("TRACECART_AGENT_API_KEY"),
            model=_required(model_variable),
            headless=_boolean("TRACECART_HEADLESS", False),
            max_steps=_integer("AGENT_MAX_STEPS", 80, 1, 200),
            timeout_seconds=_integer("AGENT_TIMEOUT_SECONDS", 300, 30, 300),
            browser_channel=channel,
            humanization_profile=input_profile,
            humanization_seed=input_seed,
            discovery_preference=discovery,
            curious_browsing=curiosity_rng.random() < CURIOUS_BROWSING_PROBABILITY,
        )

    @property
    def origin_host(self) -> str:
        return urlsplit(self.base_url).netloc

    @property
    def allowed_domains(self) -> list[str]:
        return [self.origin_host, *self.asset_hosts]


@dataclass(frozen=True)
class GatewayConfig:
    api_key: str
    base_url: str
    model: str
    request_timeout_seconds: int = 90
    thinking_mode: str | None = None
    max_output_tokens: int = 2048
    reasoning_effort: str | None = None

    @property
    def request_parameters(self) -> dict:
        mode = self.thinking_mode
        if mode is None and "deepseek" in self.model.lower():
            mode = "disabled"
        if mode not in {None, "omit", "disabled", "enabled"}:
            raise ValueError("LLM_THINKING_MODE must be disabled, enabled or omit")
        parameters = {"thinking": {"type": mode}} if mode in {"disabled", "enabled"} else {}
        if self.reasoning_effort is not None:
            if self.reasoning_effort not in {"low", "high", "max"}:
                raise ValueError("LLM_REASONING_EFFORT must be low, high or max")
            parameters["reasoning_effort"] = self.reasoning_effort
        return parameters

    @property
    def public_settings(self) -> dict:
        return {"max_tokens": self.max_output_tokens, "temperature": 0.2,
                "response_format": {"type": "json_object"}, **self.request_parameters}

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        base_url = _required("LLM_BASE_URL").rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise RuntimeError("LLM_BASE_URL must be an HTTPS URL")
        mode = _value("LLM_THINKING_MODE").lower() or None
        if mode not in {None, "disabled", "enabled", "omit"}:
            raise RuntimeError("LLM_THINKING_MODE must be disabled, enabled or omit")
        return cls(
            api_key=_required("LLM_API_KEY"),
            base_url=base_url,
            model=_required("LLM_MODEL"),
            request_timeout_seconds=_integer("LLM_REQUEST_TIMEOUT_SECONDS", 30, 5, 180),
            thinking_mode=mode,
            max_output_tokens=_integer("LLM_MAX_TOKENS", 2048, 256, 8192),
            reasoning_effort=_value("LLM_REASONING_EFFORT").lower() or None,
        )

