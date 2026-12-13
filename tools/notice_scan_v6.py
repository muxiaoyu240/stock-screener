# -*- coding: utf-8 -*-
"""
notice_scan_v6.py —— 个股公告/财报「负面体检」（v6：财务摘要扩到评分用全套字段）

v6 相对 v5 的改动：财务摘要在原 10 项基础上补抓评分要用的全套字段（营收、EPS、
商誉、净资产、流动/速动比率、应收/存货周转天数、现金含量、每股经营现金流）；
公告命中带东财原文 url、负面判定、类别排除口径与 v5 完全一致。

输出 JSON：[{code, name, level, hits:[{kind,date,text,why,words,url}], notices, fin:{...}}, ...]
只做「标题关键词 + 财报关键指标」的规则体检，不调用大模型，结果可复核。
fin 字段：报告期 / net_profit 净利润 / net_profit_deducted 扣非净利润 /
gross_margin 毛利率 / net_margin 净利率 / roe / debt_ratio 资产负债率 /
ocf 经营现金流净额 / bps 每股净资产 / revenue_yoy 营收同比 / profit_yoy 净利同比 /
revenue 营业总收入 / eps 基本每股收益 / goodwill 商誉 / equity 股东权益合计 /
current_ratio 流动比率 / quick_ratio 速动比率 / ar_days 应收周转天数 /
inv_days 存货周转天数 / ocf_to_np 现金含量(经营现金/净利) / ocf_ps 每股经营现金流。
"""
import argparse
import datetime as dt
import json
import re
import sys

BAD_WORDS = [
    "立案", "调查", "处罚", "罚款", "涉嫌", "违法违规", "违法", "冻结", "查封",
    "拍卖", "退市", "终止上市", "暂停上市", "破产", "重整", "违约", "资不抵债",
    "无法表示意见", "保留意见", "否定意见", "非标", "造假", "虚假", "舞弊",
    "失信", "爆雷", "预亏", "首亏", "亏损", "业绩预减", "大幅下滑", "被查",
    "留置", "逮捕", "强制退市", "风险警示", "ST",
]
WARN_WORDS = [
    "减持", "质押", "解禁", "诉讼", "仲裁", "担保", "关联交易", "问询",
    "关注函", "警示函", "监管函", "更正", "修正", "减值", "商誉", "停牌",
    "延期", "变更会计",
]
# 命中这些类型名也算注意（东财公告分类）
WARN_TYPES = ["风险提示", "持股变动", "资产重组"]


def norm6(code):
    c = str(code or "").strip().lower().replace(".", "")
    for p in ("sh", "sz", "bj"):
        if c.startswith(p):
            c = c[2:]
    return re.sub(r"\D", "", c)[-6:].rjust(6, "0") if re.search(r"\d", c) else ""


def scan_notices(code6, start, end, exclude=()):
    import akshare as ak
    df = ak.stock_individual_notice_report(
        symbol=code6, indicator="全部", start_date=start, end_date=end)
    hits = []
    if df is None or len(df) == 0:
        return hits, 0
    for _, r in df.iterrows():
        title = str(r.get("公告标题", "") or "")
        typ = str(r.get("公告类型", "") or "")
        date = str(r.get("公告日期", "") or "")[:10]
        url = str(r.get("网址", "") or "").strip()
        bad = [w for w in BAD_WORDS if w in title]
        warn = [w for w in WARN_WORDS if w in title]
        # 误报过滤：解除质押/解除冻结是利好；问询函「回复」类（如定增审核）是常规流程
        if "解除" in title:
            bad = [w for w in bad if w not in ("冻结", "查封")]
            warn = [w for w in warn if w not in ("质押", "冻结")]
        if "问询" in warn and "回复" in title:
            warn = [w for w in warn if w != "问询"]
        if not bad and typ in WARN_TYPES:
            warn.append(typ)
        level = "bad" if bad else ("warn" if warn else "")
        if level:
            words = sorted(set(bad) | set(warn))
            hits.append({"kind": level, "date": date, "text": title[:80],
                         "why": "/".join(words[:3]), "words": words,
                         "url": url})
    return hits, len(df)


def _num(v):
    try:
        x = float(str(v).replace(",", ""))
        return x
    except Exception:
        return None


# 财务摘要指标：(字段, 摘要表指标名候选, 单位)  单位 yi=元→亿 / pct=% / yuan=每股元
FIN_METRICS = [
    ("net_profit",          ["净利润", "归母净利润"], "yi"),
    ("net_profit_deducted", ["扣非净利润"], "yi"),
    ("gross_margin",        ["毛利率"], "pct"),
    ("net_margin",          ["销售净利率"], "pct"),
    ("roe",                 ["净资产收益率(ROE)", "净资产收益率"], "pct"),
    ("debt_ratio",          ["资产负债率"], "pct"),
    ("ocf",                 ["经营现金流量净额"], "yi"),
    ("bps",                 ["每股净资产"], "yuan"),
    ("revenue_yoy",         ["营业总收入增长率"], "pct"),
    ("profit_yoy",          ["归属母公司净利润增长率"], "pct"),
    # v6 补抓：综合财务评分用全套字段
    ("revenue",             ["营业总收入"], "yi"),
    ("eps",                 ["基本每股收益"], "yuan"),
    ("goodwill",            ["商誉"], "yi"),
    ("equity",              ["股东权益合计(净资产)", "股东权益合计"], "yi"),
    ("current_ratio",       ["流动比率"], "x"),
    ("quick_ratio",         ["速动比率"], "x"),
    ("ar_days",             ["应收账款周转天数"], "days"),
    ("inv_days",            ["存货周转天数"], "days"),
    ("ocf_to_np",           ["经营活动净现金/归属母公司的净利润"], "x"),
    ("ocf_ps",              ["每股经营现金流", "每股现金流"], "yuan"),
]


