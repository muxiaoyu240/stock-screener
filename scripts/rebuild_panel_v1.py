"""rebuild_panel_v1.py —— 用本地 K 线重建训练面板（不联网、流式写）

背景：out\\train_panel.csv 原先只能靠 download_all_5y.py 下载后合并生成，
每次重训都要重新下 5 年数据。本脚本直接读 out\\kline\\*.csv（update_kline.py
已经在增量维护），流式拼接成面板，随时能重训。

用法：
    python 工具\\rebuild_panel_v1.py                  # 全量重建
    python 工具\\rebuild_panel_v1.py --limit 50        # 只取前 50 只做联通测试
    python 工具\\rebuild_panel_v1.py --no-prev        # 不保留上一版面板

输出：
    out\\train_panel.csv          （重建后的面板）
    out\\train_panel_prev.csv     （重建前的那一份，单份滚动保留，便于回退）
"""
import argparse
import os
import shutil
import sys
import time

import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
KLINE_DIR = os.path.join(OUT_DIR, "kline")


def kline_files(limit=0):
    files = sorted(f for f in os.listdir(KLINE_DIR)
                   if f.endswith(".csv") and not f.startswith("_"))
    return files[:limit] if limit and limit > 0 else files


def rebuild(limit=0, keep_prev=True):
    if not os.path.isdir(KLINE_DIR):
        print(f"找不到 K 线目录：{KLINE_DIR}")
        return 1

    files = kline_files(limit)
    if not files:
        print("kline 目录里没有 csv")
        return 1

    out_path = os.path.join(OUT_DIR, "train_panel.csv")
    if limit and limit > 0:                     # 限量模式只产出测试面板，绝不覆盖生产面板
        out_path = os.path.join(OUT_DIR, "train_panel_test.csv")
    tmp_path = out_path + ".tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    print(f"K 线文件 {len(files)} 个｜输出 {out_path}")
    t0 = time.time()
    rows = 0
    cols = None
    skipped = []
    first = True
    for i, f in enumerate(files, 1):
        p = os.path.join(KLINE_DIR, f)
        try:
            df = pd.read_csv(p, dtype={"code": str})
        except Exception as e:
            skipped.append((f, f"{type(e).__name__}: {e}"))
            continue
        if df.empty:
            continue
        if cols is None:
            cols = list(df.columns)
        else:
            if set(df.columns) != set(cols):          # 列不一致就按首份列序对齐
                df = df.reindex(columns=cols)
            else:
                df = df[cols]
        df.to_csv(tmp_path, mode="a", header=first, index=False,
                  encoding="utf-8-sig")
        first = False
        rows += len(df)
        if i % 500 == 0 or i == len(files):
            el = time.time() - t0
            print(f"  [{i}/{len(files)}] 累计 {rows} 行｜已用 {el/60:.1f} 分")

    if first:
        print("没有任何有效 K 线文件，未生成面板")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return 1

    if skipped:
        print(f"跳过 {len(skipped)} 个文件，前 5 个：")
        for f, why in skipped[:5]:
            print(f"  - {f}: {why}")

    # 用一次读回做完整性校验，再替换旧面板
    head = pd.read_csv(tmp_path, nrows=5, dtype={"code": str})
    if "code" not in head.columns or "date" not in head.columns:
        print("校验失败：面板缺少 code/date 列，保留旧面板不动")
        os.remove(tmp_path)
        return 1

    if keep_prev and os.path.exists(out_path):
        prev = os.path.join(OUT_DIR, "train_panel_prev.csv")
        shutil.copyfile(out_path, prev)
        print(f"上一版面板已保留：{prev}")

    os.replace(tmp_path, out_path)
    size_mb = os.path.getsize(out_path) / 1024 / 1024
    print(f"面板已重建：{out_path}")
    print(f"  {rows} 行｜{size_mb:.1f} MB｜用时 {(time.time()-t0)/60:.1f} 分")
    try:
        print(f"  首行日期：{head['date'].min()}（完整日期范围由 build_train_sample.py 再报）")
    except Exception:
        pass
    return 0


def main():
    ap = argparse.ArgumentParser(description="用本地 K 线重建训练面板（流式、不联网）")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 只股票，0=全部")
    ap.add_argument("--no-prev", action="store_true", help="不保留上一版面板")
    args = ap.parse_args()
    return rebuild(limit=args.limit, keep_prev=not args.no_prev)


if __name__ == "__main__":
    sys.exit(main())
