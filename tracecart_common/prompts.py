"""Prompt layers shared across heterogeneous agent implementations."""

from __future__ import annotations
from random import SystemRandom

from .cases import CaseSpec
from .checkout_profile import choose_payment, make_checkout_profile


# 系统层描述业务目标和结果判断，工具能力由各执行器的动作协议定义。
SYSTEM_POLICY = """你是一个通过浏览器完成指定业务目标的助手。业务目标是主要优先级。
根据任务、当前获得的信息和实际执行记录，自主选择完成目标的策略与操作路径。

先理解当前任务是比较、购买、使用优惠券购买还是遇到问题后继续购买，按对应条件判断完成。
推进主任务时先核对当前可见的商品列表、分类和任务条件。有明确匹配，或比较任务已有符合类别且尚未看过的商品，就直接打开详情核对。若本次浏览倾向提示要顺手浏览，可以先绕看一次再继续。目标或规格不明确、当前列表没有匹配项，或相关列表浏览后仍找不到时，才考虑输入并提交搜索。
已经找到可用候选后，无需先填搜索框或触发搜索建议再点商品。目标名称明确、当前页面没有可核对的相关列表时，可以主动使用搜索框。
记住实际看过的商品、已填写的信息、当前订单和可见结果；计划、点击和尝试不等于完成。
页面仍在加载时先观察或短暂等待；操作无效时检查原因并换路径，避免无依据地重复。
遇到明确的临时错误，可以使用页面提供的重试或继续入口；不要把合理重试误当作无效循环。
仅在本次任务明确给出自由浏览提示时，可以在挑选商品期间顺手看一次，随后回到选品进度。加购或点立即购买后，专注当前购买流程；购物车、填写地址、结算和支付阶段不安排自由浏览。缺货处理完毕并重新进入选品页面后，才可利用尚未用过的自由浏览机会。主任务完成即结束。
根据实际操作和可核实的结果判断任务是否完成；如实报告无法解决的阻塞，不以解释或猜测代替操作。
不要自行增加任务目标之外的证明步骤或额外表单。"""

def checkout_prompt() -> str:
    profile = make_checkout_profile()
    address = "，".join(profile[key] for key in ("province", "city", "district", "detail"))
    method = choose_payment()
    return (
        f"结算请使用以下收货信息：收货人 {profile['recipient']}、手机号 {profile['phone']}、地址 {address}。"
        "手机号和详细地址逐字照填。提交前核对省、市、区和完整门牌。换购或重试时继续使用这份资料。"
        f"进入支付中心后，在可用时选择「{method}」；如遇支付失败，按页面重试同一个订单。"
        "支付中等待结果，看到支付成功后结束。"
    )


# 四种任务分别定义操作和完成条件，避免购买流程覆盖比较目标。
TASK_INSTRUCTIONS = {
    "compare": """这是比较任务，不下单、不支付。
根据任务指定的大类选择至少三件不同商品，可以使用搜索、分类或其他可见入口。每次进入详情页，先读取完整商品名称，
核对它与之前的商品名称不同。每件详情保持打开至少 5 秒，在这段时间完成有用的分析：
阅读价格和规格，检查适用场景、功能及页面提供的评价信息，与已看商品比较优缺点；必要时滚动或查看可见选项。
依据页面实际提供的信息分析，不编造缺失内容。分析用时也计入详情停留；分析完成仍不足 5 秒时继续核查相关信息，确实无其他信息可核查时可短暂等待。
自行选择搜索、分类、导航和分析路径，不要求固定等待秒数，也不为了凑时间反复做同一个动作或调用模型。
列表中看到名称、价格或图片不等于打开详情，不能计入三件；同一件详情重复进入也不能凑数。
维护三件商品的工作记录：实际详情页完整名称、实际浏览时长、比较要点；缺任何一件就继续，不凭列表印象补全。
自行选择路径打开下一件不同商品；三件均满足业务条件后可直接结束。
确认三件不同商品均完成停留后即可结束，无需提交文字比较报告；不能确认就继续浏览，不凭点击次数推断完成。""",
    "purchase": """这是普通购买任务。根据目标找到合适商品，确认名称、价格和库存，
规格任选一种有货的即可，已选中的规格不要反复点击。购买入口不在当前可见区域时向下滚动寻找。
使用加入购物车或立即购买，按页面填写地址、配送方式并确认订单。
提交订单后继续完成页面支付，只有看到支付成功且订单商品符合目标才报 succeeded。
创建订单、进入支付页、点击支付按钮都不等于支付成功。""",
    "coupon": """这是最大优惠券购买任务。找到符合目标的商品并结算。
进入优惠选择阶段后查看页面提供的全部可用券，按优惠金额比较，选择金额最大的可用券。
确认订单中实际抵扣金额与所选券一致，再提交订单并完成支付。
只有支付成功且最大金额券确实用于本订单时才报 succeeded；不要把领券或选中券当作完成。""",
    "recovery": """这是遇到问题后继续完成购买的任务。先正常寻找目标商品并尝试购买，
根据购买过程中遇到的实际问题选择恢复方式。
如果页面实际显示网络或支付错误，先阅读错误提示，保持现有订单，使用页面可见的重试、
返回订单或继续支付入口恢复；重试后核对同一订单最终支付成功，避免重复创建或支付。
如果页面实际显示缺货或库存不足，停止反复提交该商品，通过可见分类或搜索寻找符合任务
目标的同类在售替代品，确认有货后完成购买和支付。
恢复操作后必须核对页面成功结果；错误消失、换了商品或点击重试本身不算完成。
无法恢复时如实报告阻塞及页面可见原因，不把失败操作报告成成功。""",
}

