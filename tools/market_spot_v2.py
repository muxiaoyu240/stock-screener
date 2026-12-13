# -*- coding: utf-8 -*-
r"""market_spot_v1.py —— 当日全市场估值/市值快照（每日落一份本地 csv）。

背景：
    日线本地库存的是历史价量；PE(动)/PB/总市值/流通市值/量比/振幅这类当日估值与
    市值字段随行情变，离线算不出。本工具每日从东财全市场快照取一次，落本地 csv，
    供截面/个股分析 join 兜底。历史快照不补，只保留每日一份。

数据源：东方财富 ``ak.stock_zh_a_spot_em``（push2，限流敏感）。接口限流 / 失败时
不覆盖已有旧文件，并把原因带回；调用方据此降级，不阻断主流程。

输出：``out\spot_<YYYYMMDD>.csv``，列
    code, name, price, pct_chg, volume, amount, amplitude, vol_ratio,
    pe_ttm, pb, total_mv, circ_mv, day

CLI::

    python 工具\market_spot_v1.py              # 取当日快照并落 out\spot_<今天>.csv
    python 工具\market_spot_v1.py --print       # 落盘后打印前几行核对
"""
import argparse
import datetime as dt
import glob
import math
import os

import pandas as pd

import data_hub_v1 as hub
import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE, "out")

OUT_COLS = ["code", "name", "price", "pct_chg", "volume", "amount", "amplitude",
            "vol_ratio", "pe_ttm", "pb", "total_mv", "circ_mv", "day"]

# 东财列名候选（不同版本列名可能微调），按包含匹配取第一个存在的
_FIELD_CAND = {
    "code": ["代码"],
    "name": ["名称"],
    "price": ["最新价", "现价"],
    "pct_chg": ["涨跌幅"],
    "volume": ["成交量"],
    "amount": ["成交额"],
    "amplitude": ["振幅"],
    "vol_ratio": ["量比"],
    "pe_ttm": ["市盈率-动态", "市盈率(动)", "PE(动)", "市盈率"],
    "pb": ["市净率", "PB"],
    "total_mv": ["总市值"],
    "circ_mv": ["流通市值"],
}


def _col(df, *keys):
    for k in keys:
        for c in df.columns:
            if k in str(c):
                return c
    return None


def _num(v):
    try:
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def fetch_spot():
    """返回 (标准化 DataFrame, err)；限流/异常时 df=None。"""
    try:
        import akshare as ak
        raw = ak.stock_zh_a_spot_em()
    except Exception as e:
        return None, f"东财快照失败：{type(e).__name__}: {str(e)[:120]}"
    if raw is None or len(raw) == 0:
        return None, "东财快照返回空"

    day = dt.datetime.now().strftime("%Y%m%d")
    records = []
    for _, r in raw.iterrows():
        c6 = ki.code6_of(r.get(_col(raw, "代码"), ""))
        if not c6:
            continue
        rec = {"code": c6, "day": day}
        for out_k, cands in _FIELD_CAND.items():
            if out_k == "code":
                continue
            src = _col(raw, *cands)
            rec[out_k] = _num(r[src]) if src else None
        # 名称原样保留（不参与数值化）
        src_name = _col(raw, "名称")
        rec["name"] = str(r[src_name]).strip() if src_name else ""
        records.append(rec)

    df = pd.DataFrame(records, columns=OUT_COLS)
    df = df.dropna(subset=["code"]).drop_duplicates(subset=["code"], keep="last")
    return df, ""


def spot_path(day=""):
    day = day or dt.datetime.now().strftime("%Y%m%d")
    return os.path.join(OUT_DIR, f"spot_{day}.csv")


def save(df, day=""):
    """落当日快照；目录自动建。返回落盘路径。"""
    day = day or dt.datetime.now().strftime("%Y%m%d")
    os.makedirs(OUT_DIR, exist_ok=True)
    path = spot_path(day)
    df.to_csv(path, index=False, encoding="utf-8-sig", float_format="%.4f")
    return path


def main():
    ap = argparse.ArgumentParser(description="当日全市场估值/市值快照")
    ap.add_argument("--print", action="store_true", help="打印前几行核对")
    ap.add_argument("--day", default="", help="覆盖日期 YYYYMMDD（默认今天）")
    args = ap.parse_args()

    df, err = fetch_spot()
    if err:
        # 限流/失败不阻断主流程：有旧档回退旧档标 stale，无旧档标 missing，原因落 meta
        reason = hub.classify_reason(err)
        has_old = bool(glob.glob(os.path.join(OUT_DIR, "spot_*.csv")))
        hub.save_meta("spot", "stale" if has_old else "missing", reason=reason,
                      source="东财 stock_zh_a_spot_em", rows=0)
        print(f"⚠ {reason}（{'沿用旧缓存' if has_old else '无本地快照'}）")
        return 0
    path = save(df, args.day)
    hub.save_meta("spot", "online", source="东财 stock_zh_a_spot_em",
                  as_of=dt.datetime.now().strftime("%Y-%m-%d"), rows=len(df))
    print(f"当日快照：{len(df)} 只 → {os.path.basename(path)}")
    if args.print:
        for _, r in df.head(8).iterrows():
            print(f"  {r['code']} {r['name']}｜价 {r['price']}｜PE {r['pe_ttm']}｜"
                  f"PB {r['pb']}｜总市值 {r['total_mv']}｜流通 {r['circ_mv']}｜"
                  f"量比 {r['vol_ratio']}｜振幅 {r['amplitude']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
