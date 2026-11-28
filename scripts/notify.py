#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送当日复盘摘要到手机。支持三个渠道，配置了哪个 secret 就走哪个（可多个并存）：

  Server酱（微信，推荐）   secret: SERVERCHAN_SENDKEY   https://sct.ftqq.com 微信扫码获取
  PushPlus（微信）         secret: PUSHPLUS_TOKEN      https://www.pushplus.plus 微信关注公众号获取
  ntfy（App 推送）         secret: NTFY_TOPIC          主题名即收件地址，需足够随机
                           可选 NTFY_SERVER / NTFY_TOKEN / NTFY_PRIORITY

行为约定：
  - 读取 data/latest.json 构建紧凑摘要，消息正文为 Markdown
  - 仅当报告是**今天（UTC+8）新生成**时才推送 —— 定时任务在节假日重复触发时
    会静默跳过，不会重复打扰
  - 未配置任何渠道时静默跳过（exit 0），不影响 Actions 流程
"""

import datetime as dt
import json
import os
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

UA = "daily-stock-analysis-notify"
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


def watchlist_lines(rows):
    """自选股逐条摘要行（自选股是推送重点，放最前面）"""
    lines = []
    for r in rows:
        name = r.get("name", "?")
        flags = r.get("flags") or []
        if r.get("pct") is None and r.get("close") is None:
            lines.append("- %s 停牌/无数据" % name)
            continue
        pct = r.get("pct")
        mark = "🔺" if (pct or 0) > 0 else ("🔻" if (pct or 0) < 0 else "➖")
        strong = (
            "涨停" in flags
            or "跌停" in flags
            or (pct is not None and (pct >= 5 or pct <= -5))
        )
        seg = "- "
        if strong:
            seg += "**"
        seg += name
        if strong:
            seg += "**"
        if pct is not None:
            seg += " %s%+.2f%%" % (mark, pct)
        if r.get("pct5d") is not None:
            seg += "（5日%+.1f%%）" % r["pct5d"]
        if flags:
            seg += " " + "·".join(flags)
        lines.append(seg)
    return lines


def build_message(state):
    """(title, body_markdown, click_url)：自选股优先 + 一行市场背景 + 报告链接"""
    day = state.get("trade_date", "")
    mmdd = day[5:]
    by_name = {r["name"]: r for r in state.get("indices") or []}
    b = state.get("breadth")
    turn = state.get("turnover") or {}

    # 市场背景压缩成一行
    mkt = []
    for name, short in (("上证指数", "上证"), ("创业板指", "创业板"), ("科创50", "科创50")):
        r = by_name.get(name)
        if r and r.get("pct") is not None:
            mkt.append("%s%+.2f%%" % (short, r["pct"]))
    if turn.get("amount"):
        seg = "成交 %s" % fmt_amount(turn["amount"])
        if turn.get("pct") is not None:
            seg += "(%+.1f%%)" % turn["pct"]
        mkt.append(seg)
    if b:
        mkt.append("涨/跌 %d/%d" % (b["up"], b["down"]))
        mkt.append("情绪：%s" % mood_word(b))
    elif state.get("zt") and state["zt"].get("count"):
        mkt.append("涨停 %d" % state["zt"]["count"])
    if turn.get("pct") is not None:
        mkt.append("量能：%s" % ("放量" if turn["pct"] >= 5 else "缩量" if turn["pct"] <= -5 else "持平"))
    mkt.append("风格：%s" % style_word(by_name))

    url = "%s/reports/%s.html" % (SITE_BASE, day)
    title = "A股复盘 %s%s" % (mmdd, ("｜%s" % mood_word(b)) if b else "")

    parts = []
    wl = state.get("watchlist") or []
    if wl:
        parts.append("**📌 自选股（%d 只）**" % len(wl))
        parts.extend(watchlist_lines(wl))
        parts.append("")
    parts.append("市场：" + "｜".join(x for x in mkt if x))
    parts.append("")
    parts.append("[%s 完整报告](%s)" % (day, url))
    body = "\n".join(parts).strip()
    return title, body, url


# --------------------------------------------------------------------------
# 各渠道发送函数，返回 (ok: bool, detail: str)
# --------------------------------------------------------------------------

def send_serverchan(key, title, body):
    """Server酱 Turbo：POST https://sctapi.ftqq.com/<SENDKEY>.send"""
    url = "https://sctapi.ftqq.com/%s.send" % key
    data = urlencode({"title": title, "desp": body}).encode("utf-8")
    req = Request(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urlopen(req, timeout=20) as resp:
        out = json.loads(resp.read().decode("utf-8", "replace"))
    if out.get("code") == 0:
        return True, "pushid=%s" % out.get("pushid")
    return False, "code=%s %s" % (out.get("code"), out.get("message"))


def send_pushplus(token, title, body):
    """PushPlus：POST https://www.pushplus.plus/send（JSON）"""
    url = "https://www.pushplus.plus/send"
    payload = {"token": token, "title": title, "content": body, "template": "markdown"}
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"User-Agent": UA, "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=20) as resp:
        out = json.loads(resp.read().decode("utf-8", "replace"))
    if out.get("code") == 200:
        return True, "code=200"
    return False, "code=%s %s" % (out.get("code"), out.get("msg"))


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


def send_ntfy(topic, title, body, url):
    """ntfy：POST JSON 到根路径，完整支持中文"""
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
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
    with urlopen(req, timeout=20) as resp:
        out = json.loads(resp.read().decode("utf-8", "replace"))
    return True, "id=%s" % out.get("id")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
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

    channels = []
    sc_key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    pp_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    ntfy_topic = os.environ.get("NTFY_TOPIC", "").strip()
    if sc_key:
        channels.append(("Server酱", lambda: send_serverchan(sc_key, title, body)))
    if pp_token:
        channels.append(("PushPlus", lambda: send_pushplus(pp_token, title, body)))
    if ntfy_topic:
        channels.append(("ntfy", lambda: send_ntfy(ntfy_topic, title, body, url)))

    if not channels:
        log("未配置任何推送渠道（SERVERCHAN_SENDKEY / PUSHPLUS_TOKEN / NTFY_TOPIC），跳过")
        return 0

    log("推送: %s | %s" % (title, " + ".join(name for name, _ in channels)))
    results = []
    for name, fn in channels:
        try:
            ok, detail = fn()
            results.append((name, ok, detail))
        except Exception as exc:
            results.append((name, False, str(exc)))
        log("%s: %s (%s)" % (name, "成功" if results[-1][1] else "失败", results[-1][2]))

    ok_any = any(ok for _, ok, _ in results)
    if not ok_any:
        log("所有渠道均推送失败")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
