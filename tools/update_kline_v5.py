# -*- coding: utf-8 -*-
"""
update_kline_v5.py —— 增量更新 out/kline 下的日线（只补最近 N 天的行，不全量重下）

背景：download_all_5y.py 的续传判断是"文件最后日期在 10 天内就算已完成"，所以
      隔天重跑会把所有文件都跳过，拿不到新一天的 K 线。本脚本专门做日常增量：
      每只股票只请求最近 --days 天的数据，追加合并进原文件（按 date 去重、保留新的）。

v5（方案 C）：日常增量改追加式——旧库存在时只把晚于本地末日的新行 append 进去，
      不再为 1 行新增整读整写 5 年历史；仅当新数据涉及历史日期（复权修正/回填）时，
      才回退整表合并去重。本地无库仍全量落盘。

v4（方案 B）：跳过基准由"库内众数末日"改为"基准票源端最新交易日"——先问
      sh600000/sz000001 源端末行日期，只补本地末日落后于它的票；源端取不到或
      日期偏旧时回退库内众数日。旧口径在全库停在旧交易日时会把所有票判为已最新，
      新一天的 K 线永远推不进来。

用法（在仓库根目录下）：
    python tools/update_kline_v5.py                  # 全部股票，最近 60 天窗口
    python tools/update_kline_v5.py --days 40 --workers 6
    python tools/update_kline_v5.py --limit 50       # 先试 50 只

输出：
    out/kline/{code}.csv        就地追加（原 5 年历史不动）
    out/kline/_update_log.csv   本次更新结果（每只的新增行数、末日）
    out/kline/_update_failed.csv 失败清单
"""
import os
import sys
import time
import argparse
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

warnings.filterwarnings("ignore")
os.environ.setdefault("TQDM_DISABLE", "1")

import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

# ---- 复用 MiniRacer：akshare 的新浪接口每只股票都新建一个 MiniRacer 实例 ----
# 每个实例会在后台起一条 run_event_loop 线程 + 一个 V8 isolate；5000 多只股票
# 就是 5000 多条线程，跑到 3200 只时爆 MemoryError（2026-12-04 实跑复现）。
# 同一进程里反复新建 V8 isolate 还会踩 `partition_address_space` 的断言直接崩，
# 所以全进程只留一个实例、多线程共用（短锁保护创建，调用本身由 MiniRacer 内部排队）。
import py_mini_racer

_racer_inst = [None]
_racer_lock = threading.Lock()
_OrigMiniRacer = py_mini_racer.MiniRacer


def _shared_mini_racer(*_args, **_kwargs):
    with _racer_lock:
        if _racer_inst[0] is None:
            _racer_inst[0] = _OrigMiniRacer()
        return _racer_inst[0]


py_mini_racer.MiniRacer = _shared_mini_racer

import download_all_5y_v3 as dl   # 复用它的抓取函数与合并逻辑

KLINE_DIR = dl.KLINE_DIR
OUT_DIR = dl.OUT_DIR
STD_COLS = dl.STD_COLS

_lock = threading.Lock()
_done = [0]
_rows_new = [0]
_ok = [0]
_fail = [0]
_start = [0.0]


def update_one(sym, start_s, end_s, adjust):
    path = os.path.join(KLINE_DIR, f"{sym}.csv")
    df, src, err = dl.download_one(sym, sym[2:], start_s, end_s, adjust)
    if df is None:
        return {"code": sym, "status": "失败", "new_rows": 0, "end": "", "src": "", "err": err}
    df["code"] = sym
    df = df[STD_COLS]
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")

    old_last = last_date_of(path)
    if not old_last:
        # 本地无库：全量落盘
        df.to_csv(path, index=False, encoding="utf-8-sig")
        return {"code": sym, "status": "更新", "new_rows": len(df),
                "end": df["date"].iloc[-1], "src": src, "err": ""}

    new = df[df["date"] > old_last]
    overlap = len(df) - len(new)
    if len(new) == 0:
        # 无新行：不写盘（状态仍记“更新”，避免被主流程误计为失败）
        return {"code": sym, "status": "更新", "new_rows": 0,
                "end": old_last, "src": src, "err": ""}
    if overlap > 0:
        # 新数据部分涉及历史日期（复权修正 / 回填）：回退整表合并，保证去重与修正生效
        merged = dl.merge_existing(path, df)
        merged.to_csv(path, index=False, encoding="utf-8-sig")
        new_n = int((merged["date"] > old_last).sum())
        end = merged["date"].iloc[-1]
    else:
        # 纯追加：只把晚于旧末日的新行写进去，不回写 5 年历史段
        new.to_csv(path, mode="a", header=False, index=False, encoding="utf-8-sig")
        new_n = len(new)
        end = new["date"].iloc[-1]

    return {"code": sym, "status": "更新", "new_rows": new_n,
            "end": end, "src": src, "err": ""}


def last_date_of(path):
    """从文件尾部读最后一行取日期（不整文件解析，5000 只也就几秒）
    文件不存在/读不出返回空串"""
    try:
        with open(path, "rb") as f:
            size = os.path.getsize(path)
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8-sig", "ignore")
        for line in reversed(tail.strip().splitlines()):
            parts = line.split(",")
            if len(parts) >= 2 and len(parts[1]) >= 8:
                return parts[1][:10]
    except Exception:
        pass
    return ""


