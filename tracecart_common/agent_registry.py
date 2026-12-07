"""可运行 Agent 的真实感知、动作和拓扑配置。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    package: str
    engine: str
    perception: str
    actions: str
    topology: str


AGENTS = {
    "ai.visual_gui": AgentSpec("visual_gui_agent", "visual", "screenshot", "browser_pointer_and_keyboard", "single_agent"),
    "ai.browser_semantic": AgentSpec("browser_semantic_agent", "semantic", "visible_dom", "dom_target_and_browser_pointer", "single_agent"),
    "ai.workflow_hybrid": AgentSpec("workflow_hybrid_agent", "hybrid", "visible_dom_with_visual_fallback", "dom_target_and_browser_pointer", "planner_then_workflow"),
    "ai.multi_agent": AgentSpec("multi_agent", "multi", "visible_dom_and_screenshot", "dom_target_and_browser_pointer", "planner_executor_reviewer"),
}
