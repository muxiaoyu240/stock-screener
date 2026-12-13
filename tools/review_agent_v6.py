# -*- coding: utf-8 -*-
"""
review_agent_v6.py —— A 股「每日复盘 agent」（本地规则版 + 预留大模型接口）

v6 相对 v5 的提速：离线统计逐只打开 K 线前先只读末行日期，行情截至日不符
的秒跳过，避免 5000+ 只 CSV 全量读尾部（实测本地统计由约 155s 降到约 7s）。

依据：① 个股行情按优先级取当日 realtime 批次存档（out\\realtime\\<日期>.csv，
按代码取最后批次行现算）→ 截面缓存 out\\scan_section.json（样本最大日对齐）→
旧打分池 out\\data_*_lgb.csv 兜底，汇总全市场活跃度、涨跌家数、成交额与强弱分布；
② 市场快照 cache\\market_snapshot.json（`market_snapshot_v2.py` 产出：新浪指数
点位/涨跌/成交额 + 东财行业/概念板块榜）；③ 本地 K 线库离线统计（样本成交额环比、
炸板家数/炸板率、连板高度分布、行业分组强弱榜，仅 K 线末根日期等于行情截至日才纳入）；
④ 页面补充文字（--notes / --notes-file，兼容旧存档）。接共享 llm_client_v2 出七段复盘，
无 Key / 失败回退本地规则模板；缺数据的段落明确标注「未取到」并列出缺哪些。

本地离线统计口径（均为日K近似，非交易所精确口径）：
- 样本成交额环比：行情当日个股成交额合计 vs 本地 K 线前一交易日合计（样本口径，
  不等同沪深指数成交额）。
- 炸板：当日最高价触及涨停价（按 10/20/30cm 阈值）但收盘未封住；炸板率=炸板/触板。
- 连板高度：从末日往回数连续达涨停阈值的天数；一字板/T字板不细分。
- 行业聚合：优先行内行业字段，兜底 peer_valuation\\_industry_map.json 归入国民经济
  行业代码分组，算组内只数/平均涨幅/涨跌家数/涨停家数；组内少于 5 只不进榜单；口径非东财行业榜。

原则（随提示词传给模型，本地模板同样遵守）：
- 不直接推荐买入 / 卖出任何股票，不给具体买卖点、目标价、仓位；
- 重点判断市场强弱、赚钱效应、板块方向与风险信号，不围绕个股下结论；
- 用普通股民听得懂的语言；信息不足明确指出缺哪些数据，不推测、不编造；
- 只依据所给材料。

报告七段：
  一、今日市场温度（偏强 / 中性 / 偏弱 / 分化）
  二、指数表现分析
  三、成交额变化分析
  四、赚钱效应分析
  五、强势板块分析（行业 / 概念）
  六、风险信号分析
  七、下个交易日观察

用法：
    python review_agent_v6.py --snapshot cache/market_snapshot.json --out cache/review.json
"""
import argparse
import csv
import datetime as dt
import glob
import io
import json
import math
import os
import re
import sys

import pandas as pd

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOL_DIR = os.path.join(BASE, "out")
DEFAULT_SNAPSHOT = os.path.join(BASE, "cache", "market_snapshot.json")
KLINE_DIR = os.path.join(BASE, "out", "kline")
IND_MAP = os.path.join(BASE, "out", "peer_valuation", "_industry_map.json")
REALTIME_DIR = os.path.join(BASE, "out", "realtime")
SECTION_JSON = os.path.join(BASE, "out", "scan_section.json")
BASIC_CSV = os.path.join(BASE, "out", "stock_basic.csv")

SECTION_TITLES = [
    "一、今日市场温度（偏强 / 中性 / 偏弱 / 分化）",
    "二、指数表现分析",
    "三、成交额变化分析",
    "四、赚钱效应分析",
    "五、强势板块分析（行业 / 概念）",
    "六、风险信号分析",
    "七、下个交易日观察",
]

EXTRA_RULES = [
    "不直接推荐买入或卖出任何股票，不给出具体买卖点、目标价、仓位安排。",
    "重点判断市场强弱、赚钱效应、板块方向与风险信号，不围绕个股下结论。",
    "用普通股民听得懂的语言，术语后面随一句白话解释。",
    "提供的信息不足时，明确指出还缺哪些数据，不推测、不编造。",
    "只依据所给材料；材料口径冲突时先说明再判断。",
    "样本成交额（打分池个股合计）与指数成交额（沪市 / 深市口径）不同，不要相加或互相替代。",
    "high_pct 是本地模型分位 ≥90% 的个股家数，不等同市场强势股，引用时注明是模型口径。",
    "炸板率、连板高度由本地日K近似推算（最高价触及涨停价但收盘未封住记为炸板），非分时精确口径，引用时注明近似。",
    "本地行业聚合按国民经济行业代码分组，与东财行业榜口径不同；概念排行只在接口可取时引用，取不到不要推测概念方向。",
]

