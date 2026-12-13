# -*- coding: utf-8 -*-
r"""单票 K 线补下载 / 增量（供日K页后台子进程调用，隔离 akshare/MiniRacer）。

用法（在 程序\ 下）：
    python 工具\kline_single_v1.py --code 600000
        # auto：本地缺失 → 全量近 --years 年；已存在 → 增量近 --days 天
    python 工具\kline_single_v1.py --code 600000 --mode full --years 5
    python 工具\kline_single_v1.py --code 600000 --mode incr --days 60

stdout 最后一行输出 JSON：
    {"ok","code","sym","mode","rows","end","src","err"}

复用 download_all_5y 的多源抓取、合并去重与 STD_COLS 口径，落盘 out\kline\<sym>.csv。
"""
import os
import sys
import json
import argparse
import warnings

warnings.filterwarnings("ignore")
os.environ.setdefault("TQDM_DISABLE", "1")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pandas as pd

import download_all_5y_v3 as dl
from kline_ind_v1 import sym_of, code6_of

KLINE_DIR = dl.KLINE_DIR
STD_COLS = dl.STD_COLS


def _report(ok, sym, mode, rows, end, src, err):
    print(json.dumps({
        "ok": ok, "code": code6_of(sym), "sym": sym, "mode": mode,
        "rows": rows, "end": end, "src": src, "err": err,
    }, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="单票 K 线补下载/增量")
    ap.add_argument("--code", required=True, help="6 位代码或带市场前缀")
    ap.add_argument("--mode", choices=["auto", "full", "incr"], default="auto")
    ap.add_argument("--years", type=float, default=5, help="全量年限，默认 5")
    ap.add_argument("--days", type=int, default=60, help="增量窗口自然日，默认 60")
    ap.add_argument("--adjust", default="qfq", choices=["qfq", "hfq", ""])
    args = ap.parse_args()

    sym = sym_of(args.code)
    if not sym:
        _report(False, "", args.mode, 0, "", "", "代码无法识别")
        return

    path = os.path.join(KLINE_DIR, sym + ".csv")
    exists = os.path.exists(path)

    mode = args.mode
    if mode == "auto":
        mode = "incr" if exists else "full"

    today = pd.Timestamp.today().normalize()
    if mode == "full":
        start_s = (today - pd.Timedelta(days=int(args.years * 365))).strftime("%Y%m%d")
    else:
        start_s = (today - pd.Timedelta(days=args.days)).strftime("%Y%m%d")
    end_s = today.strftime("%Y%m%d")

    df, src, err = dl.download_one(sym, sym[2:], start_s, end_s, args.adjust)
    if df is None:
        _report(False, sym, mode, 0, "", "", err or "抓取失败")
        return

    df["code"] = sym
    df = df[STD_COLS]
    merged = dl.merge_existing(path, df)
    merged.to_csv(path, index=False, encoding="utf-8-sig")
    _report(True, sym, mode, len(merged), str(merged["date"].iloc[-1]), src, "")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            _report(False, "", "auto", 0, "", "", f"{type(e).__name__}: {e}")
        except Exception:
            print(json.dumps({"ok": False, "err": str(e)}, ensure_ascii=False))
