# -*- coding: utf-8 -*-
r"""concept_store_v1.py —— 概念-成分本地映射缓存（阶段 1d）。

背景：
    概念归属此前只走当日行情接口，未落地本地库。本工具拉东财概念板块列表与
    各概念成分，落正向（概念 → 成分）与反向（成分 → 概念列表）两份映射，供
    截面展示、策略模板与自然语言选股复用。成分变化慢，按天刷新即可；限流/
    失败沿用已有缓存、不阻断主流程。

输出目录 ``out\concept\``::

    concept_list.csv   概念榜单（板块名称/代码/涨跌幅，当日快照）
    concept_cons.json  正向 {概念名: [code6, ...]}
    concept_map.json   反向 {code6: [概念名, ...]}

CLI::

    python 工具\concept_store_v1.py --all                 # 全量概念成分
    python 工具\concept_store_v1.py --top 100             # 只取榜单前 N 个概念
    python 工具\concept_store_v1.py --section --limit 300 # 仅覆盖截面/自选活跃票所在概念
    python 工具\concept_store_v1.py --force

复用：``load_concepts(code6)`` 返回概念名列表（无缓存返回 []）。
"""
import argparse
import csv
import datetime as _dt
import json
import os
import time

import data_hub_v1 as hub
import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONCEPT_DIR = os.path.join(BASE, "out", "concept")
LIST_CSV = os.path.join(CONCEPT_DIR, "concept_list.csv")
CONS_JSON = os.path.join(CONCEPT_DIR, "concept_cons.json")
MAP_JSON = os.path.join(CONCEPT_DIR, "concept_map.json")
SECTION_JSON = os.path.join(BASE, "out", "scan_section.json")
WATCHLIST_CSV = os.path.join(BASE, "out", "自选", "自选股.csv")

CODE_COLS = ("代码", "股票代码", "证券代码", "symbol")
NAME_COLS = ("板块名称", "概念名称", "名称")


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def _pick_col(df, cols):
    for c in cols:
        if c in df.columns:
            return c
    return None


def fetch_concept_names():
    """概念榜单 DataFrame；失败抛异常由调用方兜底。"""
    import akshare as ak
    return ak.stock_board_concept_name_em()


def fetch_cons(concept):
    """单个概念成分 code6 列表；失败返回 []。"""
    import akshare as ak
    try:
        df = ak.stock_board_concept_cons_em(symbol=concept)
    except Exception:
        return []
    if df is None or len(df) == 0:
        return []
    col = _pick_col(df, CODE_COLS)
    if col is None:
        return []
    out = []
    for v in df[col].tolist():
        c6 = ki.code6_of(v)
        if c6:
            out.append(c6)
    return out


def _active_codes(section, limit):
    """截面/自选活跃票集合，用于定向补概念。"""
    codes = set()
    if os.path.exists(WATCHLIST_CSV):
        try:
            with open(WATCHLIST_CSV, "r", encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    c6 = ki.code6_of(r.get("代码") or r.get("code"))
                    if c6:
                        codes.add(c6)
        except Exception:
            pass
    if section and os.path.exists(SECTION_JSON):
        j = _load_json(SECTION_JSON, {})
        rows = j.get("rows", j) if isinstance(j, dict) else j
        rows = rows or []
        rows = rows[:limit] if limit else rows
        for r in rows:
            c6 = ki.code6_of(r.get("code") or r.get("sym"))
            if c6:
                codes.add(c6)
    return codes


def refresh(top=0, section=False, limit=0, force=False, sleep=0.3):
    # v182：本地概念映射 3 天内视为新鲜，非强制则跳过联网，直接用本地
    if not force:
        m = hub.load_meta("concept")
        if hub.is_fresh(m, "concept") and os.path.exists(MAP_JSON):
            cmap0 = _load_json(MAP_JSON, {})
            members = len(cmap0.get("data") or cmap0)
            hub.save_meta("concept", "fresh", source="东财概念板块",
                          as_of=m.get("as_of", ""), rows=members)
            return {"concepts": m.get("rows", 0), "ok": 0, "fail": 0,
                    "members": members, "stale": False, "skipped": True}
    old_cons = _load_json(CONS_JSON, {}) if not force else {}
    try:
        names_df = fetch_concept_names()
    except Exception as e:
        # 限流/断网：沿用旧缓存反向映射，不阻断主流程；原因落 meta
        reason = hub.classify_reason(e)
        has_old = bool(old_cons)
        hub.save_meta("concept", "stale" if has_old else "missing", reason=reason,
                      source="东财概念板块", rows=len(old_cons))
        print(f"  ⚠ 概念榜单拉取失败，{'沿用旧缓存' if has_old else '无本地缓存'}：{reason}")
        cmap = {}
        for concept, members in old_cons.items():
            for c6 in members:
                cmap.setdefault(c6, [])
                if concept not in cmap[c6]:
                    cmap[c6].append(concept)
        _save_json(MAP_JSON, {"updated": _today(), "stale": True, "data": cmap})
        return {"concepts": len(old_cons), "ok": 0, "fail": len(old_cons),
                "members": len(cmap), "stale": True}
    name_col = _pick_col(names_df, NAME_COLS)
    if name_col is None:
        raise ValueError("概念榜单缺少名称列: %s" % list(names_df.columns))

    # 落榜单快照
    os.makedirs(CONCEPT_DIR, exist_ok=True)
    names = [str(x).strip() for x in names_df[name_col].tolist() if str(x).strip()]
    if top:
        names = names[:top]
    with open(LIST_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["概念", "更新日期"])
        for n in names:
            w.writerow([n, _today()])

    active = _active_codes(section, limit)
    cons = dict(old_cons)
    ok, fail = 0, 0
    for n in names:
        members = fetch_cons(n)
        if members:
            cons[n] = members
            ok += 1
        else:
            fail += 1
            cons.setdefault(n, old_cons.get(n, []))
        time.sleep(sleep)

    # 反向映射
    cmap = {}
    for concept, members in cons.items():
        for c6 in members:
            cmap.setdefault(c6, [])
            if concept not in cmap[c6]:
                cmap[c6].append(concept)

    _save_json(CONS_JSON, {"updated": _today(), "data": cons})
    _save_json(MAP_JSON, {"updated": _today(), "data": cmap})
    hub.save_meta("concept", "online", source="东财概念板块",
                  as_of=_today(), rows=len(cmap))
    return {"concepts": len(names), "ok": ok, "fail": fail, "members": len(cmap)}


def load_concepts(code6):
    d = _load_json(MAP_JSON, {})
    return (d.get("data") or {}).get(ki.code6_of(code6)) or []


def main():
    ap = argparse.ArgumentParser(description="概念-成分本地映射缓存")
    ap.add_argument("--all", action="store_true", help="全量概念成分")
    ap.add_argument("--top", type=int, default=0, help="只取榜单前 N 个概念")
    ap.add_argument("--section", action="store_true", help="定向覆盖截面/自选活跃票")
    ap.add_argument("--limit", type=int, default=0, help="截面取前 N 只")
    ap.add_argument("--force", action="store_true", help="忽略旧缓存全量重拉")
    ap.add_argument("--sleep", type=float, default=0.3, help="概念间隔秒")
    args = ap.parse_args()

    stat = refresh(top=args.top, section=args.section, limit=args.limit,
                   force=args.force, sleep=args.sleep)
    print(f"概念 {stat['concepts']}｜成分取到 {stat['ok']}｜失败 {stat['fail']}｜"
          f"覆盖个股 {stat['members']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