BANNED_WORDS = ["买入", "卖出", "目标价", "仓位", "加仓", "减仓", "可买", "可卖",
                "建议买", "建议卖", "进场", "离场", "抄底", "逃顶", "满仓", "空仓",
                "涨停就追", "跌停割肉"]


def _num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def _f(v, n=2):
    return "—" if v is None else f"{v:.{n}f}"


def _limit_threshold(code6):
    """按板块给涨跌停近似阈值（%）：科创/创业 20cm，北交所 30cm，其余 10cm。"""
    if code6.startswith(("688", "300", "301")):
        return 19.5
    if code6.startswith(("8", "4")):
        return 29.5
    return 9.5


def _latest_pool():
    files = sorted(glob.glob(os.path.join(POOL_DIR, "data_*_lgb.csv")))
    return files[-1] if files else None


def _code6(code):
    return re.sub(r"\D", "", str(code or ""))[-6:].rjust(6, "0") if re.search(
        r"\d", str(code or "")) else ""


def _load_basic_ind():
    """基础表 code6 → industry（realtime 行无行业字段时兜底 join）。"""
    mp = {}
    try:
        if os.path.exists(BASIC_CSV):
            df = pd.read_csv(BASIC_CSV, dtype={"code": str})
            for c, ind in zip(df["code"].astype(str), df.get("industry", pd.Series(dtype=str))):
                k = _code6(c)
                if k and str(ind) not in ("", "nan", "None"):
                    mp[k] = str(ind)
    except Exception:
        pass
    return mp


def _load_realtime_rows():
    """当日盘中批次存档 out\\realtime\\<YYYYMMDD>.csv：按代码取最后批次行现算。

    返回 (rows, as_of_date, source_label)；无当日存档返回 ([], "", "")。
    行键：code/name/date/pct_chg/amount_yi/above_ma20/lgb_pct/industry。
    """
    files = sorted(glob.glob(os.path.join(REALTIME_DIR, "*.csv")))
    if not files:
        return [], "", ""
    path = files[-1]
    try:
        df = pd.read_csv(path, dtype=str)
    except Exception:
        return [], "", ""
    if df is None or len(df) == 0 or "code" not in df.columns:
        return [], "", ""
    df = df.sort_values("time") if "time" in df.columns else df
    last = df.groupby("code", as_index=False).tail(1)
    basic = _load_basic_ind()
    rows, dates = [], set()
    for _, r in last.iterrows():
        c6 = _code6(r.get("code"))
        if not c6:
            continue
        price = _num(r.get("price"))
        prev = _num(r.get("prev_close"))
        amt = _num(r.get("amount"))
        pct = round((price / prev - 1) * 100, 2) if price and prev else None
        rows.append({
            "code": c6, "name": str(r.get("name", "") or ""),
            "date": str(r.get("date", "") or ""),
            "pct_chg": pct,
            "amount_yi": round(amt / 1e8, 1) if amt is not None else None,
            "above_ma20": None, "lgb_pct": None,
            "industry": basic.get(c6, ""),
        })
        if r.get("date"):
            dates.add(str(r["date"]))
    as_of = max(dates) if dates else ""
    return rows, as_of, "realtime 当日批次（out\\realtime）"


def _load_section_rows():
    """截面缓存 scan_section.json：按样本量最大的交易日对齐过滤，避免跨日混算。

    返回 (rows, as_of_date, source_label)；无缓存返回 ([], "", "")。
    """
    if not os.path.exists(SECTION_JSON):
        return [], "", ""
    try:
        data = json.load(open(SECTION_JSON, encoding="utf-8"))
    except Exception:
        return [], "", ""
    if not isinstance(data, list) or not data:
        return [], "", ""
    by_date = {}
    for x in data:
        by_date.setdefault(str(x.get("date", "") or ""), []).append(x)
    if not by_date:
        return [], "", ""
    as_of = max(by_date.items(), key=lambda kv: len(kv[1]))[0]
    basic = _load_basic_ind()
    rows = []
    for x in by_date[as_of]:
        c6 = _code6(x.get("code"))
        if not c6:
            continue
        rows.append({
            "code": c6, "name": str(x.get("name", "") or ""),
            "date": as_of,
            "pct_chg": _num(x.get("pct_chg")),
            "amount_yi": _num(x.get("amount_yi")),
            "above_ma20": str(x.get("above_ma20", "")) == "1",
            "lgb_pct": _num(x.get("lgb_pct")),
            "industry": str(x.get("industry", "") or "") or basic.get(c6, ""),
        })
    return rows, as_of, "本地 K 线截面缓存（scan_section.json）"


