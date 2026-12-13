# -*- coding: utf-8 -*-
r"""stock_basic_v1.py —— 全市场静态基础资料表（名称/行业/上市日期/流通股本）

背景：
    ``out\kline\*.csv`` 日线字段本身不含名称/行业/股本，名称靠截面 join 打分池，
    225 只 K 线有但不在任何本地池里 → 名称空。本工具落地一张全市场基础表兜底，
    随「只拉K线」增量更新顺带刷新，不做单独按钮。

数据源（不打东财 push2 行情，避开限流）：
    - baostock ``query_stock_basic``：code/code_name/ipoDate/type/status，
      只留 ``type=='1'``（股票）、``status=='1'``（在市）。
    - baostock ``query_stock_industry``：行业归属。
    - 流通股本复用本地标定 ``out\_float_share.csv``（build_float_share 反推）。

输出：``out\stock_basic.csv``，列
    code, sym, name, industry, ipo_date, float_share, updated

合并口径（与拍板一致）：
    已有且对得上的字段不覆盖；缺字段、或与接口值不一致才用接口值补/刷。
    接口取不到的字段保留旧值；本地 K 线库里有、但 baostock 未返回的票，旧行保留。

CLI::

    python 工具\stock_basic_v1.py            # 拉取并刷新 out\stock_basic.csv
    python 工具\stock_basic_v1.py --print    # 刷新后打印前几行核对
"""
import argparse
import datetime as _dt
import os

import pandas as pd

import kline_ind_v1 as ki

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE, "out")
BASIC_PATH = os.path.join(OUT_DIR, "stock_basic.csv")
FLOAT_PATH = os.path.join(OUT_DIR, "_float_share.csv")

COLS = ["code", "sym", "name", "industry", "ipo_date", "float_share", "updated"]


def _today():
    return _dt.date.today().strftime("%Y-%m-%d")


def _load_old():
    """读旧基础表 → {code6: row}；文件缺失/损坏返回空 dict。"""
    old = {}
    if not os.path.exists(BASIC_PATH):
        return old
    try:
        df = pd.read_csv(BASIC_PATH, dtype=str)
    except Exception:
        return old
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("code", ""))
        if not c6:
            continue
        old[c6] = {
            "name": str(r.get("name", "") or "").strip(),
            "industry": str(r.get("industry", "") or "").strip(),
            "ipo_date": str(r.get("ipo_date", "") or "").strip(),
            "float_share": r.get("float_share"),
        }
    return old


def _load_float():
    """本地标定流通股本 → {code6: float_share(float)}。code 形如 sh600000。"""
    out = {}
    if not os.path.exists(FLOAT_PATH):
        return out
    try:
        df = pd.read_csv(FLOAT_PATH, dtype={"code": str})
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("code", ""))
        v = r.get("float_share")
        try:
            fv = float(v)
        except Exception:
            fv = None
        if c6 and fv and fv > 0:
            out[c6] = fv
    return out


def _fetch_baostock():
    """返回 {code6: {"name","ipo_date","industry"}}；失败给 (dict, err)。"""
    import baostock as bs

    lg = bs.login()
    if lg.error_code != "0":
        return {}, f"baostock 登录失败：{lg.error_msg}"

    basic = {}
    try:
        rs = bs.query_stock_basic()
        if rs.error_code != "0":
            return {}, f"query_stock_basic 失败：{rs.error_msg}"
        while rs.next():
            row = rs.get_row_data()
            # code, code_name, ipoDate, outDate, type, status
            if len(row) < 6 or row[4] != "1" or row[5] != "1":
                continue
            c6 = ki.code6_of(row[0])
            if not c6:
                continue
            basic[c6] = {"name": str(row[1] or "").strip(),
                         "ipo_date": str(row[2] or "").strip(),
                         "industry": ""}

        rs2 = bs.query_stock_industry()
        if rs2.error_code == "0":
            while rs2.next():
                row = rs2.get_row_data()
                # updateDate, code, code_name, industry, industryClassification
                if len(row) < 4:
                    continue
                c6 = ki.code6_of(row[1])
                if c6 in basic:
                    basic[c6]["industry"] = str(row[3] or "").strip()
    finally:
        bs.logout()

    return basic, ""


def _pick(old_v, new_v):
    """一致保留旧值；旧空/不一致且新值非空 → 用新值；新值空 → 保留旧值。"""
    old_v = str(old_v or "").strip()
    new_v = str(new_v or "").strip()
    if old_v and new_v and old_v != new_v:
        return new_v          # 对不上 → 刷成接口值
    return new_v or old_v


def refresh(progress=None):
    """刷新基础表，返回 (rows, stats, err)。stats 含 total/added/updated/kept。"""
    old = _load_old()
    float_map = _load_float()
    basic, err = _fetch_baostock()

    stats = {"total": 0, "added": 0, "refreshed": 0, "kept": 0, "old_only": 0}
    today = _today()
    merged = {}

    # 1) 接口返回的票：合并旧值
    for c6, b in basic.items():
        prev = old.get(c6, {})
        name = _pick(prev.get("name", ""), b["name"])
        industry = _pick(prev.get("industry", ""), b["industry"])
        ipo = _pick(prev.get("ipo_date", ""), b["ipo_date"])
        fsh = prev.get("float_share")
        if c6 in float_map:
            fsh = float_map[c6]
        if not prev:
            stats["added"] += 1
        elif (name != prev.get("name") or industry != prev.get("industry")
              or ipo != prev.get("ipo_date")):
            stats["refreshed"] += 1
        else:
            stats["kept"] += 1
        merged[c6] = {"name": name, "industry": industry,
                      "ipo_date": ipo, "float_share": fsh}

    # 2) 旧表独有（接口未返回，如已退市/接口漏返）：保留旧行，不删
    for c6, prev in old.items():
        if c6 not in merged:
            fsh = prev.get("float_share")
            if c6 in float_map:
                fsh = float_map[c6]
            merged[c6] = dict(prev)
            merged[c6]["float_share"] = fsh
            stats["old_only"] += 1

    rows = []
    for c6, m in merged.items():
        rows.append({
            "code": c6,
            "sym": ki.sym_of(c6),
            "name": m["name"],
            "industry": m["industry"],
            "ipo_date": m["ipo_date"],
            "float_share": m["float_share"],
            "updated": today,
        })
    rows.sort(key=lambda x: x["code"])
    stats["total"] = len(rows)

    if rows:
        os.makedirs(OUT_DIR, exist_ok=True)
        pd.DataFrame(rows, columns=COLS).to_csv(
            BASIC_PATH, index=False, encoding="utf-8-sig",
            float_format="%.0f")
    return rows, stats, err


def main():
    ap = argparse.ArgumentParser(description="刷新全市场静态基础资料表")
    ap.add_argument("--print", action="store_true", help="打印前几行核对")
    args = ap.parse_args()

    rows, stats, err = refresh()
    if err:
        print(f"⚠ {err}（基础表沿用旧缓存）")
    print(f"基础表：共 {stats['total']} 只｜新增 {stats['added']}｜"
          f"刷新 {stats['refreshed']}｜一致保留 {stats['kept']}｜"
          f"旧表独有 {stats['old_only']}")
    if args.print:
        for r in rows[:8]:
            print(f"  {r['code']} {r['name']}｜{r['industry']}｜"
                  f"上市 {r['ipo_date']}｜流通 {r['float_share']}")
    # baostock 失败/空表也不阻断增量主流程（沿用旧缓存），退出码 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
