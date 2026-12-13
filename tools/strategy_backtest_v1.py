# -*- coding: utf-8 -*-
r"""
策略级回测闭环工具（2b）

在现有 quintile 分组检验之上，补组合层策略回测：
  · 买入规则：每个调仓日按打分降序取 Top-N，等权持有；
  · 持仓期：固定 H 个交易日轮动（标签 y_ret 口径＝次日开盘买、H 日后收盘卖）；
  · 成本：单边佣金 + 卖出印花税 + 双边滑点，单笔净收益 = 毛收益 − 往返成本；
  · 指标：单笔胜率、盈亏比、期度收益、累计净值、最大回撤、年化、相对全市场超额；
  · 样本内 / 验证间 / 样本外分段统计，防止只看一段过拟合；
  · 产物落 out\backtest\strategy\，trades 明细 + nav 净值 + report.md/html，可回看。

打分来源（--score）：
  · model：用生产 LightGBM booster 对截面预测（默认，与实盘同口径）；
  · 也可后续接策略综合分（2a）：面板若已有 score 列，直接用 --score-col 读取。

口径限制：
  · 标签固定为样本构建时的 horizon（默认 10 日）；持仓期 H 只控制调仓频率，
    单笔收益仍用现成 y_ret，不重新拟合不同持有期；
  · 未建模涨跌停买不进、停牌、一字板无法成交；基准为全市场等权毛收益，未扣基准成本；
  · 回测为历史统计，不构成买卖建议。

用法（在 程序\ 目录下）：
    python 工具\strategy_backtest_v1.py
    python 工具\strategy_backtest_v1.py --topk 20 --hold 10
    python 工具\strategy_backtest_v1.py --from 2026-03-14 --to 2026-11-26
    python 工具\strategy_backtest_v1.py --score-col score --prefix model_top20
"""
import os
import sys
import argparse
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
BT_DIR = os.path.join(OUT_DIR, "backtest")
STRAT_DIR = os.path.join(BT_DIR, "strategy")
SAMPLE = os.path.join(OUT_DIR, "train_sample.csv")

# 把 程序\ 与 程序\工具\ 加进 path，复用 model_io / build_train_sample
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
TOOL_DIR = os.path.join(BASE_DIR, "tools")
if TOOL_DIR not in sys.path:
    sys.path.insert(0, TOOL_DIR)

TRADING_DAYS_YEAR = 244.0  # 年化折算用的年交易日近似


# ---------------- 成本与指标 ----------------
def round_trip_cost(commission, stamp, slip):
    """往返成本（%）：买(佣金+滑点) + 卖(佣金+印花税+滑点)。"""
    return commission * 2 + stamp + slip * 2


def summarize(rets, dd=None, hold=10):
    """由一组期度收益（小数，非%）算组合统计；rets 为序列。

    返回 dict：期数、期均收益%、累计%、年化%、最大回撤%、单笔胜率/盈亏比等。
    单笔层面的胜率/盈亏比由调用方另算后并入；这里只给期度曲线指标。
    """
    r = np.asarray(rets, dtype="float64")
    out = {"periods": int(len(r))}
    if len(r) == 0:
        out.update({"mean": np.nan, "cum": np.nan, "annual": np.nan, "max_dd": np.nan})
        return out
    nav = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(nav)
    dd_curve = nav / peak - 1.0
    out["mean"] = float(np.mean(r) * 100)
    out["cum"] = float((nav[-1] - 1.0) * 100)
    # 年化：按期均收益复利折算到年
    periods_per_year = TRADING_DAYS_YEAR / max(1, hold)
    out["annual"] = float(((1.0 + np.mean(r)) ** periods_per_year - 1.0) * 100) \
        if np.mean(r) > -1.0 else np.nan
    out["max_dd"] = float(dd_curve.min() * 100)
    out["nav_end"] = float(nav[-1])
    return out


def trade_stats(gross_ret, net_ret):
    """单笔层面统计：胜率、平均盈利、平均亏损、盈亏比。ret 单位 %。"""
    g = np.asarray(gross_ret, dtype="float64")
    n = np.asarray(net_ret, dtype="float64")
    ok = np.isfinite(n)
    n = n[ok]
    if len(n) == 0:
        return {"trades": 0, "win": np.nan, "avg_win": np.nan, "avg_loss": np.nan, "pl_ratio": np.nan}
    wins = n[n > 0]
    losses = n[n <= 0]
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(losses.mean()) if len(losses) else 0.0
    pl = (avg_win / abs(avg_loss)) if avg_loss < 0 else (np.inf if avg_win > 0 else np.nan)
    return {
        "trades": int(len(n)),
        "win": float((n > 0).mean() * 100),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "pl_ratio": float(pl) if np.isfinite(pl) else (np.nan if not np.isfinite(pl) else pl),
    }


