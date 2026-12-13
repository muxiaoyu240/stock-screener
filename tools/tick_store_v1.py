# -*- coding: utf-8 -*-
r"""tick_store_v1.py —— 盘中盘口批次落盘（随选股页 5 秒刷新批次顺手存档）。

口径（与拍板一致）：
    - 只存盘中批量报价那一批，不做手动保存按钮；历史盘口不补。
    - 五档买卖价量来自新浪批量串（``realtime_quote_v5.get_many`` 的 bids/asks）。
    - 外盘 / 内盘 / 笔数 / 均笔额：新浪批量串不含，暂留空列；后续找到可用源再填。

输出：``out\realtime\<YYYYMMDD>.csv``，每批次每只一行，列：
    time, date, code, sym, name, price, prev_close, open, high, low,
    volume, amount,
    b1p,b1v,...,b5p,b5v, a1p,a1v,...,a5p,a5v,
    outer, inner, ticks, avg_amt

由主程序 ``_apply_pick_rt`` 在主线程调用，无并发写；写盘失败不抛异常，仅回传原因。
"""
import csv
import datetime as dt
import os

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REALTIME_DIR = os.path.join(BASE, "out", "realtime")

COLUMNS = ["time", "date", "code", "sym", "name", "price", "prev_close",
           "open", "high", "low", "volume", "amount"]
# 五档：买一~买五（价,量）、卖一~卖五（价,量）
for side in ("b", "a"):
    for k in range(1, 6):
        COLUMNS += [f"{side}{k}p", f"{side}{k}v"]
COLUMNS += ["outer", "inner", "ticks", "avg_amt"]


def _path(day=""):
    day = day or dt.datetime.now().strftime("%Y%m%d")
    return os.path.join(REALTIME_DIR, f"{day}.csv")


def _pair_flat(pairs, idx):
    """从五档 [[价, 量], ...] 取第 idx 档，返回 (价, 量)；缺档给 ('', '')。"""
    try:
        p = pairs[idx]
        return p[0] if p[0] else "", p[1] if p[1] else ""
    except Exception:
        return "", ""


def _row(sym, q, now):
    code = ki.code6_of(sym)
    row = {
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "code": code,
        "sym": sym,
        "name": q.get("name", "") or "",
        "price": q.get("price") or "",
        "prev_close": q.get("prev_close") or "",
        "open": q.get("open") or "",
        "high": q.get("high") or "",
        "low": q.get("low") or "",
        "volume": q.get("volume") or "",
        "amount": q.get("amount") or "",
        "outer": "", "inner": "", "ticks": "", "avg_amt": "",
    }
    bids, asks = q.get("bids") or [], q.get("asks") or []
    for k in range(5):
        bp, bv = _pair_flat(bids, k)
        ap, av = _pair_flat(asks, k)
        row[f"b{k+1}p"], row[f"b{k+1}v"] = bp, bv
        row[f"a{k+1}p"], row[f"a{k+1}v"] = ap, av
    return row


def append_batch(qmap, now=None):
    """把一批 {sym: quote} 追加到当日盘口 csv。返回 (写入条数, err)。"""
    if not qmap:
        return 0, ""
    now = now or dt.datetime.now()
    path = _path(now.strftime("%Y%m%d"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    is_new = not os.path.exists(path)
    try:
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            if is_new:
                w.writeheader()
            for sym, q in qmap.items():
                w.writerow(_row(sym, q, now))
        return len(qmap), ""
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"
