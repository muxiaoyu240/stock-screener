# -*- coding: utf-8 -*-
"""
verdict_engine_v2.py —— 「风险排查 + AI 个股分析」综合裁决引擎（v2）

职责：
1. 门控：AI 个股分析有存档、风险排查有记录，缺一判「待补」，不出可买 / 禁买；
2. 因素归并去重：排查命中 + 三块 AI agent 的 verdict.risks，按「类别 + 关键词」
   归一，同一件事（如经营现金流为负）只保留一条，来源叠加标注「排查 + AI」；
3. 人工复核：复核存档里被标记 excluded 的不利因素不计扣分，原始排查 / AI 报告不动；
4. 综合打分 → 可买 / 观望 / 禁买 / 待补 四档结论。

打分口径（v2，沿用 v1）：
  基础分 100；致命项未排除每条 −25；注意项未排除每条 −8；
  财务评级 优 +10 / 良 +5；AI 三块 verdict good +6 / neutral 0 / risk −6；
  利好每条 +2，封顶 +10。

分档（v2 改为分数主导，注意项只通过扣分体现，不再因「还有注意项」强制观望）：
  禁买 avoid   ＝ 存在未排除致命项，或总分 < 50；
  观望 watch   ＝ 无未排除致命项，总分 50–69；
  可买 buy     ＝ 无致命项，总分 ≥ 70；
  待补 pending ＝ 门控不齐（缺 AI 存档或缺排查记录）。

条目链接字段：
  urls        公告原文链接列表（排查 hits.url 透传，去重叠加）；空列表表示无原文；
  agent_block 来源 agent 块键（tech/basic/noticeagent），界面据此跳 AI 个股分析页。

复核存档：``out/裁决/复核/<code6>.json``
    {code, name, updated_at, items: {<item_id>: {status: keep|excluded, note, updated_at}}}

用法（引擎纯函数，不依赖界面）：
    import verdict_engine_v2 as ve
    result = ve.evaluate(bundle)
    review = ve.load_review(code6)
"""
import datetime as dt
import json
import os
import re

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REVIEW_DIR = os.path.join(BASE_DIR, "out", "裁决", "复核")

# ---------------------------------------------------------------------------
# 类别归并：关键词 → 类别 tag。同 level 同 tag 的不利因素合并为一条。
# 顺序即优先级：更具体的类别放前面。
# ---------------------------------------------------------------------------
CATEGORY_RULES = [
    ("loss",          ["亏损", "扣非", "净利润为负", "财报亏损", "净利为负"]),
    ("cashflow",      ["现金流", "现金含量", "经营现金"]),
    ("debt",          ["负债", "杠杆", "偿债", "流动比率", "速动比率"]),
    ("ar",            ["应收", "回款", "回收偏慢"]),
    ("inv",           ["存货", "去化", "周转偏慢"]),
    ("goodwill",      ["商誉"]),
    ("growth_profit", ["净利同比", "净利润同比", "盈利下滑", "利润下滑",
                       "净利润大幅下滑", "净利同比下滑"]),
    ("growth_rev",    ["营收", "收入端", "营收大幅下滑", "营收同比"]),
    ("pledge",        ["质押", "冻结", "查封", "拍卖"]),
    ("reduce",        ["减持", "解禁"]),
    ("lawsuit",       ["诉讼", "仲裁", "处罚", "立案", "违规", "调查",
                       "失信", "造假", "非标", "审计", "退市", "ST", "风险警示"]),
    ("guarantee",     ["担保"]),
    ("related",       ["关联交易", "重组", "并购", "收购", "资产注入"]),
    ("inquiry",       ["问询", "监管", "关注函", "监管函"]),
    ("tech_break",    ["跌破", "破线", "站上"]),
    ("tech_fund",     ["资金净流出", "主力净流出", "资金净流入"]),
    ("tech_pattern",  ["回踩", "缩量", "放量", "冲高回落", "滞涨", "形态"]),
]

CAT_LABEL = {
    "loss": "亏损 / 利润", "cashflow": "现金流", "debt": "负债偿债",
    "ar": "应收回款", "inv": "存货周转", "goodwill": "商誉",
    "growth_profit": "利润成长", "growth_rev": "营收成长",
    "pledge": "质押冻结", "reduce": "减持解禁", "lawsuit": "诉讼处罚合规",
    "guarantee": "对外担保", "related": "关联交易重组", "inquiry": "问询监管",
    "tech_break": "技术破位", "tech_fund": "资金流向", "tech_pattern": "技术形态",
    "other": "其它",
}

# 致命 / 注意 关键词到 level 的兜底（排查 hits 已带 kind，agent verdict 已带 level）
FATAL_WORDS = BAD_WORDS = {"ST", "退市", "立案", "调查", "处罚", "违规", "冻结",
                           "查封", "拍卖", "破产", "违约", "审计", "非标", "造假",
                           "失信", "亏损", "财报亏损"}


def _tag(text):
    s = str(text or "")
    for tag, kws in CATEGORY_RULES:
        for kw in kws:
            if kw in s:
                return tag
    return "other"


