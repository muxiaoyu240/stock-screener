# -*- coding: utf-8 -*-
r"""
lgb_rank_train.py —— LightGBM LambdaRank 排序模型训练

要点：
  1. 按交易日分组（每个 date 一个 ranking group），标签用 build_train_sample.py 产出的 y_rank（0~4）
  2. 按时间切训练/验证/测试，禁止随机切（随机切会把未来信息漏进训练）
  3. 特征列表直接 import build_train_sample.py 的 FEATURES，保证训练与推理同源
  4. 输出 out\model\rank_model.txt，外加 train_meta.json 记录切分日期和特征清单

用法（在 程序\ 目录下）：
    python lgb_rank_train.py                     # 默认按日期 70% / 15% / 15% 切
    python lgb_rank_train.py --train-ratio 0.7 --valid-ratio 0.15
    python lgb_rank_train.py --max-rows 600000   # 先用小样本验证流程（内存允许时再用全量）
    python lgb_rank_train.py --num-boost-round 1500 --learning-rate 0.04

内存提示：
    509 万行 × 20 个 float32 特征 ≈ 410 MB，排序和建 Dataset 期间峰值约 600~800 MB。
    8 G 内存机器建议先关掉豆包/浏览器再跑全量；只是验证流程用 --max-rows 60 万即可。
"""
import os
import json
import time
import shutil
import tempfile
import argparse
import importlib.util
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import lightgbm as lgb

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
MODEL_DIR = os.path.join(OUT_DIR, "model")
SAMPLE = os.path.join(OUT_DIR, "train_sample.csv")
MODEL_PATH = os.path.join(MODEL_DIR, "rank_model.txt")
META_PATH = os.path.join(MODEL_DIR, "train_meta.json")


def cs_normalize(X, dcode):
    """每日截面分位归一化：同一天内把每个特征转成 0~1 的分位值

    排序模型真正要比的是"同一天里谁更强"，原始绝对值（换手率、成交额、波动）
    在不同市场阶段分布差异很大，不做这一步模型学到的多是无意义的绝对水平。
    原地改写，不额外占内存。
    """
    n = len(dcode)
    if n == 0:
        return X
    starts = np.flatnonzero(np.r_[True, dcode[1:] != dcode[:-1]])
    ends = np.r_[starts[1:], n]
    for s, e in zip(starts, ends):
        m = e - s
        if m < 5:
            continue
        block = X[s:e]
        for j in range(block.shape[1]):
            col = block[:, j]
            order = np.argsort(col, kind="stable")
            rk = np.empty(m, dtype="float32")
            rk[order] = (np.arange(m, dtype="float32") + 0.5) / m
            block[:, j] = rk
    return X


def tmp_model_path():
    """LightGBM 的 C++ 层写不了中文路径，先落到纯英文的临时目录再搬回去"""
    return os.path.join(tempfile.gettempdir(), f"lgb_rank_{os.getpid()}.txt")


