# -*- coding: utf-8 -*-
"""
策略分组打分与 OR/AND 聚合工具（2a）

职责（纯函数，不依赖主程序控件；单条条件是否满足由主程序 pass_cond 判定后回传 matched）：
- aggregate_gate：独立条件 AND；同名 OR 组内 OR、组间 AND。
- score_rows：技术/财务/资金/估值/事件五组，组内连续因子按截面分位归一化（0~100），
  组间按权重加权汇总成 comp_score；缺值因子自动剔除并重归一化；打分仅用于排序，不做硬剔除。
- BUILTIN_TEMPLATES：内置策略模板（价值/成长/突破/回踩/逆势抗跌/高股息/小盘动量/缩量企稳/
  大盘蓝筹/短线活跃/资金关注/中盘均衡），每套含条件勾选阈值、OR 组归属、五组权重。

口径限制：
- 分位为当日截面内相对排名，非历史时序分位；因子缺失不计入该组权重。
- 事件组当前无批量事件因子，权重保留接口、默认不参与。
"""

import os
import json
import statistics

# ---------------- 五组映射 ----------------
CAT_GROUP = {
    "常用": "tech", "价格": "tech", "量能技术": "tech",
    "盈利能力": "fund", "成长": "fund", "财务结构": "fund",
    "资金情绪": "money",
    "估值": "val", "估值位置": "val",
}
GROUPS = ["tech", "fund", "money", "val", "event"]
GROUP_LABEL = {"tech": "技术", "fund": "财务", "money": "资金",
               "val": "估值", "event": "事件"}

# 每组参与打分的连续因子：(row 字段, 方向 +1 越大越好 / -1 越小越好)
GROUP_FACTORS = {
    "tech": [("smooth", 1), ("dd20", -1), ("upvol", 1), ("vol_ratio", 1),
             ("amount_yi", 1), ("ret20", 1), ("rsi14", 1), ("boll_pos", 1)],
    "fund": [("roe", 1), ("gross_margin", 1), ("net_profit_yi", 1),
             ("revenue_yoy", 1), ("profit_yoy", 1), ("net_margin", 1), ("ocf_ps", 1)],
    "money": [("lhb_net_buy_yi", 1), ("fund5", 1), ("cmf20", 1), ("rzye_yi", 0)],
    "val": [("pe_pctile", -1), ("pb_pctile", -1), ("price_pos_250", -1)],
    "event": [],
}

DEFAULT_WEIGHTS = {"tech": 35.0, "fund": 25.0, "money": 15.0, "val": 15.0, "event": 10.0}


def _num(v):
    try:
        if v is None or (isinstance(v, float) and v != v):
            return None
        return float(v)
    except Exception:
        return None


def aggregate_gate(matched, cond_groups):
    """OR 组聚合硬门槛。

    matched: {key: bool} 每条勾选项是否满足（主程序判定）。
    cond_groups: {key: 组名}；组名 None/"" 表示独立条件。
    返回：独立条件 AND；同名组内 OR、组间 AND。
    """
    groups = {}
    independent = []
    for key, ok in matched.items():
        grp = (cond_groups or {}).get(key)
        if grp:
            groups.setdefault(grp, []).append(bool(ok))
        else:
            independent.append(bool(ok))
    if not all(independent):
        return False
    for grp, oks in groups.items():
        if not any(oks):      # 组内全不满足 → 该组不过
            return False
    return True


def _rank_pct(vals):
    """截面分位：返回与 vals 等长的 0~1 排名（越大越靠前）；NaN 留 None。"""
    idx_valid = [(i, v) for i, v in enumerate(vals) if v is not None]
    n = len(idx_valid)
    out = [None] * len(vals)
    if n == 0:
        return out
    order = sorted(range(n), key=lambda k: idx_valid[k][1])
    ranks = [0.0] * n
    for rank_pos, k in enumerate(order):
        # 平均名次处理并列（这里取简洁名次）
        ranks[k] = (rank_pos + 1) / n
    for k, (i, _) in enumerate(idx_valid):
        out[i] = ranks[k]
    return out


