# -*- coding: utf-8 -*-
r"""sentiment_store_v1.py —— 资金 / 情绪批量本地缓存（阶段 1c）。

背景：
    截面已有行情、财报、主力资金（本地 fund_flow），但缺两融杠杆情绪、龙虎榜
    事件、未来解禁抛压、北向持股与股东户数趋势。本工具把能批量拉的三源
    （两融、龙虎榜、解禁）落聚合 JSON 供截面 join；逐只限流的两源（北向持股、
    股东户数）按名单落个股 JSON。任一源限流/失败沿用旧缓存、不阻断主流程；
    未缓存的票截面侧留空放过。

输出目录 ``out\sentiment\``::

    margin_latest.json   两融（最近一个可取交易日，sse+szse 合并）
        {date, data: {code6: {rzye 融资余额(元), rzmre 融资买入额(元),
                              rqyl 融券余量, rqye 融券余额(元,仅szse),
                              rzrqye 两融余额(元,仅szse)}}}
    lhb_latest.json      龙虎榜（近 N 日按代码聚合）
        {as_of, data: {code6: {name, last_date, times 上榜次数,
                              net_buy 累计净买额(元), last_net_buy 最近净买额(元),
                              reason 最近上榜原因, turnover 最近成交额(元)}}}
    release_latest.json  未来解禁（按代码取最近一条）
        {as_of, horizon_days, data: {code6: {name, next_date,
                              release_mv_yi 解禁市值(亿), circ_ratio 占解禁前流通市值比例(%),
                              share_type 限售股类型}}}
    hsgt\<code6>.json    北向持股（逐只，最新一期 + 近 5 期尾部）
    gdhs\<code6>.json    股东户数（逐只，最新一期）

CLI::

    python 工具\sentiment_store_v1.py --all                 # 批量三源 + 自选名单逐只
    python 工具\sentiment_store_v1.py --margin --lhb --release
    python 工具\sentiment_store_v1.py --hsgt --gdhs --section --limit 300
    python 工具\sentiment_store_v1.py --codes 600000,000001 --hsgt --gdhs --print

复用：``load_margin / load_lhb / load_release / load_hsgt / load_gdhs(code6)``
各返回 dict（缺缓存返回 {}）。
"""
import argparse
import datetime as _dt
import json
import os
import time

import data_hub_v1 as hub
import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SENT_DIR = os.path.join(BASE, "out", "sentiment")
HSGT_DIR = os.path.join(SENT_DIR, "hsgt")
GDHS_DIR = os.path.join(SENT_DIR, "gdhs")
SECTION_JSON = os.path.join(BASE, "out", "scan_section.json")
WATCHLIST_CSV = os.path.join(BASE, "out", "自选", "自选股.csv")

MARGIN_JSON = os.path.join(SENT_DIR, "margin_latest.json")
LHB_JSON = os.path.join(SENT_DIR, "lhb_latest.json")
RELEASE_JSON = os.path.join(SENT_DIR, "release_latest.json")

LHB_DAYS = 20          # 龙虎榜回看自然日
RELEASE_HORIZON = 90   # 解禁前瞻自然日
MARGIN_LOOKBACK = 5    # 两融日期回退天数
HSGT_TAIL = 5         # 北向保留近 5 期尾部


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def _num(v):
    try:
        x = float(str(v).replace(",", "").replace("%", ""))
        return None if x != x else x
    except Exception:
        return None


def _stock_code(code):
    """过滤 ETF/基金/债券，只留 A 股 6 位（0/3/4/6/8 开头）。"""
    c6 = ki.code6_of(code)
    if len(c6) == 6 and c6[0] in "03468":
        return c6
    return ""


