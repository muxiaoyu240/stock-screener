# -*- coding: utf-8 -*-
r"""
lgb_predict.py —— 用训练好的 rank_model.txt 给某一天全市场打分，输出可下单的候选清单

流程：
    1. 读 out\kline\{code}.csv（5 年日线，download_all_5y.py 生成）
    2. 取每只股票截至目标交易日的窗口，算与训练完全一致的 20 个特征
    3. 若训练时启用了「每日截面分位归一化」，这里同样按当日全市场做分位
    4. 模型打分 → out\pred_<日期>.csv，控制台打印前 N

用法（在 程序\ 目录下）：
    python lgb_predict.py                          # 默认用 kline 里最新的交易日
    python lgb_predict.py --date 2026-11-13        # 指定交易日
    python lgb_predict.py --date 2026-11-13 --top 20
    python lgb_predict.py --pool local            # 只用 out\data_<日期>.csv 里的股票池

注意：模型里的特征清单取自 out\model\train_meta.json，保证推理与训练同源；
      找不到 meta 时回退到 build_train_sample.py 的 FEATURES。
"""
import os
import time
import argparse
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

from model_io_v1 import (load_bts, load_booster, load_meta, cs_rank_df, guess_date,
                         meta_path_for, MODEL_PATH, META_PATH)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
KLINE_DIR = os.path.join(OUT_DIR, "kline")

MIN_ROWS = 130          # 至少要有 60 日均线 + 余量
COLS = ["code", "date", "open", "high", "low", "close", "volume", "amount", "turnover"]


def build_cross_section(target_date, feats, pool_codes=None):
    """逐只读 kline，算截至目标日的特征"""
    bts = BTS
    files = sorted(f for f in os.listdir(KLINE_DIR)
                   if f.endswith(".csv") and not f.startswith("_"))
    rows, skipped, n = [], 0, 0
    t0 = time.time()
    for i, fname in enumerate(files, 1):
        code = fname[:-4]
        if pool_codes and code not in pool_codes:
            continue
        try:
            df = pd.read_csv(os.path.join(KLINE_DIR, fname), usecols=COLS,
                             dtype={"code": str})
        except Exception:
            skipped += 1
            continue
        df["date"] = df["date"].astype(str)
        df = df[df["date"] <= target_date]
        if len(df) < MIN_ROWS:
            skipped += 1
            continue
        df = df.sort_values("date").reset_index(drop=True)
        if df["date"].iloc[-1] != target_date:      # 当天停牌/无成交
            skipped += 1
            continue
        g = bts.add_features(df.copy())
        last = g.iloc[-1]
        rec = {"code": code, "date": target_date}
        for k in feats:
            rec[k] = float(last[k]) if pd.notna(last[k]) else np.nan
        rec["close"] = float(last["close"])
        rec["volume"] = float(last["volume"]) if pd.notna(last["volume"]) else np.nan
        prev = float(df["close"].iloc[-2]) if len(df) > 1 else np.nan
        rec["pct_chg"] = (float(last["close"]) / prev - 1.0) * 100 if prev and prev > 0 else np.nan
        rec["amount_yi"] = float(last["amount"]) / 1e8 if pd.notna(last["amount"]) else np.nan
        rec["turnover"] = float(last["turnover"]) if pd.notna(last["turnover"]) else np.nan
        rows.append(rec)
        n += 1
        if n % 1000 == 0:
            print(f"  已处理 {n} 只｜{time.time()-t0:.0f}s", flush=True)
    print(f"  截面构建完成：{len(rows)} 只可用，{skipped} 只跳过（停牌/历史不足）"
          f"｜{time.time()-t0:.0f}s")
    return pd.DataFrame(rows)


def load_float_share():
    """流通股本标定表：把新浪口径（总股本换手率）换算成 v28 口径（流通股本换手率%）"""
    p = os.path.join(OUT_DIR, "_float_share.csv")
    if not os.path.exists(p):
        return {}
    try:
        c = pd.read_csv(p, dtype={"code": str})
        return dict(zip(c["code"], c["float_share"].astype(float)))
    except Exception:
        return {}


