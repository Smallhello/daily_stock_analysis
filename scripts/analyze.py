#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""daily_stock_analysis

A股每日复盘报告生成器。

数据源：东方财富公开行情接口（无需 token、无需第三方库）。
输出：
  - reports/YYYY-MM-DD.md   当日复盘报告
  - docs/index.md           站点首页（最新报告 + 历史索引）
  - docs/reports/*.md       报告副本（供 GitHub Pages 渲染）
  - data/latest.json        本次抓取的原始结构化数据（便于二次处理）

用法：
  python scripts/analyze.py                 # 生成最近交易日的报告
  python scripts/analyze.py --date 2026-11-27
  python scripts/analyze.py --no-site       # 只生成报告，不动 docs/

只依赖 Python 标准库，3.7+ 可运行。
"""

import argparse
import datetime as dt
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
# 东财 push2ex 接口需要的固定 ut 参数
UT = "7eea3edcaed734bea9cbfc24409ed989"

INDEX_SECIDS = [
    ("1.000001", "上证指数"),
    ("0.399001", "深证成指"),
    ("0.399006", "创业板指"),
    ("1.000688", "科创50"),
    ("0.899050", "北证50"),
    ("1.000300", "沪深300"),
    ("1.000016", "上证50"),
    ("1.000905", "中证500"),
]

# 用于计算沪深两市成交额的指数
TURNOVER_SECIDS = [("1.000001", "沪市"), ("0.399001", "深市")]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHLIST_PATH = os.path.join(ROOT, "watchlist.json")


def log(msg):
    sys.stderr.write("[analyze] %s\n" % msg)
    sys.stderr.flush()


def http_json(url, retries=3, timeout=20):
    """带重试的 JSON GET。失败抛 RuntimeError。"""
    last = None
    for i in range(retries):
        try:
            req = Request(url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace").strip()
            if not raw:
                raise ValueError("empty response")
            return json.loads(raw)
        except (URLError, HTTPError, ValueError) as exc:
            last = exc
            log("请求失败(%d/%d): %s -> %s" % (i + 1, retries, url.split("?")[0], exc))
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("请求失败: %s (%s)" % (url, last))


# --------------------------------------------------------------------------
# 抓取
# --------------------------------------------------------------------------

def fetch_indices():
    secids = ",".join(s for s, _ in INDEX_SECIDS)
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=%s"
        "&fields=f2,f3,f4,f6,f12,f14" % secids
    )
    data = http_json(url)["data"]["diff"]
    rows = []
    for item in data:
        rows.append(
            {
                "code": item.get("f12"),
                "name": item.get("f14"),
                "close": item.get("f2"),
                "pct": item.get("f3"),
                "chg": item.get("f4"),
                "amount": item.get("f6"),
            }
        )
    # 按 INDEX_SECIDS 顺序排列，保证表格稳定
    order = {name: i for i, (_, name) in enumerate(INDEX_SECIDS)}
    rows.sort(key=lambda r: order.get(r["name"], 99))
    return rows


def fetch_latest_trade_date():
    """上证指数行情时间戳对应的最近交易日（YYYY-MM-DD）。"""
    try:
        d = http_json(
            "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000001&fields=f43,f58,f86"
        )["data"]
        ts = d.get("f86")
        if ts:
            # 东财返回的是北京时间对应的 epoch 秒
            return (dt.datetime.utcfromtimestamp(ts) + dt.timedelta(hours=8)).date().isoformat()
    except Exception as exc:  # 时间戳拿不到不影响主流程
        log("获取时间戳失败: %s" % exc)
    return dt.date.today().isoformat()


def fetch_index_history(day, days=10):
    """指定交易日各指数收盘/涨跌幅/成交额（取自日 K 线，支持历史回补）。"""
    out = []
    for secid, name in INDEX_SECIDS:
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
            "&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57"
            "&klt=101&fqt=1&end=20500101&lmt=%d" % (secid, days)
        )
        klines = http_json(url)["data"].get("klines") or []
        hit = None
        prev_close = None
        for line in klines:
            parts = line.split(",")
            if len(parts) < 7:
                continue
            try:
                close = float(parts[2])
                amount = float(parts[6])
            except ValueError:
                continue
            if parts[0] == day:
                hit = {"close": close, "amount": amount, "prev_close": prev_close}
                break
            prev_close = close
        if not hit:
            log("历史 K 线中缺少 %s 在 %s 的数据" % (name, day))
            continue
        pc = hit["prev_close"]
        out.append(
            {
                "code": secid.split(".")[1],
                "name": name,
                "close": round(hit["close"], 2),
                "pct": round((hit["close"] / pc - 1) * 100, 2) if pc else None,
                "chg": round(hit["close"] - pc, 2) if pc else None,
                "amount": hit["amount"],
            }
        )
    return out


def fetch_breadth(day):
    """涨跌分布。bin '11' = 涨停家数，bin '-11' = 跌停家数。"""
    ymd = day.replace("-", "")
    url = (
        "https://push2ex.eastmoney.com/getTopicZDFenBu?ut=%s&dpt=wz.ztzt"
        "&Pageindex=0&pagesize=30&sort=fbt:asc&date=%s" % (UT, ymd)
    )
    data = http_json(url).get("data") or {}
    if not data.get("fenbu"):
        return None
    bins = {}
    for row in data["fenbu"]:
        for k, v in row.items():
            bins[str(k)] = int(v)
    up = sum(v for k, v in bins.items() if _bin(k) >= 1)
    down = sum(v for k, v in bins.items() if _bin(k) <= -1)
    flat = bins.get("0", 0)
    return {
        "qdate": str(data.get("qdate") or ymd),
        "up": up,
        "down": down,
        "flat": flat,
        "total": up + down + flat,
        "limit_up": bins.get("11", 0),
        "limit_down": bins.get("-11", 0),
        "bins": bins,
    }


def _bin(key):
    try:
        return int(key)
    except (TypeError, ValueError):
        return 0


def fetch_limit_pool(kind, day, pagesize=20):
    """kind: 'zt' 涨停池 / 'dt' 跌停池。返回 (家数, 最高连板, 龙头, 样本列表)。"""
    ymd = day.replace("-", "")
    path = "getTopicZTPool" if kind == "zt" else "getTopicDTPool"
    # 涨停池按连板数降序，便于取到真实的高度板
    sort = "lbc:desc" if kind == "zt" else "fund:asc"
    url = (
        "https://push2ex.eastmoney.com/%s?ut=%s&dpt=wz.ztzt"
        "&Pageindex=0&pagesize=%d&sort=%s&date=%s" % (path, UT, pagesize, sort, ymd)
    )
    data = http_json(url).get("data") or {}
    pool = data.get("pool") or []
    max_lbc = 0
    leader = None
    for item in pool:
        try:
            lbc = int(item.get("lbc") or 0)
        except (TypeError, ValueError):
            lbc = 0
        if lbc > max_lbc:
            max_lbc = lbc
            leader = {"name": item.get("n"), "code": item.get("c"), "lbc": lbc}
    return {
        "count": int(data.get("tc") or len(pool)),
        "max_lbc": max_lbc,
        "leader": leader,
        "pool": pool[:20],
    }


def dedupe_sectors(rows):
    """东财行业板块含 Ⅰ/Ⅱ/Ⅲ 多级分类，名字相近的只保留首个（涨幅最高/最低的那一级）。"""
    seen = set()
    out = []
    for r in rows:
        key = (r.get("name") or "").replace("Ⅰ", "").replace("Ⅱ", "").replace("Ⅲ", "")
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def fetch_sectors(limit=10):
    """行业板块涨跌榜（po=1 降序，po=0 升序）。"""

    def one(po, pz):
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=%d&po=%d&np=1&fltt=2"
            "&fid=f3&fs=m:90+t:2+f:!50&fields=f3,f14,f104,f105" % (pz, po)
        )
        rows = []
        for item in http_json(url)["data"]["diff"]:
            rows.append(
                {
                    "name": item.get("f14"),
                    "pct": item.get("f3"),
                    "up": item.get("f104"),
                    "down": item.get("f105"),
                }
            )
        return rows

    # 多取一些再去重，保证去重后仍有 limit 条
    top = dedupe_sectors(one(1, limit * 2))[:limit]
    bottom = dedupe_sectors(one(0, limit * 2))[:limit]
    return {"top": top, "bottom": bottom}


def fetch_turnover_history(days=6):
    """沪深两市近 N 个交易日的成交额（元）。"""
    out = {}
    for secid, label in TURNOVER_SECIDS:
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
            "&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57"
            "&klt=101&fqt=1&end=20500101&lmt=%d" % (secid, days)
        )
        klines = http_json(url)["data"].get("klines") or []
        rows = []
        for line in klines:
            parts = line.split(",")
            if len(parts) >= 7:
                try:
                    rows.append({"date": parts[0], "amount": float(parts[6])})
                except ValueError:
                    continue
        out[label] = rows
    return out


# --------------------------------------------------------------------------
# 计算与文字规则
# --------------------------------------------------------------------------

def fmt_amount(v):
    """元 -> 万亿/亿 的可读字符串"""
    if v is None:
        return "—"
    v = float(v)
    if v >= 1e12:
        return "%.2f 万亿" % (v / 1e12)
    if v >= 1e8:
        return "%.0f 亿" % (v / 1e8)
    return "%.0f" % v


def fmt_pct(v, plus=True):
    if v is None:
        return "—"
    s = "%+.2f%%" % float(v) if plus else "%.2f%%" % float(v)
    return s


def pct_change_pct(old, new):
    if not old or not new:
        return None
    return (float(new) / float(old) - 1.0) * 100.0


def mood_tag(breadth):
    """情绪温度：基于上涨占比与涨停家数"""
    if not breadth or not breadth["total"]:
        return "无法判断", ""
    ratio = breadth["up"] / float(breadth["total"])
    zt = breadth["limit_up"]
    if ratio >= 0.85 and zt >= 150:
        return "极端亢奋", ">90% 个股上涨且涨停家数过百，属于情绪脉冲级别，次日接力与分化压力最大"
    if ratio >= 0.70:
        return "普涨偏暖", "多数个股上涨，赚钱效应扩散"
    if ratio >= 0.50:
        return "多空均衡偏多", "指数上涨但个股分化，结构性行情"
    if ratio >= 0.30:
        return "分化偏弱", "指数与个股背离，赚钱效应有限"
    return "普跌", "多数个股下跌，抛压主导"


def style_tag(indices):
    """风格：成长/小盘 vs 价值/大盘"""
    by_name = {r["name"]: r.get("pct") for r in indices}
    cyb = by_name.get("创业板指")
    sz50 = by_name.get("上证50")
    zz500 = by_name.get("中证500")
    if cyb is None or sz50 is None:
        return "—", ""
    gap = float(cyb) - float(sz50)
    detail = "创业板指 %s vs 上证50 %s" % (fmt_pct(cyb), fmt_pct(sz50))
    if zz500 is not None:
        detail += "，中证500 %s" % fmt_pct(zz500)
    if gap >= 3:
        return "成长/小盘显著占优", detail + "。资金明显从权重价值流向科技成长"
    if gap >= 1:
        return "成长/小盘占优", detail
    if gap > -1:
        return "风格均衡", detail
    if gap > -3:
        return "价值/大盘占优", detail
    return "价值/大盘显著占优", detail


def volume_tag(turn_now, turn_prev):
    chg = pct_change_pct(turn_prev, turn_now)
    if chg is None:
        return "—", ""
    if chg >= 20:
        return "显著放量", "成交额环比 %+.1f%%，增量资金入场特征明显" % chg
    if chg >= 5:
        return "温和放量", "成交额环比 %+.1f%%" % chg
    if chg > -5:
        return "量能持平", "成交额环比 %+.1f%%" % chg
    if chg > -20:
        return "缩量", "成交额环比 %+.1f%%，资金参与度下降" % chg
    return "显著缩量", "成交额环比 %+.1f%%，需警惕反弹动能不足" % chg


# --------------------------------------------------------------------------
# 自选股
# --------------------------------------------------------------------------

def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load_watchlist():
    """读取根目录 watchlist.json（用户可编辑的自选股列表）"""
    if not os.path.exists(WATCHLIST_PATH):
        return []
    try:
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("stocks") or []
    except (ValueError, OSError) as exc:
        log("watchlist.json 解析失败（忽略自选股）: %s" % exc)
        return []


def fetch_stock_klines(secid, lmt=10):
    """个股日 K 线（收盘价 + 成交额），用于涨跌幅/5日累计/量比计算"""
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
        "&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57"
        "&klt=101&fqt=1&end=20500101&lmt=%d" % (secid, lmt)
    )
    rows = []
    for line in http_json(url)["data"].get("klines") or []:
        parts = line.split(",")
        if len(parts) >= 7:
            try:
                rows.append({"date": parts[0], "close": float(parts[2]), "amount": float(parts[6])})
            except ValueError:
                continue
    return rows


def fetch_watchlist_quotes(stocks):
    """实时快照（一次请求全部自选股，仅最新交易日有效），主要补换手率"""
    secids = ",".join(s["secid"] for s in stocks)
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=%s"
        "&fields=f2,f3,f4,f6,f8,f12" % secids
    )
    return {item.get("f12"): item for item in http_json(url)["data"]["diff"]}


def stock_flags(code, pct, vol_ratio, close):
    """规则化标注：涨跌停（创业板/科创板 20%、主板 10%，近似不识别 ST）、大涨大跌、放量缩量"""
    flags = []
    if close is None:
        return ["停牌"]
    lim = 20.0 if code[:2] in ("30", "68") else 10.0
    if pct is not None:
        if pct >= lim * 0.995:
            flags.append("涨停")
        elif pct <= -lim * 0.995:
            flags.append("跌停")
        elif pct >= 5:
            flags.append("大涨")
        elif pct <= -5:
            flags.append("大跌")
    if vol_ratio is not None:
        if vol_ratio >= 1.5:
            flags.append("放量")
        elif vol_ratio <= 0.5:
            flags.append("缩量")
    return flags


def fetch_watchlist(stocks, day, backfill):
    """组装自选股数据：K 线为主（支持回补），最新交易日叠加实时快照换手率"""
    rows_out = []
    if not stocks:
        return rows_out
    quotes = {}
    if not backfill:
        try:
            quotes = fetch_watchlist_quotes(stocks)
        except Exception as exc:
            log("自选股快照获取失败（改用 K 线）: %s" % exc)

    for s in stocks:
        secid = s["secid"]
        code = secid.split(".")[1]
        row = {
            "name": s.get("name") or code,
            "code": code,
            "close": None, "pct": None, "chg": None, "amount": None,
            "turnover": None, "pct5d": None, "vol_ratio": None,
            "flags": [],
        }
        try:
            klines = fetch_stock_klines(secid)
        except Exception as exc:
            log("自选股 K 线失败 %s(%s): %s" % (row["name"], code, exc))
            klines = []

        idx = next((i for i, r in enumerate(klines) if r["date"] == day), None)
        if idx is not None:
            row["close"] = klines[idx]["close"]
            row["amount"] = klines[idx]["amount"]
            if idx > 0:
                pc = klines[idx - 1]["close"]
                row["pct"] = round((klines[idx]["close"] / pc - 1) * 100, 2)
                row["chg"] = round(klines[idx]["close"] - pc, 2)
            prev5 = klines[max(0, idx - 5):idx]
            if len(prev5) == 5 and prev5[0]["close"]:
                row["pct5d"] = round((klines[idx]["close"] / prev5[0]["close"] - 1) * 100, 2)
                avg = sum(p["amount"] for p in prev5) / 5.0
                if avg:
                    row["vol_ratio"] = round(klines[idx]["amount"] / avg, 2)

        # 最新交易日用实时快照覆盖（含换手率，与收盘口径一致）
        if not backfill:
            q = quotes.get(code)
            if q is not None and num(q.get("f2")) is not None:
                row["close"] = num(q.get("f2"))
                row["pct"] = num(q.get("f3"))
                row["chg"] = num(q.get("f4"))
                row["amount"] = num(q.get("f6"))
                row["turnover"] = num(q.get("f8"))

        row["flags"] = stock_flags(code, row["pct"], row["vol_ratio"], row["close"])
        rows_out.append(row)
    return rows_out


# --------------------------------------------------------------------------
# 报告渲染
# --------------------------------------------------------------------------

DISCIPLINE_BLOCK = """## 六、纪律检查（《炒股的智慧》框架）

| 检查项 | 问自己 | 通过标准 |
|---|---|---|
| 三毒自查 | 现在决定是被**恐惧**、**希望**还是**贪婪**驱动？ | 能说出具体理由，而不是「怕踏空」 |
| 买点纪律 | 这是趋势确认，还是情绪阳线？ | 趋势确认 = 回踩不破 + 二次启动，不是单日暴涨 |
| 资金管理 | 单笔最大亏损占总资金多少？ | 不超过预设上限（常见 2%~5%） |
| 买入三问 | 为什么买？止损在哪？目标在哪？ | 三个答案都写得出来，否则不买 |
| 家训对照 | 截断亏损、让利润奔跑、不频繁交易、顺势而行 | 四条都不违反 |
| 合理预期 | 期待的年化回报是多少？ | 长期 10%~20% 已是顶级水平 |

> 单日暴涨后的常见错误：在情绪最高点追高、把"政策底"当成"趋势起点"、满仓单押一个板块。
"""

DISCLAIMER = """> **免责声明**
> 本报告由 `daily_stock_analysis` 脚本自动抓取公开行情数据生成，仅用于数据复盘与交易纪律自检，**不构成任何投资建议**。
> 数据源为东方财富公开接口，可能存在延迟、缺失或口径差异；据此决策的风险由使用者自行承担。
"""


def build_markdown(state):
    indices = state["indices"]
    breadth = state["breadth"]
    zt = state["zt"]
    sectors = state["sectors"]
    day = state["trade_date"]
    style_name, style_detail = style_tag(indices)
    mood_name, mood_detail = mood_tag(breadth)

    lines = []
    add = lines.append
    add("# A股每日复盘 · %s" % day)
    add("")
    weekday = dt.date(*[int(x) for x in day.split("-")]).strftime("%A")
    add("> 生成时间：%s（UTC+8）｜交易日：%s（%s）" % (state["generated_at"], day, weekday))
    add("")

    # 一、指数
    add("## 一、指数表现")
    add("")
    add("| 指数 | 收盘 | 涨跌幅 | 涨跌点 | 成交额 |")
    add("|---|---|---|---|---|")
    for r in indices:
        add(
            "| %s | %s | **%s** | %s | %s |"
            % (
                r["name"],
                r["close"] if r["close"] is not None else "—",
                fmt_pct(r["pct"]),
                ("%+.2f" % float(r["chg"])) if r["chg"] is not None else "—",
                fmt_amount(r["amount"]),
            )
        )
    add("")

    # 二、自选股
    wl = state.get("watchlist") or []
    add("## 二、自选股（%d 只）" % len(wl))
    add("")
    if wl:
        add("| 股票 | 收盘 | 涨跌幅 | 5日累计 | 成交额 | 换手 | 提示 |")
        add("|---|---|---|---|---|---|---|")
        for r in wl:
            add(
                "| %s %s | %s | %s | %s | %s | %s | %s |"
                % (
                    r["name"],
                    r["code"],
                    ("%.2f" % r["close"]) if r.get("close") is not None else "—",
                    fmt_pct(r.get("pct")),
                    fmt_pct(r.get("pct5d")),
                    fmt_amount(r.get("amount")),
                    ("%.2f%%" % r["turnover"]) if r.get("turnover") is not None else "—",
                    "｜".join(r["flags"]) if r["flags"] else "—",
                )
            )
        add("")
        add("> 提示为规则化标注：涨/跌停按 20%（创业板/科创板）与 10%（主板）阈值近似（不识别 ST 的 5% 特例）；"
            "放量/缩量按当日成交额相对前 5 日均量 1.5×/0.5× 判定。仅为数据标注，不构成投资建议。")
        add("")
    else:
        add("> 未配置自选股（watchlist.json 为空或缺失）。")
        add("")

    # 三、量能与广度
    turn = state["turnover"]
    add("## 三、量能与市场广度")
    add("")
    add("| 指标 | 数值 |")
    add("|---|---|")
    add("| 沪深两市成交额 | **%s** |" % fmt_amount(turn["amount"]))
    if turn["prev_amount"]:
        add("| 较前一交易日 | %+.0f 亿（%s） |" % ((turn["amount"] - turn["prev_amount"]) / 1e8, fmt_pct(turn["pct"] if turn["pct"] is not None else None)))
    if breadth:
        add("| 上涨 / 下跌 / 平盘 | %d / %d / %d |" % (breadth["up"], breadth["down"], breadth["flat"]))
        add("| 全市场个股数 | %d |" % breadth["total"])
        add("| 涨停 / 跌停 | **%d** / %d |" % (breadth["limit_up"], breadth["limit_down"]))
    else:
        add("| 上涨 / 下跌 / 平盘 | 该接口不支持历史回补（仅最新交易日） |")
        if zt and zt.get("count"):
            add("| 涨停家数 | %d（涨停池接口支持历史） |" % zt["count"])
    if zt and zt.get("max_lbc"):
        leader = zt.get("leader") or {}
        if leader.get("name"):
            add(
                "| 最高连板 | %d 连板（%s %s） |"
                % (zt["max_lbc"], leader["name"], leader.get("code") or "")
            )
        else:
            add("| 最高连板 | %d 连板 |" % zt["max_lbc"])
    add("")
    if breadth:
        add("**情绪温度：%s** —— %s。" % (mood_name, mood_detail))
        add("")
    add("**量能判断：%s** —— %s。" % volume_tag(turn["amount"], turn["prev_amount"]))
    add("")
    add("**风格判断：%s** —— %s。" % (style_name, style_detail))
    add("")

    # 四、板块
    add("## 四、板块结构（行业）")
    add("")
    if not sectors:
        add("> 行业板块接口只返回**最新交易日**数据，不支持历史回补。该日板块结构请以当日实时报告为准。")
        add("")
    else:
        add("### 最强 %d 个板块" % len(sectors["top"]))
        add("")
        add("| 板块 | 涨跌幅 | 板块内涨/跌 |")
        add("|---|---|---|")
        for r in sectors["top"]:
            add("| %s | **%s** | %s / %s |" % (r["name"], fmt_pct(r["pct"]), r["up"], r["down"]))
        add("")
        add("### 最弱 %d 个板块" % len(sectors["bottom"]))
        add("")
        add("| 板块 | 涨跌幅 | 板块内涨/跌 |")
        add("|---|---|---|")
        for r in sectors["bottom"]:
            add("| %s | %s | %s / %s |" % (r["name"], fmt_pct(r["pct"]), r["up"], r["down"]))
        add("")

    # 五、结构解读（规则化，不是预测）
    add("## 五、结构解读")
    add("")
    if sectors:
        top = sectors["top"][0] if sectors["top"] else None
        bottom = sectors["bottom"][0] if sectors["bottom"] else None
        if top:
            add("- **最强方向**：%s（%s，板块内 %s 涨 / %s 跌）。" % (top["name"], fmt_pct(top["pct"]), top["up"], top["down"]))
        if bottom:
            add("- **最弱方向**：%s（%s，板块内 %s 涨 / %s 跌）。" % (bottom["name"], fmt_pct(bottom["pct"]), bottom["up"], bottom["down"]))
        if top and bottom and float(top["pct"]) > 0 > float(bottom["pct"]):
            add("- **资金流向特征**：领涨与领跌分化，属于典型的高低切换（防御/红利 → 成长/科技），而非全面普涨的增量行情。")
        elif top and float(top["pct"]) > 0:
            add("- **资金流向特征**：板块普涨，增量资金特征更明显。")
        add("- **持续性观察**：领涨板块能否在次日「高开不砸 + 缩量回踩不破」，是本轮行情是「一日游」还是「主升浪起点」的分水岭。")
    else:
        add("- **该日板块数据不可回补**，因此缺少结构性判断，仅有指数与成交额维度的信息。")
    add("")

    add(DISCIPLINE_BLOCK.strip())
    add("")
    add("## 七、数据说明")
    add("")
    if state.get("backfill"):
        add("- **回补模式**：指数与成交额来自日 K 线历史；涨跌家数/行业板块接口无历史数据，已标注为不可得")
    else:
        add("- 行情数据：东方财富公开行情接口，交易日 %s 收盘快照" % day)
    add("- 涨跌家数：涨跌分布接口分箱汇总（bin ±11 分别为涨停/跌停家数）")
    add("- 成交额：沪市 + 深市成交额合计，环比基于近 6 个交易日 K 线")
    add("- 自选股：涨跌幅/5日累计/量比由日 K 线计算，最新交易日叠加实时快照换手率；标注规则见报告第二节")
    add("- 脚本：`scripts/analyze.py`，自动化运行于 GitHub Actions")
    add("")
    add(DISCLAIMER)
    return "\n".join(lines) + "\n"


def write_file(path, content):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def update_site(day, markdown, reports_dir):
    """生成 docs/index.md 与 docs/reports/*.md（供 GitHub Pages 渲染）。"""
    docs = os.path.join(ROOT, "docs")
    site_reports = os.path.join(docs, "reports")
    write_file(os.path.join(site_reports, "%s.md" % day), markdown)

    names = []
    for fn in os.listdir(site_reports):
        if fn.endswith(".md"):
            names.append(fn[:-3])
    names.sort(reverse=True)

    body = ["# 每日 A股复盘", ""]
    body.append("自动生成 · 每个交易日收盘后更新（GitHub Actions）")
    body.append("")
    body.append("## 最新：%s" % names[0])
    body.append("")
    body.append("[阅读完整报告](reports/%s.html)" % names[0])
    body.append("")
    body.append("## 历史报告")
    body.append("")
    for n in names[:60]:
        body.append("- [%s](reports/%s.html)" % (n, n))
    body.append("")
    body.append("---")
    body.append("")
    body.append("> 数据来自东方财富公开接口，仅供复盘与纪律自检，不构成投资建议。")
    write_file(os.path.join(docs, "index.md"), "\n".join(body) + "\n")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def beijing_now():
    """当前北京时间（Actions 机器是 UTC，本地时区不定，统一用 UTC+8 计算）"""
    return dt.datetime.utcnow() + dt.timedelta(hours=8)


def main():
    ap = argparse.ArgumentParser(description="生成 A股每日复盘报告")
    ap.add_argument("--date", help="交易日 YYYY-MM-DD（默认最近交易日）")
    ap.add_argument("--no-site", action="store_true", help="不更新 docs/ 站点文件")
    ap.add_argument("--force", action="store_true", help="报告已存在时强制重新生成")
    args = ap.parse_args()

    latest = fetch_latest_trade_date()
    day = args.date or latest
    backfill = day != latest
    if backfill:
        log("回补模式：%s（最新交易日 %s）" % (day, latest))
    log("交易日: %s" % day)

    report_path = os.path.join(ROOT, "reports", "%s.md" % day)
    # 幂等：定时任务在周末/节假日会指向同一个交易日，已生成就跳过，避免空提交
    if os.path.exists(report_path) and not args.force and not args.date:
        log("报告已存在（%s），跳过。需要重算请加 --force" % report_path)
        return 0

    if backfill:
        log("拉取指数历史 K 线...")
        indices = fetch_index_history(day)
        if not indices:
            log("该日期没有行情数据（非交易日或尚未生成），退出: %s" % day)
            return 1
        breadth = None  # 涨跌分布接口仅返回最新交易日
        sectors = None  # 行业板块接口仅返回最新交易日
    else:
        log("拉取指数行情...")
        indices = fetch_indices()
        log("拉取涨跌分布...")
        breadth = fetch_breadth(day)
        log("拉取板块排行...")
        sectors = fetch_sectors()

    log("拉取涨停池...")
    try:
        zt = fetch_limit_pool("zt", day)
    except Exception as exc:
        log("涨停池获取失败（忽略）: %s" % exc)
        zt = {"count": 0, "max_lbc": 0, "leader": None, "pool": []}

    log("拉取成交额历史...")
    hist = fetch_turnover_history()

    log("拉取自选股行情...")
    wl_stocks = load_watchlist()
    watchlist = fetch_watchlist(wl_stocks, day, backfill)
    # 当日两市成交额
    amounts_today = []
    for label, rows in hist.items():
        for r in rows:
            if r["date"] == day:
                amounts_today.append(r["amount"])
                break
    if len(amounts_today) == len(hist):
        amount = sum(amounts_today)
    else:
        amount = 0.0
        for r in indices:
            if r["name"] in ("上证指数", "深证成指") and r["amount"]:
                amount += float(r["amount"])
    # 前一交易日
    prev_amount = 0.0
    per_label_prev = []
    for label, rows in hist.items():
        idx = None
        for i, r in enumerate(rows):
            if r["date"] == day:
                idx = i
                break
        if idx is not None and idx > 0:
            per_label_prev.append(rows[idx - 1]["amount"])
    if len(per_label_prev) == len(hist):
        prev_amount = sum(per_label_prev)

    turnover = {
        "amount": amount,
        "prev_amount": prev_amount,
        "pct": pct_change_pct(prev_amount, amount) if prev_amount else None,
    }

    state = {
        "trade_date": day,
        "latest_trade_date": latest,
        "backfill": backfill,
        "generated_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S"),
        "indices": indices,
        "breadth": breadth,
        "zt": zt,
        "sectors": sectors,
        "turnover": turnover,
        "watchlist": watchlist,
    }

    markdown = build_markdown(state)
    write_file(report_path, markdown)
    log("报告已写入: %s" % report_path)

    write_file(
        os.path.join(ROOT, "data", "latest.json"),
        json.dumps(state, ensure_ascii=False, indent=2),
    )

    if not args.no_site:
        update_site(day, markdown, os.path.join(ROOT, "reports"))
        log("站点已更新: docs/index.md")

    print(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