def _row_val(df, name):
    m = df[df["指标"].astype(str) == name]
    return m.iloc[0] if len(m) else None


def scan_finance(code6):
    """最近一期财务摘要：全套关键指标 + 亏损/下滑/现金流风险命中"""
    import akshare as ak
    info, hits = {}, []
    try:
        df = ak.stock_financial_abstract(symbol=code6)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}, hits
    if df is None or len(df) == 0:
        return {"error": "无财务摘要"}, hits
    cols = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c))]
    if not cols:
        return {"error": "无报告期列"}, hits
    cols.sort(reverse=True)          # 最新报告期在前
    latest = cols[0]
    info["报告期"] = str(latest)
    for key, names, _unit in FIN_METRICS:
        val = None
        for nm in names:
            r = _row_val(df, nm)
            if r is not None:
                val = _num(r.get(latest))
                break
        info[key] = val

    np = info.get("net_profit")
    if np is not None and np < 0:
        hits.append({"kind": "bad", "date": str(latest),
                     "text": f"{latest} 净利润为负（{np:.2f}）",
                     "why": "财报亏损", "words": ["财报亏损"]})
    py = info.get("profit_yoy")
    if py is not None and py < -30:
        hits.append({"kind": "warn", "date": str(latest),
                     "text": f"归母净利润同比 {py:.1f}%",
                     "why": "净利润大幅下滑", "words": ["净利润大幅下滑"]})
    rg = info.get("revenue_yoy")
    if rg is not None and rg < -20:
        hits.append({"kind": "warn", "date": str(latest),
                     "text": f"营业总收入同比 {rg:.1f}%",
                     "why": "营收大幅下滑", "words": ["营收大幅下滑"]})
    ocf = info.get("ocf")
    if ocf is not None and ocf < 0:
        hits.append({"kind": "warn", "date": str(latest),
                     "text": f"经营现金流量净额为负（{ocf:.2f}）",
                     "why": "经营现金流为负", "words": ["经营现金流为负"]})
    return info, hits


# 财报类命中的类别名 → 档位（不在 BAD_WORDS 表里，要单独映射）
FIN_KIND = {"财报亏损": "bad", "净利润大幅下滑": "warn", "营收大幅下滑": "warn",
            "经营现金流为负": "warn"}


def cat_kind(word):
    if word in FIN_KIND:
        return FIN_KIND[word]
    return "bad" if word in BAD_WORDS else "warn"


def apply_exclude(hits, exclude=()):
    """按关键词剔除人工放过的类别，再按剩下的词重算这一条是 bad 还是 warn"""
    ex = set(exclude or ())
    out = []
    for h in hits:
        ws = [w for w in (h.get("words") or [h.get("why", "")]) if w and w not in ex]
        if not ws:
            continue
        kind = "bad" if any(cat_kind(w) == "bad" for w in ws) else "warn"
        h = dict(h)
        h["kind"], h["words"] = kind, ws
        h["why"] = "/".join(ws[:3])
        out.append(h)
    return out


def level_of(hits):
    if any(h["kind"] == "bad" for h in hits):
        return "bad"
    if hits:
        return "warn"
    return "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔，如 sh601288,sz301232")
    ap.add_argument("--file", default="", help="每行一个代码的文件")
    ap.add_argument("--days", type=int, default=180, help="回看公告天数")
    ap.add_argument("--out", default="", help="结果 JSON 路径")
    ap.add_argument("--no-fin", action="store_true", help="跳过财务摘要")
    ap.add_argument("--exclude", default="",
                    help="不计入负面的类别，斜杠分隔，如 减持/质押/减值")
    a = ap.parse_args()

    exclude = [w.strip() for w in re.split(r"[/,，、]", a.exclude) if w.strip()]

    # 网络兜底：任何一次请求卡住，20 秒就抛超时，不会把整批拖死
    import socket
    socket.setdefaulttimeout(20)

    codes = [c.strip() for c in a.codes.split(",") if c.strip()]
    if a.file and not codes:
        with open(a.file, encoding="utf-8-sig") as f:
            codes = [x.strip() for x in f if x.strip()]
    if not codes:
        print("没有给代码", file=sys.stderr)
        return 2

    end = dt.date.today()
    start = end - dt.timedelta(days=max(30, a.days))
    s8, e8 = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    results = []
    for i, raw in enumerate(codes, 1):
        code6 = norm6(raw)
        rec = {"code": raw, "code6": code6, "name": "", "level": "ok",
               "hits": [], "notices": 0, "fin": {}}
        if not code6:
            rec["level"] = "unknown"
            rec["error"] = "代码无法识别"
            results.append(rec)
            continue
        try:
            hits, n = scan_notices(code6, s8, e8)
            rec["hits"].extend(hits)
            rec["notices"] = n
        except Exception as e:
            rec["error"] = f"公告: {type(e).__name__}: {e}"
        if not a.no_fin:
            try:
                fin, fhits = scan_finance(code6)
                rec["fin"] = fin
                rec["hits"].extend(fhits)
            except Exception as e:
                rec["fin"] = {"error": f"{type(e).__name__}: {e}"}
        if exclude:                                   # 人工放过某些类别
            rec["hits"] = apply_exclude(rec["hits"], exclude)
            rec["excluded"] = exclude
        rec["level"] = level_of(rec["hits"]) if rec["hits"] else (
            "unknown" if rec.get("error") else "ok")
        results.append(rec)
        print(f"[{i}/{len(codes)}] {raw} 公告{rec['notices']}条 命中{len(rec['hits'])} → {rec['level']}",
              flush=True)

    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print("已写出:", a.out)
    else:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
