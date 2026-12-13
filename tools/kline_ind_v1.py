# -*- coding: utf-8 -*-
r"""
kline_ind_v1.py —— 本地日 K 读取 + 指标 + 今日信号分级（v1）

数据：程序\out\kline\<sh|sz|bj><6位代码>.csv（本地前复权，5 年），不联网。
指标：MA5/10/20/50、20 日均量、量比、CMF20、OBV、MFI14、ATR14、20 日偏离。
信号：按红（禁买）/ 黄（谨慎）/ 绿（可买条件）/ 星（强推）四档输出，
      每条带数字依据；不写“建议买入”，只给条件是否成立。

CLI 自测：
    python kline_ind_v1.py --code 601288
    python kline_ind_v1.py --code 002415 --out result.json
"""
import argparse
import json
import os
import re

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE_DIR = os.path.join(BASE, "out", "kline")
CACHE_IDX = os.path.join(BASE, "cache", "index_50.json")


def market_of(code6):
    c = str(code6).rjust(6, "0")
    if c.startswith("6"):
        return "sh"
    if c.startswith(("0", "3")):
        return "sz"
    if c.startswith(("4", "8", "9")):
        return "bj"
    return ""


def code6_of(raw):
    s = str(raw or "").strip().lower()
    for p in ("sh.", "sz.", "bj.", "sh", "sz", "bj"):
        if s.startswith(p) and any(ch.isdigit() for ch in s):
            s = s[len(p):]
            break
    s = s.split(".")[0]
    d = "".join(ch for ch in s if ch.isdigit())
    return d[-6:].rjust(6, "0") if d else ""


def sym_of(raw):
    c6 = code6_of(raw)
    if not c6:
        return ""
    mk = market_of(c6)
    return (mk + c6) if mk else ""


def load(code_raw):
    """读本地日 K；返回 (df, sym, 错误)"""
    sym = sym_of(code_raw)
    if not sym:
        return None, "", "代码无法识别"
    p = os.path.join(KLINE_DIR, sym + ".csv")
    if not os.path.exists(p):
        return None, sym, f"本地没有 {sym}.csv（先跑「只拉K线」补数据）"
    try:
        df = pd.read_csv(p, dtype={"code": str})
    except Exception as e:
        return None, sym, f"读取失败：{type(e).__name__}: {e}"
    need = ["date", "open", "high", "low", "close", "volume"]
    if any(c not in df.columns for c in need):
        return None, sym, "文件缺列：" + ",".join(c for c in need if c not in df.columns)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    df["date"] = df["date"].astype(str)
    return df, sym, ""


def indicators(df):
    d = df.copy()
    for n in (5, 10, 20, 50):
        d[f"ma{n}"] = d["close"].rolling(n).mean()
    d["vol_ma20"] = d["volume"].rolling(20).mean()
    d["vol_ratio"] = d["volume"] / d["vol_ma20"]
    d["pct"] = d["close"].pct_change() * 100
    rng = (d["high"] - d["low"]).replace(0, np.nan)
    d["cmf_raw"] = ((d["close"] - d["low"]) - (d["high"] - d["close"]) / 1) / rng * d["volume"]
    # 上面写法等价于 ((C-L)-(H-C))/(H-L)*V
    d["cmf20"] = d["cmf_raw"].rolling(20).sum() / d["volume"].rolling(20).sum()
    d["obv"] = (np.sign(d["close"].diff()).fillna(0) * d["volume"]).cumsum()
    tp = (d["high"] + d["low"] + d["close"]) / 3
    mf = tp * d["volume"]
    pos_mf = mf.where(tp > tp.shift(1), 0.0)
    neg_mf = mf.where(tp < tp.shift(1), 0.0)
    d["mfi14"] = 100 - 100 / (1 + pos_mf.rolling(14).sum() / neg_mf.rolling(14).sum().replace(0, np.nan))
    tr = pd.concat([d["high"] - d["low"],
                    (d["high"] - d["close"].shift()).abs(),
                    (d["low"] - d["close"].shift()).abs()], axis=1).max(axis=1)
    d["atr14"] = tr.rolling(14).mean()
    d["bias20"] = (d["close"] / d["ma20"] - 1) * 100
    d["hi20"] = d["high"].rolling(20).max()
    d["lo20"] = d["low"].rolling(20).min()
    return d


