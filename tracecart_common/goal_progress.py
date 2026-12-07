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

    def describe(self):
        details = [f"{self.titles[key]}：本工具实际观察到连续停留{duration:.1f}秒" for key, duration in self.durations.items()]
        return "你自己的详情页访问记录（列表不计入，未满5秒须继续）：\n" + ("\n".join(details) or "尚无详情页访问")

    def rejection(self):
        completed = sum(duration >= 5.0 for duration in self.durations.values())
        if completed >= 3:
            return None
        return f"完成前自检：自己的公开页面记录只有{completed}件不同详情满足至少5秒，不能把列表商品算作完成。请继续打开不同详情并阅读分析，三件均满足浏览时长后再结束。"
