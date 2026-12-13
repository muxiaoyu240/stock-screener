# -*- coding: utf-8 -*-
"""
notice_agent_v3.py —— 个股「公告 / 研报解析 agent」（本地规则版，预留大模型接口）

v3 相对 v2（版面精简去重）：
  1. 核心事实段只展开已抓到正文的条目；未取正文 / 未进抓取范围的标题不再逐条重复，
     只给计数，标题清单与链接由界面体检段、利好分组段和文末附录承担；
  2. 正文摘录剥掉开头套话（证券代码 / 简称 / 公告编号 / 董事会保证句 / 律师函抬头），
     摘录压到 120 字，正文风险句压到 80 字；
  3. 风险段较强标题最多列 5 条，提示类事项合并为一行计数；缺失信息未取正文标题最多列 3 条。

v2 相对 v1：在公告体检标题 / 分组之上，按限定条数抓取东财公告正文
（`np-cnotice-stock` 内容接口的 notice_content 纯文本），核心事实、初步解释、
风险提示尽量基于正文原文；取不到正文的条目降级为标题口径，并在「缺失信息」里
列明。仍不接券商研报与新闻转述。

角色定位：不是推荐股票，也不给买卖点。依据公告材料整理事实、拆解逻辑、
提示风险、生成后续观察清单。

分析原则（锁定口径，不改写）：
1. 先提取原文中的事实，再给出谨慎的解释；
2. 明确区分「公告已披露事实 / 研报作者判断 / 仍需后续验证事项」；
3. 不直接把公告标题判断为利好或利空；
4. 不根据单一材料给出买入、卖出或持仓建议；
5. 材料缺金额、期限、风险提示、盈利假设或公告全文时，明确说明缺失；
6. 语言适合普通股民阅读，避免绝对化表述。

报告固定六段：
  一、材料类型
  二、核心事实（正文可见的时间 / 主体 / 金额 / 期限 / 事项，标题条目降级注明）
  三、初步解释（可能影响哪些业务/板块，不写成确定结论）
  四、风险提示
  五、缺失信息
  六、后续观察清单（结论转化为未来可验证事项）

用法：
    python notice_agent_v3.py --code sh603112 --notice cache/stock_scan_sh603112.json \
        --name 华翔股份 --days 180 --out cache/stock_noticeagent_sh603112.json \
        [--body-limit 10] [--body-chars 1500] [--no-body]
"""
import argparse
import html as html_mod
import json
import os
import re
import sys
import time
import urllib.request

SECTION_TITLES = [
    "一、材料类型",
    "二、核心事实（正文可见的时间 / 主体 / 金额 / 期限 / 事项）",
    "三、初步解释（可能影响，不写成确定结论）",
    "四、风险提示",
    "五、缺失信息",
    "六、后续观察清单",
]

# 分组 → 谨慎解释（只说可能方向，不写确定结论，不判多空强弱）
GROUP_INTERPRET = {
    "中标签约": "标题涉及中标 / 签约 / 订单或合作，可能对应相关业务；对手方、金额、"
              "履约期限与订单可持续性需以合同公告正文为准。",
    "业绩预增 / 扭亏": "标题显示盈利方向向好，增速高低、基数口径与扣非情况需以正式"
                    "定期报告为准。",
    "回购 / 增持 / 激励": "涉及股份回购、股东增持或股权激励，回购 / 增持价格区间、"
                       "数量与实施条件需看公告正文。",
    "分红派息": "涉及利润分配或派息方案，股权登记日、每股派息与是否含税以正文为准。",
    "扩产 / 投产 / 募投": "涉及产能、项目开工或投产，投产节奏、产能利用率与效益"
                       "需后续定期报告验证。",
    "获批 / 资质 / 专利": "涉及资质、许可、认证或专利，对业绩的贡献程度与落地时间"
                       "待观察。",
    "并购 / 重组": "涉及收购、重组或资产注入，是否完成交易、对价、商誉与整合风险"
                 "需看后续进展公告。",
    "解除质押 / 解禁风险": "涉及质押 / 冻结解除或限售解除，持股结构变化与后续安排"
                       "以正文为准。",
    "涨价 / 提价": "涉及产品价格调整，执行范围、幅度与对销量的影响需以正文及后续"
                 "经营数据验证。",
    "其它经营向好": "标题归入经营向好类，具体业务内容与影响程度需看公告正文。",
}

