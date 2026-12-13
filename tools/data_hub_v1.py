# -*- coding: utf-8 -*-
r"""data_hub_v1.py —— 统一本地缓存状态 / 新鲜度 / 兜底原因（v182）。

统一口径（与拍板一致）：
    数据尽量落本地；取数时——
      1. 本地最新 → 直接用本地（status=fresh）；
      2. 本地不是最新 → 联网刷新，成功写回本地（status=online）；
      3. 联网失败但有旧档 → 回退旧档并标注原因（status=stale）；
      4. 本地无档且联网失败 → 标 missing + 取不到的原因，字段留空放过，不剔除股票。

每份本地库在 ``out\_meta\<kind>.json`` 记一份统一状态元数据::

    {
      "kind": "spot",
      "as_of": "2026-12-11",      # 数据所属交易日 / 报告期 / 自然日
      "source": "东财 stock_zh_a_spot_em",
      "status": "online|fresh|stale|missing|skipped",
      "reason": "接口限流，请稍后重试",   # 取不到时的标准化原因
      "rows": 5320,
      "updated": "2026-12-11",
      "rule": "day"               # fresh / report_period / none
    }

状态说明：
    online   本轮联网成功并写回本地；
    fresh    本地已是最新，未联网（缓存命中）；
    stale    联网失败/空表，回退本地旧档；
    missing  本地无档且联网失败；
    skipped  批量刷新时缓存命中、跳过联网。

新鲜度规则（按源类型）：
    day            按自然日判断，超过 max_age_days 视为不最新；
    report_period  财务类：只要存有有效报告期即视为新鲜（不按天过期）；
    none           由调用方脚本自行判新鲜度，hub 只记录状态。
"""
import datetime as _dt
import json
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META_DIR = os.path.join(BASE, "out", "_meta")

# kind -> 新鲜度规则
RULES = {
    "kline":     {"rule": "none",          "max_age_days": 1},
    "basic":     {"rule": "day",           "max_age_days": 7},
    "snapshot":  {"rule": "day",           "max_age_days": 1},
    "spot":      {"rule": "day",           "max_age_days": 1},
    "fund_flow": {"rule": "day",           "max_age_days": 2},
    "finance":   {"rule": "report_period", "max_age_days": None},
    "sentiment": {"rule": "day",           "max_age_days": 1},
    "concept":   {"rule": "day",           "max_age_days": 3},
    "deep":      {"rule": "report_period", "max_age_days": None},
}

STATUS_LABEL = {
    "online": "本轮在线更新",
    "fresh": "本地最新",
    "stale": "旧档兜底（在线未取到）",
    "missing": "无本地数据且在线未取到",
    "skipped": "缓存命中，跳过",
}

# 限流 / 空表 / 网络等关键词 → 标准化中文原因
_LIMIT_KEYS = ("限流", "频繁", "429", "too many", "rate limit", "permission", "禁")
_NET_KEYS = ("timeout", "timed out", "connection", "ConnectionError", "URLError",
             "网络", "断网", "timed out", "Max retries", "SSL", "proxy")
_EMPTY_KEYS = ("返回空", "空表", "no data", "0 条")


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def meta_path(kind):
    return os.path.join(META_DIR, f"{kind}.json")


