# -*- coding: utf-8 -*-
r"""
build_train_sample.py（v2 流式版）—— 从 train_panel.csv 构造 AI 训练样本

与 v1（历史版本\build_train_sample_v1.py）的区别只在"怎么用内存"：

  v1：640 MB 面板一次读进内存 → groupby.apply 生成整份副本 → concat 再复制一份
        实测峰值 3~4 GB，8 G 内存机器必然卡死（靠页面文件硬扛，看着像"没反应"）

  v2：面板本来就是按 code 升序，改成逐只股票流式处理
        pass1  逐只算特征 + 标签 → 分批写中间文件（内存恒定）
        pass2  逐块读回 → 按交易日算截面分位 y_rank → 过滤 → 写最终文件
        峰值内存 < 600 MB；支持 --parts 分成多批跑

特征、标签、y_rank 的排序池口径与 v1 完全一致（先排名、后过滤）。

用法（在 程序\ 目录下）：
    python build_train_sample.py                         # 全量，一遍到底
    python build_train_sample.py --parts 4 --part 1      # 分 4 批跑第 1 批
    python build_train_sample.py --parts 4 --merge       # 4 批跑完后合并
    python build_train_sample.py --sample-per-date 800    # 每个交易日近似抽 800 只（调参用）
    python build_train_sample.py --keep-stage             # 保留中间文件（默认跑完删除）

输出：
    out\train_sample.csv                 全量模式结果
    out\train_sample_part<i>of<N>.csv    分批模式的分片
    out\_stage1_part<i>of<N>.csv         中间文件，默认结束删除
"""
import os
import sys
import time
import zlib
import argparse
import warnings
from array import array

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")

# 特征清单（训练脚本 import 这个列表，保证训练/推理特征一致）
FEATURES = [
    "close_vs_ma20", "close_vs_ma60", "ma5_vs_ma20", "ma20_slope",
    "ret_1", "ret_5", "ret_10", "ret_20",
    "volatility_20", "amplitude", "vol_ratio", "vol_ratio_5",
    "amount_log", "turnover", "turnover_ratio",
    "drawdown_20", "drawdown_60", "smooth", "upvol_days", "bias5",
    # v2 新增：资金流代理 + 量价配合 + 换手异常 + 位置感（全部只用价量，无外部依赖）
    "clv_ma5", "clv_ma20", "clv_amt_20", "turnover_z60",
    "dist_high60", "pv_corr20", "upper_shadow_20", "gap_ma5",
]
LABELS = ["y_ret", "y_dd", "y_rank", "y_ok"]
NEED = ["code", "date", "open", "high", "low", "close", "volume", "amount", "turnover"]
DT = {"open": "float32", "high": "float32", "low": "float32", "close": "float32",
      "volume": "float64", "amount": "float64", "turnover": "float32", "code": "str"}

NUM_STAGE = FEATURES + ["y_ret", "y_dd", "gap_next"]
STAGE_COLS = ["code", "date", "amount", "close"] + NUM_STAGE   # amount/close 供过滤用
IC_FEATURES = ("ret_20", "vol_ratio", "close_vs_ma20", "drawdown_20", "smooth", "turnover")