def _load_pool_rows():
    """旧打分池兜底：返回 (rows, as_of_date, source_label, pool_file)。"""
    pool = _latest_pool()
    if not pool:
        return [], "", "", ""
    try:
        df = pd.read_csv(pool, dtype={"code": str})
    except Exception:
        return [], "", "", pool
    basic = _load_basic_ind()
    as_of = str(df["date"].max()) if "date" in df.columns else ""
    rows = []
    for _, r in df.iterrows():
        c6 = _code6(r.get("code"))
        if not c6:
            continue
        rows.append({
            "code": c6, "name": str(r.get("name", "") or ""),
            "date": as_of,
            "pct_chg": _num(r.get("pct_chg")),
            "amount_yi": _num(r.get("amount_yi")),
            "above_ma20": str(r.get("above_ma20", "")) == "1",
            "lgb_pct": _num(r.get("lgb_pct")),
            "industry": basic.get(c6, ""),
        })
    return rows, as_of, "旧打分池（data_*_lgb.csv，兜底）", os.path.basename(pool)


def _tail_rows(p, n=6):
    """只读 CSV 末尾 n 根日线（连板/炸板/前一日成交额用不到长历史），
    尾部 seek 取 4KB，避免 5000 只逐只整表 readlines 拖慢复盘。"""
    import csv, io
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8-sig", errors="ignore")
            f.seek(0)
            head = f.readline().decode("utf-8-sig", errors="ignore")
        body = tail.splitlines()[-n:]
        if not body:
            return []
        return list(csv.DictReader(io.StringIO(head + "\n".join(body) + "\n")))
    except Exception:
        return []


def _last_row_date(p):
    """只读末行的日期列（不解析前段、不读表头），用于快速跳过 K 线未更新到
    截至日的个股，避免 5000 只逐只打开并解析 6 行尾部白白耗时。"""
    import csv, io
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size == 0:
                return ""
            f.seek(max(0, size - 1024))
            tail = f.read().decode("utf-8-sig", errors="ignore")
        body = [ln for ln in tail.splitlines() if ln.strip()]
        if not body:
            return ""
        # 末行可能因 1KB 截断不完整，解析失败返回空交由 _tail_rows 兜底
        try:
            reader = csv.DictReader(io.StringIO("date\n" + body[-1] + "\n"))
            row = next(reader, None)
        except Exception:
            return ""
        return str((row or {}).get("date", "") or "")
    except Exception:
        return ""


def _load_ind_map():
    try:
        with open(IND_MAP, "r", encoding="utf-8") as f:
            return json.load(f).get("map", {}) or {}
    except Exception:
        return {}


