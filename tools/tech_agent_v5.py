# -*- coding: utf-8 -*-
"""
tech_agent_v1.py —— 个股「技术面分析 agent」（本地规则版，预留大模型接口）

依据本地日 K 线、成交量/换手、均线、主力资金与盘中快照生成技术面复盘报告。
原则：
- 价格位置、连续性、量能、分时资金、辅助指标一起看，不单凭一根 K 线或一个指标下结论；
- MACD、RSI 等只作辅助，不单独作为买卖依据；
- 不出现买入 / 卖出 / 目标价 / 仓位等表述，只给风险信号与可验证的后续观察条件；
- 本地未保存分钟线，盘中部分用当日快照 + 五档近似，并明确标注。

报告六段：
  一、价格所处位置（低位整理 / 震荡区间 / 反弹阶段 / 前期压力附近 / 高位加速后）
  二、日 K 线连续性与形态（冲高回落 / 放量滞涨 / 缩量反弹 / 跌破均线）
  三、成交量与换手是否支持当前走势
  四、盘中资金与分时表现
  五、辅助指标（MACD / RSI / MFI / CMF / 均线，仅作参考）
  六、风险信号与后续观察条件

自检五项：
  1. 是否单凭一根 K 线或一个指标下结论；
  2. 是否忽略成交量、换手率和分时走势；
  3. 是否把 MACD 金叉、RSI 高低位直接作为买卖依据；
  4. 是否出现可买入 / 应卖出 / 目标价等不合适表述；
  5. 是否给出可验证的后续观察条件。
  任一项不通过，生成一版更谨慎、适合普通股民复盘的修订版。

用法：
    python tech_agent_v1.py --code sh603112 --out cache/tech_sh603112.json
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kline_ind_v1 as ki  # 本地日 K 读取 + MA/CMF/MFI/ATR 指标

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE_DIR = os.path.join(BASE, "out", "kline")
FUND_DIR = os.path.join(BASE, "out", "fund_flow")

SECTION_TITLES = [
    "一、价格所处位置（近期区间判断）",
    "二、日 K 线连续性与形态",
    "三、成交量与换手是否支持当前走势",
    "四、盘中资金与分时表现",
    "五、辅助指标（MACD / RSI 等，仅作参考）",
    "六、风险信号与后续观察条件",
]

# 违禁表述：技术复盘报告里不允许出现
BANNED_WORDS = ["买入", "卖出", "目标价", "仓位", "加仓", "减仓", "可买", "可卖",
                "建议买", "建议卖", "进场", "离场", "抄底", "逃顶", "满仓", "空仓"]
# 指标被当成买卖依据的表述
INDICATOR_CALL = ["金叉买入", "金叉可买", "死叉卖出", "死叉可卖", "超卖可买",
                  "超买应卖", "RSI 低位买入", "MACD 金叉买", "低位金叉买"]


def norm6(code):
    c = str(code or "").strip().lower().replace(".", "")
    for p in ("sh", "sz", "bj"):
        if c.startswith(p):
            c = c[2:]
    m = re.search(r"\d", c)
    return re.sub(r"\D", "", c)[-6:].rjust(6, "0") if m else ""


def _num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def _f(v, n=2):
    return "—" if v is None else f"{v:.{n}f}"


def load_fund(sym):
    """读历史资金库末行；v5：库末行非今日时，再接当日东财快照/接口兜底。

    返回 dict：历史口径 date/main_net/main_pct/net5/rows；若当日东财取到，
    另带 today_date/today_main_net/today_src（当日累计，独立于历史 5 日合计）。
    """
    hist = None
    p = os.path.join(FUND_DIR, sym + ".csv")
    if os.path.exists(p):
        try:
            df = pd.read_csv(p)
            if len(df):
                last = df.iloc[-1]
                hist = {
                    "date": str(last.get("date", "")),
                    "main_net": _num(last.get("main_net")),
                    "main_pct": _num(last.get("main_pct")),
                    "net5": _num(df.tail(5)["main_net"].sum()) if "main_net" in df.columns else None,
                    "rows": len(df),
                    "source": "hist",
                }
        except Exception:
            hist = None

    today = dt.date.today().strftime("%Y-%m-%d")
    c6 = sym[-6:]
    if hist is None or hist.get("date") != today:
        rt = None
        try:
            import fund_rt_em_v2 as frt
            rt = frt.load_latest_snapshot(c6)
            if rt is None:
                rt, _err = frt.get_rt_fund(c6)
        except Exception:
            rt = None
        if rt and rt.get("main_net") is not None:
            if hist is None:
                hist = {"date": rt["date"], "main_net": rt["main_net"], "main_pct": None,
                        "net5": None, "rows": 0, "source": rt.get("src", "em_rt"),
                        "today_date": rt["date"], "today_main_net": rt["main_net"],
                        "today_src": rt.get("src", "em_rt")}
            else:
                hist["today_date"] = rt["date"]
                hist["today_main_net"] = rt["main_net"]
                hist["today_src"] = rt.get("src", "em_rt")
    return hist


def add_macd_rsi(d):
    close = d["close"]
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    d["dif"] = ema12 - ema26
    d["dea"] = d["dif"].ewm(span=9, adjust=False).mean()
    d["macd_hist"] = (d["dif"] - d["dea"]) * 2
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta.clip(upper=0))
    avg_gain = gain.rolling(14).mean()
    avg_loss = loss.rolling(14).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    d["rsi14"] = 100 - 100 / (1 + rs)
    avg_gain6 = gain.rolling(6).mean()
    avg_loss6 = loss.rolling(6).mean()
    rs6 = avg_gain6 / avg_loss6.replace(0, np.nan)
    d["rsi6"] = 100 - 100 / (1 + rs6)
    return d


def classify_position(close, hi20, lo20, hi60, lo60, chg20, pos20):
    """返回 (主标签, 依据列表)。规则给倾向，不做确定性判断。"""
    reasons = []
    if hi60 and close >= hi60 * 0.97:
        reasons.append("现价贴近 60 日高点")
    if chg20 is not None and chg20 >= 25 and pos20 is not None and pos20 >= 0.8:
        return "高位加速后的区域", reasons + [f"20 日涨幅 {chg20:.1f}%，且处于 20 日区间高位"]
    if hi20 and close >= hi20 * 0.97:
        return "前期压力位附近", reasons
    if chg20 is not None and chg20 >= 5 and not (hi60 and close >= hi60 * 0.97):
        return "反弹阶段", reasons + [f"20 日涨幅 {chg20:.1f}%，尚未触及 60 日高点"]
    if lo60 and close <= lo60 * 1.05 and (chg20 is None or -5 <= chg20 <= 5):
        return "低位整理", reasons + ["现价贴近 60 日低点，近期涨跌幅不大"]
    return "震荡区间", reasons + ["现价处于近期波动中部，方向未明"]


def build_facts(df, fund):
    d = ki.indicators(df)
    d = add_macd_rsi(d)
    last = d.iloc[-1]
    n = len(d)

    close = _num(last["close"])
    hi20 = _num(d["high"].tail(20).max())
    lo20 = _num(d["low"].tail(20).min())
    hi60 = _num(d["high"].tail(60).max()) if n >= 60 else None
    lo60 = _num(d["low"].tail(60).min()) if n >= 60 else None
    chg20 = (close / d["close"].iloc[-21] - 1) * 100 if n > 21 and d["close"].iloc[-21] else None
    pos20 = (close - lo20) / (hi20 - lo20) if hi20 and lo20 and hi20 > lo20 else None

    ma5, ma10, ma20, ma50 = (_num(last.get("ma5")), _num(last.get("ma10")),
                             _num(last.get("ma20")), _num(last.get("ma50")))
    vol_ratio = _num(last.get("vol_ratio"))
    turnover = _num(last.get("turnover")) if "turnover" in d.columns else None
    turn20 = _num(d["turnover"].tail(20).mean()) if "turnover" in d.columns else None
    pct = _num(last.get("pct")) or _num(last.get("pct_chg"))

    # 近 5 根连续性
    tail5 = d.tail(5)
    signs = []
    for _, r in tail5.iterrows():
        p = _num(r.get("pct")) or _num(r.get("pct_chg")) or 0
        signs.append(1 if p > 0 else (-1 if p < 0 else 0))
    consec = 1
    for i in range(len(signs) - 1, 0, -1):
        if signs[i] == signs[i - 1] and signs[i] != 0:
            consec += 1
        else:
            break
    up_days = sum(1 for s in signs if s > 0)
    down_days = sum(1 for s in signs if s < 0)

    # 最近一根形态
    o, h, l, c = _num(last["open"]), _num(last["high"]), _num(last["low"]), close
    body = abs(c - o) if o is not None and c is not None else None
    upper = h - max(o, c) if h is not None and o is not None and c is not None else None
    lower = min(o, c) - l if l is not None and o is not None and c is not None else None
    if c is not None and o is not None:
        bar_dir = "阳线" if c >= o else "阴线"
    else:
        bar_dir = None
    amount = _num(last.get("amount"))
    amount_yi = (amount / 1e8) if amount is not None else None
    patterns = []
    if upper is not None and body is not None and body > 0 and upper > body * 2 and c < o:
        patterns.append("冲高回落（上影线明显长于实体，收在当日偏低位置）")
    if vol_ratio is not None and vol_ratio > 1.5 and pct is not None and 0 <= pct < 1:
        patterns.append("放量滞涨（量能放大但涨幅很小）")
    if pct is not None and pct > 0 and vol_ratio is not None and vol_ratio < 0.8:
        patterns.append("缩量反弹（上涨但量能低于 20 日均量）")
    if ma20 is not None and close is not None and close < ma20:
        patterns.append("跌破 20 日均线")
    if ma50 is not None and close is not None and close < ma50:
        patterns.append("跌破 50 日均线")
    if vol_ratio is not None and vol_ratio > 1.5 and pct is not None and pct < -2:
        patterns.append("放量下跌")
    # v5：接入日K页形态识别工具（kline_pattern_v2），取末根 K 线形态并入
    try:
        import kline_pattern_v2 as kp
        for pt in kp.detect(d):
            if pt.get("k") == n - 1:
                nm = str(pt.get("name", "") or "")
                brief = str(pt.get("brief", "") or "")
                if nm and not any(nm in x for x in patterns):
                    patterns.append(f"{nm}（{brief}）" if brief else nm)
    except Exception:
        pass

    label, pos_reasons = classify_position(close, hi20, lo20, hi60, lo60, chg20, pos20)

    facts = {
        "date": str(last["date"]), "close": close, "pct": pct,
        "open": o, "high": h, "low": l, "bar_dir": bar_dir,
        "body": body, "upper_shadow": upper, "lower_shadow": lower,
        "amount_yi": amount_yi,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma50": ma50,
        "hi20": hi20, "lo20": lo20, "hi60": hi60, "lo60": lo60,
        "chg20": chg20, "pos20": pos20, "position_label": label,
        "position_reasons": pos_reasons,
        "vol_ratio": vol_ratio, "turnover": turnover, "turn20": turn20,
        "consec": consec, "up_days": up_days, "down_days": down_days,
        "patterns": patterns,
        "dif": _num(last.get("dif")), "dea": _num(last.get("dea")),
        "macd_hist": _num(last.get("macd_hist")),
        "rsi14": _num(last.get("rsi14")), "rsi6": _num(last.get("rsi6")),
        "mfi14": _num(last.get("mfi14")), "cmf20": _num(last.get("cmf20")),
        "bias20": _num(last.get("bias20")), "atr14": _num(last.get("atr14")),
        "fund": fund, "rows": n,
    }
    return d, facts


def get_snapshot(code6):
    try:
        import realtime_quote_v2 as rt
        q, err = rt.get(code6)
        if err or not q:
            return None, err or "快照未取到"
        price, hi, lo, op = q.get("price"), q.get("high"), q.get("low"), q.get("open")
        day_pos = None
        if hi and lo and hi > lo and price is not None:
            day_pos = (price - lo) / (hi - lo)
        bid_v = sum(b[1] for b in q.get("bids") or [])
        ask_v = sum(a[1] for a in q.get("asks") or [])
        amount = _num(q.get("amount"))
        return {
            "price": price, "open": op, "high": hi, "low": lo,
            "day_pos": day_pos, "bid_v": bid_v, "ask_v": ask_v,
            "amount": amount, "amount_yi": (amount / 1e8) if amount is not None else None,
            "volume": _num(q.get("volume")),
            "time": q.get("time", ""), "name": q.get("name", ""),
        }, ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def build_sections(f, snap, snap_err):
    secs = []

    # 一、价格位置
    s1 = [f"  最近交易日：{f['date']}，收盘 {_f(f['close'])}，当日 {_f(f['pct'])}%"]
    s1.append(f"  位置判断：{f['position_label']}")
    if f["position_reasons"]:
        s1.append("  依据：" + "；".join(f["position_reasons"]))
    if f["hi20"] is not None:
        s1.append(f"  20 日区间 {_f(f['lo20'])} ~ {_f(f['hi20'])}，现价处于区间 "
                  f"{_f((f['pos20'] or 0) * 100, 1)}% 分位")
    if f["hi60"] is not None:
        s1.append(f"  60 日区间 {_f(f['lo60'])} ~ {_f(f['hi60'])}")
    if f["chg20"] is not None:
        s1.append(f"  近 20 日涨幅 {_f(f['chg20'], 1)}%")
    s1.append("  谨慎说明：位置判断基于近 20/60 日价格区间，不代表后续涨跌。")
    secs.append((SECTION_TITLES[0], "\n".join(s1)))

    # 二、连续性与形态
    s2 = [f"  近 5 根 K 线：{f['up_days']} 根上涨、{f['down_days']} 根下跌，"
          f"尾部连续同向 {f['consec']} 根"]
    if f.get("bar_dir"):
        bar_bits = [f"{f['bar_dir']}"]
        if f.get("body") is not None:
            bar_bits.append(f"实体 {_f(f['body'])} 元")
        if f.get("upper_shadow") is not None:
            bar_bits.append(f"上影 {_f(f['upper_shadow'])} 元")
        if f.get("lower_shadow") is not None:
            bar_bits.append(f"下影 {_f(f['lower_shadow'])} 元")
        s2.append("  当日 K 线：" + "，".join(bar_bits))
    if f["patterns"]:
        for p in f["patterns"]:
            s2.append("  · " + p)
    else:
        s2.append("  最近一根未出现冲高回落 / 放量滞涨 / 缩量反弹 / 跌破均线等典型形态。")
    ma_line = []
    if f["ma5"] is not None:
        ma_line.append(f"MA5 {_f(f['ma5'])}")
    if f["ma20"] is not None:
        ma_line.append(f"MA20 {_f(f['ma20'])}")
    if f["ma50"] is not None:
        ma_line.append(f"MA50 {_f(f['ma50'])}")
    if ma_line:
        s2.append("  均线：" + "，".join(ma_line))
    secs.append((SECTION_TITLES[1], "\n".join(s2)))

    # 三、量能与换手
    s3 = [f"  当日量比（量 / 20 日均量）：{_f(f['vol_ratio'])}"]
    if f.get("amount_yi") is not None:
        s3.append(f"  当日成交额：{_f(f['amount_yi'], 2)} 亿元")
    if f["turnover"] is not None:
        s3.append(f"  当日换手率：{_f(f['turnover'], 2)}%"
                  + (f"，20 日均换手 {_f(f['turn20'], 2)}%" if f["turn20"] else ""))
    if f["vol_ratio"] is not None:
        if f["vol_ratio"] >= 2:
            s3.append("  量能提示：明显异常放量，需结合价格位置判断是突破还是分歧。")
        elif f["vol_ratio"] < 0.7:
            s3.append("  量能提示：成交偏淡，当前走势能量不足，持续性需观察。")
        else:
            s3.append("  量能提示：量能处于近期常态区间。")
    s3.append("  说明：量能与价格、换手一起看，单独放量或缩量都不构成结论。")
    secs.append((SECTION_TITLES[2], "\n".join(s3)))

    # 四、盘中资金与分时
    s4 = []
    fund = f["fund"]
    if fund:
        hist_date = fund.get("date", "")
        hist_label = f"历史库 {hist_date}" if hist_date else "历史库"
        s4.append(f"  主力净额（{hist_label}）：{_f((fund['main_net'] or 0) / 1e4, 0)} 万元"
                  + (f"（占成交 {_f(fund['main_pct'], 1)}%）" if fund.get("main_pct") is not None else ""))
        if fund.get("today_main_net") is not None:
            s4.append(f"  当日主力净额（{fund.get('today_date', '今日')}·"
                      f"{'东财盘中' if fund.get('today_src') == 'em_rt' else '当日快照'}）："
                      f"{_f(fund['today_main_net'] / 1e4, 0)} 万元")
        if fund.get("net5") is not None:
            s4.append(f"  近 5 日主力净额合计（历史库）：{_f(fund['net5'] / 1e4, 0)} 万元")
    else:
        s4.append("  本地主力资金库未取到这只票的记录。")
    if snap:
        if snap.get("day_pos") is not None:
            s4.append(f"  快照：现价 {_f(snap['price'])}，日内位置 "
                      f"{_f(snap['day_pos'] * 100, 1)}%（0=当日最低，100=当日最高）")
        if snap.get("amount_yi") is not None:
            s4.append(f"  快照成交额：{_f(snap['amount_yi'], 2)} 亿元")
        if snap["bid_v"] or snap["ask_v"]:
            ratio = snap["bid_v"] / snap["ask_v"] if snap["ask_v"] else None
            if ratio is not None:
                s4.append(f"  五档买卖盘量比 {_f(ratio, 2)}（>1 买盘挂单偏多，仅为挂单口径，不代表成交）")
        s4.append("  注：本地未保存分钟线，以上为当日快照 + 五档近似，无法识别尾盘异动等盘中细节。")
    else:
        s4.append(f"  盘中快照：{snap_err or '非盘中或未取到'}；分时走势本次不判断，仅参考日级主力资金。")
    secs.append((SECTION_TITLES[3], "\n".join(s4)))

    # 五、辅助指标
    s5 = []
    if f["dif"] is not None:
        s5.append(f"  MACD：DIF {_f(f['dif'])}，DEA {_f(f['dea'])}，柱 {_f(f['macd_hist'])}")
    if f["rsi14"] is not None:
        s5.append(f"  RSI14 {_f(f['rsi14'], 1)}，RSI6 {_f(f['rsi6'], 1)}")
    if f["mfi14"] is not None:
        s5.append(f"  MFI14 {_f(f['mfi14'], 1)}")
    if f["cmf20"] is not None:
        s5.append(f"  CMF20 {_f(f['cmf20'], 3)}（20 日资金流量）")
    if f["bias20"] is not None:
        s5.append(f"  偏离 20 日线 {_f(f['bias20'], 1)}%")
    s5.append("  说明：MACD、RSI、MFI、CMF 与均线都只是辅助参考，不单独作为买卖依据，"
              "需与价格位置、量能、资金相互印证。")
    secs.append((SECTION_TITLES[4], "\n".join(s5)))

    # 六、风险信号与观察条件
    risks = list(f["patterns"])
    if f["vol_ratio"] is not None and f["vol_ratio"] < 0.7:
        risks.append("成交能量不足")
    if fund and fund.get("net5") is not None and fund["net5"] < 0:
        risks.append("近 5 日主力资金合计净流出")
    if f["bias20"] is not None and f["bias20"] > 8:
        risks.append("偏离 20 日线偏大，存在均值回归压力")
    s6 = ["  风险信号：" + ("；".join(risks) if risks else "本次取数范围内未识别到明显技术风险信号。")]
    obs = []
    if f["ma20"] is not None:
        obs.append(f"能否连续 2 日站稳 MA20（{_f(f['ma20'])}），或是否跌破 20 日低点 {_f(f['lo20'])}")
    if f["vol_ratio"] is not None:
        obs.append("成交量能否回到 20 日均量上方（量比 ≥ 1）")
    if fund:
        obs.append("主力净额能否连续 3 个交易日为正")
    if f["bias20"] is not None:
        obs.append("偏离 20 日线能否回落至 ±8% 以内")
    obs.append("MACD / RSI 信号只作辅助确认，需与价格、量能、资金一起验证")
    s6.append("  后续观察条件（均可在后续日 K 中核对）：")
    for o in obs:
        s6.append("  · " + o)
    s6.append("  免责说明：本报告为本地规则复盘，不构成任何操作建议，不含价格目标与持仓安排。")
    secs.append((SECTION_TITLES[5], "\n".join(s6)))

    return [{"title": t, "body": b} for t, b in secs]


def build_verdict(f):
    """技术面结构化裁决（本地规则，始终由 facts 现算，文本段可来自模型）。

    返回 {verdict: good|neutral|risk, score:0~100, risks:[{item,level,basis}],
           positives:[{item,basis}], summary}。技术面不判致命项，level 仅 warn。
    """
    risks, positives = [], []
    close = f.get("close")
    ma20, ma50 = f.get("ma20"), f.get("ma50")
    fund = f.get("fund") or {}
    net5 = fund.get("net5")
    vr, bias = f.get("vol_ratio"), f.get("bias20")
    pats = f.get("patterns") or []

    if ma50 is not None and close is not None and close < ma50:
        risks.append({"item": "跌破50日均线", "level": "warn",
                      "basis": f"收盘 {_f(close)} < MA50 {_f(ma50)}"})
    if ma20 is not None and close is not None and close < ma20:
        risks.append({"item": "跌破20日均线", "level": "warn",
                      "basis": f"收盘 {_f(close)} < MA20 {_f(ma20)}"})
    if any("放量下跌" in p for p in pats):
        risks.append({"item": "放量下跌", "level": "warn", "basis": "形态识别：放量下跌"})
    if any("冲高回落" in p or "放量滞涨" in p for p in pats):
        risks.append({"item": "冲高回落/放量滞涨", "level": "warn", "basis": "形态识别"})
    if net5 is not None and net5 < 0:
        risks.append({"item": "近5日主力资金净流出", "level": "warn",
                      "basis": f"5日净额 {net5 / 1e4:.0f} 万"})
    if bias is not None and bias > 8:
        risks.append({"item": "偏离20日线偏大", "level": "warn",
                      "basis": f"偏离 {_f(bias, 1)}%"})
    if vr is not None and vr < 0.7:
        risks.append({"item": "成交能量不足", "level": "warn",
                      "basis": f"量比 {_f(vr)}"})

    if ma20 is not None and close is not None and close >= ma20:
        positives.append({"item": "站上20日均线",
                           "basis": f"收盘 {_f(close)} ≥ MA20 {_f(ma20)}"})
    if net5 is not None and net5 > 0:
        positives.append({"item": "近5日主力资金净流入",
                           "basis": f"5日净额 {net5 / 1e4:.0f} 万"})
    if vr is not None and 0.7 <= vr <= 1.5:
        positives.append({"item": "量能处于常态区间", "basis": f"量比 {_f(vr)}"})

    score = 65 - 10 * len(risks) + 5 * len(positives)
    score = max(0, min(100, round(score)))
    hard_risk = any(r["item"] in ("跌破50日均线", "放量下跌", "近5日主力资金净流出")
                    for r in risks)
    if hard_risk:
        verdict = "risk"
    elif len(positives) >= 2 and not risks:
        verdict = "good"
    else:
        verdict = "neutral"
    summary = f"{verdict}：风险 {len(risks)} 项 / 正面 {len(positives)} 项"
    return {"verdict": verdict, "score": score, "risks": risks,
            "positives": positives, "summary": summary}


def qa_check(sections, facts):
    """返回 {checks, issues, cautious}。issues 非空时需要谨慎修订版。"""
    full = "\n".join(s["body"] for s in sections)
    # 免责说明 / 自检修订行本身会提到敏感词，不参与违禁扫描
    scan_text = "\n".join(ln for ln in full.splitlines()
                          if "免责说明" not in ln and "自检" not in ln)
    issues = []
    checks = []

    # 1. 多证据：位置、量能、均线/资金都有数字
    has_pos = facts.get("close") is not None
    has_vol = facts.get("vol_ratio") is not None
    has_ma = facts.get("ma20") is not None
    ok1 = has_pos and has_vol and has_ma
    checks.append({"name": "是否单凭一根 K 线或一个指标下结论", "ok": ok1,
                    "note": "位置、量能、均线/资金多类证据并列" if ok1 else "证据类别不足"})
    if not ok1:
        issues.append("结论证据类别不足，需补充量能或均线依据")

    # 2. 未忽略量能/换手/分时
    ok2 = ("量比" in full and ("换手" in full) and ("主力净额" in full or "资金" in full))
    checks.append({"name": "是否忽略成交量、换手率和分时走势", "ok": ok2,
                    "note": "量能、换手、资金段落齐全" if ok2 else "缺少量能/换手/资金描述"})
    if not ok2:
        issues.append("补充成交量、换手率与盘中资金描述后再下结论")

    # 3. 指标未被当成买卖依据
    hit3 = [w for w in INDICATOR_CALL if w in scan_text]
    ok3 = not hit3
    checks.append({"name": "是否把 MACD 金叉、RSI 高低位直接作为买卖依据", "ok": ok3,
                    "note": "指标仅作辅助表述" if ok3 else "发现指标直接指引操作：" + "、".join(hit3)})
    if not ok3:
        issues.append("删除把金叉/RSI 高低位直接当作操作依据的表述")

    # 4. 无违禁建议表述
    hit4 = [w for w in BANNED_WORDS if w in scan_text]
    ok4 = not hit4
    checks.append({"name": "是否出现可买入 / 应卖出 / 目标价等不合适表述", "ok": ok4,
                    "note": "未发现违禁表述" if ok4 else "发现违禁表述：" + "、".join(hit4)})
    if not ok4:
        issues.append("移除买卖/目标价/仓位类表述，改为条件观察")

    # 5. 有可验证观察条件
    ok5 = "观察条件" in full and full.count("·") >= 2
    checks.append({"name": "是否给出可验证的后续观察条件", "ok": ok5,
                    "note": "已列多条可核对的观察条件" if ok5 else "观察条件不足"})
    if not ok5:
        issues.append("补充可在后续日 K 中核对的价位/量能/资金条件")

    return {"checks": checks, "issues": issues, "cautious": bool(issues)}


def cautious_revise(sections, issues):
    """问题版修订：软化结论 + 追加强调段。本地规则下不重算数据，只调整措辞。"""
    out = []
    for s in sections:
        body = s["body"]
        for w in BANNED_WORDS + INDICATOR_CALL:
            body = body.replace(w, "相关信号")
        out.append({"title": s["title"], "body": body})
    note = "  自检提示：本版已按以下问题修订得更谨慎——" + "；".join(issues) + "。"
    out.append({"title": "自检修订说明", "body": note +
                "\n  以下结论仅供复盘参考，需结合后续量能、资金与价格走势持续验证。"})
    return out


def call_llm(role, facts, outline):
    """走共享大模型客户端 v2；返回 {"sections":[...]|None, "meta":{...}}。

    无 Key / 失败时 sections 为 None，meta 记 mode 与原因，回退本地规则。
    """
    empty = {"sections": None, "meta": {
        "mode": "error", "model": "", "elapsed_s": 0.0, "usage": None,
        "facts_chars": 0, "reason": "客户端调用异常"}}
    try:
        import llm_client_v2 as llm
        return llm.chat_sections(role, facts, outline)
    except Exception as e:
        empty["meta"]["reason"] = f"{type(e).__name__}: {e}"
        return empty


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    code6 = norm6(a.code)
    result = {"code": a.code, "code6": code6, "name": a.name, "facts": {},
              "sections": [], "qa": {}, "agent_mode": "local-rule",
              "agent_meta": {}, "error": None}
    if not code6:
        result["error"] = "代码无法识别"
        _write(a.out, result)
        return 2

    df, sym, err = ki.load(a.code)
    if df is None:
        result["error"] = err or "本地无 K 线"
        _write(a.out, result)
        return 1

    fund = load_fund(sym)
    try:
        d, facts = build_facts(df, fund)
    except Exception as e:
        result["error"] = f"技术指标计算：{type(e).__name__}: {e}"
        _write(a.out, result)
        return 1

    snap, snap_err = get_snapshot(code6)
    result["facts"] = {k: v for k, v in facts.items() if k != "patterns"}
    result["facts"]["patterns"] = facts["patterns"]
    result["verdict"] = build_verdict(facts)

    llm_res = call_llm("技术面分析 agent", facts, SECTION_TITLES)
    llm_sections = (llm_res or {}).get("sections")
    result["agent_meta"] = (llm_res or {}).get("meta") or {}
    if llm_sections:
        result["agent_mode"] = "llm"
        result["sections"] = llm_sections
        result["qa"] = {"checks": [], "issues": [], "cautious": False}
    else:
        sections = build_sections(facts, snap, snap_err)
        qa = qa_check(sections, facts)
        if qa["cautious"]:
            sections = cautious_revise(sections, qa["issues"])
        result["sections"] = sections
        result["qa"] = qa
        if result["agent_meta"].get("mode") not in ("disabled", "error"):
            result["agent_meta"]["mode"] = "local-rule"

    _write(a.out, result)
    return 0


def _write(path, result):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.exit(main())
