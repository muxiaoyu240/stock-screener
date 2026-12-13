# -*- coding: utf-8 -*-
"""
market_snapshot_v2.py —— 复盘用市场快照（指数 + 行业 / 概念板块榜）

- 指数：新浪 hq.sinajs.cn 批量拉上证 / 深成 / 创业板指 / 科创50，取现价、涨跌幅、成交额；
  另经 akshare 指数日K取近两日成交量，算成交量环比（成交额历史本地未存，成交额环比仍缺）。
- 板块：东方财富行业榜 stock_board_industry_name_em、概念榜 stock_board_concept_name_em，
  按涨跌幅各取领涨 / 领跌前 5；东财限流敏感，当日结果缓存到 out\\market\\，
  接口失败时回退当日缓存（标 stale），无缓存则该段留空并记错误原因。

只做盘面事实汇总，不判多空、不荐股。结果写 cache\\market_snapshot.json 供复盘 agent 读取。

用法：
    python market_snapshot_v2.py --out cache/market_snapshot.json
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys

import requests

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MARKET_DIR = os.path.join(BASE, "out", "market")

INDEXES = [("sh000001", "上证指数"), ("sz399001", "深证成指"),
           ("sz399006", "创业板指"), ("sh000688", "科创50")]

_H = {"Referer": "https://finance.sina.com.cn",
      "User-Agent": "Mozilla/5.0"}
_SINA = "https://hq.sinajs.cn/list={}"


def _num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def fetch_indices(timeout=6):
    """返回 (indices, err)。indices 每项：sym/name/price/pct/amount_yi/date/time。"""
    syms = ",".join(s for s, _ in INDEXES)
    out = []
    try:
        r = requests.get(_SINA.format(syms), headers=_H, timeout=timeout)
        r.encoding = "gbk"
        txt = r.text or ""
    except Exception as e:
        return [], f"新浪指数请求失败：{type(e).__name__}: {e}"

    for sym, label in INDEXES:
        m = re.search(r"hq_str_" + sym + r'="([^"]*)"', txt)
        if not m or not m.group(1):
            out.append({"sym": sym, "name": label, "price": None,
                        "pct": None, "amount_yi": None, "date": "", "time": ""})
            continue
        f = m.group(1).split(",")
        name = f[0] or label
        prev = _num(f[2]) if len(f) > 2 else None
        price = _num(f[3]) if len(f) > 3 else None
        pct = round((price / prev - 1) * 100, 2) if price and prev else None
        amt = _num(f[9]) if len(f) > 9 else None
        amt_yi = round(amt / 1e8, 1) if amt is not None else None
        out.append({"sym": sym, "name": name, "price": price, "pct": pct,
                     "amount_yi": amt_yi,
                     "date": f[30] if len(f) > 30 else "",
                     "time": f[31] if len(f) > 31 else ""})
    return out, ""


def fetch_index_volume(sym):
    """指数近两日成交量环比（%）；失败返回 (None, None, None)，不阻断快照。

    日K只有成交量、无历史成交额，故这里只给成交量环比；成交额历史环比仍缺。
    """
    try:
        import akshare as ak
        df = ak.index_zh_daily_sina(symbol=sym)
        if df is None or len(df) < 2 or "volume" not in df.columns:
            return None, None, None
        vol = [float(x) for x in df["volume"].tolist()
               if x is not None and str(x) != "nan"]
        if len(vol) < 2:
            return None, None, None
        cur, prev = vol[-1], vol[-2]
        chg = round((cur / prev - 1) * 100, 1) if prev > 0 else None
        return round(cur / 1e8, 1), round(prev / 1e8, 1), chg
    except Exception:
        return None, None, None


def _col(df, *keys):
    for k in keys:
        for c in df.columns:
            if k in str(c):
                return c
    return None


def _board_rows(df, topn=5):
    if df is None or len(df) == 0:
        return [], []
    cname = _col(df, "板块名称", "名称")
    cpct = _col(df, "涨跌幅")
    clead = _col(df, "领涨股")
    if cname is None or cpct is None:
        return [], []
    df = df.copy()
    df[cpct] = pd.to_numeric(df[cpct], errors="coerce")
    df = df.dropna(subset=[cpct])

    def pack(r):
        d = {"name": str(r[cname]), "pct": round(float(r[cpct]), 2)}
        if clead:
            d["lead"] = str(r[clead])
        return d

    up = df.sort_values(cpct, ascending=False).head(topn).apply(pack, axis=1).tolist()
    dn = df.sort_values(cpct, ascending=True).head(topn).apply(pack, axis=1).tolist()
    return up, dn


def _cache_path(kind, day):
    return os.path.join(MARKET_DIR, f"{kind}_{day}.csv")


def fetch_boards(kind, fetch_fn, day, topn=5):
    """先打接口并写当日缓存；接口限流 / 失败回退当日缓存，再不行留空记原因。"""
    cp = _cache_path(kind, day)
    cached = None
    if os.path.exists(cp):
        try:
            cached = pd.read_csv(cp)
        except Exception:
            cached = None
    try:
        df = fetch_fn()
        if df is not None and len(df):
            os.makedirs(MARKET_DIR, exist_ok=True)
            df.to_csv(cp, index=False, encoding="utf-8-sig")
            up, dn = _board_rows(df, topn)
            return {"top": up, "bottom": dn, "source": "em", "stale": False}, ""
    except Exception as e:
        if cached is not None and len(cached):
            up, dn = _board_rows(cached, topn)
            return {"top": up, "bottom": dn, "source": "cache", "stale": True}, \
                f"{kind} 接口限流/失败，回退当日缓存：{type(e).__name__}"
        return {"top": [], "bottom": [], "source": "none", "stale": True}, \
            f"{kind} 取数失败：{type(e).__name__}: {str(e)[:80]}"
    if cached is not None and len(cached):
        up, dn = _board_rows(cached, topn)
        return {"top": up, "bottom": dn, "source": "cache", "stale": True}, \
            f"{kind} 接口返回空，回退当日缓存"
    return {"top": [], "bottom": [], "source": "none", "stale": True}, f"{kind} 无数据"


def snapshot():
    day = dt.datetime.now().strftime("%Y%m%d")
    indices, ierr = fetch_indices()

    vol_err = ""
    for it in indices:
        v_cur, v_prev, v_chg = fetch_index_volume(it["sym"])
        it["volume_yi"] = v_cur
        it["volume_prev_yi"] = v_prev
        it["volume_chg_pct"] = v_chg
        if v_chg is None and not vol_err:
            vol_err = "指数成交量环比取数失败（接口限流或无历史）"

    def _ind():
        import akshare as ak
        return ak.stock_board_industry_name_em()

    def _con():
        import akshare as ak
        return ak.stock_board_concept_name_em()

    industry, ind_err = fetch_boards("industry", _ind, day)
    concept, con_err = fetch_boards("concept", _con, day)
    errors = [e for e in (ierr, vol_err, ind_err, con_err) if e]
    return {"day": day, "indices": indices, "industry": industry,
            "concept": concept, "errors": errors}


def _write(path, result):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    result = snapshot()
    _write(a.out, result)
    return 0


if __name__ == "__main__":
    import pandas as pd  # noqa: F401  (板块解析依赖)
    sys.exit(main())