def build_local_stats(df, pool_date):
    """读本地 K 线 + 行业映射，离线算样本环比、炸板、连板、行业聚合。

    返回 dict；取不到的字段保持 None / 空列表，由上层按未取到降级。
    """
    stats = {"amount_prev_yi": None, "amount_chg_pct": None,
             "touch": 0, "seal": 0, "broken": 0, "broken_rate": None,
             "max_streak": 0, "streak": {}, "kline_n": 0,
             "industry_top": [], "industry_bottom": [], "ind_groups": 0}
    if df is None or "code" not in df.columns:
        return stats

    ind_map = _load_ind_map()
    groups = {}
    prev_amt = 0.0
    prev_n = 0

    for _, row in df.iterrows():
        code = str(row["code"])
        c6 = code[-6:]
        th = _limit_threshold(c6)
        pct = _num(row.get("pct_chg"))

        # —— 行业聚合（只用池内 pct_chg，不读 K 线）——
        ind = str(row.get("industry", "") or "")
        if not ind:
            mk = ki.market_of(c6)
            ind = ind_map.get((mk + "." + c6), "") if mk else ""
        if ind and pct is not None:
            g = groups.setdefault(ind, {"n": 0, "sum": 0.0, "up": 0,
                                        "down": 0, "lu": 0})
            g["n"] += 1
            g["sum"] += pct
            if pct > 0:
                g["up"] += 1
            elif pct < 0:
                g["down"] += 1
            if pct >= th:
                g["lu"] += 1

        # —— 个股 K 线情绪（炸板 / 连板 / 前一日成交额）——
        sym = ki.sym_of(code)
        p = os.path.join(KLINE_DIR, sym + ".csv") if sym else ""
        if not p or not os.path.exists(p):
            continue
        # 先只读末行日期快速跳过；未更新到截至日的个股不纳入本地情绪统计，
        # 避免逐只解析 6 行尾部（v6 提速：此前 5000 只白读一遍约 150 秒）
        if _last_row_date(p) != str(pool_date):
            continue
        rows = _tail_rows(p, 6)
        if len(rows) < 2:
            continue
        stats["kline_n"] += 1
        last, prev = rows[-1], rows[-2]
        pc = _num(prev["close"])
        hi = _num(last["high"])
        cl = _num(last["close"])
        am1 = _num(prev["amount"])
        if am1 is not None:
            prev_amt += am1
            prev_n += 1

        if pc and pc > 0 and hi is not None and cl is not None:
            hit = hi / pc - 1 >= th / 100 - 0.003
            locked = cl / pc - 1 >= th / 100 - 0.003
            if hit:
                stats["touch"] += 1
                if locked:
                    stats["seal"] += 1
                else:
                    stats["broken"] += 1

        streak = 0
        for r in reversed(rows):
            rp = _num(r.get("pct_chg"))
            if rp is not None and rp >= th - 0.3:
                streak += 1
            else:
                break
        if streak >= 1:
            stats["streak"][str(streak)] = stats["streak"].get(str(streak), 0) + 1
            stats["max_streak"] = max(stats["max_streak"], streak)

    if prev_n:
        stats["amount_prev_yi"] = round(prev_amt / 1e8, 1)

    inds = []
    for name, g in groups.items():
        if g["n"] < 5:  # 样本太小的行业不进榜单，避免三五只票带偏排名
            continue
        inds.append({"name": name, "pct": round(g["sum"] / g["n"], 2),
                     "n": g["n"], "up": g["up"], "down": g["down"],
                     "limit_up": g["lu"]})
    inds.sort(key=lambda x: x["pct"], reverse=True)
    stats["industry_top"] = inds[:5]
    stats["industry_bottom"] = inds[-5:][::-1] if inds else []
    stats["ind_groups"] = len(groups)

    if stats["touch"] > 0:
        stats["broken_rate"] = round(stats["broken"] / stats["touch"] * 100, 1)
    return stats


def load_snapshot(path):
    """读市场快照 json；不存在 / 解析失败返回 None。"""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return None


