# -*- coding: utf-8 -*-
r"""finance_deep_store_v1.py —— 个股深度财务逐只本地缓存（阶段 1a）。

背景：
    批量业绩报表 ``stock_yjbb_em`` 只有营收/净利/ROE/毛利率/每股等轻量字段，
    偿债、扣非、商誉、周转、现金流质量、营业利润率等深度字段批量表没有。
    本工具逐只取东财财务摘要宽表 ``stock_financial_abstract``（指标 × 报告期），
    把最新一期深度指标 + 近 8 期序列落本地 JSON，供截面 join、个股分析与多年
    复合增速计算复用；未缓存的票截面侧留空放过，不阻断主流程。

输出（``out\finance_deep\<code6>.json``）::

    {
      "code": "600000", "sym": "sh600000", "name": "浦发银行",
      "report_date": "20260930", "updated": "2026-12-11",
      "source": "东财财务摘要 stock_financial_abstract",
      "latest": {
        "net_profit_deducted": 扣非净利润(亿), "debt_ratio": 资产负债率(%),
        "current_ratio": 流动比率, "quick_ratio": 速动比率, "goodwill": 商誉(亿),
        "ar_days": 应收周转天数, "inv_days": 存货周转天数, "ocf": 经营现金流净额(亿),
        "roa": ROA(%), "ocf_to_np": 经营现金流/净利润, "expense_ratio": 期间费用率(%),
        "op_margin": 营业利润率(%), "equity": 净资产(亿)
      },
      "series": { "revenue": [{"date","v"}], "net_profit": [...],
                  "net_profit_deducted": [...], "revenue_yoy": [...],
                  "profit_yoy": [...] }
    }

CLI::

    python 工具\finance_deep_store_v1.py --section --limit 200   # 截面缓存命中票前 N 只
    python 工具\finance_deep_store_v1.py --watchlist             # 自选清单
    python 工具\finance_deep_store_v1.py --codes 600000,000001
    python 工具\finance_deep_store_v1.py --codes 600000 --force --print

复用：``load_deep(code6)`` 返回 latest dict（缺缓存返回 {}）。
"""
import argparse
import datetime as _dt
import glob
import json
import os
import re
import time

import data_hub_v1 as hub
import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEEP_DIR = os.path.join(BASE, "out", "finance_deep")
SECTION_JSON = os.path.join(BASE, "out", "scan_section.json")
WATCHLIST_CSV = os.path.join(BASE, "out", "自选", "自选股.csv")

# latest 深度字段：库存字段 -> (宽表指标名, 单位)
#   yi 金额(元→亿)｜pct 百分比｜x 倍数/比率｜days 周转天数
METRICS_DEEP = {
    "net_profit_deducted": ("扣非净利润", "yi"),
    "debt_ratio":           ("资产负债率", "pct"),
    "current_ratio":        ("流动比率", "x"),
    "quick_ratio":          ("速动比率", "x"),
    "goodwill":             ("商誉", "yi"),
    "ar_days":              ("应收账款周转天数", "days"),
    "inv_days":             ("存货周转天数", "days"),
    "ocf":                  ("经营现金流量净额", "yi"),
    "roa":                  ("总资产报酬率(ROA)", "pct"),
    "ocf_to_np":            ("经营活动净现金/归属母公司的净利润", "x"),
    "expense_ratio":        ("期间费用率", "pct"),
    "op_margin":            ("营业利润率", "pct"),
    "equity":               ("股东权益合计(净资产)", "yi"),
}

# 多年序列字段：库存键 -> 宽表指标名
SERIES_MAP = {
    "revenue":             "营业总收入",
    "net_profit":         "净利润",
    "net_profit_deducted": "扣非净利润",
    "revenue_yoy":        "营业总收入增长率",
    "profit_yoy":         "归属母公司净利润增长率",
}

SERIES_PERIODS = 8  # 保留近 8 个报告期


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def _num(v):
    try:
        x = float(str(v).replace(",", ""))
        return None if x != x else x
    except Exception:
        return None


def _conv(v, unit):
    x = _num(v)
    if x is None:
        return None
    if unit == "yi":
        return round(x / 1e8, 4)
    return round(x, 4)


def _path(code6):
    return os.path.join(DEEP_DIR, f"{code6}.json")


_BASIC_NAMES = None