def index_state(ttl_h=12):
    """上证指数是否在 50 日线上方；取一次缓存 12 小时，失败返回 None"""
    try:
        import datetime as dt
        if os.path.exists(CACHE_IDX):
            if os.path.getmtime(CACHE_IDX) > dt.datetime.now().timestamp() - ttl_h * 3600:
                with open(CACHE_IDX, encoding="utf-8") as f:
                    return json.load(f)
        import akshare as ak
        df = ak.index_zh_daily_sina(symbol="sh000001").tail(120)
        df["ma50"] = df["close"].rolling(50).mean()
        last = df.dropna().iloc[-1]
        st = {"date": str(last["date"])[:10], "close": float(last["close"]),
              "ma50": float(last["ma50"]), "above": bool(last["close"] > last["ma50"])}
        os.makedirs(os.path.dirname(CACHE_IDX), exist_ok=True)
        with open(CACHE_IDX, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        return st
    except Exception:
        return None


def _signals(d, idx_ok=None, fund=None):
    """返回 (items, stats)。items=[{level:text/why/value}]"""
    items = []
    if len(d) < 60:
        return [{"level": "gray", "text": f"本地只有 {len(d)} 根 K 线，不足以判断（需 ≥60 根）",
                 "why": "", "value": ""}], {}
    r = d.iloc[-1]
    prev = d.iloc[-2]
    close, ma20, ma50, ma5 = r["close"], r["ma20"], r["ma50"], r["ma5"]
    vr, pct = r["vol_ratio"], r["pct"]
    ma20_slope = (d["ma20"].iloc[-1] - d["ma20"].iloc[-6]) if len(d) >= 6 else 0
    ma50_slope = (d["ma50"].iloc[-1] - d["ma50"].iloc[-6]) if len(d) >= 6 else 0
    chg20 = (close / d["close"].iloc[-21] - 1) * 100 if len(d) > 21 else 0
    bias = r["bias20"]
    cmf = d["cmf20"]
    mfi = r["mfi14"]
    f = lambda x, n=2: ("—" if pd.isna(x) else f"{x:.{n}f}")

    # ---------- 红：禁买 ----------
    if not pd.isna(ma50) and close < ma50 and ma50_slope < 0:
        items.append({"level": "red", "text": "跌破 50 日线，且 50 日线向下",
                      "why": "趋势走坏", "value": f"收{f(close)} < MA50 {f(ma50)}"})
    if not pd.isna(vr) and vr > 1.5 and not pd.isna(pct) and pct < -2:
        items.append({"level": "red", "text": "放量下跌（有人在出）",
                      "why": "量价背离", "value": f"量比 {f(vr)}，跌 {f(pct)}%"})
    if not pd.isna(vr) and vr > 2 and not pd.isna(pct) and 0 <= pct < 1:
        items.append({"level": "red", "text": "放量滞涨（量大但涨不动）",
                      "why": "派发嫌疑", "value": f"量比 {f(vr)}，涨 {f(pct)}%"})
    if chg20 < -15:
        recent_up_vol = (d["pct"].iloc[-5:] < 0).sum()
        if recent_up_vol >= 3:
            items.append({"level": "red", "text": "20 日跌超 15%，且近期下跌放量",
                          "why": "弱势未止", "value": f"20 日 {f(chg20)}%"})
    if fund is not None and len(fund) >= 3:
        last3 = fund.tail(3)
        if (last3["main_net"] < 0).all():
            amt5 = float(d["volume"].iloc[-3:].sum())
            share = abs(last3["main_net"].sum()) / max(1.0, float(d["amount"].iloc[-3:].sum())
                                                       if "amount" in d.columns else amt5)
            if share > 0.05:
                items.append({"level": "red", "text": "主力连续 3 日净流出，且流出占成交额较大",
                              "why": "主力撤退", "value": f"3 日流出 {last3['main_net'].sum()/1e4:,.0f} 万，占 {share*100:.1f}%"})

    # ---------- 黄：谨慎 ----------
    if not pd.isna(ma20) and close > ma20 and ma20_slope <= 0:
        items.append({"level": "yellow", "text": "站上 20 日线，但 20 日线还没向上",
                      "why": "趋势未确认", "value": f"MA20 斜率 {f(ma20_slope)}"})
    if not pd.isna(bias) and bias > 8:
        items.append({"level": "yellow", "text": "偏离 20 日线过远（追高风险）",
                      "why": "均值回归", "value": f"偏离 {f(bias)}%"})
    if len(cmf.dropna()) >= 5 and (cmf.iloc[-5:] < 0).all():
        items.append({"level": "yellow", "text": "资金流（CMF20）连续 5 日为负",
                      "why": "资金流出", "value": f"CMF {f(cmf.iloc[-1], 3)}"})
    if not pd.isna(mfi) and (mfi > 80 or mfi < 20):
        items.append({"level": "yellow", "text": "MFI 处于极值区（>80 过热 / <20 枯竭）",
                      "why": "资金情绪极端", "value": f"MFI {f(mfi, 1)}"})
    if len(d) >= 3:
        last3 = d.iloc[-3:]
        if (last3["vol_ratio"] < 0.8).all() and (last3["pct"] > 0).all():
            items.append({"level": "yellow", "text": "连续 3 日缩量上涨（持续性差）",
                          "why": "无量拉升", "value": "3 日量比均 <0.8"})

    # ---------- 绿：可买条件 ----------
    g1 = (not pd.isna(ma20)) and close > ma20
    g2 = ma20_slope > 0
    g3 = False
    if len(d) >= 4:
        back = d.iloc[-3:-1]           # 回踩的两根
        g3 = bool((back["low"] > d["ma20"].iloc[-3:-1]).all()) and \
             bool((back["vol_ratio"] < 0.8).all())
    g4 = (not pd.isna(cmf.iloc[-1])) and cmf.iloc[-1] > 0
    green = g1 and g2 and g3 and g4
    if green:
        items.append({"level": "green", "text": "技术面可买：站上 20 日线 + 线向上 + 回踩缩量 + 资金转正",
                      "why": "四项同时成立", "value": f"MA20 {f(ma20)}，CMF {f(cmf.iloc[-1], 3)}"})
    else:
        miss = []
        if not g1:
            miss.append("未站上 20 日线")
        if not g2:
            miss.append("20 日线未向上")
        if not g3:
            miss.append("回踩不缩量/破线")
        if not g4:
            miss.append("资金未转正")
        items.append({"level": "gray", "text": "可买条件差：" + "、".join(miss),
                      "why": "未满足", "value": ""})

    # ---------- 星：强推 ----------
    star = green
    if star:
        hi20_prev = d["high"].iloc[-21:-1].max() if len(d) >= 21 else None
        if hi20_prev is None or not (close >= hi20_prev and vr >= 1.5):
            star = False
        if idx_ok is False:
            star = False
        if fund is not None and len(fund) >= 5 and fund.tail(5)["main_net"].sum() <= 0:
            star = False
    if star:
        items.append({"level": "star", "text": "★ 强推：突破 20 日新高放量 + 大盘在 50 日线上 + 5 日主力净流入为正",
                      "why": "全部条件成立", "value": ""})

    # ---------- 补充：大盘与资金 ----------
    if idx_ok is not None:
        items.append({"level": "gray",
                      "text": f"大盘：上证指数 {'在' if idx_ok else '不在'} 50 日线上方",
                      "why": "大盘环境", "value": ""})
    if fund is not None and len(fund):
        v = fund.tail(5)["main_net"].sum()
        items.append({"level": "gray" if v <= 0 else "gray",
                      "text": f"近 5 日主力净流入 {v/1e4:,.0f} 万元",
                      "why": "东财口径", "value": ""})

    stats = {"close": float(close), "pct": None if pd.isna(pct) else float(pct),
             "ma20": None if pd.isna(ma20) else float(ma20),
             "ma50": None if pd.isna(ma50) else float(ma50),
             "vol_ratio": None if pd.isna(vr) else float(vr),
             "bias20": None if pd.isna(bias) else float(bias),
             "cmf20": None if pd.isna(cmf.iloc[-1]) else float(cmf.iloc[-1]),
             "mfi14": None if pd.isna(mfi) else float(mfi),
             "green": green, "star": star, "date": str(r["date"])}
    return items, stats


def evaluate(code_raw, fund=None, idx_state_=None):
    df, sym, err = load(code_raw)
    if df is None:
        return {"code": code_raw, "sym": sym, "error": err}
    d = indicators(df)
    idx_ok = None
    if idx_state_ is not None:
        idx_ok = idx_state_.get("above")
    items, stats = _signals(d, idx_ok, fund)
    return {"code": code_raw, "sym": sym, "rows": len(d), "stats": stats,
            "items": items, "df": d, "data_end": str(d["date"].iloc[-1])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    fund = None
    try:
        import fund_flow_v1 as ff
        fund, err = ff.get_flow(a.code)
        if err:
            print("资金流：", err)
    except Exception as e:
        print("资金流不可用：", e)
    idx = index_state()
    res = evaluate(a.code, fund, idx)
    res.pop("df", None)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print("已写出", a.out)
    for it in res.get("items", []):
        print(f"[{it['level']}] {it['text']}  {it['value']}")
    if res.get("stats"):
        print("状态：", json.dumps(res["stats"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
