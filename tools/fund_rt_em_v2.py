# -*- coding: utf-8 -*-
r"""fund_rt_em_v1.py —— 东财盘中实时主力资金（当日累计）+ 独立盘中快照

用途：
    日K页盘中补「今天那根」资金柱与「今日资金」显示。历史资金库（out\fund_flow，
    新浪口径）在收盘后才生成当天日级行；历史资金接口（新浪 MoneyFlow / 东财 hist）
    盘中都不返回当天累计，因此当天这笔必须走东财盘中分时资金流接口单独取。

数据源：
    push2.eastmoney.com/api/qt/stock/fflow/kline/get  klt=1（当日分钟序列）
    fields2：f51 时间 / f52 主力净流入累计 / f53 小单 / f54 中单 / f55 大单 / f56 超大单
    勾稽：超大单 f56 + 大单 f55 ≈ 主力 f52（当日累计，单位：元）。

口径与存储边界（v141）：
    1. 盘中这笔是**未收盘的累计快照**，只在内存用于当日临时柱与今日显示，
       **不回写** out\fund_flow 历史库（避免污染 5日/20日累计与 CMF20）；
    2. 独立快照另存 out\fund_rt\<sym>_<YYYYMMDD>.csv，与历史资金库分目录，
       两套口径不混；
    3. 历史柱仍是 out\fund_flow（新浪为主、东财兜底）口径，本工具只补当天。

v2 增补：
    4. load_latest_snapshot() 读回当日档最后一笔——盘中接口偶发断连时兜底显示，
       避免当天柱/今日值随每轮成败来回闪烁；仍不回写历史库。

CLI：
    python fund_rt_em_v1.py --code 000888
"""
import argparse
import datetime as dt
import os

import pandas as pd
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RT_DIR = os.path.join(ROOT, "out", "fund_rt")
COLS = ["fetched_at", "time", "main_net", "super_net", "big_net",
        "mid_net", "small_net"]

_HEAD = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
_URL = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
_UT = "b2884a393a59ad64002292a3e90d46a5"


def _code6(raw):
    d = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return d[-6:].rjust(6, "0") if d else ""


def sym_of(c6):
    c = str(c6).strip()[-6:]
    if c.startswith(("60", "68", "90")):
        return "sh" + c
    if c.startswith(("00", "20", "30")):
        return "sz" + c
    return "bj" + c


def _secid(c6):
    # 东财市场：1=沪，0=深/北
    return ("1." if c6.startswith(("60", "68", "90")) else "0.") + c6


def get_rt_fund(raw, timeout=8, retries=2):
    """返回 (dict|None, err)。dict：date/time/main_net/super_net/big_net/
    mid_net/small_net/src（金额元，当日累计）。取不到当天返回 (None, 原因)。"""
    c6 = _code6(raw)
    if not c6:
        return None, "代码不合法"
    params = {
        "secid": _secid(c6), "klt": "1", "lmt": "0",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56",
        "ut": _UT, "fltt": "2", "invt": "2",
    }
    kl = []
    last_err = ""
    for attempt in range(retries + 1):
        try:
            r = requests.get(_URL, params=params, headers=_HEAD, timeout=timeout)
            d = (r.json() or {}).get("data") or {}
            kl = d.get("klines") or []
            if kl:
                break
            last_err = "盘中资金序列为空（非盘中或接口未返回）"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt < retries:
            import time
            time.sleep(1.2)
    if not kl:
        return None, last_err or "盘中资金序列为空"
    try:
        last = str(kl[-1]).split(",")
        stamp = last[0]                       # 2026-12-09 13:57
        date, time = stamp[:10], stamp[11:16]
        main = float(last[1])
        small = float(last[2] or 0)
        mid = float(last[3] or 0)
        big = float(last[4] or 0)
        super_ = float(last[5] or 0)
    except Exception as e:
        return None, f"解析失败：{type(e).__name__}: {e}"
    return {
        "date": date, "time": time, "main_net": main,
        "super_net": super_, "big_net": big, "mid_net": mid,
        "small_net": small, "src": "em_rt",
    }, ""


def _path_of(c6, date_str):
    return os.path.join(RT_DIR, f"{sym_of(c6)}_{date_str}.csv")


def save_snapshot(c6, d):
    """把一笔盘中累计追加到独立快照档（按 time 去重，保留最新）。
    不写 out\\fund_flow。返回存档路径；失败返回 ""。"""
    try:
        c6 = _code6(c6)
        if not c6 or not d:
            return ""
        os.makedirs(RT_DIR, exist_ok=True)
        p = _path_of(c6, d["date"])
        row = {
            "fetched_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "time": d.get("time", ""),
            "main_net": d.get("main_net"),
            "super_net": d.get("super_net"),
            "big_net": d.get("big_net"),
            "mid_net": d.get("mid_net"),
            "small_net": d.get("small_net"),
        }
        old = pd.read_csv(p, dtype=str) if os.path.exists(p) else pd.DataFrame(columns=COLS)
        if len(old):
            old = old[old["time"] != row["time"]]
        out = pd.concat([old, pd.DataFrame([row])], ignore_index=True)
        out = out[COLS].sort_values("time").reset_index(drop=True)
        out.to_csv(p, index=False, encoding="utf-8-sig")
        return p
    except Exception:
        return ""


def load_latest_snapshot(c6, date_str=None):
    """读回当日独立快照最后一笔，供盘中接口偶发断连时兜底显示。
    返回 dict（date/time/main_net/.../src="em_rt_snap"）；无当日档/空表/异常返回 None。
    只读 out\\fund_rt，不写 out\\fund_flow 历史库。"""
    try:
        c6 = _code6(c6)
        if not c6:
            return None
        date_str = date_str or dt.datetime.now().strftime("%Y-%m-%d")
        p = _path_of(c6, date_str)
        if not os.path.exists(p):
            return None
        old = pd.read_csv(p, dtype=str)
        if old is None or len(old) == 0:
            return None
        old = old.sort_values("time").reset_index(drop=True)
        row = old.iloc[-1]

        def _num(k):
            v = row.get(k)
            try:
                return float(v) if v not in (None, "", "nan") else None
            except Exception:
                return None

        return {
            "date": date_str,
            "time": str(row.get("time", "") or ""),
            "main_net": _num("main_net"),
            "super_net": _num("super_net"),
            "big_net": _num("big_net"),
            "mid_net": _num("mid_net"),
            "small_net": _num("small_net"),
            "src": "em_rt_snap",
        }
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--save", action="store_true", help="同时写独立盘中快照")
    a = ap.parse_args()
    d, err = get_rt_fund(a.code)
    if d is None:
        print("失败：", err)
        return 1
    print(d)
    if a.save:
        print("快照：", save_snapshot(a.code, d) or "存档失败")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
