# -*- coding: utf-8 -*-
r"""
自然语言 → 结构化条件翻译器（阶段 3；v12：收盘价价格门槛单边抽取、行业/概念 text 文本包含通道；
v11：N 日涨幅方向/单边区间抽取，同义折叠去重，ret20 与防追高 cap 方向口径分离；
v10 序列派生通道；v8 修 LLM 崩溃回退 + EPS 兜底；v7 固化映射规则、模糊值推定本地保底；
v6 推定项标 estimated；v5 涨跌幅口语；AI 只翻译条件，本地程序再按数据筛选）

职责边界（强制）：
  · AI 只做「自然语言翻译」与「一句命中理由」；门槛判定、风险剔除仍走本地规则；
  · 白名单 key 映射到界面条件控件（conditions）；白名单外但截面已有字段，
    映射到扩展直筛表 EXT_SPEC（extra），同样参与本地筛选，缺值放过、不补数；
  · 白名单与扩展表都没有的维度记入 unrecognized，明确提示「该维度暂无数据」，
    不硬凑、不编造数值；
  · 缺数据放过（不补数值）；不输出目标价、买卖点、仓位。

产物结构（供主程序写回 cond_vars / 叠加 extra 直筛）::

    {
      "conditions": {key: {"on": bool, "lo": float|None, "hi": float|None, "type": str,
                            "estimated": bool}},
      "extra":      {ext_key: {"on": bool, "lo": float|None, "hi": float|None,
                               "type": str, "field": str, "label": str, "estimated": bool}},
      "dropped": [key, ...],            # 模型给了但白名单/扩展表都没有，已丢弃
      "unrecognized": [str, ...],        # 需求提到但本地无对应字段的维度
      "note": "一句命中理由/条件说明",
      "source": "llm" | "local" | "none",
      "meta": {"model":..., "elapsed":..., "usage":..., "reason":...}
    }

无 Key / 接口失败 / JSON 解析失败时，回退本地关键词规则；仍匹配不到则 source=none。
"""
import os
import sys
import json
import re
import time

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
if TOOL_DIR not in sys.path:
    sys.path.insert(0, TOOL_DIR)
try:
    import llm_client_v2 as llm
except Exception:  # pragma: no cover
    llm = None


# ---------------------------------------------------------------------------
# 白名单与规整
# ---------------------------------------------------------------------------

def spec_brief(spec):
    """把 COND_SPEC 压缩成给模型看的字段白名单（不泄露 hint 长文，控制 prompt 长度）。"""
    out = []
    for s in spec:
        out.append({
            "key": s["key"],
            "label": s.get("label", ""),
            "type": s.get("type", "range"),
            "cat": s.get("cat", ""),
            "default_lo": s.get("lo"),
            "default_hi": s.get("hi"),
            "field": s.get("field"),
        })
    return out


# ---------------------------------------------------------------------------
# 扩展直筛表：截面已有、但左侧界面没有建勾选控件的指标。
# 白名单条件走界面控件；这些扩展项由 AI 解析后直接参与本地筛选（缺值放过）。
# field 必须与截面 row 键名一致；type: range / min / max / bool。
# ---------------------------------------------------------------------------
EXT_SPEC = [
    {"key": "vol_ratio",  "label": "量比(倍)",        "field": "vol_ratio",  "type": "range", "scale_lo": 0.0,  "scale_hi": 10.0,  "digits": 2},
    {"key": "macd_hist",  "label": "MACD柱",          "field": "macd_hist",  "type": "range", "scale_lo": -2.0, "scale_hi": 2.0,  "digits": 3},
    {"key": "kdj_j",      "label": "KDJ-J值",         "field": "kdj_j",      "type": "range", "scale_lo": -20.0,"scale_hi": 120.0, "digits": 1},
    {"key": "vol60_ann",  "label": "60日年化波动率%",  "field": "vol60_ann",  "type": "max",   "scale_lo": 0.0,  "scale_hi": 120.0, "digits": 1},
    {"key": "chg",        "label": "涨跌额(元)",       "field": "chg",        "type": "range", "scale_lo": -20.0,"scale_hi": 20.0,  "digits": 2},
    {"key": "cmf20",      "label": "CMF20资金流量",    "field": "cmf20",      "type": "range", "scale_lo": -1.0, "scale_hi": 1.0,  "digits": 2},
    {"key": "boll_width", "label": "布林带宽",         "field": "boll_width", "type": "range", "scale_lo": 0.0,  "scale_hi": 100.0, "digits": 2},
    {"key": "lgb_score",  "label": "模型综合分",       "field": "score",      "type": "range", "scale_lo": 0.0,  "scale_hi": 100.0, "digits": 1},
    {"key": "gap_up",     "label": "向上跳空",         "field": "gap_up",     "type": "bool"},
    {"key": "above_ma10",  "label": "站上10日均线",     "field": "above_ma10",  "type": "bool"},
    # v4：序列派生（本地日线现算）——连跌/连涨天数、放量倍数、近3/5日涨幅
    {"key": "down_days",      "label": "连续下跌天数",      "field": "down_days",      "type": "min",   "scale_lo": 0.0,  "scale_hi": 10.0, "digits": 0},
    {"key": "up_days",        "label": "连续上涨天数",      "field": "up_days",        "type": "min",   "scale_lo": 0.0,  "scale_hi": 10.0, "digits": 0},
    {"key": "vol_ma5_ratio",  "label": "当日量/5日均量倍数", "field": "vol_ma5_ratio",  "type": "range", "scale_lo": 0.0,  "scale_hi": 5.0,  "digits": 2},
    {"key": "ret3",           "label": "近3日涨幅(%)",    "field": "ret3",           "type": "range", "scale_lo": -30.0,"scale_hi": 30.0, "digits": 2},
    {"key": "ret5",           "label": "近5日涨幅(%)",    "field": "ret5",           "type": "range", "scale_lo": -40.0,"scale_hi": 40.0, "digits": 2},
    # v12：文本包含通道——行业 / 概念关键词匹配（type=text，关键词放 text 字段，不做数值区间）
    {"key": "industry_contains", "label": "所属行业包含", "field": "industry", "type": "text"},
    {"key": "concept_contains",   "label": "概念包含",     "field": "concepts",  "type": "text"},
]

