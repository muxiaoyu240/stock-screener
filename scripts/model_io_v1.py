# -*- coding: utf-8 -*-
r"""
model_io.py —— 模型读写的公共底座

lgb_predict.py（每日打分）与 lgb_backtest.py（分组检验）原先各自手抄了同一套底层代码：
  · 用 importlib 动态加载 build_train_sample.py，取 FEATURES / add_features
  · LightGBM 读不了中文路径，先复制到临时目录再读
  · 读 out\model\train_meta.json，取特征清单与「是否截面归一化」
  · 截面分位归一化（rank 百分位）
  
重复的直接后果：两边算法需要手工同步，改了一边忘了另一边，实盘打分与回测口径就会悄悄分叉。
这里收成一份，两边只 import，不再各写一遍。

全部函数只读、不写模型文件；写盘的仍是各脚本自己。
"""
import os
import json
import shutil
import tempfile
import importlib.util

import numpy as np
import pandas as pd
import lightgbm as lgb

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
MODEL_DIR = os.path.join(OUT_DIR, "model")
MODEL_PATH = os.path.join(MODEL_DIR, "rank_model.txt")
META_PATH = os.path.join(MODEL_DIR, "train_meta.json")

MIN_GROUP = 5          # 截面归一化时，少于 5 只的日期组跳过（回测口径）


def load_bts():
    """动态加载同目录的 build_train_sample.py，返回模块（取 FEATURES / add_features）"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_train_sample.py")
    spec = importlib.util.spec_from_file_location("bts", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_booster(path=MODEL_PATH):
    """LightGBM 读不了中文路径：复制到系统临时目录再读，读完删。
    用 NamedTemporaryFile 而非 {pid}.txt，避免同进程多次调用撞名。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"模型不存在：{path}，请先跑 lgb_rank_train.py")
    tmp = tempfile.NamedTemporaryFile(suffix=".txt", prefix="rank_model_", delete=False)
    tmp.close()
    try:
        shutil.copyfile(path, tmp.name)
        return lgb.Booster(model_file=tmp.name)
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


def meta_path_for(model_path):
    """给模型找配套的 train_meta：rank_model<suffix>.txt ↔ train_meta<suffix>.json
    例：rank_model.txt → train_meta.json；rank_model_v20feat.txt → train_meta_v20feat.json。
    找不到返回 None（由调用方决定报错还是回退）。"""
    d = os.path.dirname(os.path.abspath(model_path))
    stem = os.path.basename(model_path)
    if not (stem.startswith("rank_model") and stem.endswith(".txt")):
        return None
    suffix = stem[len("rank_model"):-len(".txt")]
    cand = os.path.join(d, f"train_meta{suffix}.json")
    return cand if os.path.exists(cand) else None


def load_meta(default_feats, meta_path=None):
    """返回 (特征清单, 是否截面归一化, 原始 meta)。
    meta 里 features 为空/缺失时回退到 default_feats（用 or，不用 dict.get 的默认值）。
    meta_path 不给时用生产 meta（train_meta.json）。"""
    meta_path = meta_path or META_PATH
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        return (meta.get("features") or list(default_feats),
                bool(meta.get("cs_norm", True)),
                meta)
    return list(default_feats), True, {}


def _rank_col(values, groups, skip_small):
    """单列按组做百分位排名：值 = (组内序号 + 0.5) / 组内有效样本数，无效值保持 NaN"""
    n = len(values)
    r = np.full(n, np.nan)
    for g in groups:
        sub = values[g]
        m = len(sub)
        if skip_small and m < MIN_GROUP:
            continue
        ok = np.isfinite(sub)
        k = int(ok.sum())
        if k <= 1:
            continue
        order = np.argsort(sub[ok], kind="stable")
        rk = (np.arange(k, dtype="float64") + 0.5) / k
        pos = np.flatnonzero(ok)
        r[g[pos[order]]] = rk
    return r


def cs_rank_df(df, feats, by=None):
    """截面分位归一化（DataFrame 版）。
    by=None：整表当一天的截面（打分用）；
    by="date"：按日期分组，组内独立排名（回测用），少于 MIN_GROUP 只的组跳过。"""
    out = df.copy()
    n = len(out)
    if by is None:
        groups = [np.arange(n)]
        skip_small = False
    else:
        dcode = pd.factorize(out[by], sort=True)[0]
        if n == 0:
            return out
        starts = np.flatnonzero(np.r_[True, dcode[1:] != dcode[:-1]])
        ends = np.r_[starts[1:], n]
        groups = [np.arange(s, e) for s, e in zip(starts, ends)]
        skip_small = True
    for k in feats:
        out[k] = _rank_col(out[k].to_numpy(dtype="float64"), groups, skip_small)
    return out


def cs_rank_matrix(X, dcode):
    """截面分位归一化（矩阵版，回测用）：X 按 dcode 分组逐列排名，返回 float32"""
    X = np.asarray(X, dtype="float64")
    n = X.shape[0]
    if n == 0:
        return X.astype("float32")
    starts = np.flatnonzero(np.r_[True, dcode[1:] != dcode[:-1]])
    ends = np.r_[starts[1:], n]
    groups = [np.arange(s, e) for s, e in zip(starts, ends)]
    Y = np.empty_like(X)
    for j in range(X.shape[1]):
        Y[:, j] = _rank_col(X[:, j], groups, True)
    return Y.astype("float32")


def guess_date(kline_dir):
    """从 kline 里任取一只，取它的最后日期作为默认交易日"""
    for name in ("sh600000.csv", "sz000001.csv"):
        p = os.path.join(kline_dir, name)
        if os.path.exists(p):
            df = pd.read_csv(p, usecols=["date"])
            return str(df["date"].iloc[-1])
    files = [f for f in os.listdir(kline_dir) if f.endswith(".csv") and not f.startswith("_")]
    if not files:
        raise RuntimeError("out\\kline 是空的，请先跑 download_all_5y.py")
    df = pd.read_csv(os.path.join(kline_dir, files[0]), usecols=["date"])
    return str(df["date"].iloc[-1])