def remote_latest_day(start_s, end_s, adjust):
    """方案 B：问基准票源端最新交易日，作为全库“已最新”的跳过基准。
    返回 (date, src, err)；两只基准票都取不到返回 ("", "", err)。"""
    err = "两源均无返回"
    for base_sym in ("sh600000", "sz000001"):
        try:
            df_b, src_b, err_b = dl.download_one(base_sym, base_sym[2:],
                                                 start_s, end_s, adjust)
            if df_b is not None and len(df_b):
                return str(df_b["date"].iloc[-1])[:10], src_b, ""
            err = err_b
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(0.05)
    return "", "", err


def main():
    ap = argparse.ArgumentParser(description="增量更新日线（只补最近 N 天）")
    ap.add_argument("--days", type=int, default=60, help="请求最近多少自然日，默认 60")
    ap.add_argument("--adjust", type=str, default="qfq", choices=["qfq", "hfq", ""])
    ap.add_argument("--workers", type=int, default=6, help="并发线程数，默认 6")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（试跑用）")
    ap.add_argument("--refresh-all", action="store_true",
                    help="忽略“已到最新”的跳过逻辑，全部重拉一遍（分红除权后刷新历史时用）")
    args = ap.parse_args()

    today = pd.Timestamp.today().normalize()
    end_s = today.strftime("%Y%m%d")
    start_s = (today - pd.Timedelta(days=args.days)).strftime("%Y%m%d")

    syms = sorted(f[:-4] for f in os.listdir(KLINE_DIR)
                  if f.endswith(".csv") and not f.startswith("_"))
    if args.limit > 0:
        syms = syms[:args.limit]

    # ---- 已到最新交易日的直接跳过 ----
    # v4（方案 B）：跳过基准不再用“库内众数末日”，改为先问基准票源端最新交易日，
    # 只补本地末日落后于它的票；源端取不到、或源端日期反而偏旧时回退库内众数日。
    # 旧口径用众数日当基准，全库停在旧交易日时会把所有票判为已最新，新一天的 K 线永远推不进来。
    lasts = {s: last_date_of(os.path.join(KLINE_DIR, s + ".csv")) for s in syms}
    from collections import Counter
    vals = [d for d in lasts.values() if d]
    local_mode = Counter(vals).most_common(1)[0][0] if vals else ""

    remote_target, remote_src, remote_err = remote_latest_day(start_s, end_s, args.adjust)

    if args.refresh_all:
        target, basis = "", "refresh-all（全部重拉）"
        todo, skipped_n = syms, 0
    else:
        target = remote_target or local_mode
        if local_mode and remote_target and remote_target < local_mode:
            target = local_mode
            basis = "本地众数（源端日期偏旧，回退）"
        elif remote_target:
            basis = f"源端最新日（{remote_src}）"
        else:
            basis = "本地众数（源端取不到，回退）"
        todo = [s for s in syms if lasts.get(s, "") < target]
        skipped_n = len(syms) - len(todo)

    print("=" * 72)
    print(f"增量窗口：{start_s} ~ {end_s}（{args.days} 天，{args.adjust or '不复权'}）"
          f"｜并发 {args.workers}")
    print(f"本地众数日：{local_mode or '无'}｜源端最新日：{remote_target or '取不到'}｜"
          f"跳过基准：{basis}")
    print(f"已到最新跳过 {skipped_n} 只，待更新 {len(todo)} 只（就地追加到 out/kline/*.csv）")
    if args.refresh_all:
        print("已加 --refresh-all：不做跳过，全部重拉")
    if not remote_target:
        print(f"⚠ 基准票源端未取到：{str(remote_err)[:100]}（按本地众数日判断）")
    print("=" * 72)

    syms = todo
    if not syms:
        print("全部已是最新，本次无需请求（要强制刷新请加 --refresh-all）")
        return

    _start[0] = time.time()
    logs, fails = [], []

    def work(sym):
        r = update_one(sym, start_s, end_s, args.adjust)
        with _lock:
            _done[0] += 1
            if r["status"] == "更新":
                _ok[0] += 1
                _rows_new[0] += r["new_rows"]
                logs.append(r)
            else:
                _fail[0] += 1
                fails.append(r)
            if _done[0] % 200 == 0 or _done[0] == len(syms):
                el = time.time() - _start[0]
                eta = el / _done[0] * (len(syms) - _done[0]) / 60
                print(f"进度 {_done[0]}/{len(syms)}｜成功 {_ok[0]} 失败 {_fail[0]}"
                      f"｜已用 {el/60:.1f} 分，预计还需 {eta:.1f} 分"
                      f"｜线程 {threading.active_count()}", flush=True)
        return r

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(work, s) for s in syms]
        for f in as_completed(futs):
            f.result()

    if logs:
        pd.DataFrame(logs).to_csv(os.path.join(KLINE_DIR, "_update_log.csv"),
                                  index=False, encoding="utf-8-sig")
    if fails:
        pd.DataFrame(fails).to_csv(os.path.join(KLINE_DIR, "_update_failed.csv"),
                                   index=False, encoding="utf-8-sig")

    latest = sorted({r["end"] for r in logs if r["end"]})
    print("=" * 72)
    print(f"完成：更新 {_ok[0]} 只，失败 {_fail[0]} 只，新增 {_rows_new[0]} 行，"
          f"用时 {(time.time()-_start[0])/60:.1f} 分")
    print(f"最新交易日（各票末日汇总）：{latest[-3:] if latest else '无'}")
    print(f"日志：{os.path.join(KLINE_DIR, '_update_log.csv')}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断：已更新的文件都已落盘，重跑会继续补。")