def _load_json(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


# ---------- 批量：两融 ----------

def _margin_one(exchange, date):
    import akshare as ak
    if exchange == "sse":
        df = ak.stock_margin_detail_sse(date=date)
    else:
        df = ak.stock_margin_detail_szse(date=date)
    out = {}
    if df is None or len(df) == 0:
        return out
    for _, r in df.iterrows():
        c6 = _stock_code(r.get("标的证券代码") if exchange == "sse" else r.get("证券代码"))
        if not c6:
            continue
        if exchange == "sse":
            out[c6] = {
                "rzye": _num(r.get("融资余额")),
                "rzmre": _num(r.get("融资买入额")),
                "rqyl": _num(r.get("融券余量")),
                "rqye": None, "rzrqye": None,
            }
        else:
            out[c6] = {
                "rzye": _num(r.get("融资余额")),
                "rzmre": _num(r.get("融资买入额")),
                "rqyl": _num(r.get("融券余量")),
                "rqye": _num(r.get("融券余额")),
                "rzrqye": _num(r.get("融资融券余额")),
            }
    return out


def fetch_margin():
    """从今天往回找第一个两源都非空的交易日；返回 (date, data dict)。"""
    import akshare as ak  # noqa: F401
    today = _dt.date.today()
    for back in range(MARGIN_LOOKBACK + 1):
        d = today - _dt.timedelta(days=back)
        ds = d.strftime("%Y%m%d")
        try:
            sse = _margin_one("sse", ds)
            szse = _margin_one("szse", ds)
        except Exception as e:
            print(f"  ⚠ 两融 {ds} {type(e).__name__}: {str(e)[:80]}")
            continue
        if sse or szse:
            data = dict(sse)
            for c6, v in szse.items():
                if c6 in data:
                    # 深市字段补齐（融券余额/两融余额仅深市有）
                    data[c6].update({k: v[k] for k in ("rqye", "rzrqye") if v[k] is not None})
                else:
                    data[c6] = v
            return d.strftime("%Y-%m-%d"), data
    return None, {}


# ---------- 批量：龙虎榜 ----------

def fetch_lhb():
    import akshare as ak
    end = _dt.date.today()
    start = end - _dt.timedelta(days=LHB_DAYS)
    df = ak.stock_lhb_detail_em(start_date=start.strftime("%Y%m%d"),
                                 end_date=end.strftime("%Y%m%d"))
    agg = {}
    if df is None or len(df) == 0:
        return agg
    for _, r in df.iterrows():
        c6 = _stock_code(r.get("代码"))
        if not c6:
            continue
        net = _num(r.get("龙虎榜净买额"))
        turnover = _num(r.get("龙虎榜成交额"))
        date = str(r.get("上榜日") or "")[:10]
        name = str(r.get("名称") or "").strip()
        reason = str(r.get("上榜原因") or "").strip()
        cur = agg.get(c6)
        if cur is None:
            agg[c6] = {"name": name, "last_date": date, "times": 1,
                       "net_buy": net, "last_net_buy": net,
                       "reason": reason, "turnover": turnover}
        else:
            cur["times"] += 1
            if net is not None:
                cur["net_buy"] = (cur["net_buy"] or 0) + net
            if date >= cur["last_date"]:
                cur["last_date"] = date
                cur["last_net_buy"] = net
                cur["reason"] = reason
                cur["turnover"] = turnover
    return agg


# ---------- 批量：未来解禁 ----------

def fetch_release():
    import akshare as ak
    start = _dt.date.today()
    end = start + _dt.timedelta(days=RELEASE_HORIZON)
    df = ak.stock_restricted_release_detail_em(start_date=start.strftime("%Y%m%d"),
                                               end_date=end.strftime("%Y%m%d"))
    agg = {}
    if df is None or len(df) == 0:
        return agg
    for _, r in df.iterrows():
        c6 = _stock_code(r.get("股票代码"))
        if not c6:
            continue
        mv = _num(r.get("实际解禁市值"))
        item = {
            "name": str(r.get("股票简称") or "").strip(),
            "next_date": str(r.get("解禁时间") or "")[:10],
            "release_mv_yi": round(mv / 1e8, 4) if mv is not None else None,
            "circ_ratio": _num(r.get("占解禁前流通市值比例")),
            "share_type": str(r.get("限售股类型") or "").strip(),
        }
        prev = agg.get(c6)
        # 保留最近解禁日；同日取解禁市值较大的一批
        if prev is None or item["next_date"] < prev["next_date"] or (
                item["next_date"] == prev["next_date"] and
                (item["release_mv_yi"] or 0) > (prev["release_mv_yi"] or 0)):
            agg[c6] = item
    return agg


# ---------- 逐只：北向 ----------

def fetch_hsgt(code6, name=""):
    import akshare as ak
    df = ak.stock_hsgt_individual_em(symbol=code6)
    if df is None or len(df) == 0:
        return None
    df = df.sort_values("持股日期")
    last = df.iloc[-1]
    last_date = str(last.get("持股日期"))[:10]
    tail = []
    for _, r in df.tail(HSGT_TAIL).iterrows():
        tail.append({"date": str(r.get("持股日期"))[:10],
                      "hold_shares": _num(r.get("持股数量")),
                      "hold_pct": _num(r.get("持股数量占A股百分比")),
                      "chg_shares": _num(r.get("今日增持股数")),
                      "chg_mv": _num(r.get("今日增持资金"))})
    # 北向自 2024-08 起披露规则调整，源端历史序列可能停止更新；陈旧 >90 天判失效
    stale = False
    try:
        dd = _dt.datetime.strptime(last_date, "%Y-%m-%d").date()
        stale = (_dt.date.today() - dd).days > 90
    except Exception:
        stale = True
    return {
        "code": code6, "name": name or "",
        "date": last_date, "is_stale": stale,
        "hold_shares": _num(last.get("持股数量")),
        "hold_mv": _num(last.get("持股市值")),
        "hold_pct": _num(last.get("持股数量占A股百分比")),
        "chg_shares": _num(last.get("今日增持股数")),
        "chg_mv": _num(last.get("今日增持资金")),
        "tail": tail, "updated": _today(),
        "source": "沪深港通个股持股 stock_hsgt_individual_em",
    }


# ---------- 逐只：股东户数 ----------

def fetch_gdhs(code6, name=""):
    import akshare as ak
    df = ak.stock_zh_a_gdhs_detail_em(symbol=code6)
    if df is None or len(df) == 0:
        return None
    df = df.sort_values("股东户数统计截止日")
    last = df.iloc[-1]
    return {
        "code": code6, "name": name or str(last.get("名称") or "").strip(),
        "date": str(last.get("股东户数统计截止日"))[:10],
        "holders": _num(last.get("股东户数-本次")),
        "holders_prev": _num(last.get("股东户数-上次")),
        "change": _num(last.get("股东户数-增减")),
        "change_pct": _num(last.get("股东户数-增减比例")),
        "avg_mv": _num(last.get("户均持股市值")),
        "announce_date": str(last.get("股东户数公告日期"))[:10],
        "updated": _today(),
        "source": "股东户数 stock_zh_a_gdhs_detail_em",
    }


# ---------- 读取复用 ----------

def load_margin(code6):
    d = _load_json(MARGIN_JSON)
    return (d.get("data") or {}).get(ki.code6_of(code6)) or {}


def load_lhb(code6):
    d = _load_json(LHB_JSON)
    return (d.get("data") or {}).get(ki.code6_of(code6)) or {}


def load_release(code6):
    d = _load_json(RELEASE_JSON)
    return (d.get("data") or {}).get(ki.code6_of(code6)) or {}


def load_hsgt(code6):
    p = os.path.join(HSGT_DIR, ki.code6_of(code6) + ".json")
    return _load_json(p)


def load_gdhs(code6):
    p = os.path.join(GDHS_DIR, ki.code6_of(code6) + ".json")
    return _load_json(p)


# ---------- 名单 ----------

def _candidates(section, limit):
    codes = {}
    if os.path.exists(WATCHLIST_CSV):
        try:
            import csv
            with open(WATCHLIST_CSV, "r", encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    c6 = ki.code6_of(r.get("代码") or r.get("code"))
                    if c6:
                        codes[c6] = str(r.get("名称") or "")
        except Exception:
            pass
    if section and os.path.exists(SECTION_JSON):
        try:
            j = _load_json(SECTION_JSON)
            rows = j.get("rows", j) if isinstance(j, dict) else j
            for r in (rows or []):
                c6 = ki.code6_of(r.get("code") or r.get("sym"))
                if c6 and c6 not in codes:
                    codes[c6] = str(r.get("name") or "")
        except Exception:
            pass
    items = list(codes.items())
    return items[:limit] if limit else items


def _already_fresh(path, force):
    if force or not os.path.exists(path):
        return False
    try:
        d = json.load(open(path, "r", encoding="utf-8"))
        return d.get("updated") == _today()
    except Exception:
        return False


def refresh(batch=None, per_stock=None, codes=None, section=False, limit=0,
             force=False, sleep=0.5):
    batch = batch or []
    per_stock = per_stock or []
    stat = {"margin": 0, "lhb": 0, "release": 0, "hsgt": 0, "gdhs": 0,
            "skip": 0, "fail": 0, "errors": []}

    # 批量三源
    if "margin" in batch:
        try:
            date, data = fetch_margin()
            if data:
                _save_json(MARGIN_JSON, {"date": date, "data": data})
                stat["margin"] = len(data)
            else:
                print("  ⚠ 两融本次未取到，沿用旧缓存")
        except Exception as e:
            stat["fail"] += 1
            stat["errors"].append(hub.classify_reason(e))
            print(f"  ⚠ 两融失败 {type(e).__name__}: {str(e)[:80]}")
        time.sleep(1.0)
    if "lhb" in batch:
        try:
            data = fetch_lhb()
            _save_json(LHB_JSON, {"as_of": _today(), "data": data})
            stat["lhb"] = len(data)
        except Exception as e:
            stat["fail"] += 1
            stat["errors"].append(hub.classify_reason(e))
            print(f"  ⚠ 龙虎榜失败 {type(e).__name__}: {str(e)[:80]}")
        time.sleep(1.0)
    if "release" in batch:
        try:
            data = fetch_release()
            _save_json(RELEASE_JSON, {"as_of": _today(), "horizon_days": RELEASE_HORIZON,
                                      "data": data})
            stat["release"] = len(data)
        except Exception as e:
            stat["fail"] += 1
            stat["errors"].append(hub.classify_reason(e))
            print(f"  ⚠ 解禁失败 {type(e).__name__}: {str(e)[:80]}")

    # 逐只两源
    target = []
    if codes:
        for c in codes:
            c6 = ki.code6_of(c)
            if c6:
                target.append((c6, ""))
    else:
        target = _candidates(section, limit)

    for c6, name in target:
        if "hsgt" in per_stock:
            p = os.path.join(HSGT_DIR, c6 + ".json")
            if _already_fresh(p, force):
                stat["skip"] += 1
            else:
                try:
                    d = fetch_hsgt(c6, name)
                    if d is None:
                        stat["fail"] += 1
                    else:
                        os.makedirs(HSGT_DIR, exist_ok=True)
                        _save_json(p, d)
                        stat["hsgt"] += 1
                except Exception as e:
                    stat["fail"] += 1
                    print(f"  ⚠ 北向 {c6} {type(e).__name__}: {str(e)[:60]}")
                time.sleep(sleep)
        if "gdhs" in per_stock:
            p = os.path.join(GDHS_DIR, c6 + ".json")
            if _already_fresh(p, force):
                stat["skip"] += 1
            else:
                try:
                    d = fetch_gdhs(c6, name)
                    if d is None:
                        stat["fail"] += 1
                    else:
                        os.makedirs(GDHS_DIR, exist_ok=True)
                        _save_json(p, d)
                        stat["gdhs"] += 1
                except Exception as e:
                    stat["fail"] += 1
                    print(f"  ⚠ 户数 {c6} {type(e).__name__}: {str(e)[:60]}")
                time.sleep(sleep)
    return stat


def main():
    ap = argparse.ArgumentParser(description="资金/情绪批量本地缓存")
    ap.add_argument("--margin", action="store_true", help="两融批量")
    ap.add_argument("--lhb", action="store_true", help="龙虎榜批量")
    ap.add_argument("--release", action="store_true", help="未来解禁批量")
    ap.add_argument("--hsgt", action="store_true", help="北向逐只")
    ap.add_argument("--gdhs", action="store_true", help="股东户数逐只")
    ap.add_argument("--all", action="store_true", help="批量三源 + 自选逐只")
    ap.add_argument("--codes", default="", help="逗号分隔 6 位代码")
    ap.add_argument("--section", action="store_true", help="逐只名单并入截面缓存")
    ap.add_argument("--limit", type=int, default=0, help="逐只名单上限（0=不限）")
    ap.add_argument("--force", action="store_true", help="忽略今日缓存强制重拉")
    ap.add_argument("--print", action="store_true", help="打印首只缓存核对")
    args = ap.parse_args()

    batch, per = [], []
    if args.all:
        batch = ["margin", "lhb", "release"]
        per = ["hsgt", "gdhs"]
    else:
        if args.margin:
            batch.append("margin")
        if args.lhb:
            batch.append("lhb")
        if args.release:
            batch.append("release")
        if args.hsgt:
            per.append("hsgt")
        if args.gdhs:
            per.append("gdhs")
    if not batch and not per:
        batch = ["margin", "lhb", "release"]

    codes = [x for x in args.codes.split(",") if x.strip()] if args.codes else None
    stat = refresh(batch=batch, per_stock=per, codes=codes, section=args.section,
                   limit=args.limit, force=args.force)
    print(f"两融 {stat['margin']}｜龙虎榜 {stat['lhb']}｜解禁 {stat['release']}｜"
          f"北向 {stat['hsgt']}｜户数 {stat['gdhs']}｜跳过 {stat['skip']}｜失败 {stat['fail']}")
    # v182：统一状态落 meta（批量三源为主，逐只不计入主状态）
    batch_ok = stat["margin"] + stat["lhb"] + stat["release"] > 0
    has_old = any(os.path.exists(p) for p in (MARGIN_JSON, LHB_JSON, RELEASE_JSON))
    if batch_ok:
        hub.save_meta("sentiment", "online", source="东财两融/龙虎榜/解禁",
                       as_of=_today(), rows=stat["margin"] + stat["lhb"] + stat["release"])
    else:
        reason = stat["errors"][0] if stat["errors"] else "接口返回空"
        hub.save_meta("sentiment", "stale" if has_old else "missing",
                      reason=reason, source="东财两融/龙虎榜/解禁", rows=0)
    if args.print and codes:
        for loader, tag in [(load_hsgt, "北向"), (load_gdhs, "户数")]:
            d = loader(codes[0])
            print(f"  [{tag}] {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