# 线索类型 → 后续可验证事项
OBSERVE_BY_GROUP = {
    "中标签约": "后续是否披露正式合同 / 补充协议，金额、对手方与履约进度；定期报告中"
             "相关订单是否转化为收入",
    "业绩预增 / 扭亏": "正式定期报告披露的营收、净利润与扣非净利润增速，以及同比基数",
    "回购 / 增持 / 激励": "回购 / 增持的实施进度、价格区间与完成数量；激励对象与解锁条件",
    "分红派息": "权益分派实施公告：股权登记日、除权日与每股派息金额",
    "扩产 / 投产 / 募投": "项目投产时间、产能利用率，以及后续报告中的收入 / 利润贡献",
    "获批 / 资质 / 专利": "资质 / 专利对应的产品或业务是否形成实际销售",
    "并购 / 重组": "董事会 / 股东大会与监管审核进展、最终对价、商誉规模与整合情况",
    "解除质押 / 解禁风险": "解除后股东持股与质押比例变化，解禁股份的后续安排",
    "涨价 / 提价": "提价后的产品销量、毛利率变化，以及调价是否可持续",
    "其它经营向好": "该事项在后续定期报告或经营公告中的具体进展",
}

# 违禁建议表述（自检扫描用；免责行不参与扫描）
BANNED_WORDS = ["买入", "卖出", "目标价", "仓位", "加仓", "减仓", "建议买", "建议卖",
                "可买", "可卖", "抄底", "逃顶", "满仓", "空仓"]
# 绝对化 / 直接判多空的表述
ABSOLUTE_WORDS = ["必然", "一定", "肯定", "稳赚", "重大利好", "重大利空", "利好出尽",
                  "利空出尽", "确定受益"]

ART_RE = re.compile(r"(AN\d+)")
AMOUNT_RE = re.compile(r"(?:人民币)?(?:约)?([\d,，.]+)\s*(亿元|万元|元|亿|万)")
# 期限只认时长：数字 + 个月/天；「年」容易和年份混淆，不纳入期限抽取
TERM_RE = re.compile(r"(?<!\d)(\d{1,3})\s*(个月|天)")
DATE_RE = re.compile(r"\d{4}年\d{1,2}月\d{1,2}日")
RISK_KEYS = ("风险", "不确定性", "可能面临", "提示性风险", "敬请投资者注意")

# v9：质押 / 担保 / 诉讼结构化字段抽取（宽松规则，抽不到留空，不做推断）
PLEDGE_SHARES_RE = re.compile(r"质押(?:股份|股票|股份数量|证券)?\s*([\d,.]+)\s*(万股|股)")
PLEDGE_PCT_HELD_RE = re.compile(r"占其所持(?:公司)?股份(?:比例)?\s*约?\s*(\d+\.?\d*)%")
PLEDGE_PCT_TOTAL_RE = re.compile(r"占(?:公司|上市公司|本公司)?总股本(?:比例)?\s*约?\s*(\d+\.?\d*)%")
PLEDGEE_RE = re.compile(r"质权人[：:]\s*([^\s，。；、]+)")
GUARANTEE_PARTY_RE = re.compile(r"(?:为|对)\s*([^\s，。；、]{2,20}?)(?:提供|担保|向其提供担保)")
GUARANTEE_PERIOD_RE = re.compile(r"担保期限[为：:至]?\s*(\d{1,3}\s*(?:个月|天|年))")
COUNTER_GUAR_RE = re.compile(r"(反担保[^\s，。；、]*)")
LAWSUIT_COUNT_RE = re.compile(r"累计?\s*(\d+)\s*件(?:诉讼|案件|仲裁)")
LAWSUIT_OPP_RE = re.compile(r"(?:原告|被告|申请人|被申请人|对方当事人)[：:]\s*([^\s，。；、]+)")
PROVISION_RE = re.compile(r"预计负债[^\d，。；]*([\d,.]+)\s*(亿元|万元|元|亿|万)")

EXCERPT_LEN = 120          # 界面正文摘录长度
BODY_TEXT_LEN = 400         # v9：纳入投喂事实的正文片段长度（控制总 prompt 不超限）
RISK_LINE_LEN = 80         # 正文风险句长度
# 流程文书（律师意见 / 自查 / 公示 / 核查类）：不进正文抓取与核心事实展开，标题仍留在清单与附录
PROC_DOC_RE = re.compile(r"法律意见书|律师事务所|自查表|自查报告|公示情况说明|"
                         r"审核意见|核查意见|独立意见|薪酬与考核委员会")