# ---------------------------------------------------------------------------
# 序列派生现算表：截面快照未必存、但本地 out\kline 日线可现算的指标。
# 判定时按股票代码读本地日线尾部现算，无需为每个参数预存快照列。
# kind=ma：均线；period 周期（交易日）；dir=above 站上 / below 跌破。
# 新序列指标（N 日新高、N 日均量、N 日区间位置等）按同结构往这里加。
# ---------------------------------------------------------------------------
SEQ_SPEC = [
    {"key": "ma_above", "label": "站上{N}日线", "kind": "ma", "dir": "above",
     "period_min": 3, "period_max": 250},
    {"key": "ma_below", "label": "跌破{N}日线", "kind": "ma", "dir": "below",
     "period_min": 3, "period_max": 250},
]


def seq_brief(seq=None):
    """把序列派生表压缩成给模型看的清单。"""
    out = []
    for s in (seq or SEQ_SPEC):
        out.append({
            "key": s["key"], "kind": s["kind"], "dir": s["dir"],
            "period_min": s["period_min"], "period_max": s["period_max"],
            "label": s["label"],
        })
    return out


def _period(v, lo, hi):
    n = _num(v)
    if n is None:
        return None
    return max(int(lo), min(int(hi), int(round(n))))


def ext_brief(ext=None):
    """把扩展表压缩成给模型看的字段清单。"""
    out = []
    for s in (ext or EXT_SPEC):
        out.append({
            "key": s["key"],
            "label": s.get("label", ""),
            "type": s.get("type", "range"),
            "field": s.get("field"),
            "default_lo": s.get("scale_lo"),
            "default_hi": s.get("scale_hi"),
        })
    return out


def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
        return f if f == f else None  # NaN 过滤
    except (TypeError, ValueError):
        return None


def _clamp(v, lo, hi):
    if v is None or lo is None or hi is None:
        return v
    return max(float(lo), min(float(hi), v))


def validate(raw, spec, ext=None):
    """按白名单 + 扩展表清洗模型返回的条件。
    返回 clean（白名单）, extra（扩展直筛）, dropped, unrecognized, note。"""
    ext = ext or EXT_SPEC
    specmap = {s["key"]: s for s in spec}
    extmap = {s["key"]: s for s in ext}
    seqmap = {s["key"]: s for s in SEQ_SPEC}
    clean, extra, seq, dropped = {}, {}, {}, []
    raw_conds = (raw or {}).get("conditions") or {}
    if isinstance(raw_conds, dict):
        for k, v in raw_conds.items():
            if k in specmap:
                sp, bucket, is_ext = specmap[k], clean, False
            elif k in extmap:
                sp, bucket, is_ext = extmap[k], extra, True
            elif k in seqmap:
                sp = seqmap[k]
                vv = v if isinstance(v, dict) else {}
                if not bool(vv.get("on", True)):
                    continue
                period = _period(vv.get("period"), sp["period_min"], sp["period_max"])
                if period is None:
                    dropped.append(k)
                    continue
                seq[k] = {"on": True, "period": period, "dir": sp.get("dir"),
                          "kind": sp.get("kind"), "type": "bool",
                          "label": sp["label"].format(N=period),
                          "estimated": bool(vv.get("estimated", False))}
                continue
            else:
                dropped.append(k)
                continue
            if isinstance(v, dict):
                on = bool(v.get("on", True))
                lo, hi = _num(v.get("lo")), _num(v.get("hi"))
                estimated = bool(v.get("estimated", False))
            else:
                on, lo, hi, estimated = bool(v), None, None, False
            if not on:
                continue
            # 按类型规整：bool 不要数值；min/max 只用 lo；range 双值
            if sp.get("type") == "bool":
                bucket[k] = {"on": True, "lo": None, "hi": None, "type": "bool", "estimated": estimated}
                _fill_ext(bucket[k], sp, is_ext)
                continue
            if sp.get("type") == "text":
                kw = str(v.get("text") if v.get("text") is not None else v.get("lo") or "").strip()
                if not kw:
                    dropped.append(k)
                    continue
                bucket[k] = {"on": True, "text": kw, "lo": None, "hi": None,
                             "type": "text", "estimated": estimated}
                _fill_ext(bucket[k], sp, is_ext)
                bucket[k]["label"] = f"{sp.get('label', k)}：{kw}"
                continue
            if sp.get("type") == "max":
                lo = _clamp(lo, sp.get("scale_lo"), sp.get("scale_hi"))
                bucket[k] = {"on": True, "lo": lo, "hi": None, "type": "max", "estimated": estimated}
                _fill_ext(bucket[k], sp, is_ext)
                continue
            if sp.get("type") == "min":
                lo = _clamp(lo, sp.get("scale_lo"), sp.get("scale_hi"))
                bucket[k] = {"on": True, "lo": lo, "hi": None, "type": "min", "estimated": estimated}
                _fill_ext(bucket[k], sp, is_ext)
                continue
            lo = _clamp(lo, sp.get("scale_lo"), sp.get("scale_hi"))
            hi = _clamp(hi, sp.get("scale_lo"), sp.get("scale_hi"))
            if lo is not None and hi is not None and hi < lo:
                lo, hi = hi, lo
            bucket[k] = {"on": True, "lo": lo, "hi": hi, "type": "range", "estimated": estimated}
            _fill_ext(bucket[k], sp, is_ext)
    unrec = (raw or {}).get("unrecognized") or []
    if not isinstance(unrec, list):
        unrec = [str(unrec)]
    note = (raw or {}).get("note")
    note = note if isinstance(note, str) and note.strip() else None
    _dedupe(clean, extra, seq, spec, ext)
    return clean, extra, seq, dropped, [str(x) for x in unrec], note