def load_names(date_s):
    """汇总 out/data_*.csv 里的名称（并缓存到 out/_names.csv），避免单一文件缺名导致 ST 漏筛"""
    cache = os.path.join(OUT_DIR, "_names.csv")
    if os.path.exists(cache) and os.path.getmtime(cache) > time.time() - 7 * 86400:
        try:
            c = pd.read_csv(cache, dtype={"code": str})
            return dict(zip(c["code"], c["name"].astype(str)))
        except Exception:
            pass
    import glob
    mp = {}
    for p in sorted(glob.glob(os.path.join(OUT_DIR, "data_*.csv"))):
        if os.path.getsize(p) < 5000:          # 空壳文件跳过
            continue
        try:
            df = pd.read_csv(p, usecols=["code", "name"], dtype={"code": str})
        except Exception:
            continue
        df["code"] = df["code"].str.replace(".", "", regex=False).str.strip()
        df["name"] = df["name"].astype(str).str.strip()
        mp.update(dict(zip(df["code"], df["name"])))
    mp = {k: str(v).strip() for k, v in mp.items()}
    mp = {k: v for k, v in mp.items() if v and v.lower() not in ("nan", "none", "")}
    if mp:
        pd.DataFrame({"code": list(mp), "name": list(mp.values())}).to_csv(
            cache, index=False, encoding="utf-8-sig")
    return mp