# ---------------- 数据读取与打分 ----------------
def load_panel(feats, start, end, use_model, score_col, chunk=300_000):
    """流式读样本：块内构造特征打分，只回传 code/date/score/y_ret/y_dd。

    use_model=True 时用 booster predict；否则读 score_col（若面板无该列则报错）。
    """
    from model_io_v1 import load_booster, load_meta, cs_rank_matrix, MODEL_PATH  # noqa
    booster = None
    n_use = None
    if use_model:
        if not os.path.exists(MODEL_PATH):
            raise RuntimeError("找不到生产模型，请先训练 lgb_rank_train.py")
        booster = load_booster()
        _, _, meta = load_meta(feats)
        n_use = meta.get("best_iteration") or booster.current_iteration() or booster.num_trees()

    keep_cols = ["code", "date"] + feats + ["y_ret", "y_dd"]
    if not use_model and score_col:
        keep_cols.append(score_col)

    frames = []
    for ch in pd.read_csv(SAMPLE, dtype={"code": str, "date": str}, chunksize=chunk):
        ch = ch[keep_cols]
        if start:
            ch = ch[ch["date"] >= start]
        if end:
            ch = ch[ch["date"] <= end]
        ch = ch.dropna(subset=["y_ret"])
        if ch.empty:
            continue
        if use_model:
            X = ch[feats].to_numpy(dtype="float32")
            dcode = pd.factorize(ch["date"], sort=True)[0].astype("int32")
            X = cs_rank_matrix(X, dcode)
            X = np.nan_to_num(X, nan=0.0)
            ch["score"] = booster.predict(X, num_iteration=n_use)
        else:
            ch["score"] = ch[score_col]
        frames.append(ch[["code", "date", "score", "y_ret", "y_dd"]])
    if not frames:
        raise RuntimeError("区间内没有有效样本")
    df = pd.concat(frames, ignore_index=True)
    df = df.dropna(subset=["score", "y_ret"])
    return df


def label_period(date_str, train_end, valid_end):
    if train_end and date_str <= train_end:
        return "样本内"
    if valid_end and date_str <= valid_end:
        return "验证间"
    return "样本外"


# ---------------- 回测主流程 ----------------
def run_backtest(df, topk, hold, commission, stamp, slip, train_end, valid_end):
    cost = round_trip_cost(commission, stamp, slip)
    df = df.copy()
    df["period"] = df["date"].apply(lambda d: label_period(d, train_end, valid_end))
    df["net_ret"] = df["y_ret"] - cost
    df = df.sort_values(["date", "score"], ascending=[True, False]).reset_index(drop=True)

    dates = sorted(df["date"].unique())
    # 每 hold 个交易日调一次仓
    rebalance_idx = list(range(0, len(dates), max(1, hold)))
    rebal_dates = [dates[i] for i in rebalance_idx]
    rebal_set = set(rebal_dates)

    trades = []
    nav_rows = []
    for d in rebal_dates:
        day = df[df["date"] == d]
        if len(day) < topk:
            continue
        pick = day.nlargest(topk, "score")
        period = pick["period"].iloc[0]
        bench_gross = float(day["y_ret"].mean())  # 全市场等权毛收益
        port_net = float(pick["net_ret"].mean())
        trades.append(pick.assign(rebal_date=d, period=period)[
            ["rebal_date", "code", "period", "score", "y_ret", "net_ret", "y_dd"]
        ])
        nav_rows.append({
            "date": d, "period": period, "n": int(len(pick)),
            "port_net": port_net, "bench_gross": bench_gross,
            "excess": port_net - bench_gross,
        })

    if not nav_rows:
        raise RuntimeError("调仓期数为 0，检查 topk / 区间")

    trades_df = pd.concat(trades, ignore_index=True) if trades else pd.DataFrame()
    nav = pd.DataFrame(nav_rows)

    # 净值复利（期度）
    nav["port_nav"] = (1.0 + nav["port_net"] / 100.0).cumprod()
    nav["bench_nav"] = (1.0 + nav["bench_gross"] / 100.0).cumprod()
    nav["excess_nav"] = (1.0 + nav["excess"] / 100.0).cumprod()
    return trades_df, nav, cost


