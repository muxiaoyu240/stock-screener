# -*- coding: utf-8 -*-
"""
basic_agent_v4.py —— 个股「公司基本面分析 agent」（v4）

v4 相对 v3：
1. 事实包补齐标识（代码 / 名称 / 行业 / 报告期），并新增「公司概况」块：
   巨潮 ``stock_profile_cninfo`` 取全称 / 简称 / 所属行业 / 主营业务 /
   经营范围 / 上市日期 / 官网，取不到标未取到，不编造；
2. 公告侧不再只吃体检计数：读取公告解析 agent（notice_agent_v4）结果 JSON，
   提炼已读正文的利好 / 风险条目（日期、分组 / 档位、标题、金额、期限、
   摘录、风险句）与样本范围，作为「公告研判」事实块送模型；解析文件缺失
   时回退到体检 JSON 的标题计数；
3. 无 Key / 调用失败仍回退本地规则七段归纳。

相对 v1 的改动（v69）：
1. 同行估值抽样：全行业同行仍统计总数，但只均匀抽取最多 PEER_SAMPLE 只查 PE/PB，
   避免大行业逐只查询耗时过长；
2. 同行估值快照缓存：``out/peer_valuation/<行业>.json`` 按代码留存 PE/PB，
   当日及后续分析直接复用缓存值，只补查缓存里缺的同行；
3. 输出增补 ``peer_total / peer_sampled / peer_cache_hit`` 字段，报告里注明抽样口径。

角色：公司基本面分析 agent。依据已下载的基础数据、K 线等公司资料、同行业比较和
公告文字，整理公司基本面情况。

分析原则（锁定口径，不改写）：
1. 只依据我们下载 / 本次抓到的资料，不编造未提供的数据；
2. 不直接推荐买入 / 卖出任何股票，不给目标价，不给仓位建议；
3. 先描述事实，再给出谨慎判断；
4. 收入、利润、扣非净利润、毛利率、现金流、负债、应收账款、存货、商誉、估值和
   同行业比较必须放在一起看。

输出固定七段：
  一、公司主营业务概括
  二、营业收入与净利润变化
  三、盈利能力分析（毛利率、净利率、ROE、权益净利率）
  四、现金流质量分析（重点比较净利润和经营现金流）
  五、资产负债与潜在风险（负债、应收账款、存货、商誉）
  六、同行业比较（估值和盈利能力处于什么位置）
  七、需要警惕的风险

用法：
    python basic_agent_v2.py --code sh603112 --out cache/basic_sh603112.json
    可选 --notice cache/stock_scan_sh603112.json（复用公告体检结果做摘要，公告 agent 块稍后展开）

输出 JSON：
    {code, code6, name, industry, report_date, facts:{...}, peers:{...},
     notices_summary:{...}, sections:[{title, body}], agent_mode, error}
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 同行抽样上限：大行业也只取这么多只查估值，控制网络耗时与限流面
PEER_SAMPLE = 30


def _base_dir():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_local_finance():
    """本地批量财务库 out\\finance\\latest.csv → {code6: 盈利/成长字段}。

    v7：baostock 取不到本票 PE/PB 时，用这里的 EPS/BPS/净利润做本地估算兜底；
    同行毛利率/ROE 中位数也从本库按同行票集合计算。文件缺失返回空 dict。
    """
    import pandas as pd
    p = os.path.join(_base_dir(), "out", "finance", "latest.csv")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        df = pd.read_csv(p, dtype={"code": str})
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = norm6(r.get("code", ""))
        if not c6:
            continue
        np_ = _num(r.get("net_profit"))
        rev = _num(r.get("revenue"))
        out[c6] = {
            "eps": _num(r.get("eps")),
            "bps": _num(r.get("bps")),
            "net_profit": np_,
            "revenue": rev,
            "gross_margin": _num(r.get("gross_margin")),
            "roe": _num(r.get("roe")),
            "net_margin": (np_ / rev * 100) if (np_ is not None and rev not in (None, 0)) else None,
        }
    return out


def _load_local_basic():
    """静态基础表 out\\stock_basic.csv → {code6: {float_share, industry}}。"""
    import pandas as pd
    p = os.path.join(_base_dir(), "out", "stock_basic.csv")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        df = pd.read_csv(p, dtype=str)
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = norm6(r.get("code", ""))
        if not c6:
            continue
        out[c6] = {"float_share": _num(r.get("float_share")),
                   "industry": str(r.get("industry", "") or "").strip()}
    return out


def _local_close(code6):
    """本地日 K 末行收盘价；取不到返回 None。"""
    try:
        import kline_ind_v1 as ki
        df, _sym, err = ki.load(code6)
        if df is None or len(df) == 0:
            return None
        return _num(df["close"].iloc[-1])
    except Exception:
        return None


def _local_valuation(fin, basic, close):
    """财报库 EPS/BPS/净利润 + 流通股 + 现价本地估算 PE/PB/市值（v7 兜底口径）。

    与 scan_kline_v6 同一套近似口径：PE=现价/EPS，PB=现价/每股净资产，
    总股本≈净利润元/EPS，总市值=总股本×现价，流通市值=流通股×现价。
    EPS≤0 / 净资产≤0 / 净利≤0 留空；估算为期末口径，非严格 TTM。
    """
    est = {"pe_ttm": None, "pb": None, "total_mv_yi": None, "circ_mv_yi": None,
           "pe_source": None, "pb_source": None, "est_note": ""}
    if close is None:
        return est
    eps = fin.get("eps")
    bps = fin.get("bps")
    np_ = fin.get("net_profit")
    fs = basic.get("float_share")
    if eps is not None and eps > 0:
        est["pe_ttm"] = round(close / eps, 2)
        est["pe_source"] = "local_est"
    if bps is not None and bps > 0:
        est["pb"] = round(close / bps, 2)
        est["pb_source"] = "local_est"
    if np_ is not None and eps and eps > 0:
        total_share = np_ / eps
        est["total_mv_yi"] = round(total_share * close / 1e8, 2)
    if fs and fs > 0:
        est["circ_mv_yi"] = round(fs * close / 1e8, 2)
    if est["pe_ttm"] is not None or est["pb"] is not None:
        est["est_note"] = ("PE/PB 为期末财报 EPS/BPS 对现价的本地近似估算，"
                           "非严格 TTM；反推股本与真实股本可能有偏差")
    return est

# ---------------------------------------------------------------------------
# 指标映射：财务摘要指标名 → facts 字段；unit 决定界面格式化方式
#   yi   金额（元 → 亿）
#   pct  百分比
#   x    倍数 / 比率
#   days 周转天数
#   yuan 每股金额（元）
# ---------------------------------------------------------------------------
METRICS = {
    "revenue":              ("营业总收入", "yi"),
    "net_profit":           ("净利润", "yi"),
    "net_profit_deducted":  ("扣非净利润", "yi"),
    "gross_margin":         ("毛利率", "pct"),
    "net_margin":           ("销售净利率", "pct"),
    "roe":                  ("净资产收益率(ROE)", "pct"),
    "roe_avg":              ("净资产收益率_平均", "pct"),
    "roa":                  ("总资产报酬率(ROA)", "pct"),
    "equity_multiplier":    ("权益乘数", "x"),
    "debt_ratio":           ("资产负债率", "pct"),
    "current_ratio":        ("流动比率", "x"),
    "quick_ratio":          ("速动比率", "x"),
    "ocf":                  ("经营现金流量净额", "yi"),
    "ocf_to_np":            ("经营活动净现金/归属母公司的净利润", "x"),
    "goodwill":             ("商誉", "yi"),
    "ar_days":              ("应收账款周转天数", "days"),
    "inv_days":             ("存货周转天数", "days"),
    "revenue_yoy":          ("营业总收入增长率", "pct"),
    "profit_yoy":           ("归属母公司净利润增长率", "pct"),
    "bps":                  ("每股净资产", "yuan"),
    "equity":               ("股东权益合计(净资产)", "yi"),
}

SECTION_TITLES = [
    "一、公司主营业务概括",
    "二、营业收入与净利润变化",
    "三、盈利能力分析（毛利率、净利率、ROE、权益净利率）",
    "四、现金流质量分析（重点比较净利润和经营现金流）",
    "五、资产负债与潜在风险（负债、应收账款、存货、商誉）",
    "六、同行业比较（估值和盈利能力处于什么位置）",
    "七、需要警惕的风险",
]


def norm6(code):
    c = str(code or "").strip().lower().replace(".", "")
    for p in ("sh", "sz", "bj"):
        if c.startswith(p):
            c = c[2:]
    m = re.search(r"\d", c)
    return re.sub(r"\D", "", c)[-6:].rjust(6, "0") if m else ""


def bs_code(code6):
    if code6.startswith(("6", "9")):
        return "sh." + code6
    if code6.startswith(("4", "8")):
        return "bj." + code6
    return "sz." + code6


def _num(v):
    try:
        x = float(str(v).replace(",", ""))
        return None if math.isnan(x) else x
    except Exception:
        return None


def _fmt(v, unit):
    if v is None:
        return "未取到"
    if unit == "yi":
        return f"{v / 1e8:.2f} 亿"
    if unit == "pct":
        return f"{v:.2f}%"
    if unit == "x":
        return f"{v:.2f}"
    if unit == "days":
        return f"{v:.1f} 天"
    if unit == "yuan":
        return f"{v:.2f} 元"
    return str(v)


def _fmt_date(d):
    d = str(d or "")
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if re.fullmatch(r"\d{8}", d) else (d or "未取到")


# ---------------------------------------------------------------------------
# 同行估值快照缓存：out/peer_valuation/<行业>.json
#   {"date": "YYYY-MM-DD", "peers": {bs_code: {"pe": x, "pb": y}}}
# ---------------------------------------------------------------------------
def _safe_name(s):
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]+", "_", s or "未分类").strip("_") or "未分类"


def _cache_path(industry):
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "out", "peer_valuation", _safe_name(industry) + ".json")


def _load_cache(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("peers"), dict):
            return d
    except Exception:
        pass
    return {"date": "", "peers": {}}


def _save_cache(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _industry_map_path():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "out", "peer_valuation", "_industry_map.json")


def _load_industry_map(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("map"), dict):
            return d
    except Exception:
        pass
    return {"date": "", "map": {}}


# ---------------------------------------------------------------------------
# 1) 财务摘要（akshare）
# ---------------------------------------------------------------------------
def get_finance(code6):
    import akshare as ak
    df = ak.stock_financial_abstract(symbol=code6)
    if df is None or len(df) == 0:
        return {}, "无财务摘要"
    cols = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c))]
    if not cols:
        return {}, "无报告期列"
    cols.sort(reverse=True)
    latest = cols[0]

    facts = {"report_date": latest}
    for key, (name, unit) in METRICS.items():
        m = df[df["指标"].astype(str) == name]
        if len(m) == 0:
            facts[key] = None
            continue
        facts[key] = _num(m.iloc[0].get(latest))
    return facts, None


# ---------------------------------------------------------------------------
# 2) 估值 + 同行业分位（baostock：证监会行业，peTTM / pbMRQ）
# ---------------------------------------------------------------------------
def get_peers(code6, bs, local_fin=None):
    """返回 {industry, peer_total, peer_sampled, peer_cache_hit, pe_ttm, pb_mrq,
             pe_pct, pb_pct, peer_pe_median, peer_pb_median, peer_gm_median,
             peer_roe_median, note}；失败给 error。

    v2：全行业同行计入总数，估值只均匀抽 PEER_SAMPLE 只；抽中的同行优先读本地
    快照缓存，缓存没有再查 baostock，并把新取到的值写回缓存。
    v7：同行毛利率/ROE 中位数改从本地财务库按同行票集合计算（不额外联网）；
    同行 PE/PB 数组留在内部键，供本票估值本地兜底后重算行业分位。
    """
    local_fin = local_fin or {}
    out = {"industry": "", "peer_total": 0, "peer_sampled": 0, "peer_cache_hit": 0,
           "pe_ttm": None, "pb_mrq": None, "pe_pct": None, "pb_pct": None,
           "peer_pe_median": None, "peer_pb_median": None,
           "peer_gm_median": None, "peer_roe_median": None, "note": "",
           "_peer_pe_arr": [], "_peer_pb_arr": []}
    code = bs_code(code6)
    rs = bs.query_stock_industry(code=code)
    if rs.error_code != "0":
        out["note"] = f"行业查询失败：{rs.error_msg}"
        return out
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        out["note"] = "未取到行业归属"
        return out
    ind = rows[0][3]
    out["industry"] = ind

    # 全市场行业归属表落本地日缓存：query_stock_industry() 一次返回 5000+ 只、
    # 耗时近 1 分钟，当天复用缓存，只在跨天时重拉一次。
    today = dt.date.today().strftime("%Y-%m-%d")
    map_path = _industry_map_path()
    imap = _load_industry_map(map_path)
    if imap.get("date") != today:
        rs2 = bs.query_stock_industry()
        all_rows = []
        while rs2.next():
            all_rows.append(rs2.get_row_data())
        imap = {"date": today,
                "map": {r[1]: r[3] for r in all_rows if len(r) > 3}}
        _save_cache(map_path, imap)
    peers = [pc for pc, ind2 in imap["map"].items() if ind2 == ind and pc != code]
    out["peer_total"] = len(peers)

    # 均匀抽样：同行多于上限时按代码顺序等距抽取，保证可复现
    sample = peers
    if len(peers) > PEER_SAMPLE:
        step = len(peers) / PEER_SAMPLE
        idx = sorted({min(len(peers) - 1, int(i * step)) for i in range(PEER_SAMPLE)})
        sample = [peers[i] for i in idx]
    out["peer_sampled"] = len(sample)

    cache_path = _cache_path(ind)
    cache = _load_cache(cache_path)
    cached = cache["peers"]

    end = dt.date.today()
    start = end - dt.timedelta(days=20)
    s8, e8 = start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    def latest_val(c):
        r = bs.query_history_k_data_plus(
            c, "date,peTTM,pbMRQ", start_date=s8, end_date=e8,
            frequency="d", adjustflag="3")
        if r.error_code != "0":
            return None, None
        vals = []
        while r.next():
            d = r.get_row_data()
            pe, pb = _num(d[1]), _num(d[2])
            if pe is not None and pe > 0:
                vals.append((pe, pb))
        if not vals:
            return None, None
        pe, pb = vals[-1]
        return pe, pb

    target_pe, target_pb = latest_val(code)
    out["pe_ttm"], out["pb_mrq"] = target_pe, target_pb

    peer_pe, peer_pb = [], []
    peer_gm, peer_roe = [], []
    cache_hit = 0
    for pc in sample:
        cval = cached.get(pc)
        if isinstance(cval, dict):
            # 含 None 哨兵：上一轮就取不到估值的同行不再重复空查
            pe, pb = cval.get("pe"), cval.get("pb")
            cache_hit += 1
        else:
            pe, pb = latest_val(pc)
            cached[pc] = {"pe": pe, "pb": pb}
        if pe is not None:
            peer_pe.append(pe)
        if pb is not None:
            peer_pb.append(pb)
        # v7：同行盈利能力中位数取本地财务库（同一批抽样同行票），不额外联网
        pc6 = norm6(pc)
        lf = local_fin.get(pc6)
        if lf:
            if lf.get("gross_margin") is not None:
                peer_gm.append(lf["gross_margin"])
            if lf.get("roe") is not None:
                peer_roe.append(lf["roe"])
    out["peer_cache_hit"] = cache_hit
    cache["date"] = dt.date.today().strftime("%Y-%m-%d")
    cache["peers"] = cached
    _save_cache(cache_path, cache)

    def pct_rank(target, arr):
        if target is None or not arr:
            return None
        below = sum(1 for x in arr if x < target)
        return round(below / len(arr) * 100, 1)

    def median(arr):
        if not arr:
            return None
        s = sorted(arr)
        n = len(s)
        return round(s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2, 2)

    out["peer_pe_median"] = median(peer_pe)
    out["peer_pb_median"] = median(peer_pb)
    out["peer_gm_median"] = median(peer_gm)
    out["peer_roe_median"] = median(peer_roe)
    out["_peer_pe_arr"] = peer_pe
    out["_peer_pb_arr"] = peer_pb
    out["pe_pct"] = pct_rank(target_pe, peer_pe)
    out["pb_pct"] = pct_rank(target_pb, peer_pb)
    if not peer_pe:
        out["note"] = "同行估值未取到（限流或无数据）"
    return out


# ---------------------------------------------------------------------------
# 1c) 公司概况（巨潮：全称 / 简称 / 主营 / 经营范围 / 上市日期 / 官网）
# ---------------------------------------------------------------------------
def get_profile(code6):
    import akshare as ak
    df = ak.stock_profile_cninfo(symbol=code6)
    if df is None or len(df) == 0:
        return {}
    r = df.iloc[0]

    def g(k):
        v = r.get(k)
        return "" if v is None else str(v).strip()

    scope = g("经营范围")
    return {
        "公司全称": g("公司名称"),
        "A股简称": g("A股简称"),
        "所属行业": g("所属行业"),
        "主营业务": g("主营业务"),
        "经营范围": scope[:300],
        "上市日期": g("上市日期"),
        "官网": g("官方网站"),
    }


# ---------------------------------------------------------------------------
# 1d) 公告研判事实（读 notice_agent_v4 结果 JSON，提炼结构化条目）
# ---------------------------------------------------------------------------
def load_noticeagent(path):
    """返回 (notice_facts, error)；文件 / 解析问题给 (None, 原因)。"""
    if not path or not os.path.exists(path):
        return None, "公告解析结果文件不存在"
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return None, f"公告解析结果读取失败：{type(e).__name__}: {e}"
    facts = d.get("facts") or {}
    bodies = facts.get("bodies") or []

    def slim(b, kind):
        item = {"date": b.get("date", ""), "title": str(b.get("text", ""))[:80]}
        if kind == "pos":
            item["分组"] = str(b.get("label", ""))
        else:
            item["档位"] = str(b.get("label", ""))
        if b.get("amounts"):
            item["金额"] = b["amounts"][:4]
        if b.get("terms"):
            item["期限"] = b["terms"][:4]
        if b.get("dates"):
            item["日期事项"] = b["dates"][:3]
        if b.get("excerpt"):
            item["摘录"] = b["excerpt"]
        if b.get("risk_line"):
            item["风险句"] = b["risk_line"]
        return item

    pos_b = [b for b in bodies if b.get("kind") == "pos" and b.get("body_ok")]
    hit_b = [b for b in bodies if b.get("kind") == "hit" and b.get("body_ok")]
    notice_facts = {
        "样本范围": {
            "公告总数": facts.get("notice_count"),
            "已读正文": facts.get("body_fetched"),
            "抓取条目": facts.get("body_requested"),
            "利好分组": facts.get("groups") or [],
        },
        "利好条目": [slim(b, "pos") for b in pos_b[:5]],
        "风险条目": [slim(b, "hit") for b in hit_b[:5]],
        "仅标题计数": {"利好": facts.get("pos_count"),
                  "风险提示": facts.get("hit_count")},
    }
    return notice_facts, d.get("error")


# ---------------------------------------------------------------------------
# 3) 本地规则 agent：事实先行 → 谨慎判断；缺数据标“未取到”，不编造
# ---------------------------------------------------------------------------
def _line(label, v, unit):
    return f"  {label}：{_fmt(v, unit)}"


def build_sections(facts, peers, notices, profile=None, notice_facts=None):
    f = facts
    profile = profile or {}
    notice_facts = notice_facts or {}
    secs = []

    # 一、主营业务概括
    s1 = []
    ind = peers.get("industry") or "未取到"
    name_full = profile.get("公司全称") or "全称未取到"
    name_short = profile.get("A股简称") or "未取到"
    s1.append(f"  公司名称：{name_short}（{name_full}）")
    s1.append(f"  行业归属（证监会分类）：{ind}")
    if profile.get("主营业务"):
        s1.append("  主营业务：" + profile["主营业务"])
    if profile.get("经营范围"):
        s1.append("  经营范围：" + profile["经营范围"][:150])
    s1.append(f"  报告期：{_fmt_date(f.get('report_date'))}")
    s1.append(_line("营业总收入", f.get("revenue"), "yi"))
    s1.append(_line("净资产（股东权益合计）", f.get("equity"), "yi"))
    s1.append(_line("每股净资产", f.get("bps"), "yuan"))
    if not profile.get("主营业务"):
        s1.append("  说明：主营业务文字本次未从本地资料中取得；以上按行业归属与"
                  "当期财务规模概括，详细经营范围以公司公告 / 定期报告原文为准。")
    secs.append((SECTION_TITLES[0], "\n".join(s1)))

    # 二、营业收入与净利润变化
    s2 = [
        _line("营业总收入", f.get("revenue"), "yi"),
        _line("净利润", f.get("net_profit"), "yi"),
        _line("扣非净利润", f.get("net_profit_deducted"), "yi"),
        _line("营收同比", f.get("revenue_yoy"), "pct"),
        _line("归母净利润同比", f.get("profit_yoy"), "pct"),
    ]
    ry, py = f.get("revenue_yoy"), f.get("profit_yoy")
    if ry is not None or py is not None:
        judge = []
        if ry is not None:
            judge.append("营收同比增长" if ry >= 0 else "营收同比下滑")
        if py is not None:
            judge.append("净利润同比增长" if py >= 0 else "净利润同比下滑")
        s2.append("  谨慎判断：" + "，".join(judge) + "；增速为定期报告累计口径，"
                  "单季波动需结合后续财报。")
    np_, dnp = f.get("net_profit"), f.get("net_profit_deducted")
    if np_ is not None and dnp is not None and np_ > 0 and dnp < np_ * 0.7:
        s2.append("  谨慎判断：扣非净利润明显低于净利润，非经常性损益占比偏高，"
                  "主营盈利的含金量需留意。")
    secs.append((SECTION_TITLES[1], "\n".join(s2)))

    # 三、盈利能力
    s3 = [
        _line("毛利率", f.get("gross_margin"), "pct"),
        _line("销售净利率", f.get("net_margin"), "pct"),
        _line("ROE（净资产收益率）", f.get("roe"), "pct"),
        _line("权益净利率（ROE 平均口径）", f.get("roe_avg"), "pct"),
        _line("ROA（总资产报酬率）", f.get("roa"), "pct"),
    ]
    s3.append("  谨慎判断：以上为当期累计口径；盈利水平高低需结合所属行业平均水平"
              "一起看，本报告不做跨行业直接排名。")
    secs.append((SECTION_TITLES[2], "\n".join(s3)))

    # 四、现金流质量
    s4 = [
        _line("净利润", f.get("net_profit"), "yi"),
        _line("经营现金流量净额", f.get("ocf"), "yi"),
        _line("经营现金净 / 归母净利润", f.get("ocf_to_np"), "x"),
    ]
    ocf, np_, ratio = f.get("ocf"), f.get("net_profit"), f.get("ocf_to_np")
    if ocf is not None and np_ is not None:
        if np_ > 0 and ocf < 0:
            s4.append("  谨慎判断：净利润为正但经营现金流为负，利润尚未转化为"
                       "经营现金，需关注应收回收与营运资金占用。")
        elif ratio is not None and ratio >= 0.8:
            s4.append("  谨慎判断：经营现金流与净利润匹配度较好。")
        elif ratio is not None and ratio < 0.5:
            s4.append("  谨慎判断：经营现金流相对净利润偏弱，现金含量需持续观察。")
        else:
            s4.append("  谨慎判断：现金流与利润的匹配程度一般，需结合后续季度"
                      "现金流变化。")
    else:
        s4.append("  谨慎判断：净利润或经营现金流未取到，暂不评价现金含量。")
    secs.append((SECTION_TITLES[3], "\n".join(s4)))

    # 五、资产负债与潜在风险
    s5 = [
        _line("资产负债率", f.get("debt_ratio"), "pct"),
        _line("流动比率", f.get("current_ratio"), "x"),
        _line("速动比率", f.get("quick_ratio"), "x"),
        _line("应收账款周转天数", f.get("ar_days"), "days"),
        _line("存货周转天数", f.get("inv_days"), "days"),
        _line("商誉", f.get("goodwill"), "yi"),
    ]
    risks = []
    dr = f.get("debt_ratio")
    if dr is not None and dr >= 60:
        risks.append("资产负债率偏高")
    if f.get("ar_days") is not None and f["ar_days"] >= 120:
        risks.append("应收账款回收偏慢")
    if f.get("inv_days") is not None and f["inv_days"] >= 150:
        risks.append("存货周转偏慢")
    gw = f.get("goodwill")
    if gw is not None and gw > 1e8:
        risks.append("商誉规模较大，需关注减值风险")
    s5.append("  谨慎判断：" + ("；".join(risks) + "。" if risks else
              "本次数据未显示明显的负债 / 周转 / 商誉压力，仍需结合报表附注。"))
    secs.append((SECTION_TITLES[4], "\n".join(s5)))

    # 六、同行业比较
    total = peers.get("peer_total", 0)
    sampled = peers.get("peer_sampled", 0)
    hit = peers.get("peer_cache_hit", 0)
    head = f"  所属行业：{peers.get('industry') or '未取到'}"
    if total:
        head += f"（同行共 {total} 家，本次抽样 {sampled} 家比较估值）"
    if hit:
        head += f"，其中 {hit} 家取本地估值快照"
    s6 = [head]
    pe_src = "（本地估算）" if peers.get("pe_source") == "local_est" else ""
    pb_src = "（本地估算）" if peers.get("pb_source") == "local_est" else ""
    s6.append(_line("本票 PE(TTM)" + pe_src, peers.get("pe_ttm"), "x"))
    s6.append(_line("同行 PE 中位数", peers.get("peer_pe_median"), "x"))
    s6.append(_line("本票 PE 行业分位", peers.get("pe_pct"), "pct"))
    s6.append(_line("本票 PB(MRQ)" + pb_src, peers.get("pb_mrq"), "x"))
    s6.append(_line("同行 PB 中位数", peers.get("peer_pb_median"), "x"))
    s6.append(_line("本票 PB 行业分位", peers.get("pb_pct"), "pct"))
    s6.append(_line("总市值", peers.get("total_mv_yi"), "yi"))
    s6.append(_line("流通市值", peers.get("circ_mv_yi"), "yi"))
    pep = peers.get("pe_pct")
    if pep is not None:
        if pep <= 30:
            note = "估值处于行业偏低分位（相对同行偏便宜）"
        elif pep >= 70:
            note = "估值处于行业偏高分位（相对同行偏贵）"
        else:
            note = "估值处于行业中等分位"
        s6.append(f"  谨慎判断：PE 口径{note}；PB 分位同理参考。估值高低不代表"
                  "未来涨跌，仅为截面相对位置。")
    else:
        s6.append("  谨慎判断：同行估值未取到，无法给出行业内相对位置。")
    if peers.get("peer_gm_median") is not None or peers.get("peer_roe_median") is not None:
        s6.append("  盈利能力同行对照：本票毛利率 / 净利率 / ROE 见第三段；同行毛利率"
                  f"中位 {_fmt(peers.get('peer_gm_median'), 'pct')}，同行 ROE 中位 "
                  f"{_fmt(peers.get('peer_roe_median'), 'pct')}（本地财务库同行业样本）。")
    else:
        s6.append("  盈利能力：本票毛利率 / 净利率 / ROE 见第三段；同行 ROE 与利润率"
                  "本地库样本不足，不作横向排名。")
    if peers.get("valuation_note"):
        s6.append("  备注：" + peers["valuation_note"])
    if peers.get("note"):
        s6.append("  备注：" + peers["note"])
    secs.append((SECTION_TITLES[5], "\n".join(s6)))

    # 七、需要警惕的风险
    warns = []
    if py is not None and py < -20:
        warns.append(f"归母净利润同比 {py:.1f}%，盈利下滑明显")
    if ry is not None and ry < -15:
        warns.append(f"营收同比 {ry:.1f}%，收入端走弱")
    if ocf is not None and np_ is not None and np_ > 0 and ocf < 0:
        warns.append("经营现金流为负，利润现金含量不足")
    if f.get("ar_days") is not None and f["ar_days"] >= 120:
        warns.append(f"应收账款周转 {f['ar_days']:.0f} 天，回收偏慢")
    if f.get("inv_days") is not None and f["inv_days"] >= 150:
        warns.append(f"存货周转 {f['inv_days']:.0f} 天，去化偏慢")
    if gw is not None and gw > 1e8:
        warns.append("商誉规模较大，留意减值风险")
    if dr is not None and dr >= 60:
        warns.append(f"资产负债率 {dr:.1f}%，杠杆偏高")
    if notice_facts.get("风险条目"):
        for b in notice_facts["风险条目"][:3]:
            warns.append(f"公告风险提示：{b.get('title', '')}"
                         f"（{b.get('档位', '')}）")
    if notices:
        hits = notices.get("hits") or []
        if hits:
            warns.append(f"公告体检命中 {len(hits)} 条提示 / 负面项，详见上方公告区")
    if not warns:
        warns.append("本次取数范围内未识别到明显警示项；仍需结合公告原文、后续"
                     "定期报告与行业景气变化持续观察。")
    s7 = ["  · " + w for w in warns]
    s7.append("  免责说明：本报告仅依据已取到的数据做归纳，不构成买入 / 卖出建议，"
              "不含目标价与仓位建议。")
    secs.append((SECTION_TITLES[6], "\n".join(s7)))

    return [{"title": t, "body": b} for t, b in secs]


def build_verdict(facts, peers=None, notice_facts=None):
    """基本面结构化裁决（本地规则现算，文本段可来自模型）。

    fatal：净利润 / 扣非为负；warn：增长、现金流、负债、周转、商誉等压力项；
    返回 {verdict, score, risks, positives, summary}。
    """
    f = facts or {}
    peers = peers or {}
    risks, positives = [], []
    np_ = f.get("net_profit")
    dnp = f.get("net_profit_deducted")

    if np_ is not None and np_ < 0:
        risks.append({"item": "净利润为负", "level": "fatal",
                      "basis": f"净利润 {np_ / 1e8:.2f} 亿"})
    if dnp is not None and dnp < 0:
        risks.append({"item": "扣非净利润为负", "level": "fatal",
                      "basis": f"扣非净利 {dnp / 1e8:.2f} 亿"})

    py = f.get("profit_yoy")
    if py is not None and py < -20:
        risks.append({"item": "归母净利同比下滑明显", "level": "warn",
                      "basis": f"净利同比 {py:.1f}%"})
    ry = f.get("revenue_yoy")
    if ry is not None and ry < -15:
        risks.append({"item": "营收同比走弱", "level": "warn",
                      "basis": f"营收同比 {ry:.1f}%"})
    ocf = f.get("ocf")
    if ocf is not None and np_ is not None and np_ > 0 and ocf < 0:
        risks.append({"item": "经营现金流为负", "level": "warn",
                      "basis": "净利为正但经营现金流为负"})
    dr = f.get("debt_ratio")
    if dr is not None and dr >= 60:
        risks.append({"item": "资产负债率偏高", "level": "warn",
                      "basis": f"负债率 {dr:.1f}%"})
    ar = f.get("ar_days")
    if ar is not None and ar >= 120:
        risks.append({"item": "应收账款回收偏慢", "level": "warn",
                      "basis": f"应收周转 {ar:.0f} 天"})
    inv = f.get("inv_days")
    if inv is not None and inv >= 150:
        risks.append({"item": "存货周转偏慢", "level": "warn",
                      "basis": f"存货周转 {inv:.0f} 天"})
    gw = f.get("goodwill")
    if gw is not None and gw > 1e8:
        risks.append({"item": "商誉规模较大", "level": "warn",
                      "basis": f"商誉 {gw / 1e8:.2f} 亿"})

    roe = f.get("roe")
    if roe is not None and roe >= 10:
        positives.append({"item": "ROE 尚可", "basis": f"ROE {roe:.1f}%"})
    gm = f.get("gross_margin")
    if gm is not None and gm >= 30:
        positives.append({"item": "毛利率较好", "basis": f"毛利率 {gm:.1f}%"})
    ocfnp = f.get("ocf_to_np")
    if ocfnp is not None and ocfnp >= 0.8:
        positives.append({"item": "现金含量较好", "basis": f"经营现金/净利 {ocfnp:.2f}"})
    pep = peers.get("pe_pct")
    if pep is not None and pep <= 30:
        positives.append({"item": "估值处行业低分位", "basis": f"PE 分位 {pep:.1f}%"})

    n_fatal = sum(1 for r in risks if r["level"] == "fatal")
    n_warn = len(risks) - n_fatal
    score = 60 - 30 * n_fatal - 8 * n_warn + 5 * len(positives)
    score = max(0, min(100, round(score)))
    if n_fatal or n_warn >= 2:
        verdict = "risk"
    elif not risks and len(positives) >= 2:
        verdict = "good"
    else:
        verdict = "neutral"
    summary = f"{verdict}：风险 {len(risks)} 项（致命 {n_fatal}）/ 正面 {len(positives)} 项"
    return {"verdict": verdict, "score": score, "risks": risks,
            "positives": positives, "summary": summary}


def call_llm(role, facts, outline):
    """走共享大模型客户端 v2；返回 {"sections":[...]|None, "meta":{...}}。

    无 Key / 失败时 sections 为 None，meta 记 mode 与 reason，供状态栏展示。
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True, help="如 sh603112 / 603112")
    ap.add_argument("--notice", default="", help="可选：notice_scan_v3 结果 JSON")
    ap.add_argument("--noticeagent", default="",
                    help="可选：notice_agent_v4 公告解析结果 JSON")
    ap.add_argument("--name", default="", help="可选：股票名称，避免公告文件缺失时留空")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    code6 = norm6(a.code)
    result = {"code": a.code, "code6": code6, "name": "", "industry": "",
              "report_date": "", "facts": {}, "peers": {}, "profile": {},
              "notice_facts": {}, "notices_summary": None, "sections": [],
              "agent_mode": "local-rule", "agent_meta": {}, "error": None}
    if not code6:
        result["error"] = "代码无法识别"
        _write(a.out, result)
        return 2

    # 公告摘要（可选）
    notices = None
    if a.notice and os.path.exists(a.notice):
        try:
            with open(a.notice, "r", encoding="utf-8") as f:
                nd = json.load(f)
            notices = nd[0] if isinstance(nd, list) else nd
            result["notices_summary"] = {
                "hits": len(notices.get("hits") or []),
                "pos_count": notices.get("pos_count", 0),
            }
            result["name"] = notices.get("name", "") or a.name
        except Exception as e:
            result["notices_summary"] = {"error": f"{type(e).__name__}: {e}"}

    # 财务摘要
    try:
        facts, ferr = get_finance(code6)
        result["facts"] = facts
        result["report_date"] = facts.get("report_date", "")
        if ferr:
            result["error"] = f"财务摘要：{ferr}"
    except Exception as e:
        result["error"] = f"财务摘要：{type(e).__name__}: {e}"
        facts = {}

    # 本地财务/股本库（v7：估值兜底 + 同行盈利能力中位数）
    local_fin = _load_local_finance()
    local_basic = _load_local_basic()

    # 行业 + 同行估值分位（baostock：证监会行业，peTTM / pbMRQ）
    peers = {}
    try:
        import baostock as bs
        lg = bs.login()
        if lg.error_code == "0":
            peers = get_peers(code6, bs, local_fin)
            bs.logout()
        else:
            peers = {"note": f"baostock 登录失败：{lg.error_msg}"}
    except Exception as e:
        peers = {"note": f"同行比较：{type(e).__name__}: {e}"}

    # v7：本票 PE/PB/市值 baostock 取不到时，用本地财报库 + 现价估算兜底；
    # 兜底出估值后，再用同行样本数组重算行业分位。估算口径见 local_val.est_note。
    close = _local_close(code6)
    lf = local_fin.get(code6, {})
    lb = local_basic.get(code6, {})
    local_val = _local_valuation(lf, lb, close)

    def _pct_rank(target, arr):
        if target is None or not arr:
            return None
        return round(sum(1 for x in arr if x < target) / len(arr) * 100, 1)

    if peers.get("pe_ttm") is None and local_val["pe_ttm"] is not None:
        peers["pe_ttm"] = local_val["pe_ttm"]
        peers["pe_source"] = "local_est"
    else:
        peers["pe_source"] = "baostock" if peers.get("pe_ttm") is not None else None
    if peers.get("pb_mrq") is None and local_val["pb"] is not None:
        peers["pb_mrq"] = local_val["pb"]
        peers["pb_source"] = "local_est"
    else:
        peers["pb_source"] = "baostock" if peers.get("pb_mrq") is not None else None
    if peers.get("pe_ttm") is not None:
        peers["pe_pct"] = _pct_rank(peers["pe_ttm"], peers.get("_peer_pe_arr", []))
    if peers.get("pb_mrq") is not None:
        peers["pb_pct"] = _pct_rank(peers["pb_mrq"], peers.get("_peer_pb_arr", []))
    peers["total_mv_yi"] = local_val["total_mv_yi"]
    peers["circ_mv_yi"] = local_val["circ_mv_yi"]
    peers["close"] = close
    if local_val["est_note"]:
        peers["valuation_note"] = local_val["est_note"]
    peers.pop("_peer_pe_arr", None)
    peers.pop("_peer_pb_arr", None)
    result["peers"] = peers
    result["industry"] = peers.get("industry", "")

    # 公司概况（巨潮）：全称 / 简称 / 主营 / 经营范围 / 上市日期 / 官网
    profile = {}
    try:
        profile = get_profile(code6)
    except Exception as e:
        profile = {"error": f"{type(e).__name__}: {e}"}
    result["profile"] = profile
    if profile.get("A股简称"):
        result["name"] = profile["A股简称"]
    result["name"] = result.get("name") or a.name

    # 公告研判事实：优先读公告解析 agent 结果；缺失回退体检 JSON 计数
    notice_facts, nag_err = load_noticeagent(a.noticeagent)
    if notice_facts is None:
        if notices:
            notice_facts = {"仅标题计数": {
                "利好": notices.get("pos_count", 0),
                "风险提示": len(notices.get("hits") or [])}}
        else:
            notice_facts = {}
        if nag_err:
            notice_facts["读取说明"] = nag_err
    result["notice_facts"] = notice_facts

    result["verdict"] = build_verdict(facts, peers, notice_facts)

    # 大模型：有配置走模型，无 Key / 失败回退本地规则
    llm_facts = {
        "标识": {"代码": code6, "名称": result["name"],
                "行业": peers.get("industry", ""),
                "报告期": facts.get("report_date", "")},
        "公司概况": profile,
        "财务摘要": facts,
        "同行估值": peers,
        "公告研判": notice_facts,
    }
    llm_res = call_llm("公司基本面分析 agent", llm_facts, SECTION_TITLES)
    llm_sections = (llm_res or {}).get("sections")
    result["agent_meta"] = (llm_res or {}).get("meta") or {}
    if llm_sections:
        result["agent_mode"] = "llm"
        result["sections"] = llm_sections
    else:
        result["sections"] = build_sections(facts, peers, notices,
                                             profile, notice_facts)
        if result["agent_meta"].get("mode") not in ("disabled", "error"):
            result["agent_meta"]["mode"] = "local-rule"

    _write(a.out, result)
    return 0


def _write(path, result):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.exit(main())