def load_features():
    """从 build_train_sample.py 里取特征清单，避免两处各写一份"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_train_sample.py")
    spec = importlib.util.spec_from_file_location("bts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(mod.FEATURES)


def scan_dates(path):
    """一遍只读 date 列：统计总行数、交易日清单"""
    dates = set()
    n = 0
    for ch in pd.read_csv(path, usecols=["date"], dtype={"date": str}, chunksize=500000):
        n += len(ch)
        dates.update(ch["date"].to_numpy())
    ds = sorted(dates)
    if n == 0 or not ds:
        raise RuntimeError("train_sample.csv 是空的")
    return n, ds


def load_arrays(path, feats, drop_feats, date_map, max_rows, seed=7):
    """分块读进预分配的 numpy 数组，避免 pandas 全量驻留"""
    n, _ = CNT
    cols = ["date"] + feats
    if "y_ret" not in drop_feats:
        cols.append("y_ret")
    X = np.empty((n, len(feats)), dtype="float32")
    y = np.empty(n, dtype="int8")
    y_ret = np.empty(n, dtype="float32")
    dcode = np.empty(n, dtype="int32")

    r = 0
    t0 = time.time()
    for ch in pd.read_csv(path, usecols=cols + ["y_rank"], chunksize=300000,
                          dtype={**{c: "float32" for c in feats}, "y_ret": "float32",
                                 "y_rank": "int8", "date": "str"}):
        m = len(ch)
        if r + m > n:
            m = n - r
            ch = ch.iloc[:m]
        X[r:r + m] = ch[feats].to_numpy(dtype="float32")
        y[r:r + m] = ch["y_rank"].to_numpy(dtype="int8")
        y_ret[r:r + m] = ch["y_ret"].to_numpy(dtype="float32")
        dcode[r:r + m] = ch["date"].map(date_map).to_numpy(dtype="int32")
        r += m
        if r % 1000000 < m:
            print(f"  已读入 {r} 行｜{time.time()-t0:.0f}s", flush=True)
    X, y, y_ret, dcode = X[:r], y[:r], y_ret[:r], dcode[:r]

    print(f"  按日期排序…（{r} 行）")
    order = np.argsort(dcode, kind="stable")
    X = X[order]
    y = y[order]
    y_ret = y_ret[order]
    dcode = dcode[order]

    if max_rows and r > max_rows:
        rng = np.random.default_rng(seed)
        idx = np.sort(rng.choice(r, size=max_rows, replace=False))
        X, y, y_ret, dcode = X[idx], y[idx], y_ret[idx], dcode[idx]
        order2 = np.argsort(dcode, kind="stable")
        X, y, y_ret, dcode = X[order2], y[order2], y_ret[order2], dcode[order2]
        print(f"  抽样到 {len(y)} 行")

    if CS_NORM:
        print("  每日截面分位归一化…")
        t0 = time.time()
        cs_normalize(X, dcode)
        print(f"  完成｜{time.time()-t0:.0f}s")
    return X, y, y_ret, dcode


def split_by_date(ds, train_ratio, valid_ratio, test_start, valid_start):
    """按日期切，返回 (训练末日期, 验证末日期)"""
    n = len(ds)
    if valid_start and test_start:
        return valid_start, test_start
    i_tr = max(1, int(n * train_ratio))
    i_va = max(i_tr + 1, int(n * (train_ratio + valid_ratio)))
    return ds[i_tr - 1], ds[i_va - 1]


def groups_of(dcode_slice, n_dates):
    cnt = np.bincount(dcode_slice, minlength=n_dates)
    return cnt[cnt > 0]


def ndcg_at(pred, label, groups, k):
    """自己算 NDCG@k（不依赖 sklearn），按 group 逐日计算后取平均"""
    pos = 0
    vals = []
    for g in groups:
        p = pred[pos:pos + g]
        l = label[pos:pos + g]
        pos += g
        order = np.argsort(-p, kind="stable")[:k]
        gains = (2.0 ** l[order] - 1)
        disc = 1.0 / np.log2(np.arange(2, len(order) + 2))
        dcg = float((gains * disc).sum())
        ideal = np.sort(l)[::-1][:k]
        ig = (2.0 ** ideal - 1)
        idcg = float((ig * (1.0 / np.log2(np.arange(2, len(ideal) + 2)))).sum())
        vals.append(dcg / idcg if idcg > 0 else 0.0)
    return float(np.mean(vals)) if vals else float("nan")


def topk_report(pred, y_ret, dcode, n_dates, k=10):
    """每日取分数最高的 k 只，看实际未来收益（最贴近选股业务的口径）"""
    df = pd.DataFrame({"s": pred, "r": y_ret, "d": dcode})
    out = []
    for d, g in df.groupby("d", sort=False):
        if len(g) < k + 1:
            continue
        top = g.nlargest(k, "s")
        # 当日全市场退化的「随机」基准：均值
        out.append((top["r"].mean(), g["r"].mean(), float((top["r"] > 0).mean())))
    if not out:
        return None
    a = np.asarray(out)
    return {"top_ret": float(a[:, 0].mean()), "all_ret": float(a[:, 1].mean()),
            "pos_rate": float(a[:, 2].mean()), "days": int(len(a))}


def main():
    global CNT, CS_NORM
    ap = argparse.ArgumentParser(description="LightGBM LambdaRank 训练（按日期分组、按时间切分）")
    ap.add_argument("--sample", default=SAMPLE)
    ap.add_argument("--out", default=MODEL_PATH)
    ap.add_argument("--max-rows", type=int, default=0)
    ap.add_argument("--train-ratio", type=float, default=0.70)
    ap.add_argument("--valid-ratio", type=float, default=0.15)
    ap.add_argument("--valid-start", default="", help="验证集起始日期 YYYY-MM-DD（覆盖比例切分）")
    ap.add_argument("--test-start", default="", help="测试集起始日期 YYYY-MM-DD")
    ap.add_argument("--num-boost-round", type=int, default=2000)
    ap.add_argument("--learning-rate", type=float, default=0.03)
    ap.add_argument("--num-leaves", type=int, default=31)
    ap.add_argument("--min-data-in-leaf", type=int, default=500)
    ap.add_argument("--no-cs", action="store_true", help="关闭每日截面分位归一化（默认开启）")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--drop-feat", default="", help="逗号分隔，训练时剔除的特征（做消融用）")
    args = ap.parse_args()

    if not os.path.exists(args.sample):
        print(f"找不到样本文件：{args.sample}\n请先跑 build_train_sample.py")
        return 1
    os.makedirs(os.path.dirname(args.out) or MODEL_DIR, exist_ok=True)

    feats = load_features()
    CS_NORM = not args.no_cs
    drop = [s.strip() for s in args.drop_feat.split(",") if s.strip()]
    use_feats = [f for f in feats if f not in drop]
    print(f"特征 {len(use_feats)} 个" + (f"（剔除 {drop}）" if drop else ""))

    print("\n[1/5] 扫描交易日")
    n, ds = scan_dates(args.sample)
    CNT = (n, ds)
    date_map = {d: i for i, d in enumerate(ds)}
    print(f"  {n} 行｜{len(ds)} 个交易日｜{ds[0]} ~ {ds[-1]}")

    va_end_date, te_end_date = (args.valid_start, args.test_start) if (
        args.valid_start and args.test_start) else split_by_date(
        ds, args.train_ratio, args.valid_ratio, args.test_start, args.valid_start)
    print(f"  切分：训练 ≤ {va_end_date}｜验证 {va_end_date} < d ≤ {te_end_date}｜测试 > {te_end_date}")

    print("\n[2/5] 读入特征矩阵")
    X, y, y_ret, dcode = load_arrays(args.sample, use_feats, drop, date_map, args.max_rows)
    n_dates = len(ds)

    di_tr = date_map[va_end_date]
    di_va = date_map[te_end_date]
    tr = dcode <= di_tr
    va = (dcode > di_tr) & (dcode <= di_va)
    te = dcode > di_va
    if not tr.any() or not va.any() or not te.any():
        print("切分后有空集，请检查日期参数")
        return 2
    print(f"  训练 {tr.sum()} 行｜验证 {va.sum()} 行｜测试 {te.sum()} 行")

    Xtr, ytr, dtr = X[tr], y[tr], dcode[tr]
    Xva, yva, dva = X[va], y[va], dcode[va]
    Xte, yte, dte = X[te], y[te], dcode[te]
    rte = y_ret[te]

    print("\n[3/5] 构建 LightGBM Dataset（按日期分组）")
    gtr = groups_of(dtr, n_dates)
    gva = groups_of(dva, n_dates)
    gte = groups_of(dte, n_dates)
    ds_tr = lgb.Dataset(Xtr, label=ytr, group=gtr, feature_name=use_feats, free_raw_data=True)
    ds_va = lgb.Dataset(Xva, label=yva, group=gva, feature_name=use_feats, reference=ds_tr,
                        free_raw_data=True)
    ds_tr.construct()
    ds_va.construct()
    del Xtr, Xva
    print(f"  训练组 {len(gtr)} 个交易日｜验证组 {len(gva)} 个")

    params = {
        "objective": "lambdarank",
        "metric": "ndcg",
        "ndcg_eval_at": [5],              # 只用 @5 做早停信号，@1 噪声太大
        "label_gain": [1, 3, 7, 15, 31],
        "learning_rate": args.learning_rate,
        "num_leaves": args.num_leaves,
        "min_data_in_leaf": args.min_data_in_leaf,
        "feature_fraction": 0.75,
        "bagging_fraction": 0.85,
        "bagging_freq": 1,
        "lambda_l2": 5.0,
        "num_threads": max(1, (os.cpu_count() or 4)),
        "verbosity": -1,
        "seed": args.seed,
    }

    print("\n[4/5] 训练（验证集早停）")
    t0 = time.time()
    booster = lgb.train(
        params, ds_tr, num_boost_round=args.num_boost_round,
        valid_sets=[ds_tr, ds_va], valid_names=["train", "valid"],
        callbacks=[lgb.early_stopping(300, min_delta=0.002, first_metric_only=True, verbose=False),
                   lgb.log_evaluation(50)],
    )
    print(f"  训练完成，最佳迭代 {booster.best_iteration}｜{time.time()-t0:.0f}s")

    booster.save_model(tmp_model_path())
    shutil.move(tmp_model_path(), args.out)
    print(f"  模型已保存：{args.out}")

    print("\n[5/5] 测试集评估（用训练期的验证集选迭代，不碰测试集）")
    n_use = booster.best_iteration or booster.current_iteration()
    p_te = booster.predict(Xte, num_iteration=n_use)
    res = {
        "test_ndcg@1": ndcg_at(p_te, yte, gte, 1),
        "test_ndcg@5": ndcg_at(p_te, yte, gte, 5),
        "test_ndcg@10": ndcg_at(p_te, yte, gte, 10),
    }
    for k, v in res.items():
        print(f"  {k:<14} {v:.4f}")
    rep = topk_report(p_te, rte, dte, n_dates, k=10)
    if rep:
        print(f"  每日 Top10 平均未来收益 {rep['top_ret']:+.2f}%｜当日全市场均值 "
              f"{rep['all_ret']:+.2f}%｜超额 {rep['top_ret']-rep['all_ret']:+.2f} 个点"
              f"｜Top10 正收益占比 {rep['pos_rate']*100:.0f}%（{rep['days']} 个交易日）")

    meta = {
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sample": args.sample,
        "rows": {"train": int(tr.sum()), "valid": int(va.sum()), "test": int(te.sum())},
        "split": {"train_end": va_end_date, "valid_end": te_end_date},
        "data_range": [ds[0], ds[-1]],
        "features": use_feats,
        "cs_norm": bool(CS_NORM),
        "best_iteration": int(n_use),
        "params": params,
        "test_metrics": res,
        "topk": rep,
    }
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"  元信息已保存：{META_PATH}")

    imp = booster.feature_importance(importance_type="gain")
    order = np.argsort(-imp)[:15]
    print("\n特征重要性（gain 前 15）：")
    for i in order:
        print(f"  {use_feats[i]:<16} {imp[i]:,.0f}")
    print("\n下一步：用 lgb_predict.py 对某一天全市场打分，按 score 取前 N。")
    return 0


CNT = (0, [])
CS_NORM = True

if __name__ == "__main__":
    raise SystemExit(main())