def segment_stats(nav, trades, hold):
    """按三段汇总：组合期度指标 + 单笔交易指标 + 超额。"""
    rows = []
    for seg in ["样本内", "验证间", "样本外", "全部"]:
        if seg == "全部":
            nseg, tseg = nav, trades
        else:
            nseg = nav[nav["period"] == seg]
            tseg = trades[trades["period"] == seg] if not trades.empty else trades
        if nseg.empty:
            continue
        s = summarize(nseg["port_net"] / 100.0, hold=hold)
        ts = trade_stats(tseg["y_ret"].to_numpy(), tseg["net_ret"].to_numpy()) \
            if not tseg.empty else {"trades": 0, "win": np.nan, "avg_win": np.nan,
                                    "avg_loss": np.nan, "pl_ratio": np.nan}
        ex = summarize(nseg["excess"] / 100.0, hold=hold)
        rows.append({
            "区间": seg, "调仓期数": s["periods"], "单笔笔数": ts["trades"],
            "期均收益%": s["mean"], "累计%": s["cum"], "年化%": s["annual"],
            "最大回撤%": s["max_dd"], "单笔胜率%": ts["win"],
            "平均盈利%": ts["avg_win"], "平均亏损%": ts["avg_loss"],
            "盈亏比": ts["pl_ratio"], "超额累计%": ex["cum"], "超额年化%": ex["annual"],
        })
    return pd.DataFrame(rows)


# ---------------- 报告 ----------------
def svg_curve(nav, w=980, h=360):
    pad_l, pad_b, pad_t, pad_r = 56, 34, 20, 110
    curves = {"组合净值": nav["port_nav"].to_numpy(), "基准净值": nav["bench_nav"].to_numpy(),
              "超额净值": nav["excess_nav"].to_numpy()}
    n = len(nav)
    lo = float(min(np.nanmin(v) for v in curves.values()))
    hi = float(max(np.nanmax(v) for v in curves.values()))
    lo, hi = min(lo, 0.9), max(hi, 1.01)
    colors = {"组合净值": "#2d6cdf", "基准净值": "#8b8e94", "超额净值": "#27ae60"}
    x = lambda i: pad_l + (w - pad_l - pad_r) * (i / max(1, n - 1))
    y = lambda v: pad_t + (h - pad_t - pad_b) * (1 - (v - lo) / (hi - lo))
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px">']
    for k in range(6):
        v = lo + (hi - lo) * k / 5
        parts.append(f'<line x1="{pad_l}" y1="{y(v):.1f}" x2="{w-pad_r}" y2="{y(v):.1f}" stroke="#e5e6ea"/>')
        parts.append(f'<text x="8" y="{y(v)+4:.1f}" font-size="11" fill="#777">{v:.2f}</text>')
    for name, vals in curves.items():
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{colors[name]}" stroke-width="2"/>')
    for j, name in enumerate(curves):
        parts.append(f'<rect x="{w-pad_r+12}" y="{pad_t+4+j*18}" width="10" height="10" fill="{colors[name]}"/>')
        parts.append(f'<text x="{w-pad_r+27}" y="{pad_t+13+j*18}" font-size="11" fill="#333">{name}</text>')
    parts.append("</svg>")
    return "".join(parts)


def write_reports(prefix, nav, seg, cost, topk, hold, commission, stamp, slip, source):
    os.makedirs(STRAT_DIR, exist_ok=True)
    trades_path = os.path.join(STRAT_DIR, f"{prefix}_trades.csv")
    nav_path = os.path.join(STRAT_DIR, f"{prefix}_nav.csv")
    md_path = os.path.join(STRAT_DIR, f"{prefix}_report.md")
    html_path = os.path.join(STRAT_DIR, f"{prefix}_report.html")
    return trades_path, nav_path, md_path, html_path