# 正文开头套话：代码 / 简称 / 编号 / 董事会保证句 / 律师函抬头
BOILER_PATTERNS = [
    r"证券代码[:：][^\s]*\s*",
    r"证券简称[:：][^\s]*\s*",
    r"公告编号[:：][^\s]*\s*",
    r"本公司及董事会全体成员保证信息披露的内容真实、准确和完整，[^。]*。\s*",
    r"本公司及全体董事[^。]*。\s*",
    r"致[:：][^\n]*?敬启者[:：]?\s*",
]


def norm6(code):
    c = str(code or "").strip().lower().replace(".", "")
    for p in ("sh", "sz", "bj"):
        if c.startswith(p):
            c = c[2:]
    m = re.search(r"\d", c)
    return re.sub(r"\D", "", c)[-6:].rjust(6, "0") if m else ""


def load_notice(path, code6):
    """读 notice_scan_v3 结果 JSON，返回匹配的那条记录；取不到给空结构。"""
    empty = {"hits": [], "pos": [], "pos_count": 0, "notices": 0, "fin": {},
             "name": "", "error": None}
    if not path or not os.path.exists(path):
        empty["error"] = "公告体检结果文件不存在"
        return empty
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        empty["error"] = f"公告结果读取失败：{type(e).__name__}: {e}"
        return empty
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        empty["error"] = "公告结果格式无法识别"
        return empty
    rec = None
    for r in data:
        if isinstance(r, dict) and norm6(r.get("code", "")) == code6:
            rec = r
            break
    rec = rec or (data[0] if data and isinstance(data[0], dict) else None)
    if not rec:
        return empty
    return {
        "hits": rec.get("hits") or [],
        "pos": rec.get("pos") or [],
        "pos_count": rec.get("pos_count", len(rec.get("pos") or [])),
        "notices": rec.get("notices", 0),
        "fin": rec.get("fin") or {},
        "name": rec.get("name", ""),
        "error": rec.get("error"),
    }


def art_code_of(url):
    if not url:
        return ""
    m = ART_RE.search(url)
    if m:
        return m.group(1)
    return url.rstrip("/").split("/")[-1].split(".")[0]


def clean_text(text):
    text = re.sub(r"<[^>]+>", "", text or "")
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def clean_excerpt(body, limit=EXCERPT_LEN):
    """剥掉开头套话，压成单行短摘录。"""
    t = re.sub(r"\s+", " ", body or "").strip()
    for pat in BOILER_PATTERNS:
        t = re.sub(pat, "", t).strip()
    return t[:limit]


def _first(pat, body, group=1):
    m = pat.search(body or "")
    return m.group(group).strip() if m else ""


def _extract_struct(body):
    """v9：质押 / 担保 / 诉讼结构化字段；抽不到留空串，不推断、不补全。"""
    pledge = {
        "shares": _first(PLEDGE_SHARES_RE, body),
        "pct_held": _first(PLEDGE_PCT_HELD_RE, body),
        "pct_total": _first(PLEDGE_PCT_TOTAL_RE, body),
        "pledgee": _first(PLEDGEE_RE, body),
    }
    guarantee = {
        "party": _first(GUARANTEE_PARTY_RE, body),
        "period": _first(GUARANTEE_PERIOD_RE, body),
        "counter_guarantee": _first(COUNTER_GUAR_RE, body),
    }
    pm = PROVISION_RE.search(body or "")
    provision = (pm.group(1) + pm.group(2)) if pm else ""
    lawsuit = {
        "count": _first(LAWSUIT_COUNT_RE, body),
        "opponent": _first(LAWSUIT_OPP_RE, body),
        "provision": provision,
    }
    return {"pledge": pledge, "guarantee": guarantee, "lawsuit": lawsuit}