def _dedupe(clean, extra, seq, spec, ext):
    """v11：同一语义只留一个桶，优先级 conditions > extra > seq，避免同义条件重复叠加互相打架。

    · 白名单与扩展表同 field 的，留白名单；
    · 序列 ma_above period=20 与白名单 above_ma20 同义、period=10 与扩展 above_ma10 同义，
      另一侧已有时删序列项。
    """
    spec_field = {s["key"]: s.get("field", s["key"]) for s in spec}
    ext_field = {s["key"]: s.get("field", s["key"]) for s in ext}
    clean_fields = {spec_field.get(k) for k in clean}
    for k in list(extra):
        if ext_field.get(k) in clean_fields:
            del extra[k]
    for k in list(seq):
        item = seq[k]
        if item.get("kind") != "ma" or item.get("dir") != "above":
            continue
        p = item.get("period")
        if p == 20 and "above_ma20" in clean:
            del seq[k]
        elif p == 10 and "above_ma10" in extra:
            del seq[k]


def _fill_ext(item, sp, is_ext):
    if is_ext:
        item["field"] = sp.get("field")
        item["label"] = sp.get("label", sp["key"])


# ---------------------------------------------------------------------------
# 本地关键词兜底（无 Key 时的粗映射；只做粗筛，精解仍靠 LLM）
# ---------------------------------------------------------------------------

# (关键词列表, key, lo, hi, on)；命中任一关键词即套用
_LOCAL_RULES = [
    (["st", "退市", "风险警示"], "not_st", None, None, True),
    (["涨停", "买不进"], "no_limitup", None, None, True),
    (["大盘", "大市值", "蓝筹", "权重股"], "total_mv", 100.0, 5000.0, True),
    (["中盘", "中等市值"], "total_mv", 30.0, 300.0, True),
    (["小盘", "小市值", "小票"], "total_mv", 0.0, 100.0, True),
    (["低位", "位置低", "超跌", "偏低位置"], "price_pos_250", 0.0, 40.0, True),
    (["高位", "位置高", "突破新高"], "price_pos_250", 60.0, 100.0, True),
    (["放量", "成交活跃", "成交额大", "活跃"], "amount_yi", 2.0, None, True),
    # v7：换手口语保底档（仅无 Key 本地兜底；连 AI 后由模型按经验推算，不以此档为限定）
    (["低换手", "换手低", "冷门", "无人气", "成交清淡"], "turnover", 0.0, 3.0, True),
    (["高换手", "换手高", "换手活跃", "交投热烈"], "turnover", 8.0, 100.0, True),
    (["连续放量", "量能持续放大"], "upvol", 1.0, None, True),
    (["业绩增长", "净利增长", "利润增长", "同比增长", "业绩预增"], "profit_yoy", 0.0, None, True),
    (["营收增长", "收入增长"], "revenue_yoy", 0.0, None, True),
    (["不贵", "便宜", "低估", "估值低", "破净"], "pe_ttm", None, 30.0, True),
    (["破净"], "pb", None, 1.0, True),
    (["主力流入", "资金流入", "主力净流入", "资金关注"], "kj_fund5", None, None, True),
    (["回踩", "回调不破", "缩量企稳"], "kj_pullback", None, None, True),
    (["站上均线", "趋势向上", "均线多头"], "above_ma20", None, None, True),
    (["站上20日线", "二十日线上"], "above_ma20", None, None, True),
]

# 扩展直筛本地兜底：(关键词, ext_key, lo, hi, on)；仅截面已有、白名单无控件的指标
_LOCAL_EXT_RULES = [
    (["量比放大", "量比高", "放量比"], "vol_ratio", 1.0, None, True),
    (["缩量", "量比低", "量比小"], "vol_ratio", None, 1.0, True),
    (["向上跳空", "跳空高开", "高开"], "gap_up", None, None, True),
    (["10日均线", "10均线", "十日均线", "10日线", "十日线", "站上10日", "10日线上", "十日线上", "10日线上方"], "above_ma10", None, None, True),
    (["波动小", "低波动", "走势平稳"], "vol60_ann", None, 40.0, True),
    # v4：序列派生口语兜底
    (["连续下跌", "连跌", "连续收跌", "三连跌", "连日下跌", "连阴跌"], "down_days", 3.0, None, True),
    (["连续上涨", "连涨", "连续收涨", "三连涨", "连日上涨", "连阳涨"], "up_days", 3.0, None, True),
    (["量大", "量能大", "成交放量", "量放大", "放出量", "成交量放大"], "vol_ma5_ratio", 1.2, 2.5, True),
]


_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _seq_day_count(t, default=3):
    """从「连续N日/三连跌」这类口语抽天数；阿拉伯数字优先，中文数字次之，取不到回退 default。"""
    import re
    m = re.search(r"(\d+)\s*日", t)
    if m:
        return max(1, min(10, int(m.group(1))))
    for cn, val in _CN_NUM.items():
        if cn in t:
            return val
    return default


def _match_seq_trend(t):
    """识别「连续 N 日下跌/上涨」组合（兼容中间夹天数，如「连续三日下跌」）。

    返回 ("down", n) / ("up", n) / None；跌与涨同时出现时按跌处理。
    """
    if not any(w in t for w in ("连续", "连日", "连跌", "连涨", "三连", "几连", "连阴", "连阳")):
        return None
    n = _seq_day_count(t)
    if any(w in t for w in ("下跌", "收跌", "连跌", "阴线", "连阴")) or ("跌" in t and "涨" not in t):
        return "down", n
    if any(w in t for w in ("上涨", "收涨", "连涨", "阳线", "连阳")):
        return "up", n
    return None


