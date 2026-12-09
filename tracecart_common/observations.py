"""Model observations restricted to screenshot and user-visible page content."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .recording import safe_url


INTERACTIVE_SELECTOR = (
    "a, button, input, textarea, select, label, "
    "[role=button], [role=link], [role=checkbox], [role=radio], [role=option]"
)


@dataclass(frozen=True)
class InteractiveElement:
    index: int
    dom_index: int
    role: str
    name: str
    x: int
    y: int
    state: str = ""
    snapshot: str = ""
    product_path: str = ""


@dataclass(frozen=True)
class PageObservation:
    screenshot: bytes
    visible_text: str
    title: str
    url: str
    elements: tuple[InteractiveElement, ...] = ()


async def observe_page(
    page: Any, *, include_text: bool, include_interactables: bool = False,
    annotate_screenshot: bool = False, capture_screenshot: bool = True,
) -> PageObservation:
    if include_interactables or annotate_screenshot:
        snapshot = await _read_interactables(page, include_text=include_text)
        # 抽屉滑入期间，可能先命中遮罩而不是实际的购物车控件。
        if any(item["name"] == "关闭购物车" for item in snapshot["elements"]) and not any(
            item["name"] == "关闭" for item in snapshot["elements"]
        ):
            await asyncio.sleep(0.22)
            snapshot = await _read_interactables(page, include_text=include_text)
        elements = tuple(InteractiveElement(**value) for value in snapshot["elements"])
        visible_text, title, url = snapshot["text"], snapshot["title"], snapshot["url"]
    else:
        elements = ()
        visible_text = ""
        if include_text:
            try:
                visible_text = (await page.locator("body").inner_text(timeout=5_000))[:12_000]
            except Exception:
                visible_text = "[visible text unavailable]"
        title, url = await page.title(), page.url
    screenshot = await page.screenshot(type="png", scale="css") if capture_screenshot else b""
    if screenshot and annotate_screenshot and elements:
        screenshot = _annotate(screenshot, elements)
    return PageObservation(screenshot, visible_text, title[:300], safe_url(url), elements)


def observation_prompt(observation: PageObservation, history: list[str], extra: str = "") -> str:
    # The model sees a path, not the origin, so the bare IP / test host is not
    # fed back as a hint that this is an instrumented environment.
    from urllib.parse import urlsplit

    path_only = urlsplit(observation.url).path + (
        ("?" + urlsplit(observation.url).query) if urlsplit(observation.url).query else ""
    )
    # 历史和策略先给出，最后呈现当前页面及本轮索引，避免旧编号覆盖新观察。
    parts = []
    if history:
        parts.extend(["最近动作（仅供回忆，旧编号无效）：", "\n".join(history[-16:])])
    if extra:
        parts.extend(["当前目标与工作笔记：", extra])
    parts.extend([f"当前页面：{observation.title}", f"页面路径：{path_only or '/'}"])
    if observation.visible_text:
        parts.extend(["本轮页面可见文本：", observation.visible_text])
    if observation.elements:
        parts.extend([
            "本轮可交互元素（编号仅对本轮观察有效）：",
            "\n".join(
                f"E{item.index} [{item.role}] {item.name or '(无文字)'}" + (f"；当前状态：{getattr(item, 'state', '')}" if getattr(item, "state", "") else "")
                for item in observation.elements
            ),
        ])
    parts.append("下一动作只使用以上本轮编号，并按本轮控件类型选择动作：select_element用于select，fill_element用于可编辑输入框；历史编号不能复用。")
    return "\n".join(parts)


# 同一次只读DOM快照完成几何和命中检查，避免逐元素RPC期间页面变化。
# CSS is_visible 不检查滚动容器裁剪或遮挡，不能用它决定模型当前能看到什么。
_SNAPSHOT_KEY = "TraceCart observed controls"
_CONTROL_IDENTITY = r"""element => JSON.stringify([
    element.tagName, element.getAttribute('href'), element.getAttribute('role'),
    element.getAttribute('aria-label'), element.getAttribute('name'),
    element.getAttribute('placeholder'), element.tagName === 'SELECT' ? '' : element.textContent?.trim()
])"""

VISIBLE_INTERACTABLES_SCRIPT = r"""({selector, limit, snapshot, snapshotKey, includeText}) => {
    const identity = """ + _CONTROL_IDENTITY + r""";
    const viewport = {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
    const intersect = (a, b, x = true, y = true) => ({
        left: x ? Math.max(a.left, b.left) : a.left,
        right: x ? Math.min(a.right, b.right) : a.right,
        top: y ? Math.max(a.top, b.top) : a.top,
        bottom: y ? Math.min(a.bottom, b.bottom) : a.bottom
    });
    const clipped = v => /^(auto|scroll|hidden|clip)$/.test(v);
    const elements = Array.from(document.querySelectorAll(selector));
    const result = [];
    const includedElements = [];
    for (let domIndex = 0; domIndex < elements.length; domIndex++) {
        const element = elements[domIndex];
        const style = getComputedStyle(element);
        if (style.visibility !== 'visible' || style.display === 'none' ||
            style.pointerEvents === 'none' || Number(style.opacity) === 0) continue;
        let ancestors = [], hidden = false;
        for (let parent = element.parentElement; parent; parent = parent.parentElement) {
            const ps = getComputedStyle(parent);
            if (ps.display === 'none' || ps.visibility !== 'visible' || Number(ps.opacity) === 0) {
                hidden = true; break;
            }
            const paint = (ps.contain || '').split(/\s+/).some(v => ['paint', 'strict', 'content'].includes(v));
            const clipX = clipped(ps.overflowX) || paint;
            const clipY = clipped(ps.overflowY) || paint;
            if (!clipX && !clipY) continue;
            const rect = parent.getBoundingClientRect();
            const scaleX = parent.offsetWidth ? rect.width / parent.offsetWidth : 1;
            const scaleY = parent.offsetHeight ? rect.height / parent.offsetHeight : 1;
            const left = rect.left + parent.clientLeft * scaleX;
            const top = rect.top + parent.clientTop * scaleY;
            ancestors.push({rect: {left, top, right: left + parent.clientWidth * scaleX,
                                  bottom: top + parent.clientHeight * scaleY}, clipX, clipY});
        }
        if (hidden) continue;
        let point = null;
        for (const raw of element.getClientRects()) {
            let box = intersect(raw, viewport);
            for (const ancestor of ancestors) box = intersect(box, ancestor.rect, ancestor.clipX, ancestor.clipY);
            if (box.right - box.left < 2 || box.bottom - box.top < 2) continue;
            // 不把中心被覆盖但边缘仍可点的控件误丢；返回真实命中的可见位置。
            for (const fx of [0.5, 0.15, 0.85]) {
                for (const fy of [0.5, 0.15, 0.85]) {
                    const x = Math.floor(box.left + (box.right - box.left) * fx);
                    const y = Math.floor(box.top + (box.bottom - box.top) * fy);
                    const hit = document.elementFromPoint(x, y);
                    if (hit === element || (hit && element.contains(hit))) {
                        point = {x, y}; break;
                    }
                }
                if (point) break;
            }
            if (point) break;
        }
        if (!point) continue;
        const tag = element.tagName.toLowerCase();
        const attr = key => element.getAttribute(key) || '';
        let role = attr('role') || attr('type') || ({a: 'link', button: 'button', select: 'select', input: 'textbox'}[tag]) || tag;
        // 输入内容不作控件名称上报；仅暴露是否已填写及长度，密码不读取内容。
        const textField = tag === 'input' || tag === 'textarea';
        const labelCaption = label => {
            const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
            const words = [];
            while (walker.nextNode()) {
                const parent = walker.currentNode.parentElement;
                if (!parent || parent.closest('input,select,textarea')) continue;
                words.push(walker.currentNode.textContent || '');
            }
            return words.join(' ').replace(/\s+/g, ' ').trim();
        };
        const associatedLabel = Array.from(element.labels || []).map(labelCaption).filter(Boolean).join(' ');
        const buttonValue = tag === 'input' && ['button', 'submit', 'reset'].includes(attr('type')) ? attr('value') : '';
        let name = attr('aria-label') || associatedLabel || attr('placeholder') || attr('title') || (textField ? '' : element.innerText) || buttonValue;
        let product_path = '';
        if (tag === 'a' && element.pathname.startsWith('/product/') && element.origin === location.origin) {
            product_path = element.pathname;
            name ||= element.querySelector('img[alt]')?.alt || '';
        }
        const states = [];
        if (element.disabled || attr('aria-disabled') === 'true') states.push('不可用');
        for (const key of ['aria-pressed', 'aria-selected', 'aria-checked']) {
            if (attr(key) === 'true') states.push('已选中');
            else if (attr(key) === 'false') states.push('未选中');
        }
        const checkedControl = tag === 'label' ? element.control : element;
        if (checkedControl?.tagName === 'INPUT' && ['checkbox', 'radio'].includes(checkedControl.type)) states.push(checkedControl.checked ? '已勾选' : '未勾选');
        if (['button', 'label'].includes(tag) && (element.classList.contains('active') || element.classList.contains('selected'))) states.push('当前选中样式');
        if (textField && !['checkbox', 'radio', 'button', 'submit', 'reset'].includes(attr('type'))) {
            const length = String(element.value || '').length;
            states.push(length ? `已填写${length}字符` : '空白');
        }
        name = String(name || '').replace(/\s+/g, ' ').trim().slice(0, 160);
        if (tag === 'select') {
            role = 'select';
            const current = Array.from(element.selectedOptions || []).map(o => String(o.textContent || '').trim()).join(' | ');
            states.push(`当前选择：${current || '未选择'}`);
            const options = Array.from(element.options || []).filter(o => !o.hidden).slice(0, 20)
                .map(o => String(o.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
            name = `${name}；选项：${options.join(' | ')}`.slice(0, 500);
        }
        includedElements.push(element);
        result.push({index: result.length + 1, dom_index: domIndex, role: role.slice(0, 40), name, state: [...new Set(states)].join("；"), snapshot, product_path, ...point});
        if (result.length >= limit) break;
    }
    // 有独立可见输入/选择控件时，包装label只作名称，不再占第二个动作目标。
    // 隐藏radio/checkbox仍需可见label点击，不能按此规则删掉。
    const available = new Set(includedElements);
    const visible = result.filter((item, index) => {
        const element = includedElements[index];
        if (element.tagName !== 'LABEL') return true;
        const control = element.control;
        if (!control || !available.has(control)) return true;
        const tag = control.tagName.toLowerCase();
        return !(tag === 'select' || tag === 'textarea' ||
                 (tag === 'input' && !['checkbox','radio','button','submit','reset','hidden'].includes(control.type)));
    }).map((item, index) => ({...item, index: index + 1}));
    document[Symbol.for(snapshotKey)] = {
        snapshot, url: location.href,
        nodes: new Map(visible.map(item => {
            const node = elements[item.dom_index];
            return [item.dom_index, [new WeakRef(node), identity(node)]];
        })),
    };
    return {elements: visible, text: includeText ? (document.body?.innerText || '').slice(0, 12000) : '',
            title: document.title, url: location.href};
}"""


async def _visible_interactables(page: Any, limit: int = 90) -> tuple[InteractiveElement, ...]:
    snapshot = await _read_interactables(page, limit=limit)
    return tuple(InteractiveElement(**value) for value in snapshot["elements"])


async def _read_interactables(page: Any, *, limit: int = 90, include_text: bool = False) -> dict:
    return await page.evaluate(VISIBLE_INTERACTABLES_SCRIPT, {
        "selector": INTERACTIVE_SELECTOR, "limit": limit, "snapshot": uuid4().hex,
        "snapshotKey": _SNAPSHOT_KEY, "includeText": include_text,
    })


async def resolve_observed_element(page: Any, target: InteractiveElement):
    handle = await page.evaluate_handle(
        r"""({snapshotKey, snapshot, index}) => {
            const identity = """ + _CONTROL_IDENTITY + r""";
            const observation = document[Symbol.for(snapshotKey)];
            if (observation?.snapshot !== snapshot || observation.url !== location.href) return null;
            const entry = observation.nodes.get(index);
            const node = entry?.[0].deref();
            return node?.isConnected && identity(node) === entry[1] ? node : null;
        }""",
        {"snapshotKey": _SNAPSHOT_KEY, "snapshot": target.snapshot, "index": target.dom_index},
    )
    element = handle.as_element()
    if element is None:
        await handle.dispose()
        raise ValueError("页面或控件已变化，请根据新观察重新选择")
    return element


def _annotate(image_png: bytes, elements: tuple[InteractiveElement, ...]) -> bytes:
    """Draw Set-of-Marks labels without exposing hidden page content."""
    from PIL import Image, ImageDraw

    image = Image.open(io.BytesIO(image_png)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for item in elements:
        label = f"{item.index}"
        left, top = max(0, item.x - 11), max(0, item.y - 11)
        right, bottom = left + max(22, 9 * len(label)), top + 22
        draw.rectangle((left, top, right, bottom), fill="#dc2626", outline="white", width=2)
        draw.text((left + 5, top + 3), label, fill="white", stroke_width=1, stroke_fill="#7f1d1d")
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