# ==================== 单只股票 ====================
def add_features(g):
    """全部用历史数据，不引入未来信息"""
    close, high, low = g["close"], g["high"], g["low"]
    vol = g["volume"].replace(0, np.nan)
    prev_close = close.shift(1)

    ma5, ma20, ma60 = close.rolling(5).mean(), close.rolling(20).mean(), close.rolling(60).mean()

    g["close_vs_ma20"] = (close / ma20 - 1) * 100
    g["close_vs_ma60"] = (close / ma60 - 1) * 100
    g["ma5_vs_ma20"] = (ma5 / ma20 - 1) * 100
    g["ma20_slope"] = (ma20 / ma20.shift(5) - 1) * 100
    g["bias5"] = (close / ma5 - 1) * 100

    g["ret_1"] = (close / prev_close - 1) * 100
    g["ret_5"] = (close / close.shift(5) - 1) * 100
    g["ret_10"] = (close / close.shift(10) - 1) * 100
    g["ret_20"] = (close / close.shift(20) - 1) * 100

    g["volatility_20"] = g["ret_1"].rolling(20).std()
    g["amplitude"] = ((high - low) / prev_close) * 100

    v20, v5 = vol.rolling(20).mean(), vol.rolling(5).mean()
    g["vol_ratio"] = vol / v20
    g["vol_ratio_5"] = vol / v5
    g["amount_log"] = np.log1p(g["amount"])

    tr = g["turnover"]
    g["turnover_ratio"] = tr / tr.rolling(20).mean()

    g["drawdown_20"] = (close / close.rolling(20).max() - 1) * 100
    g["drawdown_60"] = (close / close.rolling(60).max() - 1) * 100

    with np.errstate(divide="ignore", invalid="ignore"):
        g["smooth"] = g["ret_20"].abs() / g["volatility_20"].replace(0, np.nan)

    # 连续放量天数：向量化（v1 是 600 万次 Python 循环，很慢）
    up = (vol > vol.shift(1)).to_numpy()
    c = np.arange(len(up))
    idx = np.where(up, 0, c)                 # 最近一次"没放量"的位置
    g["upvol_days"] = (c - np.maximum.accumulate(idx)).astype("float32")

    # ---- v2 新增特征 ----
    # CLV（收盘位置）：(收-低)-(高-收) / 振幅，刻画当天多空谁在主导，是经典的"资金流代理"
    hl = (high - low).replace(0, np.nan)
    clv = ((close - low) - (high - close)) / hl
    g["clv_ma5"] = clv.rolling(5).mean()
    g["clv_ma20"] = clv.rolling(20).mean()

    # 成交额加权的 CLV：大成交日的方向更重要，比单纯均值更接近"主力净流入"
    amt = g["amount"]
    g["clv_amt_20"] = (clv * amt).rolling(20).sum() / amt.rolling(20).sum()

    # 换手异常度（60 日 z 分数）：相对自己近三个月的常态，今天算冷还是热
    tr_std = tr.rolling(60).std()
    g["turnover_z60"] = (tr - tr.rolling(60).mean()) / tr_std.replace(0, np.nan)

    # 距 60 日最高的位置（≤0，越接近 0 越强）
    g["dist_high60"] = (close / close.rolling(60).max() - 1) * 100

    # 量价配合度：近 20 日"涨跌"与"量比"的相关系数，正=放量上涨，负=放量下跌
    g["pv_corr20"] = g["ret_1"].rolling(20).corr(g["vol_ratio"])

    # 上影线占比（20 日均）：抛压强度
    upper = (high - np.maximum(close, g["open"])) / hl
    g["upper_shadow_20"] = upper.rolling(20).mean()

    # 跳空情绪（5 日均）
    gap = (g["open"] / prev_close - 1) * 100
    g["gap_ma5"] = gap.rolling(5).mean()
    return g


def add_labels(g, horizon):
    """T+1 开盘买入，持有 H 个交易日，到 T+H 收盘卖出"""
    g = g.sort_values("date").reset_index(drop=True)
    n = len(g)
    nxt_open = g["open"].shift(-1)
    buy = nxt_open.to_numpy(dtype="float64")

    exit_close = g["close"].shift(-horizon)
    y_ret = ((exit_close / nxt_open - 1) * 100).to_numpy(dtype="float64")

    low_arr = g["low"].to_numpy(dtype="float64")
    fwd_min = np.full(n, np.nan)
    for k in range(1, horizon + 1):
        if k >= n:
            break
        shifted = np.full(n, np.nan)
        shifted[: n - k] = low_arr[k:]
        fwd_min = np.fmin(fwd_min, shifted)
    y_dd = (fwd_min / buy - 1) * 100

    gap = (buy / g["close"].to_numpy(dtype="float64") - 1) * 100

    # 开盘价缺失/为 0（停牌或数据异常）会产生 inf，统一转成 NaN，交给后续 dropna 剔除
    for arr in (y_ret, y_dd, gap):
        arr[~np.isfinite(arr)] = np.nan

    g["y_ret"] = y_ret
    g["y_dd"] = y_dd
    g["gap_next"] = gap
    g["date"] = g["date"].dt.strftime("%Y-%m-%d")
    return g