def _extract_pct_number(t):
    """从「跌幅5 / 跌 5 个点 / 涨 3%」抽百分比数字；阿拉伯优先、中文数字次之，取不到 None。"""
    import re
    # 带单位：数字 + %/％/个点/点
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|％|个点|点)", t)
    if m:
        return float(m.group(1))
    # 方向词后紧跟的裸数字：跌幅5、涨5、跌3
    m = re.search(r"(?:跌幅|涨幅|跌|涨)\s*(\d+(?:\.\d+)?)", t)
    if m:
        return float(m.group(1))
    for cn, val in _CN_NUM.items():
        if cn in t:
            return float(val)
    return None


def _parse_pct_today(t):
    """识别「今日/当天 涨幅/跌幅 N 个点」当日涨跌幅口语。

    连续 N 日的序列说法已归 down_days/up_days，这里不重复判定；
    方向冲突（涨跌同现）或无方向词返回 None。返回 ("down"|"up", N|None)。
    """
    if _match_seq_trend(t):
        return None
    # v11：含「N 日涨幅/下跌」累计口径的句子不归当日涨跌幅，避免与 ret20/ret3/ret5 叠加
    if re.search(r"\d+\s*日\s*(?:涨幅|上涨|下跌|跌幅|涨了|跌了)", t):
        return None
    down = any(w in t for w in ("跌幅", "跌了", "下跌", "跌"))
    up = any(w in t for w in ("涨幅", "涨了", "上涨", "涨"))
    if down and up:
        return None
    if not down and not up:
        return None
    n = _extract_pct_number(t)
    return ("down", n) if down else ("up", n)


# N 日累计涨幅口语映射：周期 → (key, 落桶 spec/ext)；65/130 周线暂由模型路径覆盖
_RET_PERIOD_KEY = {
    20: ("ret20", "spec"),
    3: ("ret3", "ext"),
    5: ("ret5", "ext"),
}
_RET_UPPER = ("不超过", "以内", "小于", "低于", "不高于", "控制在", "防追高", "不大于", "最多", "不超")
_RET_LOWER = ("超过", "大于", "高于", "以上", "涨过", "不低于", "至少", "超")


def _match_ret_period(t):
    """识别「N 日涨幅 超过/不超过 N%」累计涨幅口语。

    返回 (bucket, key, lo, hi)：bucket 为 "spec"/"ext"；上限词给 hi，其余（含默认）按下限 lo。
    单边区间另一侧为 None，不补默认区间；识别不到返回 None。
    """
    m = re.search(r"(\d+)\s*日\s*(?:涨幅|涨了|上涨|跌幅|跌了|下跌|涨跌)", t)
    n = int(m.group(1)) if m else None
    if n is None and "二十日" in t:
        n = 20
    if n is None:
        for cn, val in _CN_NUM.items():
            if f"{cn}日" in t and ("涨幅" in t or "涨了" in t or "下跌" in t or "跌幅" in t):
                n = val
                break
    if n is None:
        return None
    hit = _RET_PERIOD_KEY.get(n)
    if not hit:
        return None
    key, bucket = hit
    num = _extract_pct_number(t)
    if num is None:
        return None
    upper = any(w in t for w in _RET_UPPER)
    if upper:
        return bucket, key, None, round(num, 2)
    return bucket, key, round(num, 2), None


def _match_ma_period(t):
    """识别「站上/跌破 N 日均线/日线」，返回 ("above"|"below", N) 或 None。

    要求同句出现 均线/日线；方向冲突或缺方向返回 None。周期 clamp 3~250。
    """
    m = re.search(r"(\d+)\s*(?:日)?\s*(?:均线|日线)", t)
    if m:
        n = int(m.group(1))
    else:
        n = None
        for cn, val in _CN_NUM.items():
            if f"{cn}日" in t or f"{cn}均线" in t:
                n = val
                break
    if n is None:
        return None
    n = max(3, min(250, n))
    above = any(w in t for w in ("站上", "突破", "上方", "之上", "以上", "线上", "站在"))
    below = any(w in t for w in ("跌破", "下方", "之下", "以下", "线下"))
    if above and not below:
        return ("above", n)
    if below and not above:
        return ("below", n)
    return None


_PRICE_LOWER = ("大于", "超过", "高于", "以上", "不低于", "不止", "多过", "≥")
_PRICE_UPPER = ("小于", "低于", "以下", "不超过", "不到", "不高于", "少于", "≤")


def _match_close_price(t):
    """识别「收盘价/股价/价格 大于/小于 N 元/块」价格门槛口语。

    返回 ("lo"|"hi", 数值) 或 None。必须出现价格类词且方向明确；无方向词不生成，
    避免把裸价格误当门槛。单边另一侧由调用方置 None。
    """
    if not any(w in t for w in ("收盘价", "股价", "价格", "价位", "现价", "每股价")):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:元|块钱|块)?", t)
    if not m:
        return None
    n = float(m.group(1))
    upper = any(w in t for w in _PRICE_UPPER)
    lower = any(w in t for w in _PRICE_LOWER)
    if upper and not lower:
        return "hi", n
    if lower and not upper:
        return "lo", n
    return None


_SECTOR_CONCEPT_WORDS = ("概念", "题材", "板块")
_SECTOR_STRIP = ("行业", "概念", "题材", "板块", "产业", "制造业", "加工业", "工业",
                 "的股票", "股票", "个股", "的票", "票", "全部", "所有", "一下", "帮我",
                 "找", "要", "选", "属于", "主营", "做", "的")


