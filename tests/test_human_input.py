import os
import random
import inspect
import unittest
from dataclasses import fields
from unittest.mock import AsyncMock, Mock, patch

from tracecart_common.browser_actions import AgentAction, execute_action
from tracecart_common.config import RunnerConfig
from tracecart_common.human_input import (
    HumanInput,
    HumanizationProfile,
    MovementResult,
    _PointerPlanner,
    _chinese_typing_steps,
)


class FakeMouse:
    def __init__(self, fail=False):
        self.fail = fail
        self.moves = []

    def move(self, x, y):
        if self.fail:
            raise RuntimeError("device unavailable")
        self.moves.append((x, y))


class FakePage:
    def __init__(self, fail=False):
        self.mouse = FakeMouse(fail)

    def evaluate(self, _script):
        return 1


class HumanizationProfileTests(unittest.TestCase):
    def test_presets_are_ordered_by_movement_speed(self):
        careful = HumanizationProfile.preset("careful")
        balanced = HumanizationProfile.preset("balanced")
        fast = HumanizationProfile.preset("fast")
        self.assertLess(careful.movement_speed, balanced.movement_speed)
        self.assertLess(balanced.movement_speed, fast.movement_speed)

    def test_invalid_override_fails_before_browser_start(self):
        with self.assertRaisesRegex(ValueError, "movement_speed"):
            HumanizationProfile().with_overrides(movement_speed=0.01)

    def test_same_seed_produces_same_trajectory(self):
        profile = HumanizationProfile.preset("balanced")
        first = _PointerPlanner(random.Random(42), profile).plan((10, 20), (700, 500))
        second = _PointerPlanner(random.Random(42), profile).plan((10, 20), (700, 500))
        self.assertEqual(first, second)
        self.assertEqual(first[-1][:2], (700, 500))

    def test_speed_changes_duration_without_changing_target(self):
        slow = HumanizationProfile(movement_speed=0.5, overshoot_probability=0)
        fast = HumanizationProfile(movement_speed=2.0, overshoot_probability=0)
        slow_path = _PointerPlanner(random.Random(7), slow).plan((0, 0), (600, 300))
        fast_path = _PointerPlanner(random.Random(7), fast).plan((0, 0), (600, 300))
        self.assertLess(fast_path[-1][2], slow_path[-1][2])
        self.assertEqual(fast_path[-1][:2], slow_path[-1][:2])

    def test_fingerprint_tracks_behavior_configuration(self):
        base = HumanizationProfile()
        changed = base.with_overrides(typing_speed=1.2)
        self.assertEqual(base.fingerprint(), HumanizationProfile().fingerprint())
        self.assertNotEqual(base.fingerprint(), changed.fingerprint())
        self.assertNotEqual(base.fingerprint(), base.with_overrides(chinese_typing_variation=True).fingerprint())

    def test_chinese_variation_can_produce_each_error_independently(self):
        profile = HumanizationProfile(chinese_typing_variation=True)
        text = "广州市海珠区科技产业园"
        for seed, han_deletions, pinyin_deletions in [(0, 3, 0), (2, 0, 0), (8, 0, 1), (36, 3, 1)]:
            with self.subTest(seed=seed):
                steps = list(_chinese_typing_steps(text, profile, random.Random(seed)))
                self.assertEqual(sum(action == "backspace" for action, _, _ in steps), han_deletions)
                self.assertEqual(sum((action, value) == ("pinyin_key", "Backspace")
                                     for action, value, _ in steps), pinyin_deletions)
                committed = ""
                for action, value, _ in steps:
                    if action == "commit":
                        committed += value
                    elif action == "backspace":
                        self.assertNotEqual(committed, text[:len(committed)])
                        committed = committed[:-1]
                self.assertEqual(committed, text)

    def test_chinese_variation_in_short_runs_only_samples_pinyin_errors(self):
        profile = HumanizationProfile(chinese_typing_variation=True)
        steps = list(_chinese_typing_steps("广州市海珠区", profile, random.Random(15)))
        self.assertNotIn("backspace", [action for action, _, _ in steps])
        self.assertIn(("pinyin_key", "Backspace"), [(action, value) for action, value, _ in steps])

    def test_chinese_variation_can_correct_three_han_characters_in_each_block(self):
        profile = HumanizationProfile(chinese_typing_variation=True)
        steps = list(_chinese_typing_steps("广州市海珠区科技产业园" * 2, profile, random.Random(146)))
        self.assertEqual(sum(action == "backspace" for action, _, _ in steps), 6)

    def test_chinese_variation_is_disabled_by_default(self):
        text = "广州市海珠区"
        steps = list(_chinese_typing_steps(text, HumanizationProfile(), random.Random(1)))
        self.assertEqual([value for action, value, _ in steps if action != "compose"], [text])

    def test_public_profile_contains_only_behavior_settings(self):
        self.assertEqual(
            {item.name for item in fields(HumanizationProfile)},
            {
                "name", "movement_speed", "typing_speed", "scroll_speed",
                "overshoot_probability", "long_pause_probability",
                "idle_drift_probability", "chinese_typing_variation",
            },
        )

    def test_public_move_contract_hides_device_implementation_settings(self):
        move_parameters = set(inspect.signature(HumanInput.move_to).parameters)
        wheel_parameters = set(inspect.signature(HumanInput.wheel).parameters)
        self.assertEqual(move_parameters, {"self", "x", "y", "speed"})
        self.assertEqual(wheel_parameters, {"self", "delta_y"})

    def test_internal_dispatch_settings_are_rejected_from_environment(self):
        with patch.dict(os.environ, {"TRACECART_INPUT_POINTER_HZ": "60"}, clear=True):
            with self.assertRaisesRegex(ValueError, "internal movement settings"):
                HumanizationProfile.from_env()

    def test_move_returns_structured_success(self):
        driver = HumanInput(FakePage(), seed=9)
        result = driver.move_to(driver.position[0] + 8, driver.position[1] + 4, speed=4)
        self.assertIsInstance(result, MovementResult)
        self.assertTrue(result.success)
        self.assertEqual(result.final_position, result.target)
        self.assertGreater(result.emitted_events, 0)

    def test_move_returns_failure_without_hiding_partial_position(self):
        driver = HumanInput(FakePage(fail=True), seed=9)
        result = driver.move_to(driver.position[0] + 8, driver.position[1] + 4, speed=4)
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "RuntimeError")

    def test_click_does_not_press_when_target_moves_under_the_pointer(self):
        driver = HumanInput(FakePage(), seed=9)
        locator = Mock()
        locator.bounding_box.return_value = {"x": 300, "y": 250, "width": 40, "height": 30}
        locator.evaluate.side_effect = [True, True, False]
        with patch.object(driver, "click_here") as press:
            result = driver.click(locator, speed=4)
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "target changed after pointer movement")
        press.assert_not_called()

    def test_agent_config_reads_shared_input_contract(self):
        env = {
            "TRACECART_BASE_URL": "https://shop.example",
            "TRACECART_AGENT_API_KEY": "secret",
            "MODEL": "model-a",
            "TRACECART_INPUT_PROFILE": "FAST",
            "TRACECART_INPUT_MOVEMENT_SPEED": "1.6",
            "TRACECART_INPUT_TYPING_SPEED": "1.4",
            "TRACECART_INPUT_CHINESE_TYPING_VARIATION": "1",
            "TRACECART_INPUT_SEED": "31415",
        }
        with patch.dict(os.environ, env, clear=True):
            config = RunnerConfig.from_env("MODEL")
        self.assertEqual(config.humanization_profile.name, "fast")
        self.assertEqual(config.humanization_profile.movement_speed, 1.6)
        self.assertEqual(config.humanization_profile.typing_speed, 1.4)
        self.assertTrue(config.humanization_profile.chinese_typing_variation)
        self.assertEqual(config.humanization_seed, 31415)


class AgentInputRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_text_uses_cjk_capable_shared_method(self):
        human = AsyncMock()
        await execute_action(None, AgentAction("type", {"text": "广州 A1"}), human=human)
        human.type_into_focused.assert_awaited_once_with("广州 A1")
        human.type_keys.assert_not_called()

    async def test_agent_double_click_uses_public_shared_method(self):
        human = AsyncMock()
        human.double_click_at.return_value = MovementResult(
            True, (100, 200), (100, 200), 0.1, 5,
        )
        await execute_action(
            None, AgentAction("double_click", {"x": 100, "y": 200}), human=human,
        )
        human.double_click_at.assert_awaited_once_with(100, 200)


if __name__ == "__main__":
    unittest.main()