# ==================== 流式读取 ====================
def iter_stocks(panel, chunk_rows, parts, part):
    """面板按 code 升序，跨 chunk 只需缓存最后一只股票"""
    buf, last_code = None, None
    for ch in pd.read_csv(panel, usecols=NEED, dtype=DT, chunksize=chunk_rows):
        ch["date"] = pd.to_datetime(ch["date"], errors="coerce")
        ch = ch.dropna(subset=["date", "close"])
        if ch.empty:
            continue
        for code, g in ch.groupby("code", sort=False):
            # 价格为 0 的行（停牌/异常）先置空，避免后续除法出 inf
            for c in ("open", "high", "low", "close"):
                g.loc[g[c] <= 0, c] = np.nan
            g = g.dropna(subset=["close"])
            if g.empty:
                continue
            if code != last_code:
                if buf is not None:
                    yield last_code, buf
                    buf = None
                last_code = code
            if parts > 1 and (zlib.crc32(str(code).encode("utf-8")) % parts) != (part - 1):
                buf = None                    # 不在本批，丢掉
                continue
            buf = g if buf is None else pd.concat([buf, g], ignore_index=True)
    if buf is not None:
        yield last_code, buf


def pass1(panel, stage, horizon, chunk_rows, parts, part):
    """算特征 + 标签，分批落中间文件；同时收集每日 y_ret 供第二遍排名"""
    yret_by_day = {}
    rows_buf, n_rows, n_stock, t0 = [], 0, 0, time.time()
    first_write = True

    def flush():
        nonlocal rows_buf, first_write
        if not rows_buf:
            return
        df = pd.concat(rows_buf, ignore_index=True)
        df.to_csv(stage, index=False, mode="w" if first_write else "a",
                  header=first_write, encoding="utf-8", float_format="%.3f")
        first_write = False
        rows_buf = []

    for code, g in iter_stocks(panel, chunk_rows, parts, part):
        g = add_features(g.copy())
        g = add_labels(g, horizon)
        part_df = g[STAGE_COLS].copy()
        part_df[FEATURES + ["y_ret", "y_dd", "gap_next"]] = \
            part_df[FEATURES + ["y_ret", "y_dd", "gap_next"]].astype("float32")
        rows_buf.append(part_df)
        n_rows += len(part_df)
        n_stock += 1

        d = part_df["date"].to_numpy()
        v = part_df["y_ret"].to_numpy()
        valid = np.isfinite(v)
        for di, vi in zip(d[valid], v[valid]):
            yret_by_day.setdefault(di, array("d")).append(float(vi))

        if n_rows >= 300000:
            flush()
        if n_stock % 500 == 0:
            print(f"  已处理 {n_stock} 只｜{n_rows} 行｜{time.time()-t0:.0f}s", flush=True)

    flush()
    print(f"  pass1 完成：{n_stock} 只｜{n_rows} 行｜{time.time()-t0:.0f}s")
    return yret_by_day


