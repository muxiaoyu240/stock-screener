# -*- coding: utf-8 -*-
r"""finance_store_v1.py —— 全市场财务批量本地库（东财业绩报表，按报告期落库存）

背景：
    个股分析 / 风险排查原先逐只调 ``stock_financial_abstract`` 取财务，全市场 5000+
    只逐只联网限流风险高。本工具用东财批量业绩报表 ``stock_yjbb_em`` 一次拉全市场
    最新报告期，落本地库存，供截面 join 与后续体检/分析兜底；逐只详表仍由个股分析
    按需取（扣非净利、资产负债率、周转天数等批量表没有的字段）。

数据源：
    akshare ``stock_yjbb_em(date=YYYYMMDD)``（东财业绩报表，按报告期，一次全市场）。
    候选报告期从近到远尝试（年报 1231 / 一季报 0331 / 中报 0630 / 三季报 0930），
    取第一个非空的报告期。

输出（``out\finance\``）：
    - ``yjbb_<报告期>.csv``：该报告期全市场批量指标库存（只增不改，历史报告期保留）
    - ``latest.csv``：同最新报告期内容的软副本，供下游按固定文件名 join
    - ``latest.json``：``{report_date, updated, rows, source, note}``，供增量判断

列：code, sym, name, report_date, revenue, net_profit, revenue_yoy, profit_yoy,
    revenue_qoq, profit_qoq, gross_margin, roe, bps, eps, ocf_per_share, industry,
    announce_date, updated
    （revenue/net_profit/eps/ocf_per_share/bps 为元或元每股；yoy/qoq/roe/gross_margin 为 %）

增量口径：
    本地 ``latest.json`` 已是本次候选最新报告期且未 ``--force`` 时直接跳过；
    接口限流 / 空表 / 异常沿用旧缓存，退出码 0 不阻断主流程。

CLI::

    python 工具\finance_store_v1.py            # 增量刷新全市场财务库
    python 工具\finance_store_v1.py --force     # 强制重拉当前候选报告期
    python 工具\finance_store_v1.py --report 20260930 --print
"""
import argparse
import datetime as _dt
import json
import os

import pandas as pd

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIN_DIR = os.path.join(BASE, "out", "finance")
LATEST_CSV = os.path.join(FIN_DIR, "latest.csv")
LATEST_JSON = os.path.join(FIN_DIR, "latest.json")

COLS = ["code", "sym", "name", "report_date", "revenue", "net_profit",
        "revenue_yoy", "profit_yoy", "revenue_qoq", "profit_qoq",
        "gross_margin", "roe", "bps", "eps", "ocf_per_share", "industry",
        "announce_date", "updated"]

# 东财 yjbb 原始列 → 库存字段（code 由 code6_of 统一赋值，不在此映射）
COL_MAP = {
    "股票简称": "name",
    "营业总收入-营业总收入": "revenue",
    "营业总收入-同比增长": "revenue_yoy",
    "营业总收入-季度环比增长": "revenue_qoq",
    "净利润-净利润": "net_profit",
    "净利润-同比增长": "profit_yoy",
    "净利润-季度环比增长": "profit_qoq",
    "每股净资产": "bps",
    "净资产收益率": "roe",
    "每股收益": "eps",
    "每股经营现金流量": "ocf_per_share",
    "销售毛利率": "gross_margin",
    "所处行业": "industry",
    "最新公告日期": "announce_date",
}


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def _candidate_reports():
    """从当前日期倒推最近 6 个季报末（YYYYMMDD），近→远。"""
    today = _dt.date.today()
    periods = [(12, 31), (9, 30), (6, 30), (3, 31)]
    out = []
    for yr in (today.year, today.year - 1):
        for m, d in periods:
            rp = _dt.date(yr, m, d)
            if rp <= today:
                out.append(rp.strftime("%Y%m%d"))
    # 去重保序
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return res


