# -*- coding: utf-8 -*-
r"""
kj_cond_v1.py —— 把「日 K 线」页的买点条件搬到选股页（v57）

四个逐票字段（全部本地算，不联网）：
  kj_pullback  回踩缩量不破 20 日线：前两根 low > MA20 且量比都 < 0.8
  cmf20        CMF20（20 日资金流指标，>0 = 资金转正）
  kj_break     突破 20 日新高且放量：收 >= 前 20 日最高 且 量比 >= 1.5
  fund5        近 5 日主力净流入（元；本地资金库没有则 None，条件自动跳过）
  ma20_up      20 日均线向上（斜率 = MA20 今日 - 6 日前 > 0）

另有全局开关：
  idx_ok()     上证是否在 50 日线上（复用 kline_ind_v1.index_state 的 12 小时缓存）

CLI 自测：
    python kj_cond_v1.py --code 600059 --date 2026-12-04
"""
import argparse
import os

import pandas as pd

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE, "out")


def _norm_date(s):
    s = str(s or "").strip().replace("-", "").replace("/", "")
    return s[:8]


def from_df(df, date_s):
    """从任意日线 DataFrame（含 date/open/high/low/close/volume）算字段。
    最后一根必须等于 date_s，否则返回 {}（K 线没更新到该交易日）"""
    if df is None or len(df) < 30:
        return {}
    try:
        x = df.copy()
        x["date"] = x["date"].astype(str)
        if _norm_date(x["date"].iloc[-1]) != _norm_date(date_s):
            return {}
        d = ki.indicators(x)
        last = d.iloc[-1]
        back = d.iloc[-3:-1]
        pull = bool((back["low"] > d["ma20"].iloc[-3:-1]).all()
                    and (back["vol_ratio"] < 0.8).all())
        cmf = float(last["cmf20"]) if last["cmf20"] == last["cmf20"] else None
        hi20 = float(d["high"].iloc[-21:-1].max())
        vr = float(last["vol_ratio"]) if last["vol_ratio"] == last["vol_ratio"] else 0.0
        brk = bool(float(last["close"]) >= hi20 and vr >= 1.5)
        slope = (float(last["ma20"]) - float(d["ma20"].iloc[-6])) if len(d) >= 6 else 0.0
        return {"kj_ok": True, "kj_pullback": pull, "cmf20": cmf,
                "kj_break": brk, "ma20_up_kj": bool(slope > 0)}
    except Exception:
        return {}


_FUND_CACHE = {}


def fund5(code_or_sym):
    """近 5 日主力净流入（元）；没有本地库返回 None（只读 CSV 末尾几行，整表读太慢）"""
    c6 = ki.code6_of(code_or_sym)
    if not c6:
        return None
    if c6 in _FUND_CACHE:
        return _FUND_CACHE[c6]
    val = None
    try:
        import io
        import fund_flow_store_v2 as fs
        p = fs.path_of(c6)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8-sig", errors="ignore") as fh:
                head = fh.readline()
                body = fh.readlines()
            keep = body[-6:]
            df = pd.read_csv(io.StringIO(head + "".join(keep)))
            if len(df) >= 5:
                val = float(pd.to_numeric(df["main_net"], errors="coerce").tail(5).sum())
                if val != val:
                    val = None
    except Exception:
        val = None
    _FUND_CACHE[c6] = val
    return val


def _tail_df(p, n=120):
    """只读 CSV 末尾 n 根（指标最多用 20 日 + 几个回看，120 足够），比整表读取快"""
    import io
    with open(p, "r", encoding="utf-8", errors="ignore") as f:
        head = f.readline()
        body = f.readlines()
    keep = body[-n:] if len(body) > n else body
    return pd.read_csv(io.StringIO(head + "".join(keep)), dtype={"code": str})


def from_local(code_or_sym, date_s):
    """读本地 out\\kline 算字段；缺文件 / 日期不一致返回 {}"""
    sym = ki.sym_of(code_or_sym)
    if not sym:
        return {}
    p = os.path.join(ki.KLINE_DIR, sym + ".csv")
    if not os.path.exists(p):
        return {}
    try:
        df = _tail_df(p)
    except Exception:
        return {}
    out = from_df(df, date_s)
    if out:
        f5 = fund5(sym)
        if f5 is not None:
            out["fund5"] = f5
    return out


_IDX_CACHE = {}


def idx_ok():
    """上证是否在 50 日线上；取不到返回 None（条件跳过）。进程内只查一次"""
    if "v" in _IDX_CACHE:
        return _IDX_CACHE["v"]
    try:
        st = ki.index_state()
        v = None if not st else bool(st.get("above"))
    except Exception:
        v = None
    _IDX_CACHE["v"] = v
    return v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--date", required=True)
    a = ap.parse_args()
    f = from_local(a.code, a.date)
    print(f or "（无结果：本地缺K线或日期不一致）")
    print("大盘50日线上：", idx_ok())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