def _basic_names():
    """基础表 {code6: name}，模块级缓存；缺失返回空 dict。"""
    global _BASIC_NAMES
    if _BASIC_NAMES is not None:
        return _BASIC_NAMES
    _BASIC_NAMES = {}
    p = os.path.join(BASE, "out", "stock_basic.csv")
    if os.path.exists(p):
        try:
            import csv
            with open(p, "r", encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    c6 = ki.code6_of(r.get("code") or r.get("sym"))
                    if c6:
                        _BASIC_NAMES[c6] = str(r.get("name") or "").strip()
        except Exception:
            pass
    return _BASIC_NAMES


def load_deep(code6):
    """读本地深度缓存；返回 latest dict（无缓存/损坏返回 {}）。"""
    c6 = ki.code6_of(code6)
    if not c6:
        return {}
    p = _path(c6)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d.get("latest") or {}
    except Exception:
        return {}


def _row_map(df):
    """宽表 指标名 -> 行 Series。"""
    out = {}
    for _, r in df.iterrows():
        out[str(r.get("指标", "")).strip()] = r
    return out


def fetch_one(code6, name=""):
    """拉一只票的深度财务；返回 deep dict（失败返回 None）。"""
    import akshare as ak
    if not name:
        name = _basic_names().get(code6, "")
    df = ak.stock_financial_abstract(symbol=code6)
    if df is None or len(df) == 0:
        return None
    period_cols = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c))]
    if not period_cols:
        return None
    period_cols.sort(reverse=True)
    latest = period_cols[0]
    rows = _row_map(df)

    latest_facts = {}
    for key, (metric, unit) in METRICS_DEEP.items():
        r = rows.get(metric)
        latest_facts[key] = _conv(r.get(latest) if r is not None else None, unit)

    series = {}
    for skey, metric in SERIES_MAP.items():
        r = rows.get(metric)
        seq = []
        if r is not None:
            for pc in period_cols[:SERIES_PERIODS]:
                v = _num(r.get(pc))
                if v is not None:
                    seq.append({"date": pc, "v": round(v, 4)})
        series[skey] = seq

    return {
        "code": code6,
        "sym": ki.sym_of(code6),
        "name": name or "",
        "report_date": latest,
        "latest": latest_facts,
        "series": series,
        "updated": _today(),
        "source": "东财财务摘要 stock_financial_abstract",
    }


def _save(deep):
    os.makedirs(DEEP_DIR, exist_ok=True)
    with open(_path(deep["code"]), "w", encoding="utf-8") as f:
        json.dump(deep, f, ensure_ascii=False, indent=1)


def _already_fresh(code6, force):
    if force:
        return False
    p = _path(code6)
    if not os.path.exists(p):
        return False
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        # 同报告期即视为新鲜（年报/季报未更新前不重复拉）
        return bool(d.get("report_date"))
    except Exception:
        return False


def _candidates(limit):
    """返回 [(code6, name)]：优先截面缓存，其次自选。"""
    codes = {}
    if os.path.exists(SECTION_JSON):
        try:
            with open(SECTION_JSON, "r", encoding="utf-8") as f:
                j = json.load(f)
            rows = j.get("rows", j) if isinstance(j, dict) else j
            for r in (rows or []):
                c6 = ki.code6_of(r.get("code") or r.get("sym"))
                if c6:
                    codes[c6] = str(r.get("name") or "")
        except Exception:
            pass
    if os.path.exists(WATCHLIST_CSV):
        try:
            import csv
            with open(WATCHLIST_CSV, "r", encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    c6 = ki.code6_of(r.get("代码") or r.get("code"))
                    if c6 and c6 not in codes:
                        codes[c6] = str(r.get("名称") or "")
        except Exception:
            pass
    items = list(codes.items())
    return items[:limit] if limit else items


def refresh(codes=None, watchlist=False, section=False, limit=0, force=False,
            sleep=0.4):
    target = []
    if codes:
        for c in codes:
            c6 = ki.code6_of(c)
            if c6:
                target.append((c6, ""))
    elif watchlist:
        target = _candidates(0)
    else:
        target = _candidates(limit)
    if section or (not codes and not watchlist):
        target = _candidates(limit)

    ok, skip, fail = 0, 0, 0
    errors = []
    for c6, name in target:
        if _already_fresh(c6, force):
            skip += 1
            continue
        try:
            deep = fetch_one(c6, name)
            if deep is None:
                fail += 1
                errors.append("接口返回空")
                continue
            _save(deep)
            ok += 1
        except Exception as e:
            fail += 1
            errors.append(hub.classify_reason(e))
            print(f"  ⚠ {c6} {type(e).__name__}: {e}")
        time.sleep(sleep)
    return {"ok": ok, "skip": skip, "fail": fail, "total": len(target),
            "errors": errors}


def main():
    ap = argparse.ArgumentParser(description="逐只深度财务本地缓存")
    ap.add_argument("--codes", default="", help="逗号分隔 6 位代码")
    ap.add_argument("--section", action="store_true", help="读截面缓存名单")
    ap.add_argument("--watchlist", action="store_true", help="读自选清单")
    ap.add_argument("--limit", type=int, default=0, help="名单上限（0=不限）")
    ap.add_argument("--force", action="store_true", help="忽略缓存强制重拉")
    ap.add_argument("--print", action="store_true", help="打印首只 latest 核对")
    args = ap.parse_args()

    codes = [x for x in args.codes.split(",") if x.strip()] if args.codes else None
    stat = refresh(codes=codes, watchlist=args.watchlist, section=args.section,
                   limit=args.limit, force=args.force)
    print(f"深度财务缓存：新增 {stat['ok']}｜跳过 {stat['skip']}｜失败 {stat['fail']}"
          f"｜共 {stat['total']}")
    # v182：统一状态落 meta（逐只深度财务，报告期口径）
    has_old = os.path.isdir(DEEP_DIR) and bool(
        glob.glob(os.path.join(DEEP_DIR, "*.json"))) if os.path.isdir(DEEP_DIR) else False
    if stat["ok"] > 0:
        hub.save_meta("deep", "online", source="东财财务摘要 stock_financial_abstract",
                       as_of=_today(), rows=stat["ok"] + stat["skip"])
    else:
        reason = stat["errors"][0] if stat["errors"] else "接口返回空"
        hub.save_meta("deep", "stale" if has_old else "missing", reason=reason,
                      source="东财财务摘要 stock_financial_abstract", rows=stat["skip"])
    if args.print and codes:
        d = load_deep(codes[0])
        for k, v in d.items():
            print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
