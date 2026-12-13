# -*- coding: utf-8 -*-
"""
notice_scan_v3.py —— 个股公告/财报体检（v3：负面体检 + 利好公告分类型 + 公告原文链接）

v3 相对 v2 的改动：
1. 每条命中 / 每条利好都带 "url"（东财公告原文链接，点标题就能打开文档）；
2. 新增 "pos"：利好公告按类型分组（中标签约 / 业绩预增 / 回购增持 / 分红 /
   融资扩产 / 获批专利 / 并购重组 / 解除质押冻结 …），只做关键词归类，不下结论；
3. 负面判定逻辑与 v2 完全一致，v2 的调用方式、输出字段向后兼容（多出 pos / url）。

用法：
    python notice_scan_v3.py --codes "sh601288,sz301232" --days 180 --out result.json
    python notice_scan_v3.py --file codes.txt --days 180 --out result.json --exclude "减持/质押"

输出 JSON：[{code, name, level, hits:[{kind,date,text,why,words,url}],
             pos:[{date,text,group,words,url}], pos_count, notices, fin:{...}}, ...]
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

# 利好公告分组：(类别名, 关键词)。只做「按类型归类」，命中即列，不判强弱。
# 顺序即界面上的展示顺序，越靠前越常看。
POS_GROUPS = [
    ("中标签约", ["中标", "中选", "中标通知书", "签订", "签署", "合同",
                 "订单", "战略合作", "框架协议"]),
    ("业绩预增 / 扭亏", ["预增", "业绩快报", "扭亏", "净利润增长", "同比增长",
                        "超预期", "盈利预告", "增盈"]),
    ("回购 / 增持 / 激励", ["回购", "增持", "股权激励", "员工持股", "限制性股票"]),
    ("分红派息", ["分红", "派息", "权益分派", "股息", "利润分配"]),
    ("扩产 / 投产 / 募投", ["扩产", "投产", "产能", "项目开工", "试生产", "达产",
                            "募投", "募集资金投向", "新增产能"]),
    ("获批 / 资质 / 专利", ["获批", "批准", "注册证", "注册证书", "专利",
                            "认证", "许可", "资格", "备案"]),
    ("并购 / 重组", ["收购", "重组", "并购", "资产注入", "注入资产"]),
    ("解除质押 / 解禁风险", ["解除质押", "解除冻结", "解除查封", "解除限售"]),
    ("涨价 / 提价", ["涨价", "提价", "调价", "提价函"]),
    ("其它经营向好", ["新签订单", "新增订单", "产销", "销量增长", "提标",
                      "增资", "获批上市"]),
]
# 纯流程/文书类公告：标题里带这些词的一律不进利好分类（募集说明书、管理制度、
# 董事会/股东大会议案等，关键词撞上就会误报）
POS_NOISE = ["说明书", "管理办法", "管理制度", "章程", "规则", "议案",
             "无需编制", "草案", "征求意见", "认购", "债券", "回复", "函",
             "核查意见", "决议", "通知", "作废", "终止"]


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
    hits, pos = [], []
    if df is None or len(df) == 0:
        return hits, pos, 0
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
        # 利好归类：一条可以同时进多个类别（title 里出现多组关键词）
        # 说明书/管理制度/议案这类流程文书不进利好，避免「募集」「签署」误报
        gnames = []
        if not any(n in title for n in POS_NOISE):
            gnames = [g for g, ws in POS_GROUPS if any(w in title for w in ws)]
        if gnames:
            pos.append({"date": date, "text": title[:80], "group": gnames,
                        "url": url})
    return hits, pos, len(df)


def _num(v):
    try:
        x = float(str(v).replace(",", ""))
        return x
    except Exception:
        return None


def scan_finance(code6):
    """最近一期财务摘要：亏损 / 净利润同比、营收同比大幅下滑"""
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
    latest, prev_year = cols[0], None
    for c in cols[1:]:
        if str(c)[4:] == str(latest)[4:]:      # 同季度的去年
            prev_year = c
            break

    def row_val(name):
        m = df[df["指标"].astype(str) == name]
        if len(m) == 0:
            return None
        return m.iloc[0]

    prof = row_val("归母净利润")
    grow = row_val("归属母公司净利润增长率")
    rev_grow = row_val("营业总收入增长率")
    if prof is not None:
        v = _num(prof.get(latest))
        info["归母净利润"] = v
        info["报告期"] = str(latest)
        if v is not None and v < 0:
            hits.append({"kind": "bad", "date": str(latest),
                         "text": f"{latest} 归母净利润为负（{v:.2f}）",
                         "why": "财报亏损", "words": ["财报亏损"]})
    if grow is not None:
        g = _num(grow.get(latest))
        info["净利润同比%"] = g
        if g is not None and g < -30:
            hits.append({"kind": "warn", "date": str(latest),
                         "text": f"归母净利润同比 {g:.1f}%",
                         "why": "净利润大幅下滑", "words": ["净利润大幅下滑"]})
    if rev_grow is not None:
        rg = _num(rev_grow.get(latest))
        info["营收同比%"] = rg
        if rg is not None and rg < -20:
            hits.append({"kind": "warn", "date": str(latest),
                         "text": f"营业总收入同比 {rg:.1f}%",
                         "why": "营收大幅下滑", "words": ["营收大幅下滑"]})
    return info, hits


# 财报类命中的类别名 → 档位（不在 BAD_WORDS 表里，要单独映射）
FIN_KIND = {"财报亏损": "bad", "净利润大幅下滑": "warn", "营收大幅下滑": "warn"}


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
               "hits": [], "pos": [], "pos_count": 0, "notices": 0, "fin": {}}
        if not code6:
            rec["level"] = "unknown"
            rec["error"] = "代码无法识别"
            results.append(rec)
            continue
        try:
            hits, pos, n = scan_notices(code6, s8, e8)
            rec["hits"].extend(hits)
            rec["pos"] = pos
            rec["pos_count"] = len(pos)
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
        print(f"[{i}/{len(codes)}] {raw} 公告{rec['notices']}条 命中{len(rec['hits'])} "
              f"利好{rec['pos_count']} → {rec['level']}", flush=True)

    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print("已写出:", a.out)
    else:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