def _match_sector(t):
    """识别行业 / 概念口语，返回 [(bucket, 关键词)]，bucket ∈ "industry"/"concept"。

    本地只做粗提取：剥掉触发词与动词后取连续中文核心名词；抽不出返回空。
    精细同义词 / 概念归模型路径。概念库为空时由判定侧放过，不硬凑。
    """
    out = []
    is_concept = any(w in t for w in _SECTOR_CONCEPT_WORDS)
    core = t
    for w in _SECTOR_STRIP:
        core = core.replace(w, "")
    m = re.search(r"([一-龥]{2,8})", core)
    if not m:
        return out
    kw = m.group(1).strip()
    if len(kw) < 2:
        return out
    out.append(("concept" if is_concept else "industry", kw))
    return out


def local_rule(text, spec):
    """无模型时的本地粗映射；返回 (clean 白名单, extra 扩展, seqs 序列派生) 三个条件 dict。"""
    specmap = {s["key"]: s for s in spec}
    extmap = {s["key"]: s for s in EXT_SPEC}
    seqmap = {s["key"]: s for s in SEQ_SPEC}
    t = (text or "").lower()
    clean, extra, seqs = {}, {}, {}
    for kws, key, lo, hi, on in _LOCAL_RULES:
        if key not in specmap:
            continue
        if any(kw.lower() in t for kw in kws):
            sp = specmap[key]
            clean[key] = {"on": on, "lo": lo, "hi": hi, "type": sp.get("type", "range"),
                          "estimated": True}
    for kws, key, lo, hi, on in _LOCAL_EXT_RULES:
        if key not in extmap:
            continue
        if any(kw.lower() in t for kw in kws):
            sp = extmap[key]
            item = {"on": on, "lo": lo, "hi": hi, "type": sp.get("type", "range"),
                    "field": sp.get("field"), "label": sp.get("label", key), "estimated": True}
            extra[key] = item
    # v4：「连续 N 日下跌/上涨」组合判定（可抽天数，覆盖上面固定 3 天的兜底）
    seq = _match_seq_trend(t)
    if seq:
        direction, n = seq
        key = "down_days" if direction == "down" else "up_days"
        if key in extmap:
            sp = extmap[key]
            extra[key] = {"on": True, "lo": float(n), "hi": None, "type": sp["type"],
                          "field": sp["field"], "label": sp["label"], "estimated": True}
    # v5：当日涨跌幅口语（涨幅/跌幅 N 个点/%）映射 pct_chg 正负区间
    pct = _parse_pct_today(t)
    if pct and "pct_chg" in specmap:
        direction, n = pct
        sp = specmap["pct_chg"]
        if direction == "down":
            lo, hi = (-(n + 1), -n) if n is not None else (-9.5, 0.0)
        else:
            lo, hi = (n, n + 1) if n is not None else (0.0, 9.5)
        clean["pct_chg"] = {"on": True, "lo": round(lo, 2), "hi": round(hi, 2),
                             "type": sp.get("type", "range"), "estimated": n is None}
    # v11：N 日累计涨幅口语（超过/不超过 N%），单边区间，另一侧留空不补默认
    ret = _match_ret_period(t)
    if ret:
        rbucket, rkey, rlo, rhi = ret
        if rbucket == "spec" and rkey in specmap:
            rsp = specmap[rkey]
            clean[rkey] = {"on": True, "lo": rlo, "hi": rhi,
                           "type": rsp.get("type", "range"), "estimated": False}
        elif rbucket == "ext" and rkey in extmap:
            rsp = extmap[rkey]
            extra[rkey] = {"on": True, "lo": rlo, "hi": rhi, "type": rsp.get("type", "range"),
                           "field": rsp.get("field"), "label": rsp.get("label", rkey),
                           "estimated": False}
    # v8：每股收益(EPS)口语：每股收益/每股盈利/益大于 N 块(元) → eps 下限
    if "eps" in specmap:
        if any(w in t for w in ("每股收益", "每股盈利", "eps", "每股赚", "益大于", "每股利润")):
            m = re.search(r"(?:每股收益|每股盈利|EPS|每股赚|益大于|每股利润|益)[^\d]{0,8}(\d+(?:\.\d+)?)", t)
            eps_n = float(m.group(1)) if m else 0.0
            clean["eps"] = {"on": True, "lo": eps_n, "hi": None, "type": "min",
                            "estimated": eps_n == 0.0}
    # v12：收盘价/股价价格门槛口语：大于 N 元 → lo，小于 N 元 → hi，单边不补默认区间
    if "close" in specmap:
        cp = _match_close_price(t)
        if cp:
            side, n = cp
            clean["close"] = {"on": True, "lo": n if side == "lo" else None,
                              "hi": n if side == "hi" else None,
                              "type": "range", "estimated": False}
    # v12：行业 / 概念文本包含口语 → extra 文本通道（关键词匹配，缺库放过）
    for bucket, kw in _match_sector(t):
        key = "concept_contains" if bucket == "concept" else "industry_contains"
        if key in extmap:
            sp = extmap[key]
            extra[key] = {"on": True, "text": kw, "lo": None, "hi": None,
                          "type": "text", "field": sp.get("field"),
                          "label": f"{sp.get('label', key)}：{kw}", "estimated": False}
    # v194：任意周期均线（本地日线现算）。10/20 日已落截面快照，走固定兜底，避免重复叠加
    ma = _match_ma_period(t)
    if ma:
        direction, n = ma
        if n not in (10, 20):
            key = "ma_above" if direction == "above" else "ma_below"
            if key in seqmap:
                sp = seqmap[key]
                seqs[key] = {"on": True, "period": n, "dir": sp.get("dir"),
                             "kind": sp.get("kind"), "type": "bool",
                             "label": sp["label"].format(N=n), "estimated": True}
    return clean, extra, seqs


# ---------------------------------------------------------------------------
# 模型调用
# ---------------------------------------------------------------------------

