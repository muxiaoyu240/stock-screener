# -*- coding: utf-8 -*-
r"""tick_store_v2.py —— 全市场盘中批次流水落盘（v105 新增）。

与 v1（``tick_store_v1``，选股页名单批次五档存档）区分：

- 面向**全市场清单**（默认 ``out\kline`` 库全部 sym），不依赖选股结果名单；
- 只存**核心价量额**，不落五档盘口，控制全天流水体积；
- 独立文件 ``out\realtime\full_<YYYYMMDD>.csv``，与名单批次 ``<日期>.csv`` 分开存放。

输出列::

    time, date, code, sym, name, price, prev_close, open, high, low, volume, amount

由主程序后台守护线程在盘中循环调用；一轮追加一次，写完即弃，不常驻内存。
写盘失败不抛异常，仅回传原因。
"""
import csv
import datetime as dt
import glob
import os
import time

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REALTIME_DIR = os.path.join(BASE, "out", "realtime")

COLUMNS = ["time", "date", "code", "sym", "name", "price", "prev_close",
           "open", "high", "low", "volume", "amount"]


def _path(day=""):
    day = day or dt.datetime.now().strftime("%Y%m%d")
    return os.path.join(REALTIME_DIR, f"full_{day}.csv")


def list_syms():
    """全市场清单：扫 K 线库文件名（去掉 ``_`` 开头的元数据文件），返回 sym 列表。"""
    syms = []
    for f in glob.glob(os.path.join(ki.KLINE_DIR, "*.csv")):
        b = os.path.basename(f)
        if b.startswith("_"):
            continue
        syms.append(b[:-4])
    return sorted(syms)


def _row(sym, q, now):
    return {
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "code": ki.code6_of(sym),
        "sym": sym,
        "name": q.get("name", "") or "",
        "price": q.get("price") or "",
        "prev_close": q.get("prev_close") or "",
        "open": q.get("open") or "",
        "high": q.get("high") or "",
        "low": q.get("low") or "",
        "volume": q.get("volume") or "",
        "amount": q.get("amount") or "",
    }


def append_full(qmap, now=None):
    """把一轮全市场 {sym: quote} 追加到当日 full 流水 csv。返回 (写入条数, err)。"""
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


def cleanup_old(days=3):
    """删除目录内修改时间超过 ``days`` 天的旧流水，返回被删文件名列表。

    v3：清理范围从仅 ``full_*.csv``（全市场流水）扩到目录内全部 ``*.csv``，
    连同名单批次 ``<date>.csv`` 一并按天淘汰，避免旧批次残留堆积。
    """
    if days is None or days <= 0:
        return []
    cutoff = time.time() - days * 86400
    removed = []
    for f in glob.glob(os.path.join(REALTIME_DIR, "*.csv")):
        try:
            if os.path.getmtime(f) < cutoff:
                os.remove(f)
                removed.append(os.path.basename(f))
        except Exception:
            continue
    return removed


if __name__ == "__main__":
    syms = list_syms()
    print(f"全市场清单：{len(syms)} 只")
    print(f"流水目录：{REALTIME_DIR}")
    print(f"当日文件：{_path()}")
