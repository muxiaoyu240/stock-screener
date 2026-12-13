# -*- coding: utf-8 -*-
r"""
lgb_backtest.py —— 排序模型的分组检验报告（真正判断"有没有用"的那一步）

只测测试集（时间上完全在训练/验证之后），做三件事：
  1. 每日按 score 分 5 组，看各组未来收益是否**单调递增**（排序模型的核心体检）
  2. 算日度 IC（score 与未来 10 日收益的 Spearman 相关）、IC 均值 / ICIR / 胜率
  3. 算多空（第5组减第1组）与 Top-k 相对全市场的超额

输出：
    out\backtest\quintile_daily.csv   每日各组平均收益
    out\backtest\quintile_curve.csv   各组累计净值
    out\backtest\report.md            报告正文（表格 + 结论）
    out\backtest\report.html          同内容网页版，带累计净值折线图

用法（在 程序\ 目录下）：
    python lgb_backtest.py
    python lgb_backtest.py --groups 5 --topk 20
    python lgb_backtest.py --from 2026-03-05          # 自定义起止
    python lgb_backtest.py --to 2026-09-30
"""
import os
import argparse
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

from model_io_v1 import (load_bts, load_booster, load_meta, cs_rank_matrix,
                         MODEL_PATH, META_PATH)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
BT_DIR = os.path.join(OUT_DIR, "backtest")
SAMPLE = os.path.join(OUT_DIR, "train_sample.csv")


def cs_normalize(X, dcode):
    """兼容旧名：截面分位归一化统一由 model_io.cs_rank_matrix 实现"""
    return cs_rank_matrix(X, dcode)


def load_test(feats, start, end, cs):
    """流式读取 train_sample.csv，只留测试区间"""
    chunks = []
    for ch in pd.read_csv(SAMPLE, dtype={"code": str, "date": str},
                          usecols=["code", "date"] + feats + ["y_ret", "y_rank"],
                          chunksize=300000):
        ch = ch[ch["date"] >= start]
        if end:
            ch = ch[ch["date"] <= end]
        if not ch.empty:
            chunks.append(ch)
    if not chunks:
        raise RuntimeError(f"{start}~{end} 区间没有样本")
    df = pd.concat(chunks, ignore_index=True)
    df = df.dropna(subset=feats + ["y_ret"])
    df = df.sort_values(["date", "code"]).reset_index(drop=True)
    print(f"  测试区间 {df['date'].min()} ~ {df['date'].max()}｜"
          f"{len(df)} 行｜{df['date'].nunique()} 个交易日")

    X = df[feats].to_numpy(dtype="float32")
    dcode = pd.factorize(df["date"], sort=True)[0].astype("int32")
    if cs:
        X = cs_normalize(X.copy(), dcode)
    X = np.nan_to_num(X, nan=0.0)
    return df, X, dcode


def build_curves(daily, groups, horizon=10):
    """近似净值曲线：把 10 日前瞻收益按 1/horizon 摊到每日再复利，
    只用于看趋势与组间相对强弱，不能当成实盘资金曲线"""
    idx = pd.Index(daily["date"].to_numpy(), name="date")
    data = {}
    for g in range(groups):
        r = daily[f"g{g+1}"].to_numpy() / (100.0 * horizon)
        data[f"g{g+1}"] = (1.0 + r).cumprod()
    r = (daily[f"g{groups}"] - daily["g1"]).to_numpy() / (100.0 * horizon)
    data["多空"] = (1.0 + r).cumprod()
    return pd.DataFrame(data, index=idx)


def svg_curve(curves, w=980, h=360):
    """手写 SVG 折线图，不依赖 matplotlib"""
    pad_l, pad_b, pad_t, pad_r = 56, 34, 20, 110
    n = len(curves)
    keys = list(curves.columns)
    lo = float(min(curves.min()))
    hi = float(max(curves.max()))
    lo, hi = min(lo, 0.9), max(hi, 1.01)
    colors = ["#8b8e94", "#c0392b", "#e67e22", "#27ae60", "#2d6cdf", "#7d3c98"]
    x = lambda i: pad_l + (w - pad_l - pad_r) * (i / max(1, n - 1))
    y = lambda v: pad_t + (h - pad_t - pad_b) * (1 - (v - lo) / (hi - lo))
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px">']
    for k in range(6):
        v = lo + (hi - lo) * k / 5
        parts.append(f'<line x1="{pad_l}" y1="{y(v):.1f}" x2="{w-pad_r}" y2="{y(v):.1f}" '
                     f'stroke="#e5e6ea"/>')
        parts.append(f'<text x="8" y="{y(v)+4:.1f}" font-size="11" fill="#777">{v:.2f}</text>')
    for j, c in enumerate(keys):
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(curves[c].to_numpy()))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{colors[j % len(colors)]}" '
                     f'stroke-width="2"/>')
    # 图例
    for j, c in enumerate(keys):
        parts.append(f'<rect x="{w-pad_r+12}" y="{pad_t+4+j*18}" width="10" height="10" '
                     f'fill="{colors[j % len(colors)]}"/>')
        parts.append(f'<text x="{w-pad_r+27}" y="{pad_t+13+j*18}" font-size="11" fill="#333">{c}</text>')
    parts.append("</svg>")
    return "".join(parts)