def _build_messages(brief, text, ext_brief_list=None, seq_brief_list=None):
    whitelist = json.dumps(brief, ensure_ascii=False)
    ext_block = ""
    if ext_brief_list:
        ext_block = (
            "\n\n扩展指标（截面已有、界面无控件，可直接生成条件参与筛选）：\n"
            "```json\n" + json.dumps(ext_brief_list, ensure_ascii=False) + "\n```\n"
            "序列字段口径：连续下跌/上涨天数按收盘价逐日对比前收（末根向前数，平盘中断）；"
            "当日量/5日均量倍数 >1 为放量、<1 为缩量；近3/5日涨幅＝末收相对 3/5 日前收盘的涨跌%。"
            "用户说「连续 N 日下跌/上涨」时，天数取 N 填入对应 min 下限；说「放量/量大」给放量倍数经验区间 1.2~2.5。"
            "「10 日均线以上/站上 10 日线」对应 above_ma10（bool，on=true）；说 20 日线则用白名单 above_ma20。\n"
            "text 类型（industry_contains 行业 / concept_contains 概念）：关键词放 `text` 字段，"
            "如「食品行业/食品加工」→ industry_contains 的 text=\"食品\"；「锂电池概念/题材」→ concept_contains 的 text=\"锂电池\"。"
        )
    seq_block = ""
    if seq_brief_list:
        seq_block = (
            "\n\n序列派生指标（本地日线可现场现算，不必预存快照列；conditions 里带 period 参数）：\n"
            "```json\n" + json.dumps(seq_brief_list, ensure_ascii=False) + "\n```\n"
            "如「站上 17 日线」→ ma_above，period=17；「跌破 30 日线」→ ma_below，period=30。"
            "周期取口语里的数字，clamp 到清单 period_min~period_max；方向按 above/below。"
        )
    sys_prompt = (
        "你是 A 股本地选股工具的「自然语言条件翻译器」。先从用户口语里提取关键意图"
        "（市值/价格/涨幅/量能/换手/趋势/资金/估值/盈利/成长/现金流/技术指标等），"
        "再翻译成本地已有的结构化条件，字段取自下方白名单、扩展指标或序列派生清单。\n"
        "硬性规则：\n"
        "1. 映射覆盖现有数据能算的任何条件，不要轻易丢弃：①能对上白名单 key 的进 conditions；"
        "②白名单没有、但扩展指标清单有字段（截面快照已有，含行业/概念文本包含）的进 extra；"
        "③快照没存、但本地日线能现算的进序列派生（带 period 等参数）；"
        "④只有这三类来源都不具备的维度才放进 unrecognized，标注「本地暂无数据」、不生成条件。"
        "先审本地数据能不能算：截面有字段、或日线能派生，就要生成条件；"
        "不要因为界面控件默认区间窄、快照没预存列、或口语不精确就不敢给。对上现有控件的标到 conditions，"
        "超出现有控件但数据能算的走 extra/seq，按分析出的内容直接筛。\n"
        "同一指标只进一个桶（conditions / extra / seq 择一），不要在两处重复表达同一语义。\n"
        "2. bool 只给 on=true；min 只给 lo（下限）；max 只给 lo（上限值）；range 给 lo/hi。"
        "用户明确说出的数字照用、不改动；用户没给数值的模糊高低词（量大、低换手、活跃、低位、"
        "不贵）由你按 A 股通用市场经验推算成合理数值/区间，代码不预设档位限制你，推算结果"
        "在该项加 \"estimated\": true，用户明确给出的数值不加。清单确实没有默认值的维度才给 null。\n"
        "2a. 单边区间：口语只说一侧时，另一侧给 null，不要补默认区间。如「涨幅超过 40%」只设下限"
        " lo=40、hi=null；「涨幅不超过 30%」只设上限 hi=30、lo=null。\n"
        "2b. 当日涨跌幅 pct_chg：上涨给正区间、下跌给负区间；如「跌 5%/跌幅5」给 lo≈-6、hi≈-5，"
        "「涨 5%/涨幅5」给 lo≈5、hi≈6；百分比数字从口语里抽取，不要套用默认的上涨区间。\n"
        "2d. 累计涨幅方向别搞反：ret20/ret65/ret130 是区间强弱条件。「超过/大于/高于/N 以上」"
        "是下限强势，进对应 range 的 lo；「不超过/以内/小于/低于」是上限，进 hi。"
        "ret20_cap 是防追高上限（超过即剔除），只有用户说「涨幅控制在多少以内/防追高/别涨太多」"
        "才用；用户说「超过 40%」这种强势诉求禁止套到 ret20_cap，方向相反。\n"
        "2e. 价格门槛 close（收盘价/股价/价位）：「大于/高于/超过 N 元」→ close lo=N、hi=null；"
        "「小于/低于/不到 N 元」→ close hi=N、lo=null；不要套用默认 3~50 元区间，数字照口语抽取。\n"
        "2c. 模糊量能/换手术语（量大、放量、活跃、低换手、高换手）按经验推放量倍数、成交额或"
        "换手区间，推定值标 estimated=true；数值不要求精确，取通常活跃/清淡的一般水平即可，"
        "不必套用固定档位。\n"
        "3. 门槛判定与风险剔除由本地程序完成，你只翻译条件；\n"
        "4. 禁止输出买入/卖出/加仓/减仓/目标价/仓位/抄底/逃顶等建议表述；\n"
        "5. note 用一句中文说明这套条件在找什么样的票，不含买卖结论。\n"
        "只输出一个 JSON 对象，不要代码围栏、不要额外解释。"
    )
    user_prompt = (
        f"白名单字段（key/label/type/默认区间）：\n```json\n{whitelist}\n```"
        f"{ext_block}\n\n"
        f"{seq_block}\n\n"
        f"用户需求：「{text}」\n\n"
        "输出格式：\n"
        '{"conditions":{"<key>":{"on":true,"lo":<number|null>,"hi":<number|null>,"period":<number|null>,"estimated":<true|false>}},'
        '"unrecognized":["需求提到但本地没有的维度"],"note":"一句条件说明"}\n'
        "序列派生项用 period 传周期（如 ma_above 的 period=17）；estimated 仅对推定补值的项置 true，用户明确给出的数值置 false 或省略。"
        "extra/seq 与 conditions 同结构；text 类型（行业/概念）用 \"text\" 传关键词字符串，不用 lo/hi。"
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]