def _latest_cache():
    if not os.path.exists(LATEST_JSON):
        return {}
    try:
        with open(LATEST_JSON, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _num(v):
    try:
        x = float(v)
        if pd.isna(x):
            return None
        return x
    except Exception:
        return None


def _fetch(report):
    """拉指定报告期全市场业绩报表；返回 DataFrame（可能为空），异常抛给上层。"""
    import akshare as ak
    return ak.stock_yjbb_em(date=report)


def _normalize(df, report):
    """原始 yjbb 表 → 库存行列表。"""
    rows = []
    if df is None or len(df) == 0:
        return rows
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("股票代码", ""))
        if not c6:
            continue
        row = {"code": c6, "sym": ki.sym_of(c6), "report_date": report,
               "updated": _today()}
        for raw, dst in COL_MAP.items():
            if raw in df.columns:
                row[dst] = _num(r.get(raw)) if dst not in ("name", "industry",
                                                           "announce_date") else str(
                    r.get(raw, "") or "").strip()
            else:
                row[dst] = None if dst not in ("name", "industry",
                                               "announce_date") else ""
        rows.append(row)
    rows.sort(key=lambda x: x["code"])
    return rows


def refresh(force=False, report_hint=""):
    """增量刷新财务库。返回 (rows, meta, err)。

    meta: {report_date, rows, source, note, skipped}
    """
    cache = _latest_cache()
    candidates = [report_hint] if report_hint else _candidate_reports()

    # 先确定候选期是否已有缓存命中（非 force 时跳过）
    if not force and cache.get("report_date") in candidates:
        return [], {"report_date": cache.get("report_date"), "rows": cache.get("rows", 0),
                    "source": "本地缓存", "note": "已是最新报告期，跳过", "skipped": True}, ""

    rows, used_report, err = [], "", ""
    for rp in candidates:
        try:
            df = _fetch(rp)
            rows = _normalize(df, rp)
            if rows:
                used_report = rp
                break
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            continue

    if not rows:
        # 全部失败/空表：沿用旧缓存，不删旧文件
        note = err or "候选报告期均无数据"
        return [], {"report_date": cache.get("report_date", ""),
                    "rows": cache.get("rows", 0), "source": "旧缓存（未刷新）",
                    "note": note, "skipped": False}, note

    os.makedirs(FIN_DIR, exist_ok=True)
    df_out = pd.DataFrame(rows, columns=COLS)
    period_path = os.path.join(FIN_DIR, f"yjbb_{used_report}.csv")
    df_out.to_csv(period_path, index=False, encoding="utf-8-sig",
                  float_format="%.4f")
    df_out.to_csv(LATEST_CSV, index=False, encoding="utf-8-sig",
                  float_format="%.4f")
    meta = {"report_date": used_report, "rows": len(rows),
            "source": "东财业绩报表 stock_yjbb_em", "note": "",
            "updated": _today(), "skipped": False}
    with open(LATEST_JSON, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return rows, meta, ""


def main():
    ap = argparse.ArgumentParser(description="刷新全市场财务批量本地库")
    ap.add_argument("--report", default="", help="指定报告期 YYYYMMDD（默认自动选最新可得）")
    ap.add_argument("--force", action="store_true", help="强制重拉，忽略缓存命中")
    ap.add_argument("--print", action="store_true", help="打印前几行核对")
    args = ap.parse_args()

    rows, meta, err = refresh(force=args.force, report_hint=args.report)
    if meta.get("skipped"):
        print(f"财务库已是最新（报告期 {meta['report_date']}，{meta['rows']} 只），跳过")
        return 0
    if err and not rows:
        print(f"⚠ {err}（财务库沿用旧缓存）")
    print(f"财务库：报告期 {meta['report_date']}｜共 {meta['rows']} 只｜"
          f"来源 {meta['source']}")
    if args.print:
        for r in rows[:8]:
            print(f"  {r['code']} {r['name']}｜营收 {r['revenue']}｜"
                  f"净利 {r['net_profit']}｜ROE {r['roe']}｜毛利率 {r['gross_margin']}")
    # 限流/空表也不阻断增量主流程，退出码 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