def build_facts(notes, snapshot=None):
    """汇总全市场统计并并入市场快照（指数 / 板块）。

    个股行情选源优先级：当日 realtime 批次存档 → 截面 scan_section.json → 旧打分池兜底；
    缺项记进 missing，历史情绪指标仅在本地 K 线末根日期等于行情截至日时纳入。
    """
    facts = {"date": "", "total": 0, "up": 0, "down": 0, "flat": 0,
             "limit_up": 0, "limit_down": 0, "amount_yi": None,
             "avg_pct": None, "above_ma20": 0, "high_pct": 0,
             "high_pct_desc": "",
             "notes": (notes or "").strip(), "missing": [], "pool_file": "",
             "data_source": "", "source_file": "",
             "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
             "indices": [], "industry": {"top": [], "bottom": []},
             "concept": {"top": [], "bottom": []}, "snapshot_errors": [],
             "local": {}}

    if snapshot:
        facts["indices"] = snapshot.get("indices") or []
        facts["industry"] = snapshot.get("industry") or {"top": [], "bottom": []}
        facts["concept"] = snapshot.get("concept") or {"top": [], "bottom": []}
        facts["snapshot_errors"] = snapshot.get("errors") or []

    # ---- 个股行情选源：当日实时批次 → 截面 → 旧打分池 ----
    rows, as_of, source = _load_realtime_rows()
    if rows:
        facts["data_source"] = source
    else:
        rows, as_of, source = _load_section_rows()
        if rows:
            facts["data_source"] = source
        else:
            rows, as_of, source, pool_file = _load_pool_rows()
            facts["data_source"] = source
            facts["pool_file"] = pool_file

    facts["date"] = as_of

    if not rows:
        facts["missing"].append("本地无可用个股行情（当日实时批次 / 截面 / 打分池均缺），活跃度与成交额无法统计")
    else:
        df = pd.DataFrame(rows)
        facts["total"] = len(df)

        pct = df["pct_chg"].apply(_num) if "pct_chg" in df.columns else pd.Series(dtype=float)
        facts["up"] = int((pct > 0).sum())
        facts["down"] = int((pct < 0).sum())
        facts["flat"] = int((pct == 0).sum())
        facts["avg_pct"] = round(float(pct.dropna().mean()), 2) if pct.notna().any() else None

        if "amount_yi" in df.columns:
            amt = df["amount_yi"].apply(_num).dropna()
            facts["amount_yi"] = round(float(amt.sum()), 1) if len(amt) else None

        if "above_ma20" in df.columns:
            facts["above_ma20"] = int(df["above_ma20"].apply(
                lambda v: v in (True, 1, "1")).sum())

        if "lgb_pct" in df.columns:
            hp = df["lgb_pct"].apply(_num)
            if hp.notna().any():
                facts["high_pct"] = int((hp >= 90).sum())
                facts["high_pct_desc"] = "high_pct=模型分位≥90%家数（本地模型口径，不等同市场强势股）"
            else:
                facts["missing"].append("模型分位未取到（实时批次无模型分字段）")

        codes = df["code"].astype(str).str[-6:] if "code" in df.columns else pd.Series(dtype=str)
        lu = ld = 0
        for c6, p in zip(codes, pct):
            if p is None:
                continue
            th = _limit_threshold(c6)
            if p >= th:
                lu += 1
            elif p <= -th:
                ld += 1
        facts["limit_up"] = lu
        facts["limit_down"] = ld

        stats = build_local_stats(df, facts["date"])
        if facts["amount_yi"] is not None and stats["amount_prev_yi"]:
            prev = stats["amount_prev_yi"]
            if prev > 0:
                stats["amount_chg_pct"] = round(
                    (facts["amount_yi"] / prev - 1) * 100, 1)
        facts["local"] = stats

    # ---- 指数日期与个股截至日口径错位提示 ----
    idx_dates = {str(i.get("date", "")) for i in facts["indices"] if i.get("date")}
    if facts["date"] and idx_dates and facts["date"] not in idx_dates:
        facts["snapshot_errors"].append(
            f"指数行情日期 {sorted(idx_dates)[0]} 与个股截至日 {facts['date']} 不一致，口径请勿混用")

    # ---- 快照维度缺项判断 ----
    has_index = any(i.get("price") is not None or i.get("pct") is not None
                    for i in facts["indices"])
    if not has_index:
        facts["missing"].append("未取到主要指数（上证 / 深成 / 创业板 / 科创50）点位与涨跌")
    has_ind = facts["industry"].get("top") or facts["industry"].get("bottom")
    has_con = facts["concept"].get("top") or facts["concept"].get("bottom")
    loc = facts.get("local") or {}
    has_ind_local = bool(loc.get("industry_top"))
    if not has_ind and not has_ind_local:
        facts["missing"].append("未取到行业板块涨跌排行（接口限流，本地行业映射样本也不足）")
    if not has_con:
        facts["missing"].append("未取到概念板块涨跌排行（本地无概念成分映射，接口限流或无缓存）")
    if loc.get("amount_chg_pct") is None:
        facts["missing"].append("无样本成交额环比前一日数据，无法判断个股量能放大还是萎缩")
    if loc.get("touch", 0) == 0 and loc.get("max_streak", 0) == 0:
        facts["missing"].append("无炸板率、连板高度等短线情绪数据（本地K线未取到足够触板/连板个股）")
    return facts


def _temp(facts):
    total = facts["total"] or 1
    up_ratio = facts["up"] / total
    avg = facts["avg_pct"]
    lu, ld = facts["limit_up"], facts["limit_down"]
    if up_ratio >= 0.60 and lu > ld:
        return "偏强", f"上涨家数占 {up_ratio*100:.0f}%，涨停 {lu} 多于跌停 {ld}"
    if up_ratio <= 0.40 and ld >= lu:
        return "偏弱", f"下跌家数占 {(1-up_ratio)*100:.0f}%，跌停 {ld} 多于涨停 {lu}"
    if abs(up_ratio - 0.5) <= 0.10 and ld > 0:
        return "分化", f"涨跌家数接近（涨 {facts['up']} / 跌 {facts['down']}），且有 {ld} 家跌停"
    return "中性", f"上涨 {facts['up']} 家、下跌 {facts['down']} 家，平均涨幅 {_f(avg, 1)}%"