def score_rows(rows, group_weights=None, spec_meta=None):
    """五组归一化打分，写回 row["comp_score"] 与 row["g_scores"]。

    group_weights: {组: 权重}，缺省用 DEFAULT_WEIGHTS；自动按可用组归一化。
    spec_meta: 预留（可按条件启用状态裁剪因子），本轮未用。
    返回 rows（原地改写）。
    """
    if not rows:
        return rows
    weights = dict(DEFAULT_WEIGHTS)
    if group_weights:
        for g in GROUPS:
            if g in group_weights and group_weights[g] is not None:
                try:
                    weights[g] = float(group_weights[g])
                except (TypeError, ValueError):
                    pass

    n = len(rows)
    # 每组因子的截面分位矩阵
    group_pcts = {g: [] for g in GROUPS}
    for g, factors in GROUP_FACTORS.items():
        for field, direction in factors:
            raw = [_num(r.get(field)) for r in rows]
            pct = _rank_pct(raw)
            for i, p in enumerate(pct):
                if p is not None and direction < 0:
                    p = 1.0 - p
                group_pcts[g].append((i, p))
        # 组内按票聚合：可用因子均分
    # 逐票算组均分
    group_score = {g: [[] for _ in range(n)] for g in GROUPS}
    for g, entries in group_pcts.items():
        for i, p in entries:
            if p is not None:
                group_score[g][i].append(p)

    avail_w = {g: weights[g] for g in GROUPS if any(group_score[g][i] for i in range(n))}
    wsum = sum(avail_w.values()) or 1.0

    for i, r in enumerate(rows):
        g_scores = {}
        for g in GROUPS:
            vals = group_score[g][i]
            g_scores[g] = round(statistics.mean(vals) * 100, 1) if vals else None
        comp = 0.0
        wused = 0.0
        for g, w in avail_w.items():
            if g_scores[g] is not None:
                comp += w * g_scores[g]
                wused += w
        comp = comp / wused if wused else 0.0
        r["g_scores"] = g_scores
        r["comp_score"] = round(comp, 1)
    return rows