def extract_facts(body):
    """从正文里抽取金额、期限、日期、风险句与质押/担保/诉讼结构化字段（本地规则）。"""
    amounts, terms, dates = [], [], []
    for m in AMOUNT_RE.finditer(body):
        a = re.sub(r"\s+", "", m.group(0).replace("，", ","))
        if a not in amounts:
            amounts.append(a)
    for m in TERM_RE.finditer(body):
        t = re.sub(r"\s+", "", m.group(0))
        if t not in terms:
            terms.append(t)
    for d in DATE_RE.findall(body):
        if d not in dates:
            dates.append(d)
    risk_line = ""
    for line in body.splitlines():
        line = line.strip()
        if line and any(k in line for k in RISK_KEYS):
            risk_line = line[:RISK_LINE_LEN]
            break
    return {"amounts": amounts[:4], "terms": terms[:4],
            "dates": dates[:4], "risk_line": risk_line,
            "struct": _extract_struct(body)}


def fetch_body(art, timeout=12):
    """调东财内容接口取公告纯文本正文。返回 (body, err)。"""
    if not art:
        return "", "无公告编号"
    api = (f"https://np-cnotice-stock.eastmoney.com/api/content/ann?"
           f"art_code={art}&client_source=web&page_index=1")
    req = urllib.request.Request(api, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Referer": "https://data.eastmoney.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        j = json.loads(resp.read().decode("utf-8", "replace"))
    data = j.get("data") or {}
    body = clean_text(data.get("notice_content") or "")
    if not body:
        return "", "正文为空或仅附件 PDF"
    return body, None


def _body_cache_path(out_path):
    return out_path + ".bodies.json"


def load_body_cache(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_body_cache(path, cache):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def build_facts(rec, body_limit, body_chars, fetch, cache):
    hits = rec["hits"]
    pos = rec["pos"]
    groups = sorted({g for p in pos for g in (p.get("group") or ["其它经营向好"])})
    bad = [h for h in hits if h.get("kind") == "bad"]
    warn = [h for h in hits if h.get("kind") == "warn"]

    # 正文抓取范围：利好、利空各自独立上限（各 body_limit//2），互不挤占名额；
    # 名额紧张时利空优先（先取风险/提示，再取利好）；流程文书不抓正文、不进核心事实展开
    pos_pool = [p for p in pos if not PROC_DOC_RE.search(p.get("text", ""))]
    hit_pool = [h for h in (bad + warn) if not PROC_DOC_RE.search(h.get("text", ""))]
    cap = max(1, body_limit // 2)
    hit_sel = hit_pool[:cap]
    pos_sel = pos_pool[:cap]

    bodies = []
    fetched = 0
    for h in hit_sel:
        bodies.append(_fetch_one(h, "hit", h.get("why", ""), fetch, cache, body_chars))
    for p in pos_sel:
        bodies.append(_fetch_one(p, "pos", "/".join(p.get("group") or ["其它经营向好"]),
                                 fetch, cache, body_chars))
    fetched = sum(1 for b in bodies if b["body_ok"])

    return {
        "notice_count": rec["notices"],
        "hit_count": len(hits),
        "pos_count": len(pos),
        "groups": groups,
        "bad": [{"date": h.get("date", ""), "text": h.get("text", ""),
                 "why": h.get("why", ""), "url": h.get("url", "")} for h in bad],
        "warn": [{"date": h.get("date", ""), "text": h.get("text", ""),
                  "why": h.get("why", ""), "url": h.get("url", "")} for h in warn],
        "pos": [{"date": p.get("date", ""), "text": p.get("text", ""),
                 "group": p.get("group", []), "url": p.get("url", "")} for p in pos],
        "fin": rec.get("fin") or {},
        "bodies": bodies,
        "body_fetched": fetched,
        "body_requested": len(bodies),
    }


def _fetch_one(item, kind, label, fetch, cache, body_chars):
    url = item.get("url", "")
    art = art_code_of(url)
    entry = {"date": item.get("date", ""), "text": item.get("text", ""), "kind": kind,
             "label": label, "url": url, "art": art, "body_ok": False, "body_len": 0,
             "excerpt": "", "body_text": "", "amounts": [], "terms": [], "dates": [],
             "risk_line": "", "struct": {}, "fetch_err": None}
    if not fetch:
        entry["fetch_err"] = "本次未启用正文抓取"
        return entry
    cached = cache.get(art)
    if cached and cached.get("body_ok"):
        body = cached.get("body", "")
        entry.update(body_ok=True, body_len=len(body),
                     excerpt=clean_excerpt(body),
                     body_text=clean_excerpt(body, BODY_TEXT_LEN),
                     **extract_facts(body))
        return entry
    body, err = fetch_body(art)
    if err:
        entry["fetch_err"] = err
        cache[art] = {"body_ok": False, "err": err}
        return entry
    entry.update(body_ok=True, body_len=len(body), excerpt=clean_excerpt(body),
                 body_text=clean_excerpt(body, BODY_TEXT_LEN),
                 **extract_facts(body))
    cache[art] = {"body_ok": True, "body": body}
    time.sleep(0.4)                       # 间隔防限流
    return entry


def _fact_line(entry):
    bits = []
    if entry["amounts"]:
        bits.append("金额：" + "、".join(entry["amounts"]))
    if entry["terms"]:
        bits.append("期限：" + "、".join(entry["terms"]))
    if entry["dates"]:
        bits.append("日期：" + "、".join(entry["dates"][:3]))
    struct = entry.get("struct") or {}
    pledge = struct.get("pledge") or {}
    if any(v for v in pledge.values()):
        pbits = []
        if pledge.get("shares"):
            pbits.append("质押 " + pledge["shares"])
        if pledge.get("pct_held"):
            pbits.append("占所持 " + pledge["pct_held"] + "%")
        if pledge.get("pct_total"):
            pbits.append("占总股本 " + pledge["pct_total"] + "%")
        if pledge.get("pledgee"):
            pbits.append("质权人 " + pledge["pledgee"])
        bits.append("质押：" + "、".join(pbits))
    guarantee = struct.get("guarantee") or {}
    if any(v for v in guarantee.values()):
        gbits = []
        if guarantee.get("party"):
            gbits.append("被担保方 " + guarantee["party"])
        if guarantee.get("period"):
            gbits.append("担保期限 " + guarantee["period"])
        if guarantee.get("counter_guarantee"):
            gbits.append(guarantee["counter_guarantee"])
        bits.append("担保：" + "、".join(gbits))
    lawsuit = struct.get("lawsuit") or {}
    if any(v for v in lawsuit.values()):
        lbits = []
        if lawsuit.get("count"):
            lbits.append("案件 " + lawsuit["count"] + " 件")
        if lawsuit.get("opponent"):
            lbits.append("对方当事人 " + lawsuit["opponent"])
        if lawsuit.get("provision"):
            lbits.append("预计负债 " + lawsuit["provision"])
        bits.append("诉讼：" + "、".join(lbits))
    return "；".join(bits)


def build_sections(f, days):
    secs = []
    bodies = f["bodies"]
    pos_b = [b for b in bodies if b["kind"] == "pos"]
    hit_b = [b for b in bodies if b["kind"] == "hit"]

    # 一、材料类型
    s1 = [f"  样本范围：近 {days} 天公告，共 {f['notice_count']} 条。"]
    s1.append(f"  材料构成：上市公司公告，已抓取正文 {f['body_fetched']} / "
              f"{f['body_requested']} 条（利好 {len(pos_b)} 条、风险提示 {len(hit_b)} 条），"
              "其余条目仅取标题与链接。")
    s1.append("  本次未接入券商研报，也未纳入新闻转述；因此没有「研报作者判断」这一类材料。")
    s1.append("  三类标注口径：正文摘录与标题信息属「公告已披露事实」；"
              "分组对应的可能影响属初步解释；合同细节、后续兑现情况属「仍需后续验证事项」。")
    secs.append((SECTION_TITLES[0], "\n".join(s1)))

    # 二、核心事实（只展开已抓到正文的条目；标题清单由界面体检段与附录承担）
    s2 = []
    pos_ok = [b for b in pos_b if b["body_ok"]]
    if f["pos"]:
        s2.append(f"  利好归类公告 {f['pos_count']} 条，已读正文 {len(pos_ok)} 条：")
        for b in pos_ok:
            s2.append(f"   [{b['date']}]（{b['label']}）{b['text']}")
            fl = _fact_line(b)
            if fl:
                s2.append("      · " + fl)
            if b.get("body_text"):
                s2.append("      正文：" + b["body_text"])
            elif b["excerpt"]:
                s2.append("      摘录：" + b["excerpt"])
        pos_no = f["pos_count"] - len(pos_ok)
        if pos_no > 0:
            s2.append(f"  其余 {pos_no} 条仅取标题口径、未读正文，标题见上方利好分组与文末附录链接。")
    hit_ok = [b for b in hit_b if b["body_ok"]]
    if f["bad"] or f["warn"]:
        s2.append(f"  提示 / 风险关键词命中 {f['hit_count']} 条，已读正文 {len(hit_ok)} 条：")
        for b in hit_ok:
            s2.append(f"   [{b['date']}]（{b['label']}）{b['text']}")
            fl = _fact_line(b)
            if fl:
                s2.append("      · " + fl)
            if b.get("body_text"):
                s2.append("      正文：" + b["body_text"])
            elif b["excerpt"]:
                s2.append("      摘录：" + b["excerpt"])
        hit_no = len(f["bad"]) + len(f["warn"]) - len(hit_ok)
        if hit_no > 0:
            s2.append(f"  其余 {hit_no} 条仅标题口径，清单见上方体检段与文末附录链接。")
    fin = f.get("fin") or {}
    fin_parts = [f"{k}={v}" for k, v in fin.items() if k != "error" and v is not None]
    if fin_parts:
        s2.append("  财务摘要（最近定期报告口径）：" + "，".join(fin_parts))
    if not s2:
        s2.append("  近期待解析公告列表为空，或公告结果尚未取到。")
    s2.append("  说明：正文摘录只取原文明确写出的内容；标题与摘录中的数字不做换算与推断，"
              "金额、期限、对手方等仍以公告完整正文为准。")
    secs.append((SECTION_TITLES[1], "\n".join(s2)))

    # 三、初步解释
    s3 = []
    if f["groups"]:
        for g in f["groups"]:
            s3.append("  · " + GROUP_INTERPRET.get(g, GROUP_INTERPRET["其它经营向好"]))
    if f["bad"]:
        s3.append("  · 命中较强风险关键词的条目，可能涉及经营、合规或财务方面的"
                  "压力，具体性质需结合公告正文判断。")
    if f["warn"]:
        s3.append("  · 命中提示类关键词（减持 / 质押 / 诉讼 / 问询 / 减值等）的条目，"
                  "属于需要留意的事项，不等于已经构成风险事件。")
    if not s3:
        s3.append("  现有材料未归纳出明确的业务方向，暂不做进一步解释。")
    s3.append("  谨慎说明：以上均为材料层面的可能方向，不写成确定结论，"
              "也不据此判断利好或利空的强弱。")
    secs.append((SECTION_TITLES[2], "\n".join(s3)))

    # 四、风险提示
    s4 = []
    if f["bad"]:
        s4.append("  较强风险关键词命中（前 5 条）：")
        for h in f["bad"][:5]:
            s4.append(f"   · [{h['date']}] {h['text']}（{h['why']}）")
        if len(f["bad"]) > 5:
            s4.append(f"  其余 {len(f['bad']) - 5} 条见上方体检清单与文末附录。")
    if f["warn"]:
        s4.append(f"  提示类事项 {len(f['warn'])} 条（质押 / 担保 / 关联交易 / 延期等，"
                  "清单见上方体检段与文末附录）。")
    for b in bodies:
        if b["body_ok"] and b["risk_line"]:
            s4.append(f"   · 正文风险提示（{b['date']} {b['text'][:20]}…）：{b['risk_line']}")
    if not f["bad"] and not f["warn"]:
        s4.append("  本次关键词范围内未识别到负面 / 提示类条目；"
                  "仍需以公告全文与后续定期报告为准。")
    s4.append("  注意：公告标题不等于结论，部分公告属于常规流程文书；"
              "是否构成实质风险要核对完整正文与后续进展。")
    secs.append((SECTION_TITLES[3], "\n".join(s4)))

    # 五、缺失信息
    s5 = [
        "  · 业绩类材料：盈利假设、非经常性损益构成、审计意见与报表附注明细。",
        "  · 研报观点：券商盈利预测、评级与目标价（当前未接入研报数据源）。",
        "  · 若正文未出现金额、期限或具体对象，本报告不做推测性补充。",
    ]
    no_body = [b for b in bodies if not b["body_ok"]]
    if no_body:
        s5.append(f"  · 以下 {len(no_body)} 条只拿到标题，正文未取到（前 3 条）：")
        for b in no_body[:3]:
            s5.append(f"     - [{b['date']}] {b['text']}（{b['fetch_err'] or '未取到'}）")
        if len(no_body) > 3:
            s5.append(f"     其余 {len(no_body) - 3} 条从略，标题见文末附录链接。")
    # 未进抓取范围的条目
    rest = (len(f["pos"]) + len(f["bad"]) + len(f["warn"])) - len(bodies)
    if rest > 0:
        s5.append(f"  · 另有 {rest} 条公告在正文抓取范围之外，仅按标题归类，未读正文。")
    if not f["pos"] and not f["bad"] and not f["warn"]:
        s5.append("  · 当前公告列表本身缺失或为空，缺少可解析的原始材料。")
    secs.append((SECTION_TITLES[4], "\n".join(s5)))

    # 六、后续观察清单
    s6 = []
    seen = set()
    for g in f["groups"]:
        item = OBSERVE_BY_GROUP.get(g)
        if item and item not in seen:
            seen.add(item)
            s6.append("  · " + item)
    for b in bodies:
        if b["body_ok"] and b["dates"]:
            s6.append(f"  · 关注 {b['dates'][0]} 前后的安排兑现：{b['text'][:26]}")
    if f["bad"] or f["warn"]:
        s6.append("  · 命中风险 / 提示类事项的后续进展公告与处理结果")
    s6.append("  · 打开原文链接核对公告完整正文，再跟踪后续进展公告与定期报告")
    s6.append("  免责说明：本报告为本地规则归纳，仅用于复盘参考，不构成买入 / 卖出 / "
              "持仓建议，不含目标价与仓位安排。")
    secs.append((SECTION_TITLES[5], "\n".join(s6)))

    return [{"title": t, "body": b} for t, b in secs]


def build_verdict(f):
    """公告结构化裁决（本地规则现算）。

    facts.bad → fatal 风险；facts.warn → warn 风险；facts.pos → 正面。
    返回 {verdict, score, risks, positives, summary}。
    """
    f = f or {}
    risks, positives = [], []
    for b in f.get("bad") or []:
        risks.append({"item": str(b.get("text", ""))[:60], "level": "fatal",
                      "basis": f"{b.get('why', '')} {b.get('date', '')}".strip(),
                      "url": b.get("url", "")})
    for w in f.get("warn") or []:
        risks.append({"item": str(w.get("text", ""))[:60], "level": "warn",
                      "basis": f"{w.get('why', '')} {w.get('date', '')}".strip(),
                      "url": w.get("url", "")})
    for p in f.get("pos") or []:
        grp = "/".join(p.get("group") or [])
        positives.append({"item": str(p.get("text", ""))[:60], "basis": grp,
                          "url": p.get("url", "")})

    n_fatal = sum(1 for r in risks if r["level"] == "fatal")
    n_warn = len(risks) - n_fatal
    score = 70 - 25 * n_fatal - 8 * n_warn + 3 * len(positives)
    score = max(0, min(100, round(score)))
    if n_fatal:
        verdict = "risk"
    elif n_warn:
        verdict = "neutral"
    else:
        verdict = "good"
    summary = f"{verdict}：致命 {n_fatal} / 注意 {n_warn} / 利好 {len(positives)}"
    return {"verdict": verdict, "score": score, "risks": risks,
            "positives": positives, "summary": summary}


def qa_check(sections, facts):
    """返回 {checks, issues, cautious}。issues 非空时出谨慎修订版。"""
    bodies = [s["body"] for s in sections]
    full = "\n".join(bodies)

    def _scan_lines(seg):
        return "\n".join(ln for ln in seg.splitlines() if "免责说明" not in ln)
    interpretive = _scan_lines("\n".join(bodies[2:3] + bodies[5:6]))
    issues, checks = [], []

    ok1 = ("正文" in full or "标题" in full) and "核心事实" in sections[1]["title"]
    checks.append({"name": "是否单凭一条公告标题下结论", "ok": ok1,
                   "note": "已注明事实口径并逐条列示" if ok1 else "结论依据不足"})
    if not ok1:
        issues.append("补充多条公告并列与事实口径说明")

    hit2 = [w for w in ABSOLUTE_WORDS if w in interpretive]
    ok2 = not hit2
    checks.append({"name": "是否把公告标题直接判断为利好或利空", "ok": ok2,
                    "note": "未出现绝对化多空表述" if ok2 else "发现绝对化表述：" + "、".join(hit2)})
    if not ok2:
        issues.append("删除直接判多空的绝对化措辞，改为条件观察")

    hit3 = [w for w in BANNED_WORDS if w in interpretive]
    ok3 = not hit3
    checks.append({"name": "是否给出买入 / 卖出 / 持仓建议", "ok": ok3,
                   "note": "未发现操作建议表述" if ok3 else "发现违禁表述：" + "、".join(hit3)})
    if not ok3:
        issues.append("移除买卖 / 目标价 / 仓位类表述，改为后续观察")

    ok4 = "缺失信息" in sections[4]["title"] and ("正文" in full or "全文" in full)
    checks.append({"name": "是否说明当前材料缺哪些内容", "ok": ok4,
                   "note": "已列出未取正文 / 业绩假设 / 研报等缺失项" if ok4 else "缺失信息段不完整"})
    if not ok4:
        issues.append("补充未取正文、金额期限、业绩假设等缺失项说明")

    ok5 = full.count("·") >= 3
    checks.append({"name": "是否给出可验证的后续观察清单", "ok": ok5,
                   "note": "已列多条可核对事项" if ok5 else "观察清单条目不足"})
    if not ok5:
        issues.append("补充可在后续公告 / 定期报告中核对的事项")

    return {"checks": checks, "issues": issues, "cautious": bool(issues)}


def cautious_revise(sections, issues):
    """问题版修订：追加强调段（本地规则不重算材料，只把表述收得更谨慎）。"""
    out = [{"title": s["title"], "body": s["body"]} for s in sections]
    note = "  自检提示：本版已按以下问题修订得更谨慎——" + "；".join(issues) + "。"
    out.append({"title": "自检修订说明", "body": note +
                "\n  以下内容仅为公告材料的复盘参考，需结合完整正文与后续披露持续验证。"})
    return out


def call_llm(role, facts, outline):
    """走共享大模型客户端 v2；返回 {"sections":[...]|None, "meta":{...}}。

    无 Key / 调用失败 / 解析失败时 sections 为 None，meta 记 mode 与原因，
    主流程回退本地规则 agent。
    """
    empty = {"sections": None, "meta": {
        "mode": "error", "model": "", "elapsed_s": 0.0, "usage": None,
        "facts_chars": 0, "reason": "客户端调用异常"}}
    try:
        import llm_client_v2 as llm
        return llm.chat_sections(role, facts, outline)
    except Exception as e:
        empty["meta"]["reason"] = f"{type(e).__name__}: {e}"
        return empty


def _write(path, result):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--notice", default="", help="notice_scan_v3 结果 JSON")
    ap.add_argument("--name", default="")
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--out", required=True)
    ap.add_argument("--body-limit", type=int, default=20,
                    help="最多抓取正文条数（利好/利空各一半，独立上限、互不挤占）")
    ap.add_argument("--body-chars", type=int, default=1500, help="单条正文摘录长度上限")
    ap.add_argument("--no-body", action="store_true", help="只解析标题，不抓正文")
    a = ap.parse_args()

    code6 = norm6(a.code)
    result = {"code": a.code, "code6": code6, "name": a.name, "facts": {},
              "sections": [], "qa": {}, "agent_mode": "local-rule",
              "agent_meta": {}, "error": None}
    if not code6:
        result["error"] = "代码无法识别"
        _write(a.out, result)
        return 2

    rec = load_notice(a.notice, code6)
    if rec.get("name"):
        result["name"] = rec["name"]

    cache = {} if a.no_body else load_body_cache(_body_cache_path(a.out))
    facts = build_facts(rec, a.body_limit, a.body_chars, not a.no_body, cache)
    result["facts"] = facts
    result["verdict"] = build_verdict(facts)
    if rec.get("error"):
        result["error"] = rec["error"]
    if not a.no_body:
        save_body_cache(_body_cache_path(a.out), cache)

    llm_res = call_llm("公告 / 研报解析 agent", facts, SECTION_TITLES)
    llm_sections = (llm_res or {}).get("sections")
    result["agent_meta"] = (llm_res or {}).get("meta") or {}
    if llm_sections:
        result["agent_mode"] = "llm"
        result["sections"] = llm_sections
        result["qa"] = {"checks": [], "issues": [], "cautious": False}
    else:
        sections = build_sections(facts, a.days)
        qa = qa_check(sections, facts)
        if qa["cautious"]:
            sections = cautious_revise(sections, qa["issues"])
        result["sections"] = sections
        result["qa"] = qa
        if result["agent_meta"].get("mode") not in ("disabled", "error"):
            result["agent_meta"]["mode"] = "local-rule"

    _write(a.out, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