def build_sections(facts):
    """本地规则模板：能算的给数字与白话判断，缺项标注未取到。"""
    total = facts["total"] or 1
    secs = []

    # 一、市场温度
    label, reason = _temp(facts)
    s1 = [f"  温度判断：{label}。", f"  依据：{reason}。"]
    if facts["date"]:
        src = facts.get("data_source") or "本地行情"
        s1.append(f"  统计口径：行情截至 {facts['date']}，共 {facts['total']} 只（来源：{src}）。")
        if facts.get("generated_at"):
            s1.append(f"  报告生成时间：{facts['generated_at']}。")
        today = dt.date.today().strftime("%Y-%m-%d")
        if facts["date"] != today:
            s1.append(f"  提示：本地行情截至 {facts['date']}，非今日（{today}）；"
                      "个股活跃度为最近一个已落地交易日口径，今日盘面请先补 K 线 / 实时批次。")
    s1.append("  说明：温度仅由个股涨跌与停跌家数近似，未结合指数点位与成交量，倾向仅供参考。")
    secs.append({"title": SECTION_TITLES[0], "body": "\n".join(s1)})

    # 二、指数表现
    s2 = []
    idx_rows = []
    for i in facts["indices"]:
        if i.get("price") is None and i.get("pct") is None:
            continue
        pct = _f(i.get("pct"), 2)
        row = f"  · {i.get('name')}：{_f(i.get('price'), 2)}（涨跌幅 {pct}%）"
        if i.get("amount_yi") is not None:
            row += f"，成交额约 {_f(i['amount_yi'], 1)} 亿"
        idx_rows.append(row)
    if idx_rows:
        s2.append("  主要指数行情：")
        s2.extend(idx_rows)
    else:
        s2.append("  未取到主要指数（上证 / 深成 / 创业板 / 科创50）的点位与涨跌。")
    if facts["notes"]:
        s2.append("  补充材料：" + facts["notes"].replace("\n", "；").strip())
    if facts["snapshot_errors"]:
        s2.append("  取数提示：" + "；".join(facts["snapshot_errors"]))
    secs.append({"title": SECTION_TITLES[1], "body": "\n".join(s2)})

    # 三、成交额
    loc = facts.get("local") or {}
    s3 = []
    if facts["amount_yi"] is not None:
        s3.append(f"  本地打分池样本合计成交额约 {_f(facts['amount_yi'], 1)} 亿元（样本口径，非全市场）。")
    else:
        s3.append("  未取到个股成交额数据。")
    if loc.get("amount_chg_pct") is not None:
        s3.append(f"  样本成交额环比前一交易日 {loc['amount_chg_pct']:+.1f}%"
                  f"（前一日样本约 {_f(loc.get('amount_prev_yi'), 1)} 亿；个股样本口径，不等同沪深指数成交额）。")
    else:
        s3.append("  样本成交额环比：本地 K 线前一日成交额不足，无法判断个股样本放量 / 缩量。")
    sh_amt = next((i.get("amount_yi") for i in facts["indices"] if i.get("sym") == "sh000001"), None)
    sz_amt = next((i.get("amount_yi") for i in facts["indices"] if i.get("sym") == "sz399001"), None)
    if sh_amt is not None and sz_amt is not None:
        s3.append(f"  指数口径参考：沪市约 {_f(sh_amt, 1)} 亿、深市约 {_f(sz_amt, 1)} 亿，合计约 {_f(sh_amt + sz_amt, 1)} 亿。")
    vol_lines = [f"{i.get('name')} {i['volume_chg_pct']:+.1f}%"
                 for i in facts["indices"] if i.get("volume_chg_pct") is not None]
    if vol_lines:
        s3.append("  指数成交量环比（近两日，日K口径）：" + "、".join(vol_lines)
                  + "；成交量非成交额，仅作量能辅助参考。")
    s3.append("  注：指数口径（沪 / 深）历史成交额本地未存，指数层面的成交额环比需补指数历史行情；样本与指数成交额不可相加或互替。")
    secs.append({"title": SECTION_TITLES[2], "body": "\n".join(s3)})

    # 四、赚钱效应
    s4 = [f"  上涨 {facts['up']} 家、下跌 {facts['down']} 家、平盘 {facts['flat']} 家，"
          f"上涨占比 {(facts['up']/total)*100:.0f}%。",
          f"  涨停近似 {facts['limit_up']} 家、跌停近似 {facts['limit_down']} 家"
          "（按 10cm / 20cm / 30cm 板块阈值粗分，非交易所精确口径）。"]
    if facts["avg_pct"] is not None:
        s4.append(f"  个股平均涨幅 {_f(facts['avg_pct'], 1)}%。")
    if facts["high_pct"]:
        s4.append(f"  模型分位 ≥90% 的强势个股 {facts['high_pct']} 家（仅本地模型口径，不等同市场强势股）。")
    if loc.get("touch"):
        s4.append(f"  触板 {loc['touch']} 家，封死 {loc['seal']} 家，炸板 {loc['broken']} 家，"
                  f"炸板率约 {_f(loc.get('broken_rate'), 1)}%"
                  "（日K近似：最高价触及涨停价但收盘未封住，认不出盘中反复开板与封单大小）。")
    if loc.get("max_streak", 0) >= 1:
        dist = "、".join(f"{k}板 {v} 家" for k, v in
                         sorted(loc["streak"].items(), key=lambda kv: int(kv[0])))
        s4.append(f"  连板：最高 {loc['max_streak']} 连板，{dist}（日K近似口径，不细分一字 / T字板）。")
    if facts["limit_down"] > facts["limit_up"]:
        s4.append("  短线情绪偏弱：跌停多于涨停，亏钱效应相对明显。")
    elif facts["limit_up"] > facts["limit_down"]:
        s4.append("  短线情绪偏暖：涨停多于跌停；连板高度与炸板率见上，仍需结合板块持续性确认。")
    secs.append({"title": SECTION_TITLES[3], "body": "\n".join(s4)})

    # 五、强势板块
    def _board_line(items):
        line = []
        for b in items:
            lead = ""
            if b.get("lead") and str(b["lead"]) not in ("", "nan", "None"):
                lead = f"，领涨 {b['lead']}"
            line.append(f"{b['name']}（{_f(b.get('pct'), 2)}%{lead}）")
        return line

    s5 = []
    ind_top = facts["industry"].get("top") or []
    ind_bot = facts["industry"].get("bottom") or []
    con_top = facts["concept"].get("top") or []
    con_bot = facts["concept"].get("bottom") or []
    loc_ind_top = loc.get("industry_top") or []
    loc_ind_bot = loc.get("industry_bottom") or []

    def _ind_local_line(items):
        out = []
        for b in items:
            out.append(f"{b['name']}（均涨幅 {_f(b.get('pct'), 2)}%，{b['n']} 家，"
                       f"涨 {b['up']}/跌 {b['down']}，涨停 {b['limit_up']}）")
        return out

    if ind_top:
        s5.append("  行业领涨：" + "、".join(_board_line(ind_top)))
    elif loc_ind_top:
        s5.append("  行业（本地个股聚合口径，非东财行业榜）领涨：" + "、".join(_ind_local_line(loc_ind_top)))
    if ind_bot:
        s5.append("  行业领跌：" + "、".join(_board_line(ind_bot)))
    elif loc_ind_bot:
        s5.append("  行业（本地个股聚合口径）领跌：" + "、".join(_ind_local_line(loc_ind_bot)))
    if con_top:
        s5.append("  概念领涨：" + "、".join(_board_line(con_top)))
    if con_bot:
        s5.append("  概念领跌：" + "、".join(_board_line(con_bot)))
    if not (ind_top or ind_bot or con_top or con_bot or loc_ind_top or loc_ind_bot):
        s5.append("  未取到行业板块与概念板块的涨跌排行。")
    elif not con_top and not con_bot:
        s5.append("  概念板块排行未取到（本地无概念成分映射）；行业方向为本地个股聚合近似，不代表东财概念榜。")
    if facts["notes"]:
        s5.append("  补充材料提到的方向：" + facts["notes"].replace("\n", "；").strip())
    s5.append("  缺：板块内个股贡献、板块资金流向与持续性；榜单为当日快照，不代表趋势延续。")
    secs.append({"title": SECTION_TITLES[4], "body": "\n".join(s5)})

    # 六、风险信号
    risks = []
    if facts["down"] > facts["up"]:
        risks.append("下跌家数多于上涨，市场面偏弱")
    if facts["limit_down"] > 0:
        risks.append(f"存在 {facts['limit_down']} 家跌停，注意个股风险扩散")
    if facts["amount_yi"] is None:
        risks.append("成交额未取到，无法判断是否缩量")
    has_idx = any(i.get("price") is not None or i.get("pct") is not None for i in facts["indices"])
    has_board = facts["industry"].get("top") or facts["concept"].get("top")
    if not has_idx and not has_board:
        risks.append("缺少指数与板块材料，判断维度不全，结论需谨慎")
    s6 = ["  识别到的风险信号：" + ("；".join(risks) if risks else "本次取数范围内未识别到明显风险信号。")]
    s6.append("  注：分化、缩量、炸板、短线过热等信号需指数、量能、连板数据配合，部分本地未取到。")
    secs.append({"title": SECTION_TITLES[5], "body": "\n".join(s6)})

    # 七、下个交易日观察
    obs = [
        "上涨家数能否回升到过半，涨跌停对比是否改善",
        "成交额能否维持 / 放大（需补前一日成交额做对比）",
        "领涨方向是否延续，还是出现高低切换",
        "跌停家数是否收敛，有无新增风险扩散",
    ]
    s7 = ["  下个交易日可验证的观察条件："]
    for o in obs:
        s7.append("  · " + o)
    s7.append("  免责说明：本复盘为数据整理与规则归纳，不构成任何操作建议，不含目标价与持仓安排。")
    secs.append({"title": SECTION_TITLES[6], "body": "\n".join(s7)})
    return secs


