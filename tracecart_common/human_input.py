"""Human-shaped pointer and keyboard input for TraceCart actors.

What this module is for
-----------------------
The three research subjects (human / script / ai) must be separable by *behaviour*,
not by sampling artefacts.  A stock Playwright script jumps the pointer in one CDP
event per click, so the collector records two or three points per page and the
classifier can separate classes by point count alone.  This module drives the same
browser pointer along a curved, minimum-jerk path with tremor, reaction time,
overshoot and correction. The platform collector alone owns sampling.

What this module is *not*
-------------------------
Source labels are assigned by trusted tickets; this input module does not
declare actor identity in browser requests.
Everything here exists to produce a continuous browser movement; it does not
set or compensate the research sampling interval.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import string
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace

Point = tuple[float, float]

# Private device-model constants. The platform collector independently owns
# sampling (currently one pointer position every 100 ms). This dispatch cadence merely
# gives the browser a continuous route to observe and is not caller-configurable.
_POINTER_DISPATCH_HZ = 56.0
_POINTER_TREMOR_PX = 0.42
_FRAME_INTERVAL_JITTER = 0.0
_REACTION_SCALE = 1.0
_WHEEL_NOTCH_PX = 100.0
_IDLE_DRIFT_RADIUS_X = 26.0
_IDLE_DRIFT_RADIUS_Y = 17.0


@dataclass(frozen=True)
class MovementResult:
    """Outcome returned to the upper layer after a pointer operation."""

    success: bool
    target: Point
    final_position: Point
    duration_seconds: float
    emitted_events: int
    reason: str = ""

    def raise_for_failure(self) -> "MovementResult":
        if not self.success:
            raise RuntimeError(f"pointer operation failed: {self.reason or 'unknown'}")
        return self


@dataclass(frozen=True)
class HumanizationProfile:
    """Small public behaviour contract shared by Script and Agent drivers.

    Callers choose pace and a few micro-action probabilities. Route shape,
    dispatch cadence, device noise and pixel handling remain internal.
    """

    name: str = "balanced"
    movement_speed: float = 1.0
    overshoot_probability: float = 0.28
    typing_speed: float = 1.0
    long_pause_probability: float = 0.06
    scroll_speed: float = 1.0
    idle_drift_probability: float = 0.72
    chinese_typing_variation: bool = False

    def __post_init__(self) -> None:
        ranges = {
            "movement_speed": (0.25, 4.0), "overshoot_probability": (0.0, 1.0),
            "typing_speed": (0.25, 4.0), "long_pause_probability": (0.0, 0.5),
            "scroll_speed": (0.25, 4.0), "idle_drift_probability": (0.0, 1.0),
        }
        for field, (low, high) in ranges.items():
            value = float(getattr(self, field))
            if not low <= value <= high:
                raise ValueError(f"{field} must be between {low} and {high}")
        if not self.name or len(self.name) > 40:
            raise ValueError("profile name must contain 1-40 characters")

    @classmethod
    def preset(cls, name: str) -> "HumanizationProfile":
        presets = {
            "balanced": cls(),
            "careful": cls(name="careful", movement_speed=0.75,
                           typing_speed=0.82, scroll_speed=0.8),
            "fast": cls(name="fast", movement_speed=1.35,
                        typing_speed=1.3, scroll_speed=1.25),
        }
        try:
            return presets[name]
        except KeyError as exc:
            raise ValueError(f"unknown humanization preset: {name}") from exc

    def with_overrides(self, **values: bool | float | str | None) -> "HumanizationProfile":
        return replace(self, **{key: value for key, value in values.items() if value is not None})

    def as_dict(self) -> dict[str, bool | float | str]:
        return asdict(self)

    def fingerprint(self) -> str:
        canonical = json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def chinese_typing_variation_from_env(prefix: str = "TRACECART_INPUT_") -> bool:
        name = prefix + "CHINESE_TYPING_VARIATION"
        raw = os.environ.get(name, "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"", "0", "false", "no", "off"}:
            return False
        raise ValueError(f"{name} must be true or false")

    @classmethod
    def from_env(cls, prefix: str = "TRACECART_INPUT_") -> "HumanizationProfile":
        internal_suffixes = (
            "POINTER_HZ", "TREMOR_PX", "FRAME_JITTER", "REACTION_SCALE",
            "WHEEL_NOTCH_PX", "IDLE_DRIFT_RADIUS_X", "IDLE_DRIFT_RADIUS_Y",
        )
        forbidden = [prefix + suffix for suffix in internal_suffixes
                     if os.environ.get(prefix + suffix, "").strip()]
        if forbidden:
            raise ValueError(f"{', '.join(forbidden)} are internal movement settings")
        profile_name = os.environ.get(prefix + "PROFILE", "balanced").strip().lower() or "balanced"
        profile = cls.preset(profile_name)
        fields = {
            "movement_speed": "MOVEMENT_SPEED",
            "overshoot_probability": "OVERSHOOT_PROBABILITY",
            "typing_speed": "TYPING_SPEED", "long_pause_probability": "LONG_PAUSE_PROBABILITY",
            "scroll_speed": "SCROLL_SPEED",
            "idle_drift_probability": "IDLE_DRIFT_PROBABILITY",
        }
        overrides: dict[str, float] = {}
        for field, suffix in fields.items():
            raw = os.environ.get(prefix + suffix, "").strip()
            if raw:
                try:
                    overrides[field] = float(raw)
                except ValueError as exc:
                    raise ValueError(f"{prefix + suffix} must be numeric") from exc
        return profile.with_overrides(
            chinese_typing_variation=cls.chinese_typing_variation_from_env(prefix), **overrides,
        )


@dataclass
class _Phase:
    duration: float
    points: list[tuple[float, float]]  # position in CSS px, unquantised
    times: list[float]  # seconds relative to phase start


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _cubic(p0: Point, p1: Point, p2: Point, p3: Point, s: float) -> Point:
    inv = 1.0 - s
    a = inv * inv * inv
    b = 3.0 * inv * inv * s
    c = 3.0 * inv * s * s
    d = s * s * s
    return (
        a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
        a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
    )


def _minimum_jerk(tau: float) -> float:
    """Normalised minimum-jerk position profile: slow start, fast middle, slow end."""
    tau = _clamp(tau, 0.0, 1.0)
    return 10 * tau**3 - 15 * tau**4 + 6 * tau**5


class _PointerPlanner:
    """Builds a timed pointer path between two points.

    The path is a cubic Bezier with a random, bounded sideways bow; motion along
    it follows a minimum-jerk velocity profile; a correlated tremor is added on
    the normal axis so the curve is not mathematically clean.  Long movements
    sometimes overshoot and correct, as ballistic human aiming does.
    """

    def __init__(self, rng: random.Random, profile: HumanizationProfile | None = None) -> None:
        self.rng = rng
        self.profile = profile or HumanizationProfile()

    # -- public API ---------------------------------------------------------
    def plan(self, start: Point, end: Point, *, target_width: float = 80.0,
             speed: float | None = None) -> list[tuple[float, float, float]]:
        """Return ``[(x, y, t), ...]`` in CSS pixels and seconds from start."""
        movement_speed = self.profile.movement_speed if speed is None else float(speed)
        if not 0.25 <= movement_speed <= 4.0:
            raise ValueError("speed must be between 0.25 and 4.0")
        dx, dy = end[0] - start[0], end[1] - start[1]
        distance = math.hypot(dx, dy)
        if distance < 1.5:
            return [(end[0], end[1], 0.0)]
        duration = self._fitts_duration(distance, target_width, movement_speed)
        phases: list[_Phase] = []
        if distance > 240 and self.rng.random() < self.profile.overshoot_probability:
            unit = (dx / distance, dy / distance)
            overshoot = distance * self.rng.uniform(0.015, 0.065)
            peak = (end[0] + unit[0] * overshoot, end[1] + unit[1] * overshoot)
            main_duration = duration * self.rng.uniform(0.72, 0.86)
            phases.append(self._phase(start, peak, main_duration, distance))
            phases.append(self._phase(peak, end, duration - main_duration, distance * 0.1,
                                      settle=self.rng.uniform(0.03, 0.09)))
        else:
            phases.append(self._phase(start, end, duration, distance))
        return self._merge(phases, exact_end=end)

    def click_hold(self) -> float:
        """How long the button stays down, in seconds."""
        return self.rng.uniform(0.055, 0.125) * _REACTION_SCALE

    def hover_before_press(self) -> float:
        return self.rng.uniform(0.05, 0.16) * _REACTION_SCALE

    def reaction_pause(self) -> float:
        return self.rng.uniform(0.12, 0.34) * _REACTION_SCALE

    # -- internals ----------------------------------------------------------
    def _fitts_duration(self, distance: float, width: float, speed: float) -> float:
        index = math.log2(distance / max(width, 1.0) + 1.0)
        duration = (0.085 + 0.128 * index) * self.rng.uniform(0.86, 1.22)
        return _clamp(duration / speed, 0.08, 4.0)

    def _phase(self, start: Point, end: Point, duration: float, distance: float,
               settle: float = 0.0) -> _Phase:
        rng = self.rng
        dx, dy = end[0] - start[0], end[1] - start[1]
        norm = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / norm, dx / norm
        bow1 = rng.gauss(0.0, 0.10) * distance
        bow2 = rng.gauss(0.0, 0.08) * distance
        bow1 = _clamp(bow1, -0.22 * distance, 0.22 * distance)
        bow2 = _clamp(bow2, -0.18 * distance, 0.18 * distance)
        c1 = (start[0] + dx * 0.30 + nx * bow1, start[1] + dy * 0.30 + ny * bow1)
        c2 = (start[0] + dx * 0.70 + nx * bow2, start[1] + dy * 0.70 + ny * bow2)

        frame_count = max(2, int(round(duration * _POINTER_DISPATCH_HZ)))
        intervals = [1.0 + rng.uniform(-_FRAME_INTERVAL_JITTER, _FRAME_INTERVAL_JITTER)
                     for _ in range(frame_count)]
        scale = duration / sum(intervals)
        times: list[float] = []
        elapsed = 0.0
        for gap in intervals:
            times.append(elapsed)
            elapsed += gap * scale
        times.append(duration)

        # Correlated tremor: Ornstein-Uhlenbeck along the normal axis.
        sigma = _POINTER_TREMOR_PX
        tau = 0.09
        phi = rng.gauss(0.0, sigma)
        points: list[tuple[float, float]] = []
        previous = times[0]
        for index, t in enumerate(times):
            dt = max(t - previous, 1e-4)
            decay = math.exp(-dt / tau)
            phi = phi * decay + rng.gauss(0.0, sigma * math.sqrt(1.0 - decay * decay))
            tau_pos = t / duration if duration else 1.0
            s = _minimum_jerk(tau_pos)
            base = _cubic(start, c1, c2, end, s)
            sway = math.sin(t * rng.uniform(2.4, 3.6) + rng.random()) * sigma * 0.6
            points.append((base[0] + nx * (phi + sway), base[1] + ny * (phi + sway)))
            previous = t
        if settle:
            times = [t + settle for t in times]
        points[-1] = end
        return _Phase(duration + settle, points, times)

    def _merge(self, phases: list[_Phase], *, exact_end: Point) -> list[tuple[float, float, float]]:
        merged: list[tuple[float, float, float]] = []
        offset = 0.0
        for phase in phases:
            for (x, y), t in zip(phase.points, phase.times):
                merged.append((x, y, offset + t))
            offset = merged[-1][2]
        if merged:
            merged[-1] = (exact_end[0], exact_end[1], merged[-1][2])
        return merged


class _Quantiser:
    """Snap CSS coordinates to the physical pixel grid, as a real mouse does."""

    def __init__(self, dpr: float) -> None:
        self.dpr = dpr if dpr and dpr > 0 else 1.0

    def __call__(self, x: float, y: float) -> Point:
        dpr = self.dpr
        return (round(x * dpr) / dpr, round(y * dpr) / dpr)


class _Timeline:
    """Shared pacing logic: sleep until the next sample deadline, then dispatch.

    Windows ``time.sleep`` is accurate to ~0.2 ms on Python 3.12, so a pure sleep
    is used when the remaining wait is comfortable and a short spin covers the
    last millisecond.  This keeps the delivered cadence within a frame of the
    schedule without burning a full core.
    """

    @staticmethod
    def remaining(deadline: float) -> float:
        return deadline - time.perf_counter()

    @staticmethod
    def spin_until(deadline: float) -> None:
        while time.perf_counter() < deadline:
            pass


class HumanInput:
    """Synchronous driver used by the Playwright script runner."""

    def __init__(self, page, *, profile: HumanizationProfile | None = None,
                 seed: int | None = None) -> None:
        self.page = page
        self.profile = profile or HumanizationProfile()
        self.rng = random.Random(seed)
        self.planner = _PointerPlanner(self.rng, self.profile)
        dpr = 1.0
        try:
            dpr = float(page.evaluate("() => window.devicePixelRatio || 1"))
        except Exception:
            pass
        self.quantise = _Quantiser(dpr)
        self.position: Point = (self.rng.uniform(200, 900), self.rng.uniform(180, 620))

    # -- low level ----------------------------------------------------------
    def _emit(self, x: float, y: float) -> None:
        self.page.mouse.move(x, y)

    def pause(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    def move_to(self, x: float, y: float, *, speed: float | None = None) -> MovementResult:
        """Plan and execute a route, returning success information to the caller."""
        return self._move_to(x, y, speed=speed, target_width=60.0)

    def _move_to(self, x: float, y: float, *, speed: float | None,
                 target_width: float) -> MovementResult:
        start = self.position
        target = self.quantise(x, y)
        samples = self.planner.plan(start, target, target_width=target_width, speed=speed)
        started = time.perf_counter()
        last = self.position
        emitted = 0
        try:
            for px, py, at in samples:
                deadline = started + at
                remaining = deadline - time.perf_counter()
                if remaining > 0.002:
                    time.sleep(remaining - 0.001)
                _Timeline.spin_until(started + at)
                point = self.quantise(px, py)
                if point == last:
                    continue
                self._emit(*point)
                emitted += 1
                last = point
        except Exception as exc:
            self.position = last
            return MovementResult(False, target, last, time.perf_counter() - started,
                                  emitted, type(exc).__name__)
        self.position = target
        return MovementResult(True, target, self.position, time.perf_counter() - started, emitted)

    def click_here(self) -> None:
        self.pause(self.planner.hover_before_press())
        self.page.mouse.down()
        self.pause(self.planner.click_hold())
        self.page.mouse.up()

    def click_at(self, x: float, y: float, *, speed: float | None = None) -> MovementResult:
        return self._click_at(x, y, speed=speed, target_width=48.0)

    def _click_at(self, x: float, y: float, *, speed: float | None,
                  target_width: float) -> MovementResult:
        result = self._move_to(x, y, speed=speed, target_width=target_width)
        if not result.success:
            return result
        try:
            self.click_here()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    def double_click_at(self, x: float, y: float, *, speed: float | None = None) -> MovementResult:
        """Move once, then emit a human-paced double click at the target."""
        result = self.click_at(x, y, speed=speed)
        if not result.success:
            return result
        try:
            self.pause(self.rng.uniform(0.08, 0.16) * _REACTION_SCALE)
            self.click_here()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    # -- element level ------------------------------------------------------
    def _visible_box(self, locator):
        locator.wait_for(state="visible", timeout=15_000)
        try:
            locator.scroll_into_view_if_needed(timeout=5_000)
        except Exception:
            pass
        return locator.bounding_box()

    def _hits(self, locator, x: float, y: float) -> bool:
        try:
            return bool(locator.evaluate(
                "(el, p) => { const hit = document.elementFromPoint(p.x, p.y);"
                " return !!hit && el.contains(hit); }",
                {"x": x, "y": y},
            ))
        except Exception:
            return False

    def _pick_point(self, box: dict) -> Point:
        width, height = box["width"], box["height"]
        margin_x = min(6.0, width * 0.18)
        margin_y = min(6.0, height * 0.18)
        return (
            self.rng.uniform(box["x"] + margin_x, box["x"] + width - margin_x),
            self.rng.uniform(box["y"] + margin_y, box["y"] + height - margin_y),
        )

    def click(self, locator, *, speed: float | None = None) -> MovementResult:
        box = self._visible_box(locator)
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise RuntimeError("element has no clickable box")
        point: Point | None = None
        for _ in range(4):
            candidate = self._pick_point(box)
            if self._hits(locator, *candidate):
                point = candidate
                break
        if point is None:
            point = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        point = self.quantise(*point)
        if not self._hits(locator, *point) or not locator.is_enabled():
            return MovementResult(False, point, self.position, 0.0, 0, "target not actionable")
        width = min(box["width"], box["height"], 80.0)
        result = self._move_to(
            point[0], point[1], speed=speed, target_width=max(width, 16.0),
        )
        if not result.success:
            return result
        if not self._hits(locator, *point) or not locator.is_enabled():
            return replace(result, success=False, reason="target changed after pointer movement")
        try:
            self.click_here()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    def hover(self, locator, *, speed: float | None = None) -> MovementResult:
        box = self._visible_box(locator)
        if not box:
            raise RuntimeError("element has no hover box")
        point = self._pick_point(box)
        return self._move_to(
            point[0], point[1], speed=speed,
            target_width=max(min(box["width"], box["height"], 60.0), 12.0),
        )

    def type_text(self, locator, text: str) -> None:
        """Click the field and type at human speed.

        Chinese text goes through the CDP IME path so the page sees the same
        ``compositionstart/update/end`` + ``input`` event sequence a real pinyin
        input method produces.  ASCII text is typed one key at a time.
        """
        self.click(locator).raise_for_failure()
        self.pause(self.rng.uniform(0.09, 0.26) / self.profile.typing_speed)
        self.type_into_focused(text)

    def type_into_focused(self, text: str) -> None:
        """Type ``text`` into the currently focused element, IME for CJK."""
        for run, is_cjk in _split_text_runs(text):
            if is_cjk:
                self._type_chinese_run(run)
            else:
                for index, char in enumerate(run):
                    self.page.keyboard.type(char)
                    self.pause(self.rng.uniform(0.055, 0.185) / self.profile.typing_speed)
                    if index and self.rng.random() < self.profile.long_pause_probability:
                        self.pause(self.rng.uniform(0.28, 0.75) / self.profile.typing_speed)

    def _type_chinese_run(self, run: str) -> None:
        _type_chinese_sync(self.page, run, self.profile, self.rng, self.pause)

    def press(self, keys: str) -> None:
        self.pause(self.rng.uniform(0.04, 0.14) * _REACTION_SCALE)
        self.page.keyboard.press(keys)

    def select_option(self, locator, *, label: str) -> None:
        self.hover(locator).raise_for_failure()
        self.pause(self.rng.uniform(0.08, 0.22) * _REACTION_SCALE)
        try:
            locator.select_option(label=label)
        except Exception:
            locator.select_option(value=label)

    def wheel(self, delta_y: float) -> None:
        """Scroll the way a notched mouse wheel does: several small bursts."""
        notch = _WHEEL_NOTCH_PX
        remaining = delta_y
        direction = 1.0 if delta_y >= 0 else -1.0
        while abs(remaining) > 1:
            step = min(abs(remaining), notch * self.rng.uniform(0.85, 1.15))
            self.page.mouse.wheel(0, direction * step)
            remaining -= direction * step
            self.pause(self.rng.uniform(0.035, 0.11) / self.profile.scroll_speed)

    def idle(self, seconds: float, *, drift: bool = True) -> None:
        """Wait like a reader: occasional small hand movements, not frozen silence.

        The human arm spends most of a dwell time with the pointer resting but
        makes short corrective movements every second or so; a perfectly still
        pointer during a 4 s read is itself a signal.
        """
        if seconds <= 0:
            return
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            slice_seconds = min(self.rng.uniform(0.55, 1.35), max(deadline - time.perf_counter(), 0))
            if slice_seconds <= 0:
                break
            self.pause(slice_seconds)
            if (drift and self.rng.random() < self.profile.idle_drift_probability
                    and time.perf_counter() < deadline - 0.12):
                x, y = self.position
                for _ in range(self.rng.choice((1, 1, 2, 3))):
                    self._move_to(x + self.rng.uniform(-_IDLE_DRIFT_RADIUS_X,
                                                       _IDLE_DRIFT_RADIUS_X),
                                  y + self.rng.uniform(-_IDLE_DRIFT_RADIUS_Y,
                                                       _IDLE_DRIFT_RADIUS_Y),
                                  speed=None, target_width=34.0)
                    x, y = self.position
                    self.pause(self.rng.uniform(0.05, 0.22))


class AsyncHumanInput:
    """Asynchronous driver used by the screenshot/semantic agents."""

    def __init__(self, page, *, profile: HumanizationProfile | None = None,
                 seed: int | None = None) -> None:
        self.page = page
        self.profile = profile or HumanizationProfile()
        self.rng = random.Random(seed)
        self.planner = _PointerPlanner(self.rng, self.profile)
        self.quantise = _Quantiser(1.0)
        self.position: Point = (self.rng.uniform(200, 900), self.rng.uniform(180, 620))

    async def initialise(self) -> None:
        try:
            dpr = float(await self.page.evaluate("() => window.devicePixelRatio || 1"))
            self.quantise = _Quantiser(dpr)
        except Exception:
            pass

    async def _async_pause(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def move_to(self, x: float, y: float, *, speed: float | None = None) -> MovementResult:
        """Plan and execute a route, returning success information to the caller."""
        return await self._move_to(x, y, speed=speed, target_width=60.0)

    async def _move_to(self, x: float, y: float, *, speed: float | None,
                       target_width: float) -> MovementResult:
        start = self.position
        target = self.quantise(x, y)
        samples = self.planner.plan(start, target, target_width=target_width, speed=speed)
        loop = asyncio.get_running_loop()
        started = loop.time()
        schedule_start = started
        last = self.position
        emitted = 0
        try:
            for px, py, at in samples:
                remaining = schedule_start + at - loop.time()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                elif remaining < -0.025:
                    schedule_start -= remaining
                point = self.quantise(px, py)
                if point == last:
                    continue
                await self.page.mouse.move(*point)
                emitted += 1
                last = point
        except Exception as exc:
            self.position = last
            return MovementResult(False, target, last, loop.time() - started,
                                  emitted, type(exc).__name__)
        self.position = target
        return MovementResult(True, target, self.position, loop.time() - started, emitted)

    async def click_here(self) -> None:
        await self._async_pause(self.planner.hover_before_press())
        await self.page.mouse.down()
        await self._async_pause(self.planner.click_hold())
        await self.page.mouse.up()

    async def click_at(self, x: float, y: float, *, speed: float | None = None) -> MovementResult:
        return await self._click_at(x, y, speed=speed, target_width=48.0)

    async def _click_at(self, x: float, y: float, *, speed: float | None,
                        target_width: float) -> MovementResult:
        result = await self._move_to(x, y, speed=speed, target_width=target_width)
        if not result.success:
            return result
        try:
            await self.click_here()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    async def double_click_at(self, x: float, y: float,
                              *, speed: float | None = None) -> MovementResult:
        """Move once, then emit a human-paced double click at the target."""
        result = await self.click_at(x, y, speed=speed)
        if not result.success:
            return result
        try:
            await self._async_pause(self.rng.uniform(0.08, 0.16) * _REACTION_SCALE)
            await self.click_here()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    async def wheel(self, delta_y: float) -> None:
        notch = _WHEEL_NOTCH_PX
        remaining = delta_y
        direction = 1.0 if delta_y >= 0 else -1.0
        while abs(remaining) > 1:
            step = min(abs(remaining), notch * self.rng.uniform(0.85, 1.15))
            await self.page.mouse.wheel(0, direction * step)
            remaining -= direction * step
            await self._async_pause(self.rng.uniform(0.035, 0.11) / self.profile.scroll_speed)

    # -- element level ------------------------------------------------------
    def _pick_point(self, box: dict) -> Point:
        width, height = box["width"], box["height"]
        margin_x = min(6.0, width * 0.18)
        margin_y = min(6.0, height * 0.18)
        return (
            self.rng.uniform(box["x"] + margin_x, box["x"] + width - margin_x),
            self.rng.uniform(box["y"] + margin_y, box["y"] + height - margin_y),
        )

    async def _hits(self, locator, x: float, y: float) -> bool:
        try:
            return bool(await locator.evaluate(
                "(el, p) => { const hit = document.elementFromPoint(p.x, p.y);"
                " return !!hit && el.contains(hit); }",
                {"x": x, "y": y},
            ))
        except Exception:
            return False

    async def click(self, locator, *, speed: float | None = None) -> MovementResult:
        await locator.scroll_into_view_if_needed(timeout=5_000)
        box = await locator.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise RuntimeError("element has no clickable box")
        point: Point = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        for _ in range(4):
            candidate = self._pick_point(box)
            if await self._hits(locator, *candidate):
                point = candidate
                break
        width = min(box["width"], box["height"], 80.0)
        point = self.quantise(*point)
        if not await self._hits(locator, *point) or not await locator.is_enabled():
            raise ValueError("目标被遮挡或不可操作，请重新观察页面")
        result = await self._move_to(
            point[0], point[1], speed=speed, target_width=max(width, 16.0),
        )
        if not result.success:
            return result
        await self._async_pause(self.planner.hover_before_press())
        if not await self._hits(locator, *point) or not await locator.is_enabled():
            raise ValueError("指针移动后目标已变化，请重新观察页面")
        try:
            await self.page.mouse.down()
            try:
                await self._async_pause(self.planner.click_hold())
            finally:
                await self.page.mouse.up()
        except Exception as exc:
            return replace(result, success=False, reason=type(exc).__name__)
        return result

    async def hover(self, locator, *, speed: float | None = None) -> MovementResult:
        await locator.scroll_into_view_if_needed(timeout=5_000)
        box = await locator.bounding_box()
        if not box:
            raise RuntimeError("element has no hover box")
        point = self._pick_point(box)
        return await self._move_to(
            point[0], point[1], speed=speed,
            target_width=max(min(box["width"], box["height"], 60.0), 12.0),
        )

    async def type_text(self, locator, text: str) -> None:
        (await self.click(locator)).raise_for_failure()
        await self._async_pause(self.rng.uniform(0.09, 0.26) / self.profile.typing_speed)
        await self.page.keyboard.press("ControlOrMeta+a")
        await self.page.keyboard.press("Backspace")
        await self.type_into_focused(text)

    async def press(self, keys: str) -> None:
        await self._async_pause(self.rng.uniform(0.04, 0.14) * _REACTION_SCALE)
        await self.page.keyboard.press(keys)

    async def select_option(self, locator, *, label: str) -> None:
        (await self.hover(locator)).raise_for_failure()
        await self._async_pause(self.rng.uniform(0.08, 0.22) * _REACTION_SCALE)
        try:
            await locator.select_option(label=label, timeout=5_000)
        except Exception:
            await locator.select_option(value=label, timeout=5_000)

    async def type_keys(self, text: str) -> None:
        """Type into the focused element one key at a time (ASCII only)."""
        for index, char in enumerate(text):
            await self.page.keyboard.type(char)
            await self._async_pause(self.rng.uniform(0.055, 0.185) / self.profile.typing_speed)
            if index and self.rng.random() < self.profile.long_pause_probability:
                await self._async_pause(self.rng.uniform(0.28, 0.75) / self.profile.typing_speed)

    async def type_into_focused(self, text: str) -> None:
        """Type ``text`` into the focused element, IME for CJK, keys for ASCII."""
        for run, is_cjk in _split_text_runs(text):
            if is_cjk:
                await self._type_chinese_run(run)
            else:
                await self.type_keys(run)

    async def _type_chinese_run(self, run: str) -> None:
        try:
            session = await self.page.context.new_cdp_session(self.page)
        except Exception:
            if self.profile.chinese_typing_variation:
                raise RuntimeError("Chinese typing variation requires Chromium IME access")
            await self.page.keyboard.insert_text(run)
            return
        try:
            for action, text, delay in _chinese_typing_steps(run, self.profile, self.rng):
                if action == "backspace":
                    await self.page.keyboard.press("Backspace")
                else:
                    for method, params in _chinese_cdp_commands(action, text):
                        await session.send(method, params)
                await self._async_pause(delay)
        finally:
            try:
                await session.detach()
            except Exception:
                pass

    async def idle(self, seconds: float, *, drift: bool = True) -> None:
        if seconds <= 0:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0.01:
                return
            await asyncio.sleep(min(self.rng.uniform(0.55, 1.35), remaining))
            if (loop.time() >= deadline - 0.12 or not drift
                    or self.rng.random() >= self.profile.idle_drift_probability):
                continue
            x, y = self.position
            for _ in range(self.rng.choice((1, 1, 2, 3))):
                await self._move_to(x + self.rng.uniform(-_IDLE_DRIFT_RADIUS_X,
                                                         _IDLE_DRIFT_RADIUS_X),
                                    y + self.rng.uniform(-_IDLE_DRIFT_RADIUS_Y,
                                                         _IDLE_DRIFT_RADIUS_Y),
                                    speed=None, target_width=34.0)
                x, y = self.position
                await self._async_pause(self.rng.uniform(0.05, 0.22))


_CJK_RANGE = (
    ("\u3400", "\u4dbf"), ("\u4e00", "\u9fff"), ("\uf900", "\ufaff"),
    ("\U00020000", "\U0002a6df"), ("\U0002a700", "\U0002ee5f"),
    ("\U0002f800", "\U0002fa1f"), ("\U00030000", "\U000323af"),
)


def _is_cjk(char: str) -> bool:
    return any(low <= char <= high for low, high in _CJK_RANGE)


def _split_text_runs(text: str) -> list[tuple[str, bool]]:
    runs: list[tuple[str, bool]] = []
    for char in text:
        is_cjk = _is_cjk(char)
        if runs and runs[-1][1] == is_cjk:
            runs[-1] = (runs[-1][0] + char, is_cjk)
        else:
            runs.append((char, is_cjk))
    return runs


def _han_typing_segments(run: str, rng: random.Random) -> Iterator[tuple[str, bool]]:
    start = 0
    for block_start in range(0, len(run) - 9, 10):
        if rng.random() < 0.10:
            offset = block_start + rng.randrange(8)
            if offset > start:
                yield run[start:offset], False
            wrong = "".join(rng.choice("的一是在不了有和这".replace(char, ""))
                            for char in run[offset:offset + 3])
            yield wrong, True
            start = offset
    yield run[start:], False


def _chinese_typing_steps(run: str, profile: HumanizationProfile,
                          rng: random.Random) -> Iterator[tuple[str, str, float]]:
    """Grow Chinese candidates and simulate the pinyin keystrokes used to compose them."""
    varied = profile.chinese_typing_variation
    if varied:
        from pypinyin import lazy_pinyin

        spellings = iter(lazy_pinyin(run, errors=list))
        # Candidate mistakes and spelling mistakes use separate random streams.
        segments = _han_typing_segments(run, random.Random(rng.getrandbits(64)))
        pinyin_rng = random.Random(rng.getrandbits(64))
    else:
        segments = [(run, False)]

    speed = profile.typing_speed
    slow = rng.choice((True, False)) if varied else False
    remaining = 0
    for segment, is_typo in segments:
        for end in range(1, len(segment) + 1):
            if varied:
                if remaining == 0:
                    slow = not slow
                    remaining = rng.randint(1, 3)
                delay = rng.uniform(0.20, 0.36) if slow else rng.uniform(0.04, 0.09)
                remaining -= 1
            else:
                delay = rng.uniform(0.055, 0.19)
            delay /= speed
            if varied and not is_typo:
                spelling = next(spellings)
                if spelling.isascii() and spelling.isalpha():
                    delay /= len(spelling) + 1
                    prefix = segment[:end - 1]
                    for index, letter in enumerate(spelling):
                        entered = prefix + spelling[:index]
                        if pinyin_rng.random() < 0.005:
                            wrong = pinyin_rng.choice(string.ascii_lowercase.replace(letter, ""))
                            yield "pinyin_key", wrong, 0.0
                            yield "compose", entered + wrong, delay
                            yield "pinyin_key", "Backspace", 0.0
                            yield "compose", entered, rng.uniform(0.06, 0.15) / speed
                        yield "pinyin_key", letter, 0.0
                        yield "compose", entered + letter, delay
            yield "compose", segment[:end], delay
        yield "commit", segment, rng.uniform(0.12, 0.4) / speed
        if is_typo:
            for _ in segment:
                yield "backspace", "", rng.uniform(0.06, 0.15) / speed


def _chinese_cdp_commands(action: str, text: str) -> Iterator[tuple[str, dict]]:
    if action == "commit":
        yield "Input.insertText", {"text": text}
    elif action == "pinyin_key":
        code = text if text == "Backspace" else "Key" + text.upper()
        for event_type in ("rawKeyDown", "keyUp"):
            yield "Input.dispatchKeyEvent", {
                "type": event_type, "key": "Process", "code": code, "windowsVirtualKeyCode": 229,
            }
    else:
        # Chromium measures composition selection offsets in UTF-16 code units.
        end = len(text.encode("utf-16-le")) // 2
        yield "Input.imeSetComposition", {"text": text, "selectionStart": end, "selectionEnd": end}


def _type_chinese_sync(page, run: str, profile: HumanizationProfile,
                       rng: random.Random, pause: Callable[[float], None]) -> None:
    try:
        session = page.context.new_cdp_session(page)
    except Exception:
        if profile.chinese_typing_variation:
            raise RuntimeError("Chinese typing variation requires Chromium IME access")
        page.keyboard.insert_text(run)
        return
    try:
        for action, text, delay in _chinese_typing_steps(run, profile, rng):
            if action == "backspace":
                page.keyboard.press("Backspace")
            else:
                for method, params in _chinese_cdp_commands(action, text):
                    session.send(method, params)
            pause(delay)
    finally:
        try:
            session.detach()
        except Exception:
            pass


class StockInput:
    """Teleport-and-click driver for the control (non-humanised) script arm.

    Mirrors the ``HumanInput`` interface so the same business flow runs either
    way, but performs every pointer action in a single jump — the classic
    Playwright behaviour that leaves only one pointer move per click.  This is
    the arm used to quantify how much of the classifier's signal came from
    sampling density alone.
    """

    def __init__(self, page, *, profile: HumanizationProfile | None = None,
                 seed: int | None = None) -> None:
        self.page = page
        self.profile = profile or HumanizationProfile()
        self.rng = random.Random(seed)

    def click(self, locator) -> None:
        locator.click()

    def hover(self, locator) -> None:
        locator.hover()

    def type_text(self, locator, text: str) -> None:
        runs = _split_text_runs(text) if self.profile.chinese_typing_variation else []
        if not any(is_cjk for _, is_cjk in runs):
            locator.fill(text)
            return
        locator.fill("")
        for run, is_cjk in runs:
            if is_cjk:
                _type_chinese_sync(self.page, run, self.profile, self.rng, time.sleep)
            else:
                self.page.keyboard.insert_text(run)

    def press(self, keys: str) -> None:
        self.page.keyboard.press(keys)

    def select_option(self, locator, *, label: str) -> None:
        try:
            locator.select_option(label=label)
        except Exception:
            locator.select_option(value=label)

    def wheel(self, delta_y: float) -> None:
        self.page.mouse.wheel(0, delta_y)

    def idle(self, seconds: float) -> None:
        self.page.wait_for_timeout(int(max(0.0, seconds) * 1000))


def create_sync_humanized_input(page, *, profile: HumanizationProfile | None = None,
                                seed: int | None = None) -> HumanInput:
    """Public Script entry point for the shared humanized interaction layer."""
    return HumanInput(page, profile=profile, seed=seed)


async def create_async_humanized_input(page, *, profile: HumanizationProfile | None = None,
                                       seed: int | None = None) -> AsyncHumanInput:
    """Public Agent entry point; initialise browser-dependent state before use."""
    driver = AsyncHumanInput(page, profile=profile, seed=seed)
    await driver.initialise()
    return driver
