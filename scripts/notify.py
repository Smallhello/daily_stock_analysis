#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送当日复盘摘要到手机（ntfy）。

工作方式：
  - 读取 data/latest.json 构建紧凑摘要（ntfy JSON 发布，完整支持中文/Markdown）
  - 仅当报告是**今天（UTC+8）新生成**时才推送 —— 定时任务在节假日重复触发时
    会静默跳过，不会重复打扰
  - 点击通知跳转到 GitHub Pages 的完整报告页

环境变量（均可选，未配置就静默跳过，不报错）：
  NTFY_TOPIC     订阅主题，**必须足够随机**（主题名=收件箱地址，猜到就能给你发消息）
  NTFY_SERVER    ntfy 服务器，默认 https://ntfy.sh（被墙可自建后改这里）
  NTFY_TOKEN     访问令牌（使用 access-control 的自建服务器时才需要）
  NTFY_PRIORITY  优先级，默认 high；可选 min/low/default/high/urgent 或 1-5
"""

import datetime as dt
import json
import os
import sys
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

UA = "daily-stock-analysis-notify"
DEFAULT_SERVER = "https://ntfy.sh"
SITE_BASE = "https://smallhello.github.io/daily_stock_analysis"


def log(msg):
    sys.stderr.write("[notify] %s\n" % msg)
    sys.stderr.flush()


def beijing_now():
    return dt.datetime.utcnow() + dt.timedelta(hours=8)


def fmt_amount(v):
    if v is None:
        return "—"
    v = float(v)
    if v >= 1e12:
        return "%.2f万亿" % (v / 1e12)
    if v >= 1e8:
        return "%.0f亿" % (v / 1e8)
    return "%.0f" % v


def load_state():
    path = os.path.join(ROOT, "data", "latest.json")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def pick(indices, names):
    for r in indices:
        if r["name"] in names:
            yield r


def build_message(state):
    """(title, body) 摘要：3 个代表指数 + 成交/广度 + 情绪/风格 + 报告链接"""
    day = state.get("trade_date", "")
    mmdd = day[5:].replace("-", "-")
    by_name = {r["name"]: r for r in state.get("indices") or []}

    line1 = []
    for name in ("上证指数", "创业板指", "科创50"):
        r = by_name.get(name)
        if r and r.get("pct") is not None:
            line1.append("%s %s%+.2f%%" % (name.replace("指数", ""), "📈" if r["pct"] >= 0 else "📉", r["pct"]))
    line2 = []
    turn = state.get("turnover") or {}
    if turn.get("amount"):
        seg = "成交 %s" % fmt_amount(turn["amount"])
        if turn.get("pct") is not None:
            seg += "(%+.1f%%)" % turn["pct"]
        line2.append(seg)
    b = state.get("breadth")
    if b:
        line2.append("涨/跌 %d/%d" % (b["up"], b["down"]))
        line2.append("涨停 %d/跌停 %d" % (b["limit_up"], b["limit_down"]))
    elif state.get("zt") and state["zt"].get("count"):
        line2.append("涨停 %d" % state["zt"]["count"])

    line3 = []
    if b:
        line3.append("情绪：%s" % mood_word(b))
    if turn.get("pct") is not None:
        line3.append("量能：%s" % ("放量" if turn["pct"] >= 5 else "缩量" if turn["pct"] <= -5 else "持平"))
    line3.append("风格：%s" % style_word(by_name))

    url = "%s/reports/%s.html" % (SITE_BASE, day)
    title = "A股复盘 %s%s" % (mmdd, ("｜%s" % mood_word(b)) if b else "")
    body = "\n".join(
        [
            " ".join(line1) if line1 else "指数数据缺失",
            "｜".join(line2) if line2 else "",
            "｜".join(line3) if line3 else "",
            "",
            "[%s 完整报告](%s)" % (day, url),
        ]
    )
    # 去掉空行段
    body = "\n".join(x for x in body.split("\n") if x).strip()
    return title, body, url


def mood_word(b):
    total = b.get("total") or 0
    if not total:
        return "未知"
    ratio = (b.get("up") or 0) / float(total)
    zt = b.get("limit_up") or 0
    if ratio >= 0.85 and zt >= 150:
        return "极端亢奋"
    if ratio >= 0.70:
        return "普涨"
    if ratio >= 0.50:
        return "分化偏多"
    if ratio >= 0.30:
        return "分化偏弱"
    return "普跌"


def style_word(by_name):
    cyb = by_name.get("创业板指", {}).get("pct")
    sz50 = by_name.get("上证50", {}).get("pct")
    if cyb is None or sz50 is None:
        return "—"
    gap = float(cyb) - float(sz50)
    if gap >= 3:
        return "成长占优"
    if gap >= 1:
        return "成长略优"
    if gap > -1:
        return "均衡"
    if gap > -3:
        return "价值略优"
    return "价值占优"


def parse_priority(raw):
    """ntfy JSON 发布模式要求 priority 为整数；'high'/'urgent' 等映射为 1-5。"""
    table = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}
    s = str(raw or "").strip().lower()
    if s in table:
        return table[s]
    try:
        return min(5, max(1, int(float(s))))
    except (TypeError, ValueError):
        return 4


def main():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        log("未配置 NTFY_TOPIC（仓库 Secrets），跳过推送")
        return 0

    state = load_state()
    if not state:
        log("缺少 data/latest.json，跳过推送")
        return 0

    # 只在"今天新生成"时推送，节假日重跑不打扰
    gen_raw = state.get("generated_at", "")
    try:
        gen = dt.datetime.strptime(gen_raw, "%Y-%m-%d %H:%M:%S")
        if gen.date() != beijing_now().date():
            log("报告生成于 %s，非今日产物（节假日重复运行），跳过推送" % gen_raw)
            return 0
    except ValueError:
        log("generated_at 解析失败: %r" % gen_raw)
        return 0

    title, body, url = build_message(state)
    server = os.environ.get("NTFY_SERVER", DEFAULT_SERVER).rstrip("/")
    payload = {
        "topic": topic,
        "title": title,
        "message": body,
        "priority": parse_priority(os.environ.get("NTFY_PRIORITY", "high")),
        "tags": ["chart_with_upwards_trend"],
        "markdown": True,
        "click": url,
    }
    headers = {"User-Agent": UA, "Content-Type": "application/json"}
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer %s" % token

    req = Request(server + "/", data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=20) as resp:
            out = json.loads(resp.read().decode("utf-8", "replace"))
        log("已推送: id=%s title=%s" % (out.get("id"), title))
        return 0
    except Exception as exc:
        log("推送失败: %s" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
