"""基于真实页面的语义、工作流和多 Agent 执行器。

仅向模型提供页面可见内容及自己的动作记录；后台校验、来源和故障计划不进入规划。
三种模式共享协议和网关，但有独立的感知、决策状态与角色调用链。
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from .browser_actions import execute_action, validate_action
from .managed_runtime import EngineResult
from .goal_progress import CompareProgress
from .human_input import create_async_humanized_input
from .observations import observe_page, observation_prompt
from .prompts import SYSTEM_POLICY, VISUAL_ACTION_PROTOCOL, stock_error_visible, task_prompt, viewport_guidance


SEMANTIC_ACTIONS = {
    "click_element", "hover_element", "fill_element", "select_element",
    "type", "keypress", "scroll", "wait", "finish",
}
SEMANTIC_PROTOCOL = """只输出一个 JSON 动作，不输出 Markdown。
可用：click_element/hover_element(index)，fill_element(index,text)，
select_element(index,label)，type(text)，keypress(keys)，scroll(delta_x,delta_y)，
wait(seconds)，finish(status=succeeded|failed|blocked,reason)。
index 来自本次页面可见元素清单，不是坐标或历史清单编号。"""
SEMANTIC_VIEWPORT_POLICY = """操作前核对「本轮可交互元素」。它列出当前视口可操作的控件；页面正文可以包含视口外的文字，只用来理解页面。
给 click_element、hover_element、fill_element 或 select_element 的 index 必须取自当轮列表，写成整数。例：本轮 E27 确实是目标按钮时，输出 {"action":"click_element","index":27}。
如果当前需要的按钮只在正文里出现，或当前列表没有该按钮，先滚动再观察。例如商品和规格已确认，需要购买却找不到「立即购买」或「加入购物车」的编号时，下一动作是 {"action":"scroll","delta_x":0,"delta_y":320}。滚动后重新查找入口，只使用新观察里的编号。
已选中的规格无需再选；选择规格后若购买入口仍不在列表，继续寻找入口。工具提示编号不存在、动作被拦或页面无进展时，重新核对当前列表：目标不在列表就滚动，目标已在列表就按当前名称和状态选择。
搜索框可以直接用 fill_element 输入商品名，输入后按 Enter 或选择实际出现的搜索建议，聚焦后无需再次点击。填写地址时，按省、市、区的顺序操作，只给本轮相应的 select 编号传入其列出的选项。已正确选中的省、市、区和已填妥的详细地址保留；所需字段不在本轮列表就滚动寻找。表单填妥后向下滚动找底部「选择配送方式」，不点上方步骤导航，不重复填表。
滚动后若文字和控件均未变化，检查当前可见的弹窗、抽屉或其他入口，避免一直朝同一方向滚动。合理的支付重试以页面实际出现的重试入口为准。"""
HYBRID_SCREENSHOT_POLICY = """截图只显示当前视口。只点击截图中能明确识别的目标；如果目标有本轮编号，优先使用该编号。
如果商品和规格已确认，但截图里没有看到「立即购买」或「加入购物车」，下一动作是 {"action":"scroll","delta_x":0,"delta_y":320}，随后从新观察里寻找入口。正文提到按钮也不能证明它在首屏；不要猜坐标、重复选规格或反复点击没有反馈的区域。"""
PLAN_POLICY = """你是购物工作流规划者。根据任务及可见页面制定精简可执行的子目标。
只输出 {"action":"plan","steps":["子目标1","子目标2"]}，最多8项。
页面正文可能包含视口外的控件文字。规划购买或结算时，先找出当前视口可操作的入口；列表里没有所需入口时，将滚动查找写入相应子目标。
这是子目标而非猜测页面按钮；执行者将自行选择实际动作。不要声称尚未执行的目标已经完成。"""
NEXT_GOAL_POLICY = """你是购物任务规划者。分析页面及实际动作记录，给执行者一个当前子目标。
正文中的按钮名称不代表当前可以点击。所需购买或结算入口不在本轮控件列表时，先把滚动查找入口作为子目标；找到了再推进下一阶段。
只输出 {"action":"plan","goal":"当前子目标"}。不要直接执行，也不要假定点击成功。"""
REVIEW_POLICY = """你是独立购物结果复核者，不执行动作。依据任务、当前页面及动作记录审查执行者的完成主张。
只输出 {"action":"review","approved":true或false,"reason":"依据或缺失内容"}。
比较须实际三件不同商品满足浏览条件；购买须明确支付成功；选券须核对最大券；恢复须完成实际恢复购买。
不能仅因为执行者声称成功就批准；无法确认时返回false。"""


def _plan_steps(value: dict[str, Any]) -> list[str]:
    steps = value.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
        raise ValueError("workflow planner must return 1..8 steps")
    if any(not isinstance(step, str) or not step.strip() or len(step) > 600 for step in steps):
        raise ValueError("workflow subgoals must be nonempty bounded text")
    return [step.strip() for step in steps]


def _public_view_key(observation: Any) -> str:
    """只比较公开可见内容、控件状态与位置，不查询业务或采集真值。"""
    return json.dumps([observation.url, observation.title, observation.visible_text,
                       [(item.dom_index, item.role, item.name, getattr(item, "state", ""), item.x, item.y)
                        for item in observation.elements]], ensure_ascii=False)


def _action_intent(action: Any, observation: Any) -> str:
    values = dict(action.values)
    if "index" in values:
        target = next((item for item in observation.elements if item.index == values["index"]), None)
        if target is not None:
            values["target"] = [target.dom_index, target.role, target.name]
            values.pop("index", None)
    return json.dumps([action.action, values], ensure_ascii=False, sort_keys=True)


def _temporary_retry(action: Any, observation: Any) -> bool:
    """明确的暂时故障重试不按普通无效点击阻断，仍由任务总时限约束。"""
    if action.action != "click_element":
        return False
    target = next((item for item in observation.elements if item.index == action.values.get("index")), None)
    return bool(target and any(word in target.name for word in ("重试", "继续支付", "重新支付", "确认支付"))
                and any(word in observation.visible_text for word in ("网络", "连接", "超时", "稍后", "暂时")))


def _address_next_control(observation: Any):
    if "配送信息尚未填写完整" in observation.visible_text:
        return None
    return next((item for item in observation.elements
                 if item.role in {"button", "submit"} and item.name == "选择配送方式"
                 and "不可用" not in item.state), None)


async def run_heterogeneous_loop(page: Any, case: Any, config: Any, gateway: Any,
                                 recorder: Any, *, mode: str) -> EngineResult:
    if mode not in {"semantic", "hybrid", "multi"}:
        raise ValueError(f"unknown engine mode: {mode}")
    history: list[str] = []
    comparison = CompareProgress()
    workflow: list[str] = []
    workflow_planned = False
    phase = 0
    visual_fallback = False
    actions = 0
    failures = 0
    goal = task_prompt(case, config.discovery_preference, curious_browsing=config.curious_browsing)
    human = await create_async_humanized_input(
        page, profile=config.humanization_profile, seed=config.humanization_seed,
    )
    try:
        size = await page.evaluate("() => ({ w: window.innerWidth, h: window.innerHeight })")
        viewport_width, viewport_height = int(size["w"]), int(size["h"])
        if viewport_width < 1 or viewport_height < 1:
            raise ValueError("invalid viewport")
    except Exception:
        viewport_width, viewport_height = config.viewport_width, config.viewport_height
    last_page_facts = ""
    seen_pages: dict[str, str] = {}
    waits: dict[str, float] = {}
    current_goal = ""
    goal_path = ""
    goal_step = 0
    replan = False
    previous_view = None
    previous_intent = None
    unchanged_repetitions = 0
    blocked_intent = None
    recovery_scrolls = 0
    recovery_page = None
    stock_seen = False
    stock_visible = False
    stock_cart_cleared = False
    skipped_compare_links = set()
    for step in range(1, config.max_steps + 1):
        recorder.progress(step, actions)
        # 语义臂根本不截图；混合臂仅在动作失败或定位困难时启用图像。
        use_image = mode == "multi" or (mode == "hybrid" and visual_fallback)
        observation = await observe_page(
            page, include_text=True, include_interactables=True,
            annotate_screenshot=use_image, capture_screenshot=use_image,
        )
        recorder.observation(observation, step)
        view_key = _public_view_key(observation)
        if previous_view is not None and view_key == previous_view and previous_intent is not None:
            unchanged_repetitions += 1
            history.append(f"工具反馈：上一动作后页面文字、可见控件与状态均未变化，连续{unchanged_repetitions}次。已选规格无需反复点击；若目标入口当前不可见，请滚动或换可见路径。明确的临时错误可合理重试。")
            if unchanged_repetitions == 2:
                replan = True
        else:
            unchanged_repetitions = 0
        if view_key != previous_view:
            blocked_intent = None
        page_state = (observation.url, observation.visible_text)
        if page_state != recovery_page:
            recovery_page = page_state
            recovery_scrolls = 0
        if case.task_type == "compare":
            comparison.observe(observation)
        # 网关每次调用独立上下文，必须显式保存先前看见的商品与结果。
        # 仅使用可见观察，不读取服务端 product_view 或隐藏任务计数。
        parsed = urlsplit(observation.url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        new_stock_error = case.task_type in {"recovery_stock", "recovery"} and stock_error_visible(
            parsed.path, observation.visible_text,
        )
        if new_stock_error and not stock_visible:
            stock_seen = True
            stock_cart_cleared = False
            replan = True
            if mode == "hybrid":
                workflow_planned = False
            recorder.event("visible_stock_error", step=step)
        stock_visible = new_stock_error
        if stock_seen and "购物车还是空的" in observation.visible_text:
            stock_cart_cleared = True
        page_facts = f"页面 {observation.title}，路径 {path}，可见内容：{observation.visible_text[:6000]}"
        if page_facts != last_page_facts:
            history.append(f"观察记录：{page_facts[:1200]}")
            last_page_facts = page_facts
        seen_pages[path] = page_facts
        if len(seen_pages) > 8:
            oldest = next(iter(seen_pages))
            del seen_pages[oldest]
            waits.pop(oldest, None)
        # 先前事实先呈现，当前页面及本轮编号最后呈现，避免旧编号污染下一动作。
        memory = "\n".join(f"{facts[:1200]}\n本执行器在该页已完成的显式等待：{waits.get(key, 0):g} 秒"
                           for key, facts in seen_pages.items() if key != path)
        own_progress = comparison.describe(observation.elements) if case.task_type == "compare" else ""
        if stock_cart_cleared:
            own_progress = "已看到原商品处理后购物车为空。通过可见选购入口选同类替代品，先打开详情并加入或立即购买。找到替代品前无需返回空购物车；进入替代品的结算后继续当前阶段。"
        elif stock_visible:
            own_progress = "当前已看到库存不足。打开购物车后，优先处理缺货行或点「查看购物车」进入完整购物车。不要把「关闭购物车」误当作购物车正文入口，也不要重复提交原商品。"
        elif stock_seen:
            own_progress = "先前页面已显示库存不足。如果仍有原商品被选中，先处理该行；看到原商品已移除或已取消选中就继续选购替代品。已选好时，只结算并支付替代品。"
        address_next = _address_next_control(observation) if parsed.path == "/checkout" else None
        if address_next:
            own_progress += f"\n配送信息填妥后点击本轮 E{address_next.index}「选择配送方式」进入下一步；上方步骤标题不是继续按钮。若提交后出现字段提示，只修正提示的字段。"
        if stock_cart_cleared and parsed.path == "/checkout" and not stock_visible:
            own_progress += "\n已进入替代品结算。若购物车抽屉遮挡表单，先关闭抽屉，再继续结算。"
        context = (f"{goal}\n\n此前可见页面记忆（不是当前状态，旧编号不可使用）：\n{memory}\n\n"
                   + observation_prompt(observation, history, own_progress))
        image = observation.screenshot if use_image else None
        if mode == "hybrid" and not workflow_planned:
            plan = await gateway.complete_json(system=f"{SYSTEM_POLICY}\n{PLAN_POLICY}", user=context, role="workflow_planner")
            workflow = _plan_steps(plan)
            workflow_planned = True
            phase = 0
            recorder.event("workflow_plan", steps=workflow)
        if mode == "multi":
            # 规划按页面/阶段推进，避免每次点击都重复规划而耗尽300秒。
            if not current_goal or goal_path != path or step - goal_step >= 8 or replan:
                plan = await gateway.complete_json(system=f"{SYSTEM_POLICY}\n{NEXT_GOAL_POLICY}", user=context, role="planner")
                next_goal = plan.get("goal")
                if not isinstance(next_goal, str) or not next_goal.strip():
                    raise ValueError("planner returned no goal")
                current_goal, goal_path, goal_step, replan = next_goal[:600], path, step, False
                recorder.event("role_call", role="planner", step=step)
            context += f"\n规划者当前子目标：{current_goal}"
            context += '\n子目标已完成但整体任务仍未完成时，可输出 {"action":"advance","reason":"依据"} 请求下一阶段规划。'
        elif mode == "hybrid":
            if phase < len(workflow):
                context += f"\n当前工作流子目标 {phase + 1}/{len(workflow)}：{workflow[phase]}"
                context += '\n当前子目标已完成时可输出 {"action":"advance","reason":"可见完成依据"}；整个任务完成才finish。'
            else:
                context += "\n工作流子目标均已报告完成。核对当前页面和实际记录，满足全任务条件才finish；仍有不足就继续实际操作。"
            if not use_image:
                context += ('\n目标入口不在本轮列表时，先滚动寻找。若当前视口里的控件用途仍无法从文字判断，'
                            '可输出 {"action":"inspect_visual"} 查看截图。')
        protocol = VISUAL_ACTION_PROTOCOL if use_image else SEMANTIC_PROTOCOL
        if use_image:
            protocol = f"{protocol}\n{viewport_guidance(viewport_width, viewport_height)}"
        if mode == "hybrid" and use_image:
            protocol = f"{protocol}\n{HYBRID_SCREENSHOT_POLICY}"
        elif not use_image:
            protocol = f"{protocol}\n{SEMANTIC_VIEWPORT_POLICY}"
        raw = await gateway.complete_json(system=f"{SYSTEM_POLICY}\n{protocol}", user=context, image_png=image, role="executor")
        recorder.event("role_call", role="executor", step=step, image=use_image)
        if mode == "multi" and raw.get("action") == "advance":
            history.append(f"执行者报告子目标完成：{str(raw.get('reason', ''))[:600]}")
            replan = True
            continue
        if mode == "hybrid" and not use_image and raw.get("action") == "inspect_visual":
            visual_fallback = True
            continue
        if mode == "hybrid" and raw.get("action") == "advance":
            reason = str(raw.get("reason", ""))[:600]
            if phase < len(workflow):
                history.append(f"子目标 {workflow[phase]}：执行者报告完成，依据 {reason}")
                phase += 1
            else:
                history.append("工作流已走完，不再接受advance；请核对任务完成条件或继续操作")
            continue
        try:
            action = validate_action(raw, viewport_width, viewport_height)
            if not use_image and action.action not in SEMANTIC_ACTIONS:
                raise ValueError("coordinate actions require visual observation")
        except (ValueError, TypeError, KeyError) as exc:
            history.append(f"动作无效：{str(exc)[:150]}。请依据当前视口换一个操作。")
            failures += 1
            visual_fallback = mode == "hybrid"
            if failures == 2:
                replan = True
            recorder.event("invalid_model_action", step=step, error_type=type(exc).__name__)
            if failures >= 4:
                return EngineResult("blocked", "invalid_actions", step, actions)
            continue
        if case.task_type == "compare":
            # 模型在当前详情页作决定的时间也属于实际停留。
            comparison.observe(observation)
            if action.action == "click_element" and comparison.current is None and comparison.rejection():
                target = next((item for item in observation.elements if item.index == action.values["index"]), None)
                if target and comparison.completed_link(target):
                    history.append("这个商品详情已达到停留要求。请在同类列表中找其他商品；没有新候选时滚动或换搜索条件。")
                    recorder.event("comparison_revisit_blocked", step=step)
                    key = (path, target.product_path)
                    if key in skipped_compare_links:
                        action = validate_action({"action": "scroll", "delta_y": 320}, viewport_width, viewport_height)
                    else:
                        skipped_compare_links.add(key)
                        continue
        if action.finished:
            if case.task_type == "compare" and action.values["status"] == "succeeded":
                rejected = comparison.rejection()
                if rejected:
                    history.append(rejected)
                    recorder.event("goal_self_check", step=step, accepted=False)
                    continue
            if mode == "multi" and action.values["status"] == "succeeded":
                # 复核者有独立系统角色，只看可见依据，不接触服务端真值。
                review = await gateway.complete_json(
                    system=f"{SYSTEM_POLICY}\n{REVIEW_POLICY}",
                    user=f"{context}\n执行者主张：{action.values['reason']}",
                    image_png=image,
                    role="reviewer",
                )
                approved = review.get("approved") is True
                reason = str(review.get("reason", ""))[:600]
                recorder.event("role_call", role="reviewer", step=step, approved=approved)
                if not approved:
                    history.append(f"独立复核未通过：{reason}；请补充实际操作或如实报告阻塞")
                    replan = True
                    continue
            return EngineResult(action.values["status"], action.values["reason"], step, actions, action.values["reason"])
        bounded_wait = action.action == "wait" and case.task_type == "compare" and not comparison.needs_dwell()
        intent = "compare_wait_without_dwell" if bounded_wait else _action_intent(action, observation)
        track_intent = bounded_wait or action.action not in {"wait", "type", "keypress"}
        if address_next and action.action == "fill_element" and intent == previous_intent and unchanged_repetitions >= 2:
            target = next((item for item in observation.elements if item.index == action.values["index"]), None)
            if target and target.name.startswith("详细地址") and target.state.startswith("已填写"):
                # 同一表单已连续执行该填充却无变化。可见的下一步按钮会校验全部地址字段。
                action = validate_action({"action": "click_element", "index": address_next.index},
                                         viewport_width, viewport_height)
                intent = _action_intent(action, observation)
                recorder.event("checkout_address_advance", step=step)
                history.append("已结束反复改写同一详细地址，改用本轮「选择配送方式」校验并推进。")
        if (track_intent and unchanged_repetitions >= 2
                and intent == previous_intent and not _temporary_retry(action, observation)):
            recorder.event("repeated_action_blocked", step=step, action=action.action)
            if blocked_intent != intent:
                history.append("该动作已连续执行且没有可见进展，本次不再重复；请根据当前任务滚动寻找入口或选择不同操作。")
                visual_fallback = mode == "hybrid"
                if mode == "hybrid" and recovery_scrolls == 0:
                    workflow_planned = False
                blocked_intent = intent
                continue
            if recovery_scrolls == 2:
                return EngineResult("blocked", "no_visible_progress", step, actions)
            # Inspect another part of the same page using ordinary wheel input.
            direction = -1 if action.action == "scroll" and action.values["delta_y"] > 0 else 1
            delta_y = direction * (-1 if recovery_scrolls else 1) * 320
            recovery_scrolls += 1
            action = validate_action({"action": "scroll", "delta_x": 0, "delta_y": delta_y},
                                     viewport_width, viewport_height)
            recovery_event = "semantic_recovery_scroll" if mode == "semantic" else "agent_recovery_scroll"
            recorder.event(recovery_event, step=step, delta_y=delta_y)
            history.append("重复动作仍无进展，已改用滚轮寻找其他可见控件。请按滚动后的本轮观察操作。")
        else:
            if intent != previous_intent:
                unchanged_repetitions = 0
            previous_view = view_key if action.action != "wait" or bounded_wait else None
            previous_intent = intent if previous_view is not None else None
        recorder.event("agent_action", step=step, action=action.action, values=action.values)
        try:
            await execute_action(page, action, observation.elements, human)
            actions += 1
            target_name = next((item.name for item in observation.elements if item.index == action.values.get("index")), "")
            detail = f"控件 {target_name}" if target_name else "页面操作"
            if action.action == "select_element": detail += f"，选择 {action.values['label']}"
            if action.action in {"fill_element", "type"}: detail += f"，输入 {len(action.values['text'])} 个字符"
            history.append(f"步骤 {step}: {action.action} {detail} 已执行；结果以下次页面观察为准。历史编号不适用。")
            if action.action == "wait":
                waits[path] = waits.get(path, 0) + action.values["seconds"]
                history.append(f"等待记录：已在页面 {observation.title}（{path}）实际等待 {action.values['seconds']} 秒")
            failures = 0
            visual_fallback = False
        except Exception as exc:
            failures += 1
            history.append(f"步骤 {step}: {action.action} -> {str(exc)[:180] if isinstance(exc, ValueError) else type(exc).__name__}，需要按本轮控件类型与编号重新选择")
            recorder.event("action_error", step=step, error_type=type(exc).__name__)
            visual_fallback = mode == "hybrid"
            if failures == 2:
                replan = True
            if mode == "hybrid" and failures == 2:
                workflow = []
                workflow_planned = False
        # 限制上下文增长；当前任务目标和工作流状态始终独立保留。
        history = history[-40:]
    return EngineResult("failed", "max_steps", config.max_steps, actions)