def translate(text, spec, use_llm=True):
    """翻译入口。spec 为 COND_SPEC 列表；返回产物 dict（见模块 docstring）。"""
    text = (text or "").strip()
    if not text:
        return {"conditions": {}, "extra": {}, "seq": {}, "dropped": [], "unrecognized": [],
                "note": None, "source": "none", "meta": {"reason": "空输入"}}

    # ---- 优先 LLM ----
    if use_llm and llm is not None and llm.is_enabled():
        meta = {}
        try:
            cfg = llm.load_config()
            msgs = _build_messages(spec_brief(spec), text, ext_brief(), seq_brief())
            content, usage, elapsed, model = llm._post_chat(
                cfg, msgs, cfg.get("timeout", 90))
            meta = {"model": model, "elapsed": elapsed, "usage": usage}
            obj = llm._extract_json(content)
            if obj is None:
                meta["reason"] = "json_parse_fail"
                raise ValueError("JSON 解析失败")
            clean, extra, seqs, dropped, unrec, note = validate(obj, spec)
            return {
                "conditions": clean, "extra": extra, "seq": seqs, "dropped": dropped,
                "unrecognized": unrec, "note": note, "source": "llm", "meta": meta,
            }
        except Exception as e:
            meta["reason"] = str(e)[:200]
            clean_local, extra_local, seq_local = local_rule(text, spec)
            return {
                "conditions": clean_local, "extra": extra_local, "seq": seq_local, "dropped": [],
                "unrecognized": [], "note": _local_note(clean_local, extra_local, seq_local, spec),
                "source": "local" if clean_local or extra_local or seq_local else "none", "meta": meta,
            }

    # ---- 本地兜底 ----
    clean, extra, seqs = local_rule(text, spec)
    return {
        "conditions": clean, "extra": extra, "seq": seqs, "dropped": [], "unrecognized": [],
        "note": _local_note(clean, extra, seqs, spec),
        "source": "local" if clean or extra or seqs else "none",
        "meta": {"reason": "llm_disabled" if (llm is None or not llm.is_enabled()) else "skipped"},
    }


def _local_note(clean, extra, seqs, spec):
    specmap = {s["key"]: s["label"] for s in spec}
    extmap = {s["key"]: s["label"] for s in EXT_SPEC}
    seqmap = {s["key"]: s for s in SEQ_SPEC}
    parts = ([specmap.get(k, k) for k in clean] + [extmap.get(k, k) for k in extra]
             + [c.get("label", k) for k, c in seqs.items()])
    if not parts:
        return "本地规则未识别到可映射的条件，可换用更具体的表述（如价格区间、换手率、ROE、市值）。"
    return "本地关键词粗匹配：" + "、".join(parts)


