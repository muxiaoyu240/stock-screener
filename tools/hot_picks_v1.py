# -*- coding: utf-8 -*-
"""hot_picks_v1.py —— AI 选股输入框「热门组合」话术库。

三来源：
  1. 内置常用话术（趋势/形态/量能/基本面/排雷，纯本地，永远可用）；
  2. 东财热搜概念词（ak.stock_hot_keyword_em，按热度聚合去重）；
  3. 东财概念板块涨幅榜（ak.stock_board_concept_name_em，限流/失败时跳过）。

轻口径：只拼可选股的自然语言话术，最终条件仍由 nl_cond 翻译，本模块不直接出条件。
当日缓存：cache/hot_picks.json；离线/失败沿用旧缓存或内置库兜底，不抛异常。
"""
import os
import json
import datetime as dt

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE, "cache")
CACHE_FILE = os.path.join(CACHE_DIR, "hot_picks.json")

# 分类 → 内置话术（只用 nl_cond 本地兜底/模型都能接住的词，避免拼出翻不出的“金叉”等）
BUILTIN = [
    {"cat": "趋势动量", "text": "站上20日均线，均线多头，趋势向上"},
    {"cat": "趋势动量", "text": "近5日上涨，站上10日均线"},
    {"cat": "趋势动量", "text": "放量突破20日均线"},
    {"cat": "技术形态", "text": "回踩支撑不破，缩量企稳"},
    {"cat": "技术形态", "text": "MACD柱由负转正，站上20日均线"},
    {"cat": "量能资金", "text": "放量，成交活跃，量比放大"},
    {"cat": "量能资金", "text": "连续放量，量能持续放大"},
    {"cat": "量能资金", "text": "主力资金流入，资金关注度高"},
    {"cat": "量能资金", "text": "高换手，交投活跃"},
    {"cat": "基本面", "text": "业绩增长，净利同比增长"},
    {"cat": "基本面", "text": "营收增长，收入增长"},
    {"cat": "风险排除", "text": "非ST，未涨停，不追高"},
]


def _today():
    return dt.date.today().strftime("%Y-%m-%d")


def load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and isinstance(obj.get("picks"), list):
            return obj
    except Exception:
        pass
    return {}


def cache_fresh():
    return load_cache().get("date") == _today()


def save_cache(picks, note=""):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        obj = {
            "date": _today(),
            "saved_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": note,
            "picks": picks,
        }
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _norm_concept(name):
    s = str(name or "").strip()
    for w in ("概念", "题材", "板块"):
        if s.endswith(w):
            s = s[:-len(w)]
    return s.strip()


def _pick_col(df, cols):
    return next((c for c in cols if c in df.columns), None)


def fetch_hot_keywords(top=8):
    import akshare as ak
    df = ak.stock_hot_keyword_em()
    col_name = _pick_col(df, ("概念名称", "概念", "名称"))
    col_heat = _pick_col(df, ("热度", "heat"))
    if col_name is None:
        return []
    heat = {}
    for _, r in df.iterrows():
        name = _norm_concept(r[col_name])
        if not name:
            continue
        h = 0.0
        if col_heat is not None:
            try:
                h = float(r[col_heat] or 0)
            except Exception:
                h = 0.0
        heat[name] = heat.get(name, 0.0) + h
    ranked = sorted(heat.items(), key=lambda x: x[1], reverse=True)
    return [{"concept": n, "heat": h} for n, h in ranked[:top]]


def fetch_concept_top(top=8):
    import akshare as ak
    df = ak.stock_board_concept_name_em()
    col_name = _pick_col(df, ("板块名称", "概念名称", "名称"))
    col_chg = _pick_col(df, ("涨跌幅", "涨跌幅(%)", "涨跌额"))
    if col_name is None:
        return []
    rows = []
    for _, r in df.iterrows():
        name = _norm_concept(r[col_name])
        chg = 0.0
        if col_chg is not None:
            try:
                chg = float(r[col_chg] or 0)
            except Exception:
                chg = 0.0
        if name:
            rows.append((name, chg))
    rows.sort(key=lambda x: x[1], reverse=True)
    return [{"concept": n, "chg": c} for n, c in rows[:top]]


def _builtin_picks():
    return [{"cat": p["cat"], "text": p["text"], "src": "内置"} for p in BUILTIN]


def build_picks(online=True):
    picks = _builtin_picks()
    if online:
        try:
            for it in fetch_hot_keywords():
                c = it["concept"]
                picks.append({"cat": "当日热搜", "text": f"{c}概念，放量上涨，站上20日均线",
                              "src": "热搜", "concept": c})
        except Exception:
            pass
        try:
            for it in fetch_concept_top():
                c = it["concept"]
                picks.append({"cat": "板块热点", "text": f"{c}板块领涨，放量，趋势向上",
                              "src": "板块", "concept": c})
        except Exception:
            pass
    seen, out = set(), []
    for p in picks:
        if p["text"] in seen:
            continue
        seen.add(p["text"])
        out.append(p)
    return out


def refresh(online=True):
    """抓在线并合并内置，写当日缓存；任何异常回退旧缓存/内置库，不抛。返回 (picks, 来源)。"""
    try:
        picks = build_picks(online=online)
        if picks:
            save_cache(picks, note="在线合并" if online else "内置库")
            return picks, "ok"
    except Exception:
        pass
    cached = load_cache()
    if cached.get("picks"):
        return cached["picks"], "cache"
    return _builtin_picks(), "builtin"


def get_picks(online=True):
    """界面读取入口：有缓存用缓存（fresh 标记当日是否有效），无缓存回内置。"""
    cached = load_cache()
    if cached.get("picks"):
        return cached["picks"], cache_fresh()
    return _builtin_picks(), False