def _norm6(code):
    c = str(code or "").strip().lower().replace(".", "")
    for p in ("sh", "sz", "bj"):
        if c.startswith(p):
            c = c[2:]
    return re.sub(r"\D", "", c)[-6:].rjust(6, "0") if re.search(r"\d", c) else ""


# ---------------------------------------------------------------------------
# 复核存档读写
# ---------------------------------------------------------------------------
def review_path(code6):
    return os.path.join(REVIEW_DIR, _norm6(code6) + ".json")


def load_review(code6):
    """返回 {item_id: {status, note, updated_at}}；无档 / 异常返回 {}。"""
    p = review_path(code6)
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items") or {}
        return {k: v for k, v in items.items() if isinstance(v, dict)}
    except Exception:
        return {}


def save_review(code6, name, items):
    """items: {item_id: {status, note, updated_at}}；落盘复核存档。"""
    os.makedirs(REVIEW_DIR, exist_ok=True)
    p = review_path(code6)
    data = {"code": _norm6(code6), "name": name or "",
            "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "items": items}
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return p


# ---------------------------------------------------------------------------
# 因素抽取
# ---------------------------------------------------------------------------
def _agent_verdict(block):
    """从一块 agent 结果取 verdict；旧存档缺 verdict 返回 None。"""
    if not isinstance(block, dict):
        return None
    v = block.get("verdict")
    if isinstance(v, dict) and isinstance(v.get("risks"), list):
        return v
    return None


def _collect_risks(bundle):
    """归并排查命中 + 三块 AI verdict.risks → 去重后的风险条目列表。

    返回 [{id, level, category, cat_label, item, basis, sources, agent_block, urls}]
    level: fatal / warn；sources: 来源标签列表；urls: 公告原文链接去重列表。
    """
    merged = {}  # key=level:category → item
    order = []

    def add(level, item, basis, source, agent_block="", url=""):
        tag = _tag(item + " " + basis)
        key = f"{level}:{tag}"
        if key not in merged:
            merged[key] = {"id": key, "level": level, "category": tag,
                           "cat_label": CAT_LABEL.get(tag, "其它"),
                           "item": item, "basis": basis, "sources": [],
                           "agent_block": agent_block, "urls": []}
            order.append(key)
        rec = merged[key]
        if source not in rec["sources"]:
            rec["sources"].append(source)
        if url and url not in rec["urls"]:
            rec["urls"].append(url)
        # 保留更严重 / 更长的描述作为条目文本
        if len(str(item)) > len(rec["item"]):
            rec["item"] = item
        if basis and not rec["basis"]:
            rec["basis"] = basis

    # 1) 风险排查记录
    rec = bundle.get("rec")
    if isinstance(rec, dict):
        for h in (rec.get("hits") or []):
            kind = h.get("kind") or ("bad" if _is_fatal(h) else "warn")
            level = "fatal" if kind == "bad" else "warn"
            words = h.get("words") or [h.get("why", "")]
            item = h.get("text") or "/".join([w for w in words if w]) or "公告命中"
            add(level, item, h.get("why", ""), "风险排查", "排查",
                h.get("url", ""))

    # 2) 三块 AI agent verdict.risks
    ai = bundle.get("ai") or {}
    block_label = {"tech": "AI技术面", "basic": "AI基本面", "noticeagent": "AI公告"}
    for blk_key, label in block_label.items():
        v = _agent_verdict(ai.get(blk_key))
        if not v:
            continue
        for r in (v.get("risks") or []):
            level = r.get("level") if r.get("level") in ("fatal", "warn") else "warn"
            add(level, r.get("item", ""), r.get("basis", ""), label, blk_key,
                r.get("url", ""))

    return [merged[k] for k in order]


def _is_fatal(hit):
    words = hit.get("words") or [hit.get("why", "")]
    return any(w in FATAL_WORDS for w in words if w)


def _collect_positives(bundle):
    """归并三块 AI verdict.positives + 排查 / 公告利好条目。"""
    merged, order = {}, []

    def add(item, basis, source):
        tag = _tag(item + " " + basis)
        key = f"pos:{tag}:{item[:12]}"
        if key not in merged:
            merged[key] = {"item": item, "basis": basis, "sources": []}
            order.append(key)
        if source not in merged[key]["sources"]:
            merged[key]["sources"].append(source)

    ai = bundle.get("ai") or {}
    block_label = {"tech": "AI技术面", "basic": "AI基本面", "noticeagent": "AI公告"}
    for blk_key, label in block_label.items():
        v = _agent_verdict(ai.get(blk_key))
        if not v:
            continue
        for p in (v.get("positives") or []):
            add(p.get("item", ""), p.get("basis", ""), label)

    # 公告利好（notices.pos 或 noticeagent facts.pos）
    notices = bundle.get("notices") or {}
    for p in (notices.get("pos") or []):
        grp = "/".join(p.get("group") or [])
        add(p.get("text", ""), grp, "公告利好")

    return [merged[k] for k in order]


# ---------------------------------------------------------------------------
# 主裁决
# ---------------------------------------------------------------------------
def evaluate(bundle):
    code6 = _norm6(bundle.get("code"))
    name = bundle.get("name", "")
    review = bundle.get("review") or {}

    # 门控
    ai_done = bool(bundle.get("ai_done"))
    risk_done = bool(bundle.get("risk_done"))
    missing = []
    if not ai_done:
        missing.append("待补 AI 个股分析")
    if not risk_done:
        missing.append("待补风险排查")

    risks = _collect_risks(bundle)
    positives = _collect_positives(bundle)

    # 复核状态挂到风险条目
    for r in risks:
        rv = review.get(r["id"]) or {}
        r["review"] = {"status": rv.get("status", "keep"), "note": rv.get("note", "")}

    # 未排除 = keep；excluded 不计分
    open_risks = [r for r in risks if r["review"]["status"] != "excluded"]
    fatal_open = [r for r in open_risks if r["level"] == "fatal"]
    warn_open = [r for r in open_risks if r["level"] == "warn"]
    excluded = [r for r in risks if r["review"]["status"] == "excluded"]

    score = 100
    detail = [{"label": "基础分", "delta": 100}]

    for r in fatal_open:
        score -= 25
        detail.append({"label": f"致命：{r['item']}", "delta": -25})
    for r in warn_open:
        score -= 8
        detail.append({"label": f"注意：{r['item']}", "delta": -8})

    # 财务评级加减分
    fin_grade = bundle.get("fin_grade") or ""
    if fin_grade == "优":
        score += 10
        detail.append({"label": "财务评级 优", "delta": 10})
    elif fin_grade == "良":
        score += 5
        detail.append({"label": "财务评级 良", "delta": 5})

    # AI 三块 verdict 档位加减分
    ai = bundle.get("ai") or {}
    block_label = {"tech": "AI技术面", "basic": "AI基本面", "noticeagent": "AI公告"}
    ai_scores = {}
    for blk_key, label in block_label.items():
        v = _agent_verdict(ai.get(blk_key))
        if not v:
            ai_scores[blk_key] = {"verdict": "unknown", "score": None, "label": label}
            continue
        vd = v.get("verdict", "neutral")
        ai_scores[blk_key] = {"verdict": vd, "score": v.get("score"), "label": label}
        if vd == "good":
            score += 6
            detail.append({"label": f"{label} 偏正面", "delta": 6})
        elif vd == "risk":
            score -= 6
            detail.append({"label": f"{label} 偏风险", "delta": -6})

    # 利好每条 +2，封顶 +10
    pos_bonus = min(10, 2 * len(positives))
    if pos_bonus:
        score += pos_bonus
        detail.append({"label": f"利好 {len(positives)} 条", "delta": pos_bonus})

    score = max(0, min(100, round(score)))

    # 分档（v2 分数主导：注意项只扣分，不强制压观望）
    if not (ai_done and risk_done):
        verdict, label = "pending", "待补"
    elif fatal_open or score < 50:
        verdict, label = "avoid", "禁买"
    elif score < 70:
        verdict, label = "watch", "观望"
    else:
        verdict, label = "buy", "可买"

    summary = (f"总分 {score}；未排除致命 {len(fatal_open)} 项、注意 {len(warn_open)} 项；"
               f"已排除 {len(excluded)} 项；利好 {len(positives)} 条。")

    return {
        "code": code6, "name": name,
        "gate": {"ai_done": ai_done, "risk_done": risk_done, "missing": missing},
        "risks": risks, "positives": positives,
        "open_fatal": [r["id"] for r in fatal_open],
        "open_warn": [r["id"] for r in warn_open],
        "excluded": [r["id"] for r in excluded],
        "score": score, "score_detail": detail,
        "ai_scores": ai_scores, "fin_grade": fin_grade,
        "verdict": verdict, "verdict_label": label, "summary": summary,
    }


if __name__ == "__main__":
    # 离线自检样例
    demo = {
        "code": "sh600993", "name": "马应龙",
        "ai_done": True, "risk_done": True, "fin_grade": "良",
        "ai": {"tech": {"verdict": {"verdict": "good", "score": 72,
                "risks": [], "positives": [{"item": "站上20日均线", "basis": ""}]}},
               "basic": {"verdict": {"verdict": "neutral", "score": 60,
                "risks": [{"item": "经营现金流为负", "level": "warn", "basis": ""}],
                "positives": []}},
               "noticeagent": {"verdict": {"verdict": "good", "score": 75,
                "risks": [], "positives": []}}},
        "rec": {"hits": [{"kind": "warn", "text": "经营现金流量净额为负",
                           "why": "经营现金流为负", "words": ["经营现金流为负"]}]},
        "notices": {"pos": [{"text": "分红派息", "group": ["分红派息"]}]},
        "review": {},
    }
    res = evaluate(demo)
    print(json.dumps(res, ensure_ascii=False, indent=1))