if __name__ == "__main__":
    # 桩测：用一份精简白名单验证校验与本地兜底（不依赖网络/Key）
    demo_spec = [
        {"key": "not_st", "label": "排除 ST/退市风险", "type": "bool", "cat": "常用"},
        {"key": "total_mv", "label": "总市值(亿)", "type": "range", "cat": "估值",
         "field": "total_mv_yi", "scale_lo": 0, "scale_hi": 5000},
        {"key": "price_pos_250", "label": "近一年价格位置", "type": "range", "cat": "估值位置",
         "field": "price_pos_250", "scale_lo": 0, "scale_hi": 100},
        {"key": "amount_yi", "label": "成交额(亿元)", "type": "min", "cat": "量能技术"},
        {"key": "turnover", "label": "换手率(%)", "type": "range", "cat": "量能技术"},
        {"key": "eps", "label": "每股收益(元)", "type": "min", "cat": "盈利能力"},
        {"key": "profit_yoy", "label": "净利同比(%)", "type": "range", "cat": "成长"},
        {"key": "kj_fund5", "label": "5日主力净流入>0", "type": "bool", "cat": "量能技术"},
        {"key": "ret20", "label": "20日涨幅(%)", "type": "range", "cat": "价格",
         "field": "ret20", "scale_lo": -60, "scale_hi": 100},
        {"key": "above_ma20", "label": "站上20日均线", "type": "bool", "cat": "量能技术"},
        {"key": "close", "label": "收盘价(元)", "type": "range", "cat": "价格"},
    ]
    demo_raw = {
        "conditions": {
            "total_mv": {"on": True, "lo": 30, "hi": 300},
            "price_pos_250": {"on": True, "lo": 5, "hi": 35},
            "amount_yi": {"on": True, "lo": 2.5},
            "kj_fund5": {"on": True},
            "vol_ratio": {"on": True, "lo": 1.2, "hi": 5.0},
            "ma_above": {"on": True, "period": 17},
            "above_ma20": {"on": True},
            "fake_key": {"on": True, "lo": 1},
        },
        "unrecognized": ["行业地位排名"],
        "note": "找中盘、年内位置偏低、成交活跃且主力近期净流入的票。",
    }
    clean, extra, seqs, dropped, unrec, note = validate(demo_raw, demo_spec)
    assert "fake_key" in dropped and "fake_key" not in clean
    assert clean["total_mv"]["on"] and clean["total_mv"]["lo"] == 30.0 \
        and clean["total_mv"]["hi"] == 300.0 and clean["total_mv"]["type"] == "range"
    assert clean["total_mv"]["estimated"] is False
    assert clean["amount_yi"]["type"] == "min" and clean["amount_yi"]["hi"] is None
    assert "vol_ratio" in extra and extra["vol_ratio"]["field"] == "vol_ratio"
    assert "ma_above" in seqs and seqs["ma_above"]["period"] == 17
    assert seqs["ma_above"]["dir"] == "above" and "17" in seqs["ma_above"]["label"]
    assert unrec == ["行业地位排名"]

    local = translate("找小盘、低位放量、量比放大的票", demo_spec, use_llm=False)
    assert local["source"] in ("local", "none")
    assert "total_mv" in local["conditions"]
    assert "vol_ratio" in local["extra"]

    # v6：模糊词推定区间 + estimated 标记
    c_amt, e_amt, _s_amt = local_rule("今日量大，成交活跃", demo_spec)
    assert e_amt["vol_ma5_ratio"]["estimated"] is True
    assert e_amt["vol_ma5_ratio"]["lo"] == 1.2 and e_amt["vol_ma5_ratio"]["hi"] == 2.5
    c_pct, _, _s_pct = local_rule("今日跌幅5", demo_spec + [
        {"key": "pct_chg", "label": "涨幅%", "type": "range", "cat": "价格"}])
    assert c_pct["pct_chg"]["lo"] == -6.0 and c_pct["pct_chg"]["hi"] == -5.0
    assert c_pct["pct_chg"]["estimated"] is False
    c_pct0, _, _s_pct0 = local_rule("今日下跌", demo_spec + [
        {"key": "pct_chg", "label": "涨幅%", "type": "range", "cat": "价格"}])
    assert c_pct0["pct_chg"]["estimated"] is True
    # v7：低/高换手本地保底档（推定）
    c_low, _, _s_low = local_rule("低换手，冷门", demo_spec)
    assert c_low["turnover"]["lo"] == 0.0 and c_low["turnover"]["hi"] == 3.0
    assert c_low["turnover"]["estimated"] is True
    c_high, _, _s_high = local_rule("高换手，交投热烈", demo_spec)
    assert c_high["turnover"]["lo"] == 8.0 and c_high["turnover"]["hi"] == 100.0
    # v8：EPS 口语抽数字；ext_brief 无参不报错（LLM 路径崩溃回归）
    c_eps, _, _s_eps = local_rule("益大于1块钱", demo_spec)
    assert c_eps["eps"]["lo"] == 1.0 and c_eps["eps"]["estimated"] is False
    c_eps0, _, _s_eps0 = local_rule("每股收益为正", demo_spec)
    assert c_eps0["eps"]["lo"] == 0.0 and c_eps0["eps"]["estimated"] is True
    # v194：任意周期均线本地兜底 → seq
    c_ma, e_ma, s_ma = local_rule("站上17日线", demo_spec)
    assert "ma_above" in s_ma and s_ma["ma_above"]["period"] == 17
    c_mb, _, s_mb = local_rule("跌破30日线", demo_spec)
    assert "ma_below" in s_mb and s_mb["ma_below"]["period"] == 30
    # v11：N 日涨幅方向——超过按下限单边、不超过按上限单边，另一侧留空
    c_r20, _, _s_r20 = local_rule("20日涨幅超过40%", demo_spec)
    assert c_r20["ret20"]["lo"] == 40.0 and c_r20["ret20"]["hi"] is None
    c_r20u, _, _s_r20u = local_rule("20日涨幅不超过30%", demo_spec)
    assert c_r20u["ret20"]["hi"] == 30.0 and c_r20u["ret20"]["lo"] is None
    # v11：同义折叠——above_ma20 已在白名单时，seq 里的 20 日站上均线被删
    _dc = {"above_ma20": True}
    _de = {}
    _ds = {"ma_above": {"kind": "ma", "dir": "above", "period": 20, "label": "站上20日线"},
           "ma_above17": {"kind": "ma", "dir": "above", "period": 17, "label": "站上17日线"}}
    _dedupe(_dc, _de, _ds, demo_spec, EXT_SPEC)
    assert "ma_above" not in _ds and "ma_above17" in _ds
    # v12：收盘价价格门槛——大于 N 元落 lo，低于 N 元落 hi，单边不补默认区间
    c_close, _, _s_close = local_rule("收盘价大于5元", demo_spec)
    assert c_close["close"]["lo"] == 5.0 and c_close["close"]["hi"] is None
    c_closeu, _, _s_closeu = local_rule("股价低于8块", demo_spec)
    assert c_closeu["close"]["hi"] == 8.0 and c_closeu["close"]["lo"] is None
    # v12：行业 / 概念文本包含通道
    _, e_ind, _s_ind = local_rule("找食品行业的票", demo_spec)
    assert e_ind["industry_contains"]["text"] == "食品" and e_ind["industry_contains"]["type"] == "text"
    _, e_con, _s_con = local_rule("锂电池概念", demo_spec)
    assert e_con["concept_contains"]["text"] == "锂电池"
    # v12：validate 规整 text 分支，关键词保留、类型 text
    raw_text = {"conditions": {"industry_contains": {"on": True, "text": "汽车"}}}
    _cc, _ee, _ss, _dd, _uu, _nn = validate(raw_text, demo_spec)
    assert _ee["industry_contains"]["text"] == "汽车" and _ee["industry_contains"]["type"] == "text"
    assert isinstance(ext_brief(), list) and len(ext_brief()) > 0
    assert isinstance(seq_brief(), list) and len(seq_brief()) > 0
    print("nl_cond_v12 OK")
    print("本地兜底条件：", list(local["conditions"].keys()))
    print("本地扩展直筛：", list(local["extra"].keys()))
    print("本地序列派生：", list(local.get("seq", {}).keys()))
