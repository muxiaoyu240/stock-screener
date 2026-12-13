# -*- coding: utf-8 -*-
r"""
fund_flow_sina_v1.py —— 个股主力资金（新浪口径，最多 500 个交易日）

数据源：vip.stock.finance.sina.com.cn MoneyFlow.ssl_qsfx_zjlrqs
        字段 netamount（主力净额，元）、ratioamount（净占比，0.1528=15.28%）、
        r0_net（超大单净额，元）；大单净额 = 主力净额 - 超大单净额。
口径注意：新浪「主力」= 大单 + 超大单，数值比东财口径偏大（同一天 601288：
        东财 2.84 亿 / 7.55%，新浪 5.66 亿 / 15.3%），界面必须标明口径。
缓存：程序\cache\fund_flow\<6位>_sina.json，当天取过就不再联网（ttl_h 控制）。
失败：返回 (None, 原因)，调用方降级，不能假装有数据。

CLI：
    python fund_flow_sina_v1.py --code 601288
"""
import argparse
import datetime as dt
import json
import os
import urllib.request

import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE, "cache", "fund_flow")
HEAD = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Referer": "https://finance.sina.com.cn/"}
URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
       "MoneyFlow.ssl_qsfx_zjlrqs?page=1&num={num}&sort=opendate&asc=0&daima={sym}")
COLS = ["date", "main_net", "main_pct", "super_net", "big_net"]


def _code6(raw):
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return d[-6:].rjust(6, "0") if d else ""


def sym_of(c6):
    c = str(c6)[-6:]
    if c.startswith(("60", "68", "90")):
        return "sh" + c
    if c.startswith(("00", "20", "30")):
        return "sz" + c
    return "bj" + c


def _cache_path(c6):
    return os.path.join(CACHE_DIR, c6 + "_sina.json")


def _age_h(path):
    try:
        return (dt.datetime.now().timestamp() - os.path.getmtime(path)) / 3600.0
    except Exception:
        return 1e9


def _read_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        rows = obj.get("rows") or []
        return pd.DataFrame(rows) if rows else None
    except Exception:
        return None


def _write_cache(c6, df):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(_cache_path(c6), "w", encoding="utf-8") as f:
            json.dump({"code": c6, "src": "sina",
                       "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                       "rows": df.to_dict("records")}, f, ensure_ascii=False)
    except Exception:
        pass


def _fetch(c6, num):
    req = urllib.request.Request(URL.format(num=num, sym=sym_of(c6)), headers=HEAD)
    txt = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore").strip()
    if not txt or txt in ("null", "[]"):
        return []
    try:
        d = json.loads(txt)
    except Exception:
        d = json.loads(txt.replace("\\'", "'"))
    return d or []


def get_flow(raw, ttl_h=8, num=250):
    """返回 (DataFrame|None, 错误)。列：date/main_net/main_pct/super_net/big_net（金额元）"""
    c6 = _code6(raw)
    if not c6:
        return None, "代码不合法"
    p = _cache_path(c6)
    if ttl_h > 0 and _age_h(p) <= ttl_h:
        df = _read_cache(p)
        if df is not None and len(df):
            return df, ""
    try:
        rows = _fetch(c6, num)
    except Exception as e:
        df = _read_cache(p)
        if df is not None and len(df):
            return df, f"联网失败，用旧缓存：{type(e).__name__}"
        return None, f"{type(e).__name__}: {e}"
    if not rows:
        return None, "接口返回空"
    recs = []
    for r in rows:
        try:
            m = float(r.get("netamount"))
        except Exception:
            continue
        sup = float(r.get("r0_net") or 0)
        try:
            pct = float(r.get("ratioamount") or 0) * 100.0
        except Exception:
            pct = 0.0
        recs.append({"date": str(r.get("opendate"))[:10],
                     "main_net": m, "main_pct": pct,
                     "super_net": sup, "big_net": m - sup})
    if not recs:
        return None, "无有效行"
    df = pd.DataFrame(recs)
    for c in COLS[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["main_net"]).sort_values("date").reset_index(drop=True)
    _write_cache(c6, df)
    return df[COLS], ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--num", type=int, default=250)
    a = ap.parse_args()
    df, err = get_flow(a.code, ttl_h=0, num=a.num)
    if err:
        print("失败：", err)
        return 1
    print(f"行数 {len(df)}｜{df['date'].iloc[0]} ~ {df['date'].iloc[-1]}")
    print(df.tail(3).to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
