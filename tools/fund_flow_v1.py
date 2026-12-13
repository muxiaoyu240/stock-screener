# -*- coding: utf-8 -*-
r"""
fund_flow_v1.py —— 个股主力资金（东财口径，近 120 日）+ 本地缓存

数据源：akshare stock_fund_flow_individual_hist_em（东财逐笔大单分类，
        主力净流入 = 超大单 + 大单）。只有 120 个交易日，更早没有。
缓存：程序\cache\fund_flow\<6位代码>.json，当天取过就不再联网。
失败：返回 (None, 原因)，调用方必须降级为“只显示量价指标”，不能假装有数据。

CLI：
    python fund_flow_v1.py --code 601288
"""
import argparse
import datetime as dt
import json
import os

import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE, "cache", "fund_flow")

COLS = {"日期": "date", "主力净流入-净额": "main_net",
        "主力净流入-净占比": "main_pct", "超大单净流入-净额": "super_net",
        "大单净流入-净额": "big_net", "中单净流入-净额": "mid_net",
        "小单净流入-净额": "small_net"}


def _code6(raw):
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return d[-6:].rjust(6, "0") if d else ""


def _market(c6):
    if c6.startswith("6"):
        return "sh"
    if c6.startswith(("0", "3")):
        return "sz"
    if c6.startswith(("4", "8", "9")):
        return "bj"
    return ""


def _cache_path(c6):
    return os.path.join(CACHE_DIR, c6 + ".json")


def get_flow(raw, ttl_h=20):
    """返回 (DataFrame|None, 错误)。列：date/main_net/main_pct/super_net/big_net"""
    c6 = _code6(raw)
    if not c6:
        return None, "代码无法识别"
    p = _cache_path(c6)
    try:
        if os.path.exists(p):
            if os.path.getmtime(p) > dt.datetime.now().timestamp() - ttl_h * 3600:
                with open(p, encoding="utf-8") as f:
                    j = json.load(f)
                df = pd.DataFrame(j.get("rows") or [])
                if len(df):
                    return df, ""
    except Exception:
        pass
    mk = _market(c6)
    if not mk:
        return None, "无法判断交易所"
    try:
        import akshare as ak
        df = ak.stock_fund_flow_individual_hist_em(symbol=c6, market=mk)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if df is None or len(df) == 0:
        return None, "接口返回空"
    df = df.rename(columns=COLS)
    keep = [c for c in ["date", "main_net", "main_pct", "super_net", "big_net"]
            if c in df.columns]
    df = df[keep].copy()
    for c in keep[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["date"] = df["date"].astype(str).str[:10]
    df = df.dropna(subset=["main_net"]).sort_values("date").reset_index(drop=True)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"code": c6, "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                       "rows": df.to_dict("records")}, f, ensure_ascii=False)
    except Exception:
        pass
    return df, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    a = ap.parse_args()
    df, err = get_flow(a.code)
    if err:
        print("失败：", err)
        return 1
    print(f"行数 {len(df)}｜{df['date'].iloc[0]} ~ {df['date'].iloc[-1]}")
    print(df.tail(3).to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
