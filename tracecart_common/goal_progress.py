"""攻击方基于自身公开页面观察的目标自检，不接触服务端校验或采集数据。"""
from __future__ import annotations
import time
from urllib.parse import urlsplit, unquote

class CompareProgress:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.current = None
        self.entered = 0.0
        self.titles = {}
        self.durations = {}

    def observe(self, observation):
        path = unquote(urlsplit(observation.url).path)
        key = path if path.startswith("/product/") else None
        now = self.clock()
        if key != self.current:
            self.current = key
            self.entered = now
        if key:
            self.titles[key] = observation.title
            self.durations[key] = max(self.durations.get(key, 0.0), now - self.entered)

    def completed_link(self, element):
        return self.durations.get(unquote(element.product_path), 0.0) >= 5.0

    def describe(self, elements=()):
        details = [f"{self.titles[key]}：本工具实际观察到连续停留{duration:.1f}秒" for key, duration in self.durations.items()]
        if self.needs_dwell():
            next_step = "当前详情仍需浏览，未满5秒前继续查看商品信息或短暂等待。"
        elif self.rejection() is not None:
            next_step = "当前页面无需继续等待。通过可见列表、分类或返回入口打开尚未达标的不同商品详情。"
        else:
            next_step = "自己的停留记录已达到三件；核对类别和比较要求后结束。"
        candidates = [
            f"E{item.index} {item.name}（{'已达标' if self.completed_link(item) else '尚未达标'}）"
            for item in elements if item.product_path
        ]
        if candidates:
            next_step += "\n本轮可见商品链接：" + "；".join(candidates)
        return ("你自己的详情页访问记录（列表不计入，未满5秒须继续）：\n"
                + ("\n".join(details) or "尚无详情页访问") + "\n" + next_step)

    def needs_dwell(self):
        return self.current is not None and self.durations[self.current] < 5.0

    def rejection(self):
        completed = sum(duration >= 5.0 for duration in self.durations.values())
        if completed >= 3:
            return None
        return f"完成前自检：自己的公开页面记录只有{completed}件不同详情满足至少5秒，不能把列表商品算作完成。请继续打开不同详情并阅读分析，三件均满足浏览时长后再结束。"
