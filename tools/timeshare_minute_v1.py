# -*- coding: utf-8 -*-
r"""timeshare_minute_v1.py —— 当日/近日 1 分钟分时数据（v97 日K页「分时」用）。

数据源：akshare ``stock_zh_a_hist_min_sina``（新浪源，1 分钟），兜底新浪
``getKLineData`` 直连。新浪分钟源历史深度有限（约 9 个交易日 / 2000 根上下），
更早拿不到 1 分钟，调用方据此只列可得交易日。

返回行字段::

    day     "YYYY-MM-DD HH:MM:SS"
    open/high/low/close  float（元）
    volume  float（股）
    amount  float（元）

均价线由 ``avg_price`` 累计成交额 / 累计成交量现算，不依赖接口。
"""
import datetime as dt
import math
import re

import pandas as pd

_H = {"Referer": "https://finance.sina.com.cn",
      "User-Agent": "Mozilla/5.0"}
_URL = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData?symbol={sym}&scale=1&ma=no&datalen={dl}"


def sym_of(code6):
    c = str(code6 or "").strip()[-6:]
    if c.startswith(("60", "68", "90")):
        return "sh" + c
    if c.startswith(("00", "20", "30")):
        return "sz" + c
    return "bj" + c


def _num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def _rows_from_df(df):
    out = []
    if df is None or len(df) == 0:
        return out
    for _, r in df.iterrows():
        day = str(r.get("day", "")).strip()
        if not day:
            continue
        out.append({
            "day": day,
            "open": _num(r.get("open")),
            "high": _num(r.get("high")),
            "low": _num(r.get("low")),
            "close": _num(r.get("close")),
            "volume": _num(r.get("volume")) or 0.0,
            "amount": _num(r.get("amount")) or 0.0,
        })
    out.sort(key=lambda x: x["day"])
    return out


def _fetch_sina_direct(sym, datalen=1000):
    import requests
    r = requests.get(_URL.format(sym=sym, dl=datalen), headers=_H, timeout=6)
    r.encoding = "gbk"
    m = re.search(r"\[(.*)\]", r.text or "", re.S)
    if not m:
        return []
    import json
    arr = json.loads("[" + m.group(1) + "]")
    df = pd.DataFrame(arr)
    return _rows_from_df(df)


def fetch_minute(code6, limit=2000):
    """返回 (rows, err)；rows 为升序 1 分钟行列表。失败时 rows=[]。"""
    sym = sym_of(code6)
    try:
        import akshare as ak
        df = ak.stock_zh_a_hist_min_sina(symbol=sym, period="1", adjust="")
        rows = _rows_from_df(df)
        if rows:
            return rows[-limit:], ""
    except Exception as e:
        err1 = f"{type(e).__name__}: {str(e)[:80]}"
    else:
        err1 = ""
    # 兜底：新浪直连
    try:
        rows = _fetch_sina_direct(sym, datalen=min(limit, 1000))
        if rows:
            return rows[-limit:], ""
        return [], err1 or "分钟接口返回空"
    except Exception as e:
        return [], (err1 + "；" if err1 else "") + f"{type(e).__name__}: {str(e)[:80]}"


def trade_days(rows):
    """升序去重的交易日列表（YYYY-MM-DD）。"""
    return sorted({r["day"][:10] for r in rows if r.get("day")})


def filter_day(rows, day):
    """取指定交易日（YYYY-MM-DD）的分钟行。"""
    return [r for r in rows if str(r.get("day", ""))[:10] == day]


def avg_series(day_rows):
    """累计均价序列：cum(amount)/cum(volume)，volume 为 0 时沿用上一值。"""
    avg = []
    cum_amt = 0.0
    cum_vol = 0.0
    last = None
    for r in day_rows:
        cum_amt += r.get("amount") or 0.0
        cum_vol += r.get("volume") or 0.0
        if cum_vol > 0:
            last = cum_amt / cum_vol
        avg.append(last)
    return avg


def prev_close(rows, day):
    """所选 day 前一交易日末根收盘；取不到返回 None。"""
    days = trade_days(rows)
    if day not in days:
        return None
    idx = days.index(day)
    if idx == 0:
        return None
    prev_day = days[idx - 1]
    prev_rows = filter_day(rows, prev_day)
    if prev_rows:
        return prev_rows[-1].get("close")
    return None


if __name__ == "__main__":
    import sys
    c6 = (sys.argv[1] if len(sys.argv) > 1 else "601288")[-6:]
    data, err = fetch_minute(c6)
    print("rows=", len(data), "err=", err)
    if data:
        ds = trade_days(data)
        print("days=", ds)
        last = ds[-1]
        dr = filter_day(data, last)
        av = avg_series(dr)
        print("last day", last, "minutes=", len(dr),
              "close=", dr[-1]["close"], "avg=", round(av[-1], 3) if av else None,
              "prev=", prev_close(data, last))