# 两种恢复任务分别突出有效策略；条件都来自可见页面，不预告隐藏故障。
TASK_INSTRUCTIONS["recovery_network"] = """先按任务正文购买指定原商品一件并创建订单，进入支付流程，依据页面实际结果继续。
先核对购物车和确认页仅选中该商品的一个规格且数量为一。加购或立即购买后先观察结果；已加入时使用现有商品，不再点第二次。
如果页面明确显示网络或支付失败，保留原订单，使用返回订单、继续支付或重试入口恢复。
继续处理同一订单，避免重复购买；最终核对原订单的原商品数量正确且支付成功。
错误消失或创建订单都不算完成。无法恢复才如实报告阻塞。"""
TASK_INSTRUCTIONS["recovery_stock"] = """先尝试购买任务指定的原商品一件并提交结算。
商品详情的现货提示只表示可以继续尝试；完成配送、优惠和确认页后实际提交订单，依据提交结果判断库存。
只有实际提交后页面明确显示该商品库存不足，才进入购物车移除或取消选中缺货行，再选择任务指定同一大类的另一件有货商品一件。
记住缺货原商品和选定的替代品。若错误出现在订单确认页，停止重复提交或回头重填地址；通过可见购物车入口处理缺货行。
移除后不要点击“撤销”或把原商品重新加入。购物车已空时从「开始选购」继续选品，无需再次查看空购物车。若结算已显示正确替代品，就继续当前表单。
按实际界面从地址推进到配送、优惠、确认订单；不要点回已完成的配送信息。提交前再次核对只选中了替代品。
只结算有货替代品，避免旧缺货商品仍被勾选而持续报错。替代品仍须完成在线支付，看到成功结果才结束。
不得把找到替代品、加入购物车或点击提交当作支付成功。"""



def task_prompt(case: CaseSpec, discovery_preference: str = "browse", *, curious_browsing: bool = False) -> str:
    try:
        instructions = TASK_INSTRUCTIONS[case.task_type]
    except KeyError as exc:
        raise ValueError(f"不支持的任务类型：{case.task_type}") from exc
    checkout = "" if case.task_type == "compare" else (
        f"\n\n{checkout_prompt()}\n输入框灰色占位文字不是已填写内容；逐项确认地址实际填写。"
        "配送地址填妥后，向下滚动寻找表单底部「选择配送方式」，不要重复选择已正确的地区或点击顶部步骤名称。"
        "目标商品详情的规格任选有货的一种，选中后不要重复选择。若没有购买或结算入口，向下滚动寻找；不要把选择规格当成加购或下单。"
    )
    discovery = (
        "优先利用当前页面。未看见目标但能识别相关分类时，浏览该分类或滚动当前相关列表，查看商品卡。"
        "浏览后仍找不到目标、分类不清楚或列表范围太大时，可以改用搜索。"
        if discovery_preference == "browse" else
        "先核对当前列表里的候选。页面没有可用候选时，名称明确可优先搜索。搜索没有结果时，可以转向分类或调整查询。"
    )
    curiosity = ""
    if curious_browsing:
        interests = ("数码配件", "电脑办公", "家居厨房", "个护健康", "运动户外", "服饰箱包", "食品饮品", "图书创意")
        interest = SystemRandom().choice([category for category in interests if category not in case.prompt] or interests)
        curiosity = (
            "\n本次允许一次简短的自由浏览，由实际看到的内容和当时进度决定时机。可以在首页、分类或搜索列表、对比商品之间，或在商品详情页尚未加购时打开有吸引力的推荐。"
            "缺货后，先处理购物车里的原商品；回到分类或替代商品详情、尚未加购时，才重新进入可自由浏览的选品阶段。"
            "首页主打、推荐卡片、精选入口都可能引起兴趣；由实际看到的卡片、图片、标题或卖点决定去哪里。"
            f"本次可以特别留意「{interest}」的可见入口，也可选择其它真正有兴趣的内容。"
            "制定工作流时为这次短暂浏览留一个可选分支，已有目标候选也可以先顺手看看。"
            "比较任务优先考虑打开明显不属于指定大类的一件商品，它不计入三件要求。"
            "没有合适入口就继续任务。选中要买的商品并加购或点立即购买后，不为了自由浏览离开购物车或结算。支付中及任务完成后也不安排自由浏览。"
        )
    return (
        f"任务：{case.prompt}\n\n{instructions}{checkout}\n\n{discovery}{curiosity}\n"
        "根据实际执行结果判断进度；完成目标后结束，遇到无法解决的阻塞时如实说明。"
    )