def pass2(stage, out_path, yret_by_day, sample_per_date,
          min_amount, min_price, exclude_limitup):
    """按交易日算截面分位 y_rank → 过滤 → 写最终文件；顺带算体检统计"""
    day_sorted = {k: np.sort(np.asarray(v, dtype="float64")) for k, v in yret_by_day.items()}

    st = {"n": 0, "pos": 0, "ret_sum": 0.0, "dd_sum": 0.0,
          "rank_cnt": np.zeros(5, dtype="int64"),
          "days": set(), "agg": {f: np.zeros(6, dtype="float64") for f in IC_FEATURES}}
    rng = np.random.default_rng(7)
    first_write = True
    t0 = time.time()

    reader = pd.read_csv(stage, dtype={"code": str, "date": str}, chunksize=300000)
    for chunk in reader:
        pieces = []
        for ds, g in chunk.groupby("date", sort=False):
            arr = day_sorted.get(ds)
            if arr is None or arr.size == 0:
                continue
            v = g["y_ret"].to_numpy(dtype="float64")
            left = np.searchsorted(arr, v, side="left")
            right = np.searchsorted(arr, v, side="right")
            pct = ((left + right + 1) / 2.0) / arr.size      # 等价 pandas rank(pct=True)
            g["y_rank"] = np.clip(pct * 5, 0, 4).astype("int8")
            g["y_ok"] = ((g["y_ret"] > 0) & (g["y_dd"] > -8)).astype("int8")

            if sample_per_date and sample_per_date > 0:
                p = min(1.0, sample_per_date / max(1, len(g)))
                if p < 1.0:
                    g = g[rng.random(len(g)) < p]
            g = g.dropna(subset=FEATURES + ["y_ret"])
            g = g[np.isfinite(g["y_ret"].to_numpy(dtype="float64"))]
            if g.empty:
                continue

            # 可交易性过滤（与 v1 一致，排名已在上一步完成）
            g = g[g["y_ret"].notna()]
            g = g[g["amount"] >= min_amount * 1e8]
            g = g[g["close"] >= min_price]
            if exclude_limitup:
                g = g[g["gap_next"] < 9.5]
            if g.empty:
                continue

            st["n"] += len(g)
            st["pos"] += int((g["y_ret"] > 0).sum())
            st["ret_sum"] += float(g["y_ret"].sum())
            st["dd_sum"] += float(g["y_dd"].sum())
            st["days"].add(ds)
            for k in range(5):
                st["rank_cnt"][k] += int((g["y_rank"] == k).sum())
            y = g["y_ret"].to_numpy(dtype="float64")
            for f in IC_FEATURES:
                x = g[f].to_numpy(dtype="float64")
                ok = np.isfinite(x) & np.isfinite(y)
                a = st["agg"][f]
                a[0] += ok.sum()
                a[1] += x[ok].sum()
                a[2] += y[ok].sum()
                a[3] += (x[ok] * y[ok]).sum()
                a[4] += (x[ok] ** 2).sum()
                a[5] += (y[ok] ** 2).sum()
            pieces.append(g)

        if not pieces:
            continue
        res = pd.concat(pieces, ignore_index=True)
        cols = ["code", "date"] + FEATURES + LABELS
        res[cols].to_csv(out_path, index=False, mode="w" if first_write else "a",
                         header=first_write, encoding="utf-8", float_format="%.3f")
        first_write = False

    print(f"  pass2 完成：{st['n']} 行｜{time.time()-t0:.0f}s")
    return st


def report(out_path, st, horizon, parts, part):
    n = max(1, st["n"])
    print("\n" + "=" * 66)
    print(f"输出：{out_path}")
    print(f"  {st['n']} 行｜{len(st['days'])} 个交易日"
          f"｜平均每个交易日 {st['n']/max(1,len(st['days'])):.0f} 行")
    if os.path.exists(out_path):
        print(f"  文件大小 {os.path.getsize(out_path)/1024/1024:.1f} MB")
    print(f"  正收益样本占比 {st['pos']/n*100:.1f}%｜平均未来 {horizon} 日收益 "
          f"{st['ret_sum']/n:.2f}%｜平均持有期最大回撤 {st['dd_sum']/n:.2f}%")
    print("  y_rank 分布：" + ", ".join(
        f"{i}:{st['rank_cnt'][i]/n*100:.0f}%" for i in range(5)))

    print("\n特征与未来收益的全样本相关系数（|r|>0.03 算有一定信息量）：")
    rows = []
    for f, a in st["agg"].items():
        k = a[0]
        if k < 1000:
            continue
        mx, my = a[1] / k, a[2] / k
        cov = a[3] / k - mx * my
        vx = a[4] / k - mx * mx
        vy = a[5] / k - my * my
        r = cov / np.sqrt(vx * vy) if vx > 0 and vy > 0 else float("nan")
        rows.append((f, r))
    for f, v in sorted(rows, key=lambda kv: -abs(kv[1] if kv[1] == kv[1] else 0)):
        print(f"  {f:<16} r {v:+.3f}")
    print("=" * 66)
    print("提示：训练时按 date 分组（LambdaRank 的 group），按时间切训练/验证，别随机切。")
    if parts > 1:
        print(f"本批 {part}/{parts}；全部批次跑完执行 --parts {parts} --merge")