def qa_check(sections, facts):
    full = "\n".join(s["body"] for s in sections)
    scan = "\n".join(ln for ln in full.splitlines() if "免责说明" not in ln)
    issues = []
    hit = [w for w in BANNED_WORDS if w in scan]
    if hit:
        issues.append("移除买卖 / 目标价 / 仓位类表述：" + "、".join(hit))
    if len(sections) != len(SECTION_TITLES):
        issues.append("章节不齐，需补齐七段")
    return {"checks": [], "issues": issues, "cautious": bool(issues)}


def cautious_revise(sections, issues):
    out = []
    for s in sections:
        body = s["body"]
        for w in BANNED_WORDS:
            body = body.replace(w, "相关信号")
        out.append({"title": s["title"], "body": body})
    out.append({"title": "自检修订说明",
                "body": "  自检提示：本版已按——" + "；".join(issues) + "——修订得更谨慎。"})
    return out


def call_llm(facts, outline):
    empty = {"sections": None, "meta": {
        "mode": "error", "model": "", "elapsed_s": 0.0, "usage": None,
        "facts_chars": 0, "reason": "客户端调用异常"}}
    try:
        import llm_client_v2 as llm
        return llm.chat_sections("A股每日复盘 agent", facts, outline, EXTRA_RULES)
    except Exception as e:
        empty["meta"]["reason"] = f"{type(e).__name__}: {e}"
        return empty