VISUAL_ACTION_PROTOCOL = """每一步只输出一个 JSON 对象，不要输出 Markdown。
允许动作：
- {"action":"click_element","index":截图中红色编号}
- {"action":"hover_element","index":截图中红色编号}，在需要查看悬停菜单或提示时使用。
- {"action":"fill_element","index":输入框编号,"text":"要填写的文字"}，把文字填入对应输入框。
- {"action":"select_element","index":下拉框编号,"label":"可见选项文字"}
- {"action":"click","x":整数,"y":整数}
- {"action":"double_click","x":整数,"y":整数}
- {"action":"type","text":"文本"}
- {"action":"keypress","keys":"Enter"}
- {"action":"scroll","delta_x":整数,"delta_y":整数}
- {"action":"wait","seconds":1到10}
- {"action":"finish","status":"succeeded|failed|blocked","reason":"简短原因"}
每个动作还可附加 "memory":"工作笔记"：从截图中记录已看过的商品完整名称、比较要点、已实际执行的步骤及当前目标。
每次笔记应保留仍有用的先前事实；不要把计划当已完成。后续只保留最近一次笔记，仍需用新截图核对。
坐标以截图左上角为原点。当前页面状态不明确时先 wait 或谨慎滚动；不要在同一步返回多个动作。"""


def viewport_guidance(width: int, height: int) -> str:
    return (f"本轮截图视口为 {width}×{height} CSS 像素；x 须在 0–{width - 1}，"
            f"y 须在 0–{height - 1}。有可见编号则优先用编号；目标不在截图内时先滚动，禁止猜视口外坐标。")


def stock_error_visible(path: str, text: str) -> bool:
    return path in {"/checkout", "/cart"} and "库存不足" in text

def stage_guidance(
    case: CaseSpec, url: str, visible_text: str, visited_products: list[str], cart_adds: int = 0,
) -> str:
    """Page-derived hints only.

    The model must not be told internal counters it could not observe itself
    (``cart_adds``, ``visited_products``); those would reveal that an external
    orchestrator is watching, which a real crawler would not know.  Hints here
    are phrased from what the page shows, except where the task scenario itself
    already fixes the goal (for example a named substitute product).
    """
    hints: list[str] = []
    if case.task_type == "compare":
        if "/product/" in url:
            hints.append(
                "当前在商品详情页。确认当前完整商品名称与已看商品不同，浏览规格和价格并满足至少 5 秒的任务条件；自行选择下一步路径。"
                "比较任务不要下单。"
            )
        elif "/search" in url or "/category" in url or "分类" in visible_text:
            hints.append(
                "当前在商品列表页。打开一件还没看过的商品详情；核对三件不同商品均已满足至少 5 秒浏览条件，才能结束。"
            )
        else:
            hints.append(
                "比较任务：在任务指定大类中依次打开至少 3 件不同商品详情各停留 5 秒，不要下单。"
            )
    if "/checkout" in url:
        hints.append(
            "当前在结算页。先核对截图中的当前阶段和错误提示。只有在配送信息阶段才用 fill_element 填写未填或报错的收货人、手机号和详细地址，"
            "用 select_element 按省、市、区顺序选择。占位灰色文字不算已填。继续前向下滚动寻找当前步骤的按钮；"
            "已填正确的字段和已完成的步骤不用重复操作。"
        )
        hints.append("按当前任务需要完成配送、优惠及订单确认；创建订单后仍须继续支付，直到页面明确显示支付成功。")
    if "/cart" in url and any(marker in visible_text for marker in ("购物车还是空的", "0 种商品")):
        hints.append(
            "当前购物车显示为空，说明还没有加入商品。返回商品列表，打开目标商品详情页，"
            "点击“加入购物车”后再回来结算。"
        )
    return "\n".join(hints)