# ---------------- 内置策略模板 ----------------
# conds: {key: {"on": bool, "lo": str, "hi": str}}；groups: {key: 组名}；weights: {组: 权重}
BUILTIN_TEMPLATES = [
    {
        "name": "价值低估",
        "desc": "低估值分位 + 盈利稳健 + 回撤浅，偏防守",
        "weights": {"tech": 20.0, "fund": 35.0, "money": 10.0, "val": 35.0, "event": 0.0},
        "conds": {
            "pe_pctile": {"on": True, "lo": "0", "hi": "30"},
            "pb_pctile": {"on": True, "lo": "0", "hi": "30"},
            "roe": {"on": True, "lo": "8", "hi": "100"},
            "dd20": {"on": True, "lo": "-15", "hi": None},
            "not_st": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
    {
        "name": "成长进攻",
        "desc": "营收/净利同比高增 + 中期趋势向上",
        "weights": {"tech": 30.0, "fund": 40.0, "money": 10.0, "val": 20.0, "event": 0.0},
        "conds": {
            "revenue_yoy": {"on": True, "lo": "15", "hi": "500"},
            "profit_yoy": {"on": True, "lo": "15", "hi": "500"},
            "ret65": {"on": True, "lo": "0", "hi": "60"},
            "above_ma20": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
    {
        "name": "趋势突破",
        "desc": "放量站上平台、MACD/KDJ 多头，动量偏强",
        "weights": {"tech": 55.0, "fund": 15.0, "money": 15.0, "val": 15.0, "event": 0.0},
        "conds": {
            "kj_break": {"on": True, "lo": None, "hi": None},
            "macd_bull": {"on": True, "lo": None, "hi": None},
            "kdj_bull": {"on": True, "lo": None, "hi": None},
            "amount_yi": {"on": True, "lo": "2", "hi": None},
        },
        "groups": {"macd_bull": "动量", "kdj_bull": "动量", "kj_break": "动量"},
    },
    {
        "name": "回踩企稳",
        "desc": "回踩 20 日线缩量不破、资金转正",
        "weights": {"tech": 50.0, "fund": 20.0, "money": 20.0, "val": 10.0, "event": 0.0},
        "conds": {
            "kj_pullback": {"on": True, "lo": None, "hi": None},
            "kj_cmf": {"on": True, "lo": None, "hi": None},
            "smooth": {"on": True, "lo": "0.6", "hi": None},
        },
        "groups": {},
    },
    {
        "name": "逆势抗跌",
        "desc": "大盘弱时回撤浅、走势顺滑、相对抗跌",
        "weights": {"tech": 60.0, "fund": 20.0, "money": 10.0, "val": 10.0, "event": 0.0},
        "conds": {
            "dd20": {"on": True, "lo": "-8", "hi": None},
            "smooth": {"on": True, "lo": "0.8", "hi": None},
            "vol20_ann": {"on": True, "lo": "0", "hi": "40"},
        },
        "groups": {},
    },
    {
        "name": "高股息防守",
        "desc": "低估值分位 + 低波动 + 财务稳健（股息率字段待补，先以估值/稳健代替）",
        "weights": {"tech": 20.0, "fund": 35.0, "money": 5.0, "val": 40.0, "event": 0.0},
        "conds": {
            "pb_pctile": {"on": True, "lo": "0", "hi": "25"},
            "gross_margin": {"on": True, "lo": "20", "hi": "100"},
            "vol20_ann": {"on": True, "lo": "0", "hi": "35"},
        },
        "groups": {},
    },
    {
        "name": "小盘动量",
        "desc": "中小市值 + 中期动量 + 换手活跃（流通市值下限由估值条件兜底）",
        "weights": {"tech": 50.0, "fund": 15.0, "money": 20.0, "val": 15.0, "event": 0.0},
        "conds": {
            "ret20": {"on": True, "lo": "5", "hi": "30"},
            "turnover": {"on": True, "lo": "3", "hi": "15"},
            "upvol": {"on": True, "lo": "1", "hi": None},
        },
        "groups": {},
    },
    {
        "name": "缩量企稳",
        "desc": "低位缩量、波动收敛、未破位",
        "weights": {"tech": 55.0, "fund": 20.0, "money": 10.0, "val": 15.0, "event": 0.0},
        "conds": {
            "boll_pos": {"on": True, "lo": "0", "hi": "45"},
            "vol20_ann": {"on": True, "lo": "0", "hi": "35"},
            "price_pos_250": {"on": True, "lo": "0", "hi": "40"},
        },
        "groups": {},
    },
    {
        "name": "大盘蓝筹",
        "desc": "大市值 + 成交活跃 + 站上 50 日线，偏权重稳健；弹性通常较小",
        "weights": {"tech": 30.0, "fund": 20.0, "money": 5.0, "val": 45.0, "event": 0.0},
        "conds": {
            "total_mv": {"on": True, "lo": "100", "hi": "5000"},
            "amount_yi": {"on": True, "lo": "2", "hi": None},
            "ma50": {"on": True, "lo": "3", "hi": "200"},
            "close": {"on": True, "lo": "3", "hi": "200"},
            "not_st": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
    {
        "name": "短线活跃",
        "desc": "当日有涨幅/振幅、换手活跃、成交有量，偏短线情绪；波动大，注意风险",
        "weights": {"tech": 55.0, "fund": 10.0, "money": 25.0, "val": 10.0, "event": 0.0},
        "conds": {
            "pct_chg": {"on": True, "lo": "1", "hi": "7"},
            "amplitude": {"on": True, "lo": "3", "hi": "12"},
            "turnover": {"on": True, "lo": "2", "hi": "15"},
            "amount_yi": {"on": True, "lo": "2", "hi": None},
            "not_st": {"on": True, "lo": None, "hi": None},
            "no_limitup": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
    {
        "name": "资金关注",
        "desc": "5 日主力净流入 + 龙虎榜净买入为正，偏资金事件驱动；榜单为短线行为，持续性有限",
        "weights": {"tech": 20.0, "fund": 10.0, "money": 60.0, "val": 10.0, "event": 0.0},
        "conds": {
            "kj_fund5": {"on": True, "lo": None, "hi": None},
            "lhb_times": {"on": True, "lo": "1", "hi": None},
            "lhb_net_buy_yi": {"on": True, "lo": "0", "hi": None},
            "amount_yi": {"on": True, "lo": "2", "hi": None},
            "not_st": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
    {
        "name": "中盘均衡",
        "desc": "中等市值 + 净利增长 + 估值不高 + 趋势在，攻守平衡；口径偏中性",
        "weights": {"tech": 30.0, "fund": 30.0, "money": 10.0, "val": 30.0, "event": 0.0},
        "conds": {
            "total_mv": {"on": True, "lo": "30", "hi": "300"},
            "profit_yoy": {"on": True, "lo": "0", "hi": "500"},
            "pe_ttm": {"on": True, "lo": "0", "hi": "30"},
            "amount_yi": {"on": True, "lo": "2", "hi": None},
            "above_ma20": {"on": True, "lo": None, "hi": None},
        },
        "groups": {},
    },
]


def get_template(name):
    return next((t for t in BUILTIN_TEMPLATES if t["name"] == name), None)


if __name__ == "__main__":
    # 自检：构造两只票跑打分与聚合
    demo = [
        {"code": "600000", "smooth": 0.9, "dd20": -3.0, "upvol": 2, "vol_ratio": 1.5,
         "amount_yi": 5.0, "ret20": 8.0, "rsi14": 55, "boll_pos": 60, "roe": 12.0,
         "gross_margin": 30.0, "net_profit_yi": 5.0, "revenue_yoy": 10.0, "profit_yoy": 12.0,
         "net_margin": 8.0, "ocf_ps": 0.5, "lhb_net_buy_yi": 0.3, "fund5": 0.2,
         "cmf20": 0.1, "rzye_yi": 100.0, "pe_pctile": 20.0, "pb_pctile": 25.0, "price_pos_250": 30.0},
        {"code": "000001", "smooth": 0.5, "dd20": -12.0, "upvol": 0, "vol_ratio": 0.8,
         "amount_yi": 1.0, "ret20": -2.0, "rsi14": 40, "boll_pos": 30, "roe": 6.0,
         "gross_margin": 15.0, "net_profit_yi": 1.0, "revenue_yoy": 3.0, "profit_yoy": -5.0,
         "net_margin": 3.0, "ocf_ps": 0.1, "lhb_net_buy_yi": -0.2, "fund5": -0.1,
         "cmf20": -0.05, "rzye_yi": 50.0, "pe_pctile": 70.0, "pb_pctile": 65.0, "price_pos_250": 80.0},
    ]
    score_rows(demo)
    for r in demo:
        print(r["code"], "综合", r["comp_score"], r["g_scores"])
    # OR 组：组内任一满足即过
    assert aggregate_gate({"a": True, "b": False}, {"a": "G1", "b": "G1"}) is True
    assert aggregate_gate({"a": False, "b": False}, {"a": "G1", "b": "G1"}) is False
    assert aggregate_gate({"a": False, "b": True}, {}) is False
    print("templates:", [t["name"] for t in BUILTIN_TEMPLATES])
    print("strategy_score_v2 OK")