def _write(path, result):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", default="", help="页面补充的盘面 / 指数 / 板块文字")
    ap.add_argument("--notes-file", default="", help="补充文字落盘的临时文件，优先于 --notes")
    ap.add_argument("--snapshot", default=DEFAULT_SNAPSHOT, help="市场快照 json（market_snapshot_v1 产出）")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    notes = a.notes
    if a.notes_file and os.path.exists(a.notes_file):
        try:
            with open(a.notes_file, "r", encoding="utf-8") as f:
                notes = f.read()
        except Exception:
            pass
    facts = build_facts(notes, load_snapshot(a.snapshot))
    result = {"date": facts["date"], "notes": facts["notes"], "facts": facts,
              "sections": [], "qa": {}, "agent_mode": "local-rule",
              "agent_meta": {}, "error": None}

    llm_res = call_llm(facts, SECTION_TITLES)
    llm_sections = (llm_res or {}).get("sections")
    result["agent_meta"] = (llm_res or {}).get("meta") or {}
    if llm_sections:
        result["agent_mode"] = "llm"
        result["sections"] = llm_sections
        result["qa"] = {"checks": [], "issues": [], "cautious": False}
    else:
        sections = build_sections(facts)
        qa = qa_check(sections, facts)
        if qa["cautious"]:
            sections = cautious_revise(sections, qa["issues"])
        result["sections"] = sections
        result["qa"] = qa
        if result["agent_meta"].get("mode") not in ("disabled", "error"):
            result["agent_meta"]["mode"] = "local-rule"

    _write(a.out, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