def load_meta(kind):
    """读某源状态元数据；文件缺失/损坏返回 {}。"""
    p = meta_path(kind)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_meta(kind, status, reason="", source="", as_of="", rows=0, extra=None):
    """统一写状态元数据。失败不抛异常，不阻断主流程。"""
    try:
        os.makedirs(META_DIR, exist_ok=True)
        rule = RULES.get(kind, {}).get("rule", "none")
        meta = {
            "kind": kind,
            "as_of": as_of or _today(),
            "source": source,
            "status": status,
            "reason": reason or "",
            "rows": rows,
            "updated": _today(),
            "rule": rule,
        }
        if extra:
            meta.update(extra)
        with open(meta_path(kind), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        return meta
    except Exception:
        return {}


def classify_reason(exc):
    """把异常 / 文案归类成标准化中文取不到原因。"""
    if exc is None:
        return "未知原因"
    text = str(exc)
    low = text.lower()
    if any(k.lower() in low for k in _LIMIT_KEYS):
        return "接口限流，请稍后重试"
    if any(k.lower() in low for k in _EMPTY_KEYS) or text.strip() == "":
        return "接口返回空"
    if any(k.lower() in low for k in _NET_KEYS):
        return "网络异常，请检查连接"
    # 取首段可读信息，截短
    head = re.split(r"[:：]", text)[0].strip()
    return (head or "接口异常")[:60]


def _age_days(meta):
    """meta.as_of 距今天数；取不到返回 None。"""
    as_of = meta.get("as_of") or meta.get("updated") or ""
    try:
        d = _dt.datetime.strptime(str(as_of)[:10], "%Y-%m-%d").date()
        return (_dt.date.today() - d).days
    except Exception:
        return None


def is_fresh(meta, kind=""):
    """按规则判断本地是否最新。无 meta → False。"""
    if not meta:
        return False
    rule = (RULES.get(kind) or RULES.get(meta.get("kind"), {})).get("rule", "none")
    if meta.get("status") == "missing":
        return False
    if rule == "report_period":
        # 财务/深度类：存有有效报告期即视为新鲜
        return bool(meta.get("as_of") or meta.get("report_date"))
    if rule == "none":
        # 脚本自判：hub 不代为判新鲜，有 meta 且非 missing 即认为可用
        return meta.get("status") != "missing"
    max_age = (RULES.get(kind) or RULES.get(meta.get("kind"), {})).get("max_age_days")
    age = _age_days(meta)
    if age is None:
        return False
    return age <= (max_age if max_age is not None else 1)


def describe(kind):
    """供界面展示：返回 (状态中文, 原因)。无记录返回 ('', '')。"""
    meta = load_meta(kind)
    if not meta:
        return "", ""
    label = STATUS_LABEL.get(meta.get("status"), meta.get("status", ""))
    reason = meta.get("reason") or ""
    return label, reason


def resolve(kind, load_local, fetch_online, persist=None, source="", as_of=""):
    r"""统一兜底闭环（供按需逐只 / 单源取数调用）。

    参数：
        load_local   : () -> local_data（本地读取，空/None 表示无本地）；
        fetch_online : () -> online_data（联网取数，空/None 表示取不到；
                       抛异常也算失败）；
        persist      : (online_data) -> None，联网成功后写回本地；可空；
        source       : 数据源名称，记入 meta。

    返回：
        dict {data, status, reason, meta}
        status ∈ fresh / online / stale / missing；data 在 stale 时为旧档，
        missing 时为 None。
    """
    def _empty(d):
        if d is None:
            return True
        if isinstance(d, (list, dict)) and len(d) == 0:
            return True
        return False

    local = load_local()
    meta = load_meta(kind)

    # 1) 本地最新 → 用本地
    if not _empty(local) and is_fresh(meta, kind):
        save_meta(kind, "fresh", source=source,
                  as_of=meta.get("as_of", as_of), rows=len(local) if hasattr(local, "__len__") else 0)
        return {"data": local, "status": "fresh", "reason": "", "meta": meta}

    # 2) 联网
    online, err = None, ""
    try:
        online = fetch_online()
    except Exception as e:
        err = classify_reason(e)
    if _empty(online):
        err = err or "接口返回空"

    if not _empty(online):
        try:
            if persist:
                persist(online)
        except Exception as e:
            err = classify_reason(e)
        rows = len(online) if hasattr(online, "__len__") else 0
        save_meta(kind, "online", reason="", source=source, as_of=as_of, rows=rows)
        return {"data": online, "status": "online", "reason": "", "meta": {}}

    # 3) 联网失败：回退旧档 / 标 missing
    reason = err or "接口返回空"
    if not _empty(local):
        save_meta(kind, "stale", reason=reason, source=source,
                  as_of=meta.get("as_of", as_of),
                  rows=len(local) if hasattr(local, "__len__") else 0)
        return {"data": local, "status": "stale", "reason": reason, "meta": meta}
    save_meta(kind, "missing", reason=reason, source=source, as_of=as_of, rows=0)
    return {"data": None, "status": "missing", "reason": reason, "meta": {}}