def merge(parts):
    files = [os.path.join(OUT_DIR, f"train_sample_part{i}of{parts}.csv")
             for i in range(1, parts + 1)]
    miss = [f for f in files if not os.path.exists(f)]
    if miss:
        print("缺少分批文件：")
        for m in miss:
            print("  " + os.path.basename(m))
        return 1
    out = os.path.join(OUT_DIR, "train_sample.csv")
    first = True
    for f in files:
        for ch in pd.read_csv(f, dtype={"code": str}, chunksize=300000):
            ch.to_csv(out, index=False, mode="w" if first else "a",
                      header=first, encoding="utf-8", float_format="%.3f")
            first = False
        print("  合并 " + os.path.basename(f))
    print(f"合并完成：{out}（{os.path.getsize(out)/1024/1024:.1f} MB）")
    return 0


def main():
    ap = argparse.ArgumentParser(description="构造 AI 训练样本（流式低内存版）")
    ap.add_argument("--panel", default=os.path.join(OUT_DIR, "train_panel.csv"))
    ap.add_argument("--out", default="")
    ap.add_argument("--horizon", type=int, default=10)
    ap.add_argument("--min-amount", type=float, default=0.2)
    ap.add_argument("--min-price", type=float, default=2.0)
    ap.add_argument("--keep-limitup", action="store_true")
    ap.add_argument("--sample-per-date", type=int, default=0)
    ap.add_argument("--chunk-rows", type=int, default=200000)
    ap.add_argument("--parts", type=int, default=1)
    ap.add_argument("--part", type=int, default=1)
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--keep-stage", action="store_true")
    args = ap.parse_args()

    if args.merge:
        return merge(args.parts)
    if args.parts < 1 or not (1 <= args.part <= args.parts):
        print("--part 必须在 1..--parts 范围内")
        return 2
    if not os.path.exists(args.panel):
        print(f"找不到面板：{args.panel}\n请先运行 download_all_5y.py")
        return 1

    tag = f"part{args.part}of{args.parts}" if args.parts > 1 else "all"
    stage = os.path.join(OUT_DIR, f"_stage1_{tag}.csv")
    out_path = args.out or os.path.join(
        OUT_DIR, f"train_sample_{tag}.csv" if args.parts > 1 else "train_sample.csv")

    print("面板：" + args.panel)
    print("模式：" + (f"分批 {args.part}/{args.parts}" if args.parts > 1 else "全量")
          + f"｜持有 {args.horizon} 日｜抽样 {args.sample_per_date or '不抽'}")

    print("\npass1：逐只算特征 + 标签（流式，内存恒定）")
    yret_by_day = pass1(args.panel, stage, args.horizon, args.chunk_rows,
                        args.parts, args.part)

    print("\npass2：按交易日算截面分位 + 过滤 + 落盘")
    st = pass2(stage, out_path, yret_by_day, args.sample_per_date,
               args.min_amount, args.min_price, not args.keep_limitup)

    report(out_path, st, args.horizon, args.parts, args.part)

    if not args.keep_stage:
        try:
            os.remove(stage)
            print(f"已删除中间文件 {os.path.basename(stage)}（要保留加 --keep-stage）")
        except OSError as e:
            print(f"删除中间文件失败：{e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