def main():
    global BTS
    ap = argparse.ArgumentParser(description="用 LambdaRank 模型给某一天全市场打分")
    ap.add_argument("--date", default="", help="交易日 YYYY-MM-DD，留空取最新")
    ap.add_argument("--model", default=MODEL_PATH)
    ap.add_argument("--out", default="", help="输出 CSV，默认 out\\pred_<日期>.csv")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--pool", default="kline", choices=["kline", "local"])
    ap.add_argument("--no-st", action="store_true", help="剔除 ST/*ST/退市股")
    ap.add_argument("--min-price", type=float, default=0.0, help="最低收盘价（默认不限）")
    ap.add_argument("--min-amount", type=float, default=0.0, help="最低成交额，单位亿元")
    ap.add_argument("--write-pool", action="store_true",
                    help="额外写一份 v28 可识别的池文件 out\\data_<日期>_lgb.csv")
    args = ap.parse_args()

    BTS = load_bts()
    date_s = args.date or guess_date(KLINE_DIR)
    print(f"目标交易日：{date_s}")

    model_path = os.path.abspath(args.model)
    if not os.path.exists(model_path):
        print(f"找不到模型：{model_path}")
        return 1
    mpath = meta_path_for(model_path)
    if mpath is None and os.path.abspath(model_path) != os.path.abspath(MODEL_PATH):
        print(f"这个模型没有配套的训练元信息（应在同目录 train_meta*.json），"
              f"特征口径无法保证，已中止：{model_path}")
        return 1

    booster = load_booster(model_path)
    feats, use_cs, meta = load_meta(list(BTS.FEATURES), mpath)
    print(f"模型：{os.path.basename(model_path)}｜特征 {len(feats)} 个"
          f"｜截面归一化 {'开' if use_cs else '关'}"
          f"｜训练于 {meta.get('trained_at', '未知')}"
          f"｜元信息 {os.path.basename(mpath) if mpath else '默认'}")

    pool = None
    if args.pool == "local":
        p = os.path.join(OUT_DIR, "data_" + date_s.replace("-", "") + ".csv")
        if not os.path.exists(p):
            print(f"找不到本地池文件：{p}")
            return 1
        pool = set(pd.read_csv(p, usecols=["code"], dtype={"code": str})["code"])

    print("\n[1/3] 构建当日截面特征")
    df = build_cross_section(date_s, feats, pool)
    if df.empty:
        print("没有可用股票，检查日期是否为交易日")
        return 2

    print("\n[2/3] 打分")
    raw_feat = df[feats].copy()          # 保留归一化之前的原始指标，给池文件用
    if use_cs:
        df = cs_rank_df(df, feats)
    X = np.nan_to_num(df[feats].to_numpy(dtype="float32"), nan=0.0)
    p = booster.predict(X)
    df["score"] = p
    df["score_pct"] = (df["score"].rank(pct=True) * 100).round(1)   # 全市场百分位，便于阅读

    print("\n[3/3] 输出")
    names = load_names(date_s)
    df["name"] = df["code"].map(names).fillna("")
    n0 = len(df)
    if args.no_st:
        df = df[~df["name"].str.upper().str.contains("ST")]      # ST/*ST/退市
        df = df[df["name"] != ""]        # 名字都查不到的（多为退市/长期停牌）一并剔除，避免漏筛
    if args.min_price > 0:
        df = df[df["close"] >= args.min_price]
    if args.min_amount > 0:
        df = df[df["amount_yi"] >= args.min_amount]
    if len(df) != n0:
        print(f"  硬过滤：{n0} → {len(df)} 只（剔除 ST/低价/低成交 {n0-len(df)} 只）")

    # 换手率换算：kline 的 turnover 按总股本，v28 按流通股本，差异 4~13 倍
    fs = load_float_share()
    if fs:
        df["turnover_pct"] = (df["volume"] / df["code"].map(fs).astype(float) * 100).round(2)
    else:
        df["turnover_pct"] = df["turnover"]
        print("  提示：缺 out\\_float_share.csv，换手率仍是新浪口径（总股本），"
              "v28 里的换手率条件会对不上，先跑 工具\\build_float_share.py")

    if args.write_pool:
        rp = raw_feat.loc[df.index]
        pool = pd.DataFrame({
            "code": df["code"].to_numpy(),
            "name": df["name"].to_numpy(),
            "date": date_s,
            "close": df["close"].to_numpy(),
            "pct_chg": df["pct_chg"].to_numpy(),
            "amount_yi": df["amount_yi"].to_numpy(),
            "turnover": df["turnover_pct"].to_numpy(),
            "amplitude": rp["amplitude"].to_numpy(),
            "ret20": rp["ret_20"].to_numpy(),
            "vol_ratio": rp["vol_ratio"].to_numpy(),
            "above_ma20": (rp["close_vs_ma20"] > 0).astype(int).to_numpy(),
            "ma20_up": (rp["ma20_slope"] > 0).astype(int).to_numpy(),
            "smooth": rp["smooth"].to_numpy(),
            "dd20": rp["drawdown_20"].to_numpy(),
            "upvol": rp["upvol_days"].to_numpy(),
            "bias20": rp["close_vs_ma20"].to_numpy(),
            "matched": 1,
            "source": "lgb",
            "note": "",
            "lgb_score": df["score"].to_numpy(),
            "lgb_pct": df["score_pct"].to_numpy(),
        })
        pool = pool.sort_values("lgb_score", ascending=False)
        pool_path = os.path.join(OUT_DIR, f"data_{date_s.replace('-', '')}_lgb.csv")
        pool.to_csv(pool_path, index=False, encoding="utf-8-sig", float_format="%.3f")
        print(f"  v28 可读池文件：{pool_path}（{len(pool)} 只，按 lgb_score 降序）")
    cols = ["code", "name", "score", "score_pct", "close", "pct_chg", "amount_yi", "turnover_pct",
            "ret_20", "vol_ratio", "drawdown_20"]
    out_path = args.out or os.path.join(OUT_DIR, f"pred_{date_s.replace('-', '')}.csv")
    df.sort_values("score", ascending=False)[cols].to_csv(
        out_path, index=False, encoding="utf-8-sig", float_format="%.3f")
    print(f"  全市场打分完成：{len(df)} 只 → {out_path}")

    top = df.nlargest(args.top, "score")
    print(f"\n评分前 {args.top}：")
    print("  百分位  评分  代码       名称        收盘   涨跌%  成交亿  换手%  20日涨%  量比  回撤%")
    for r in top.itertuples(index=False):
        print("  {:>6.1f} {:>6.2f}  {:<9} {:<10} {:>6.2f} {:>6.2f} {:>6.2f} {:>6.2f} {:>7.2f} {:>5.2f} {:>6.1f}"
              .format(r.score_pct, r.score, r.code, str(r.name)[:10], r.close, r.pct_chg,
                      r.amount_yi, r.turnover_pct, r.ret_20, r.vol_ratio, r.drawdown_20))
    print("\n提示：评分只代表当日截面相对强弱，仍要人工过公告/财务/流动性风险。")
    return 0


BTS = None

if __name__ == "__main__":
    raise SystemExit(main())