def main():
    ap = argparse.ArgumentParser(description="策略级回测")
    ap.add_argument("--topk", type=int, default=20, help="每期持有只数")
    ap.add_argument("--hold", type=int, default=10, help="调仓间隔交易日（对齐标签 horizon）")
    ap.add_argument("--commission", type=float, default=0.025, help="单边佣金 %")
    ap.add_argument("--stamp", type=float, default=0.05, help="卖出印花税 %")
    ap.add_argument("--slip", type=float, default=0.10, help="单边滑点 %")
    ap.add_argument("--score-col", default="", help="面板现成打分列名（不用模型时）")
    ap.add_argument("--from", dest="start", default="")
    ap.add_argument("--to", dest="end", default="")
    ap.add_argument("--prefix", default="model_top20")
    args = ap.parse_args()

    from model_io_v1 import load_meta, MODEL_PATH  # noqa
    from model_io_v1 import load_bts  # noqa
    bts = load_bts()
    feats, _, meta = load_meta(list(bts.FEATURES))
    split = meta.get("split", {})
    train_end = split.get("train_end") or ""
    valid_end = split.get("valid_end") or ""
    use_model = not args.score_col

    print(f"打分来源：{'模型 booster' if use_model else '面板列 ' + args.score_col}"
          f"｜Top{args.topk}｜持仓 {args.hold} 日｜往返成本 {round_trip_cost(args.commission, args.stamp, args.slip):.3f}%")
    print(f"分段：样本内 ≤{train_end}｜验证间 ~{valid_end}｜样本外 >{valid_end}")

    print("[1/3] 载入样本并打分 ...")
    df = load_panel(feats, args.start, args.end, use_model, args.score_col)
    print(f"  有效样本 {len(df):,} 行｜{df['date'].nunique()} 个交易日")

    print("[2/3] 组合回测 ...")
    trades, nav, cost = run_backtest(df, args.topk, args.hold,
                                      args.commission, args.stamp, args.slip,
                                      train_end, valid_end)
    seg = segment_stats(nav, trades, args.hold)
    print(seg.to_string(index=False))

    print("[3/3] 落盘报告 ...")
    trades_path, nav_path, md_path, html_path = write_reports(
        args.prefix, nav, seg, cost, args.topk, args.hold,
        args.commission, args.stamp, args.slip,
        "模型" if use_model else args.score_col)

    trades.to_csv(trades_path, index=False, encoding="utf-8-sig", float_format="%.4f")
    nav.to_csv(nav_path, index=False, encoding="utf-8-sig", float_format="%.4f")

    # ---- Markdown ----
    md = ["# 策略级回测报告\n"]
    md.append(f"- 打分来源：**{('模型 booster' if use_model else args.score_col)}**｜"
              f"每期 Top **{args.topk}**｜调仓间隔 **{args.hold}** 交易日")
    md.append(f"- 成本假设：单边佣金 {args.commission}%、印花税 {args.stamp}%、"
              f"单边滑点 {args.slip}%，往返合计 **{cost:.3f}%**")
    md.append(f"- 区间：**{nav['date'].min()} ~ {nav['date'].max()}**"
              f"（{len(nav)} 个调仓期）｜单笔成交 {len(trades)} 笔\n")
    md.append("## 分段表现（样本内 / 验证间 / 样本外）\n")
    md.append(seg.to_markdown(index=False, floatfmt=".2f"))
    md.append("\n\n## 口径与限制\n")
    md.append("- 买入：调仓日次日开盘；卖出：标签 horizon 到期收盘（沿用样本 y_ret 口径）。")
    md.append("- 基准为全市场等权毛收益，未扣基准成本；未建模涨跌停、停牌、一字板无法成交。")
    md.append("- 回测为历史统计，不构成买卖建议；样本外表现优先于样本内，防止过拟合。")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    # ---- HTML ----
    html = ["<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>",
            "<title>策略回测报告</title>",
            "<style>body{font-family:-apple-system,'Microsoft YaHei',sans-serif;"
            "max-width:1000px;margin:32px auto;padding:0 18px;color:#222;line-height:1.7}"
            "h1{font-size:22px}h2{font-size:16px;margin-top:26px;border-left:4px solid #2d6cdf;"
            "padding-left:10px}table{border-collapse:collapse;margin:10px 0}"
            "td,th{border:1px solid #ddd;padding:6px 12px;font-size:13px}"
            "th{background:#f6f7f9}</style>",
            "<h1>策略级回测报告</h1>",
            f"<p>Top{args.topk}｜{args.hold} 日轮动｜往返成本 {cost:.3f}%｜"
            f"区间 {nav['date'].min()} ~ {nav['date'].max()}</p>",
            "<h2>净值曲线</h2>", svg_curve(nav),
            "<h2>分段表现</h2>",
            seg.to_html(index=False, float_format=lambda v: f"{v:.2f}"),
            "</html>"]
    with open(html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(html))

    print(f"  明细：{trades_path}")
    print(f"  净值：{nav_path}")
    print(f"  报告：{md_path}")
    print(f"  网页：{html_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