def main():
    ap = argparse.ArgumentParser(description="排序模型分组检验")
    ap.add_argument("--groups", type=int, default=5)
    ap.add_argument("--topk", type=int, default=20)
    ap.add_argument("--from", dest="start", default="")
    ap.add_argument("--to", dest="end", default="")
    ap.add_argument("--sample", default=SAMPLE)
    args = ap.parse_args()

    os.makedirs(BT_DIR, exist_ok=True)
    if not os.path.exists(MODEL_PATH):
        print("找不到模型，请先跑 lgb_rank_train.py")
        return 1
    feats, cs, meta = load_meta(list(load_bts().FEATURES))
    if args.start:
        start = args.start
    else:
        ve = meta.get("split", {}).get("valid_end") or "2026-01-01"
        start = (pd.Timestamp(ve) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    print(f"模型 {os.path.basename(MODEL_PATH)}｜训练于 {meta.get('trained_at','未知')}"
          f"｜特征 {len(feats)}｜截面归一化 {'开' if cs else '关'}")
    print(f"测试起点：{start}（验证集结束日的次日，确保样本外）")

    print("\n[1/4] 载入测试区间")
    df, X, dcode = load_test(feats, start, args.end, cs)
    df["dcode"] = dcode

    print("[2/4] 打分")
    booster = load_booster()
    n_use = meta.get("best_iteration") or booster.current_iteration() or booster.num_trees()
    df["score"] = booster.predict(X, num_iteration=n_use)

    print("[3/4] 每日分组与 IC")
    rows = []
    for d, g in df.groupby("dcode", sort=True):
        if len(g) < args.groups * 20:
            continue
        q = pd.qcut(g["score"], args.groups, labels=False, duplicates="drop")
        rec = {"date": g["date"].iloc[0], "n": len(g)}
        for k in range(args.groups):
            sel = g[q == k]
            rec[f"g{k+1}"] = float(sel["y_ret"].mean()) if len(sel) else np.nan
            rec[f"n{k+1}"] = int(len(sel))
        top = g.nlargest(args.topk, "score")
        rec[f"top{args.topk}"] = float(top["y_ret"].mean())
        rec["all"] = float(g["y_ret"].mean())
        rec["ic"] = float(g["score"].corr(g["y_ret"], method="spearman"))
        rows.append(rec)
    daily = pd.DataFrame(rows).dropna(subset=["ic"])
    if daily.empty:
        print("没有有效分组结果")
        return 2

    curves = build_curves(daily, args.groups)
    daily.to_csv(os.path.join(BT_DIR, "quintile_daily.csv"), index=False,
                 encoding="utf-8-sig", float_format="%.4f")
    curves.to_csv(os.path.join(BT_DIR, "quintile_curve.csv"), encoding="utf-8-sig",
                  float_format="%.6f")

    print("[4/4] 生成报告")
    gcols = [f"g{k+1}" for k in range(args.groups)]
    stats = []
    for k, c in enumerate(gcols, 1):
        s = daily[c]
        eq = float(curves[c].iloc[-1])
        stats.append({
            "组": f"第{k}组" + ("（低分）" if k == 1 else ("（高分）" if k == args.groups else "")),
            "mean_ret": s.mean(), "win": (s > 0).mean() * 100,
            "cum": (eq - 1) * 100,
        })
    stats = pd.DataFrame(stats)
    top_col = f"top{args.topk}"
    ic_mean = daily["ic"].mean()
    ic_std = daily["ic"].std(ddof=1)
    icir = ic_mean / ic_std if ic_std else float("nan")
    ic_win = (daily["ic"] > 0).mean() * 100
    longs = daily[gcols[-1]].mean() - daily[gcols[0]].mean()
    top_excess = daily[top_col].mean() - daily["all"].mean()

    mono = np.corrcoef(np.arange(1, args.groups + 1), daily[gcols].mean().to_numpy())[0, 1]
    verdict = "**单调性成立**，分数越高、未来收益越高" if mono > 0.85 else (
        "单调性偏弱，最高分组并没有明显优于次高分组，需要谨慎" if mono > 0.5 else
        "**单调性不成立**，排序基本无效")

    md = []
    md.append(f"# 排序模型分组检验报告\n")
    md.append(f"- 模型：`{os.path.basename(MODEL_PATH)}`（训练于 {meta.get('trained_at','未知')}，"
              f"最佳迭代 {n_use}）")
    md.append(f"- 检验区间：**{daily['date'].min()} ~ {daily['date'].max()}**"
              f"（{len(daily)} 个交易日，完全在训练/验证之后）")
    md.append(f"- 样本：{len(df):,} 行，平均每日 {daily['n'].mean():.0f} 只\n")
    md.append("## 一、分组收益（核心体检）\n")
    md.append("| 组 | 日均收益% | 胜率% | 区间累计% |\n|---|---|---|---|")
    for r in stats.itertuples(index=False):
        md.append(f"| {r.组} | {r.mean_ret:.3f} | {r.win:.1f} | {r.cum:.1f} |")
    md.append(f"\n按分数从低到高，各组日均收益与组序的相关系数 **{mono:+.2f}** → {verdict}。\n")
    md.append("## 二、IC 表现\n")
    md.append(f"- 日度 IC（Spearman，score vs 未来 10 日收益）均值 **{ic_mean:+.4f}**")
    md.append(f"- ICIR（均值/标准差）**{icir:+.2f}**｜IC>0 占比 **{ic_win:.1f}%**\n")
    md.append("## 三、可交易口径\n")
    md.append(f"- 多空（第{args.groups}组 − 第1组）日均收益 **{longs:+.3f}%**，"
              f"区间累计 **{(curves['多空'].iloc[-1]-1)*100:+.1f}%**")
    md.append(f"- Top{args.topk} 日均收益 **{daily[top_col].mean():+.3f}%**，"
              f"全市场日均 **{daily['all'].mean():+.3f}%**，"
              f"超额 **{top_excess:+.3f} 个百分点**\n")
    md.append("## 四、结论与下一步\n")
    if mono > 0.7 and ic_mean >= 0.02:
        md.append(f"- 分组单调（{mono:+.2f}）、IC {ic_mean:+.4f}（ICIR {icir:+.2f}、胜率 "
                  f"{ic_win:.0f}%），已达到「可进入实盘小规模试跑」的量化门槛。下一步不是继续加特征，"
                  "而是做 walk-forward 滚动验证 + 组合层约束（成本、涨跌停、持仓上限）。")
    elif mono > 0.6:
        md.append(f"- 分组单调（相关 {mono:+.2f}）但全截面 IC 仅 {ic_mean:+.4f}，说明信息集中在"
                  "两端的尾部股票，中段区分度差。打法应只取最高分一小撮、配合基本面与流动性"
                  "硬过滤（剔除 ST、低价、低成交），不要指望全市场排序。")
    else:
        md.append("- 排序能力偏弱或单调性不足：优先补因子（资金流、行业相对强弱、"
                  "财务质量）与延长持有期，而不是继续调参。")
    md.append("- 注意：这里是按 10 日持有收益评估，未扣交易成本、未考虑涨跌停买不进。")
    text = "\n".join(md)
    with open(os.path.join(BT_DIR, "report.md"), "w", encoding="utf-8") as f:
        f.write(text)

    html = ["<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>",
            "<title>排序模型分组检验报告</title>",
            "<style>body{font-family:-apple-system,'Microsoft YaHei',sans-serif;"
            "max-width:1000px;margin:32px auto;padding:0 18px;color:#222;line-height:1.7}"
            "h1{font-size:22px}h2{font-size:16px;margin-top:26px;border-left:4px solid #2d6cdf;"
            "padding-left:10px}table{border-collapse:collapse;margin:10px 0}"
            "td,th{border:1px solid #ddd;padding:6px 12px;font-size:13px}"
            "th{background:#f6f7f9}.k{background:#fff8e1;border:1px solid #ffe082;"
            "padding:10px 14px;border-radius:6px;font-size:13px}</style>",
            f"<h1>排序模型分组检验报告</h1>",
            f"<p>检验区间 <b>{daily['date'].min()} ~ {daily['date'].max()}</b>"
            f"（{len(daily)} 个交易日）｜样本 {len(df):,} 行</p>",
            "<h2>各组累计净值</h2>", svg_curve(curves),
            "<h2>分组收益</h2>", stats.to_html(index=False, float_format=lambda v: f"{v:.3f}",
                                              classes="", border=0),
            f"<h2>IC</h2><p>日度 IC 均值 <b>{ic_mean:+.4f}</b>｜ICIR <b>{icir:+.2f}</b>"
            f"｜IC&gt;0 占比 <b>{ic_win:.1f}%</b></p>",
            f"<h2>可交易口径</h2><p>多空日均 <b>{longs:+.3f}%</b>；"
            f"Top{args.topk} 超额 <b>{top_excess:+.3f}</b> 个百分点</p>",
            f"<div class='k'>单调性相关系数 {mono:+.2f} → {verdict}</div>",
            "</html>"]
    with open(os.path.join(BT_DIR, "report.html"), "w", encoding="utf-8") as f:
        f.write("\n".join(html))

    print(f"  报告：{os.path.join(BT_DIR,'report.md')}")
    print(f"  网页：{os.path.join(BT_DIR,'report.html')}")
    print("\n" + text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
