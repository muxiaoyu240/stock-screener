# -*- coding: utf-8 -*-
r"""fund_flow_backfill_v2.py —— 全市场主力资金库批量补齐（v162）

干什么：
  遍历 out\kline 下所有股票（或 --codes 指定的代码），逐只用 fund_flow_store_v3.refresh()
  补到最新（新浪 MoneyFlow 为主、东财兜底），落 out\fund_flow\<sym>.csv。
  已经是最新的（本地最后一天距今 <= --stale-days 天）直接跳过，不联网、不重写。

v162 修正：跳过口径默认收紧到 0 天——库末行不是今天（昨天及更早）就判过期补当日，
  只有库末行已是今天才跳过；避免收盘后源端已出当日、却因自然日差被整批跳过，
  导致资金库缺今天。判定为 age > stale_days，默认 stale_days=0 即 age>0 补。

用法：
  python 工具\fund_flow_backfill_v2.py                 # 全市场，4 线程，跳过近 1 天已最新的
  python 工具\fund_flow_backfill_v2.py --limit 50      # 只补前 50 只（试跑）
  python 工具\fund_flow_backfill_v2.py --workers 3 --stale-days 1
  python 工具\fund_flow_backfill_v2.py --codes 600059,002415
退出码：0 跑完（或有失败但已打印）；1 参数/目录错。

v3：启动时顺带清理 ``cache\\fund_flow`` 下超过 --cache-ttl-hours（默认 24h）的当日缓存。
"""
import argparse
import os
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "tools"))

KLINE_DIR = os.path.join(BASE, "out", "kline")
CACHE_DIR = os.path.join(BASE, "cache", "fund_flow")


def cleanup_cache(ttl_hours=24):
    """清理超过 ttl_hours 未更新的资金流当日联网缓存 JSON；返回删除数量。

    只清 ``cache\\fund_flow`` 下的当日联网缓存（``*_sina.json`` / ``*.json``），
    永久历史库 ``out\\fund_flow\\*.csv`` 不受影响。阈值比复用 TTL（8/20h）宽，
    保留当天联网失败时的旧缓存兜底。
    """
    if not os.path.isdir(CACHE_DIR):
        return 0
    cutoff = time.time() - ttl_hours * 3600
    removed = 0
    for fn in os.listdir(CACHE_DIR):
        if not fn.lower().endswith(".json"):
            continue
        p = os.path.join(CACHE_DIR, fn)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
        except Exception:
            continue
    return removed


def list_syms(codes=None):
    if codes:
        import kj_cond_v2 as kj
        return [kj.ki.sym_of(c) for c in codes if kj.ki.sym_of(c)]
    if not os.path.isdir(KLINE_DIR):
        return []
    out = []
    for fn in os.listdir(KLINE_DIR):
        if fn.lower().endswith(".csv") and re.match(r"^(sh|sz|bj)\d{6}$", fn[:-4]):
            out.append(fn[:-4])
    return sorted(out)


def _stale(code6, stale_days):
    """本地库是否已经够新；返回 True=要补"""
    try:
        import fund_flow_store_v3 as fs
        df = fs.load(code6)
        if df is None or not len(df):
            return True
        import pandas as pd
        last = pd.to_datetime(df["date"].iloc[-1]).date()
        return (pd.Timestamp.now().date() - last).days > stale_days
    except Exception:
        return True


def one(sym, stale_days):
    """补一只，返回 (sym, status, n, err)  status: ok/skip/fail"""
    code6 = sym[-6:]
    try:
        import fund_flow_store_v3 as fs
        if not _stale(code6, stale_days):
            df = fs.load(code6)
            return sym, "skip", (0 if df is None else len(df)), ""
        df, err = fs.refresh(code6)
        if df is not None and len(df):
            return sym, "ok", len(df), (err or "")
        return sym, "fail", 0, (err or "两源均无返回")
    except Exception as e:
        return sym, "fail", 0, f"{type(e).__name__}: {e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--stale-days", type=int, default=0)
    ap.add_argument("--codes", default="")
    ap.add_argument("--cache-ttl-hours", type=float, default=24,
                    help="清理超过该小时数未更新的当日缓存 JSON，0 表示不清理")
    a = ap.parse_args()

    if a.cache_ttl_hours and a.cache_ttl_hours > 0:
        removed = cleanup_cache(a.cache_ttl_hours)
        if removed:
            print(f"清理过期资金流缓存 {removed} 个（>{a.cache_ttl_hours:.0f}h）")

    codes = [c.strip() for c in a.codes.split(",") if c.strip()]
    syms = list_syms(codes or None)
    if not syms:
        print("没有可补的股票（检查 out\\kline 是否存在）")
        return 1
    if a.limit and a.limit > 0:
        syms = syms[:a.limit]

    n = len(syms)
    print(f"待补 {n} 只，线程 {a.workers}，跳过近 {a.stale_days} 天已最新的")
    t0 = time.time()
    ok = skip = fail = 0
    fails = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = {ex.submit(one, s, a.stale_days): s for s in syms}
        for fu in as_completed(futs):
            done += 1
            try:
                sym, st, cnt, err = fu.result()
            except Exception as e:
                sym, st, cnt, err = futs[fu], "fail", 0, f"{type(e).__name__}: {e}"
            if st == "ok":
                ok += 1
            elif st == "skip":
                skip += 1
            else:
                fail += 1
                fails.append((sym, err))
                print(f"  失败 {sym}：{err[:120]}")
            if done % 50 == 0 or done == n:
                el = time.time() - t0
                eta = (el / done) * (n - done) if done else 0
                print(f"[{done}/{n}] 新增 {ok} 跳过 {skip} 失败 {fail} "
                      f"｜{el:.0f}s，预计还要 {eta:.0f}s")
    el = time.time() - t0
    print(f"完成：共 {n} 只，新增/更新 {ok}，已最新跳过 {skip}，失败 {fail}，用时 {el:.0f}s")
    if fails:
        print("失败清单（前 20）：")
        for s, e in fails[:20]:
            print(f"  {s}  {e[:100]}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("已中断")
        raise SystemExit(130)
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
