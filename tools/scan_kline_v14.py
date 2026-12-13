# -*- coding: utf-8 -*-
r"""全市场本地 K 线截面现算（v87 选股页用，不联网）。

遍历 ``out\kline\`` 逐只尾巴读 120 根，用 ``kline_ind_v1.indicators`` 现算最新交易日
行情截面；名称 / 模型分 / 质量因子 / 日K买点字段 join 最新本地快照池，行业 join
``peer_valuation\_industry_map.json``。v95 起：名称/行业在打分池、行业表为空时，
再用静态基础表 ``out\stock_basic.csv`` 兜底。盘中实时行情由主程序批量报价另行覆盖。

v111 起：再 join 财务批量库 ``out\finance\latest.csv`` 与最新 ``spot_*.csv`` 快照，
带出盈利/成长/估值/财务结构门槛字段（缺库/缺值留空，判定侧缺值放过）。

v113 起：截面 K 线窗口 120→200 根，补长周期均线/周涨幅/均量字段；财务侧补主营收入
(亿)、净利率；快照侧补流通比例(%)。字段缺值留 None，判定侧缺值放过。

v161 起：当日估值快照缺失时，估值五字段（市盈率/市净率/总市值/流通市值/流通比例）
用财报库 + 现价本地估算兜底（快照优先，估算仅作粗筛；亏损股 EPS≤0 或每股净资产≤0
留空放过）。估算口径：PE=现价/EPS，PB=现价/每股净资产，总股本≈净利润元/EPS，
总市值=总股本×现价，流通市值=流通股×现价，流通比例=流通股/总股本×100。

v8（1b）起：本地日线现算 RSI14（Wilder 平滑，14 日），截面行带出 ``rsi14``；
纯价格摆动强度指标，不联网，K 线不足 14 根留空，判定侧缺值放过。

CLI 自测::

    python scan_kline_v5.py                 # 打印条数、日期与前几行
    python scan_kline_v5.py --out section.json

输出记录字段（对齐主程序 pass_cond 与行情表）::

    sym, code6, name, date, close, open, high, low, pct_chg, chg,
    volume, amount, amount_yi, turnover, amplitude, vol_ratio, ret20,
    ma10, ma50, ma150, ma200, ret65, ret130, vol_ma5, vol_ma10, vol_ma20,
    above_ma10, above_ma20, ma20_up, bias20, smooth, dd20, upvol, score, lgb_pct,
    cmf20, kj_pullback, kj_break, fund5, kj_ok, industry,
    ipo_date, float_share,
    gross_margin, roe, eps, bps, net_profit_yi, revenue_yi, net_margin,
    revenue_yoy, profit_yoy, ocf_ps,
    pe_ttm, pb, total_mv_yi, circ_mv_yi, float_ratio, rsi14,
    macd_dif, macd_dea, macd_hist, macd_bull, macd_cross,
    kdj_k, kdj_d, kdj_j, kdj_bull,
    boll_up, boll_mid, boll_low, boll_width, boll_pos,
    vol20_ann, vol60_ann, gap_pct, gap_up,
    down_days, up_days, vol_ma5_ratio, ret3, ret5,
    rzye_yi, rzmre_yi, rzrqye_yi, lhb_times, lhb_net_buy_yi,
    lhb_last_date, lhb_reason, release_date, release_days,
    release_mv_yi, release_circ_ratio
"""
import argparse
import datetime as _dt
import glob
import io
import json
import os

import pandas as pd

import kline_ind_v1 as ki
import kj_cond_v2 as kjc

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE, "out")
KLINE_DIR = ki.KLINE_DIR

FACTOR_COLS = ["name", "smooth", "dd20", "upvol", "bias20", "lgb_score", "lgb_pct"]
# v93：日K买点字段不再 join 旧快照池（旧池这几列全空），改为本地日线现算


def _tail_df(p, n=200):
    """只读 CSV 末尾 n 根（v14：按字节 seek 尾部，不再 readlines 整文件入内存）。
    表头单独读首行；小文件 / 尾部缓冲不足（极端长行）时回退整读。指标窗口需 ≥200 根。"""
    try:
        size = os.path.getsize(p)
    except OSError:
        size = 0
    if size <= 64 * 1024:
        return pd.read_csv(p, dtype={"code": str})
    try:
        with open(p, "rb") as f:
            header = f.readline().decode("utf-8-sig", "ignore")
            block = 16 * 1024
            pos, collected, nl_count = size, [], 0
            while pos > 0 and nl_count < n:
                step = min(block, pos)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                collected.append(chunk)
                nl_count += chunk.count(b"\n")
        raw = b"".join(reversed(collected))
        lines = [ln for ln in raw.decode("utf-8-sig", "ignore").splitlines() if ln.strip()]
        if len(lines) < n:
            # 缓冲不够或文件本就很短：回退整读，保证窗口完整
            return pd.read_csv(p, dtype={"code": str})
        keep = lines[-n:]
        return pd.read_csv(io.StringIO(header + "\n".join(keep) + "\n"), dtype={"code": str})
    except Exception:
        return pd.read_csv(p, dtype={"code": str})


def _latest(pattern):
    files = sorted(glob.glob(os.path.join(OUT_DIR, pattern)))
    return files[-1] if files else None


def _load_pool(pattern, cols):
    """读最新匹配池，返回 {sym: {col: value}}；缺列自动跳过。"""
    path = _latest(pattern)
    out = {}
    if not path or not os.path.exists(path):
        return out, path
    try:
        df = pd.read_csv(path, dtype={"code": str})
    except Exception:
        return out, path
    have = [c for c in cols if c in df.columns]
    for _, r in df.iterrows():
        sym = str(r.get("code", "")).strip().lower()
        if not sym:
            continue
        rec = {}
        for c in have:
            v = r.get(c)
            rec[c] = None if (v is None or (isinstance(v, float) and v != v)) else v
        out[sym] = rec
    return out, path


def _load_industry():
    """_industry_map.json 键形如 ``sh.600000``，转 6 位代码 → 行业名。"""
    p = os.path.join(OUT_DIR, "peer_valuation", "_industry_map.json")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        m = obj.get("map", obj)
        for k, v in m.items():
            code6 = ki.code6_of(k)
            if code6:
                out[code6] = str(v or "")
    except Exception:
        pass
    return out


def _load_basic():
    r"""静态基础表 → {code6: {"name","industry","ipo_date","float_share"}}。

    ``out\stock_basic.csv`` 由 ``stock_basic_v1.py`` 生成；文件缺失返回空 dict，
    截面仍按打分池/行业表口径出结果，不报错。
    """
    p = os.path.join(OUT_DIR, "stock_basic.csv")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        df = pd.read_csv(p, dtype=str)
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("code", ""))
        if not c6:
            continue
        out[c6] = {
            "name": str(r.get("name", "") or "").strip(),
            "industry": str(r.get("industry", "") or "").strip(),
            "ipo_date": str(r.get("ipo_date", "") or "").strip(),
            "float_share": r.get("float_share"),
        }
    return out


def _load_finance():
    r"""财务批量库 ``out\finance\latest.csv`` → {code6: 盈利/成长/财务结构字段}。

    净利润原值单位元，换算成亿元 ``net_profit_yi``；库缺列/空值留 None。
    """
    p = os.path.join(OUT_DIR, "finance", "latest.csv")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        df = pd.read_csv(p, dtype={"code": str})
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("code", ""))
        if not c6:
            continue
        np_ = _num(r.get("net_profit"))
        rev = _num(r.get("revenue"))
        rev_yi = (rev / 1e8) if rev is not None else None
        net_margin = (np_ / rev * 100) if (np_ is not None and rev not in (None, 0)) else None
        out[c6] = {
            "gross_margin": _num(r.get("gross_margin")),
            "roe": _num(r.get("roe")),
            "eps": _num(r.get("eps")),
            "bps": _num(r.get("bps")),
            "net_profit_yi": (np_ / 1e8) if np_ is not None else None,
            "revenue_yi": rev_yi,
            "net_margin": net_margin,
            "revenue_yoy": _num(r.get("revenue_yoy")),
            "profit_yoy": _num(r.get("profit_yoy")),
            "ocf_ps": _num(r.get("ocf_per_share")),
        }
    return out


def _load_spot():
    r"""最新 ``out\spot_*.csv`` 估值快照 → {code6: PE/PB/市值（亿元）}。

    东财快照市值单位元，换算成亿；无快照文件返回空 dict，估值字段留空。
    """
    path = _latest("spot_*.csv")
    out = {}
    if not path or not os.path.exists(path):
        return out
    try:
        df = pd.read_csv(path, dtype={"code": str})
    except Exception:
        return out
    for _, r in df.iterrows():
        c6 = ki.code6_of(r.get("code", ""))
        if not c6:
            continue
        tm = _num(r.get("total_mv"))
        cm = _num(r.get("circ_mv"))
        tm_yi = (tm / 1e8) if tm is not None else None
        cm_yi = (cm / 1e8) if cm is not None else None
        float_ratio = (cm / tm * 100) if (tm not in (None, 0) and cm is not None) else None
        out[c6] = {
            "pe_ttm": _num(r.get("pe_ttm")),
            "pb": _num(r.get("pb")),
            "total_mv_yi": tm_yi,
            "circ_mv_yi": cm_yi,
            "float_ratio": float_ratio,
        }
    return out


def _load_sentiment():
    r"""情绪批量库 ``out\sentiment\*.json`` → {code6: 两融/龙虎榜/解禁字段}。

    两融原值元换算亿元；库缺文件/字段留 None。北向、股东户数为逐只名单制且
    北向源端陈旧，不进全市场截面，留给个股分析/日K面板按需读。
    """
    def _read(fn):
        p = os.path.join(OUT_DIR, "sentiment", fn)
        if not os.path.exists(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                return (json.load(f) or {}).get("data") or {}
        except Exception:
            return {}

    margin, lhb, release = _read("margin_latest.json"), _read("lhb_latest.json"), _read("release_latest.json")
    out = {}
    for c6, m in margin.items():
        out.setdefault(c6, {})
        out[c6]["rzye_yi"] = (m.get("rzye") / 1e8) if _num(m.get("rzye")) is not None else None
        out[c6]["rzmre_yi"] = (m.get("rzmre") / 1e8) if _num(m.get("rzmre")) is not None else None
        out[c6]["rzrqye_yi"] = (m.get("rzrqye") / 1e8) if _num(m.get("rzrqye")) is not None else None
    for c6, l in lhb.items():
        d = out.setdefault(c6, {})
        d["lhb_times"] = _num(l.get("times"))
        d["lhb_net_buy_yi"] = (_num(l.get("net_buy")) / 1e8) if _num(l.get("net_buy")) is not None else None
        d["lhb_last_date"] = l.get("last_date") or ""
        d["lhb_reason"] = l.get("reason") or ""
    for c6, r in release.items():
        d = out.setdefault(c6, {})
        d["release_date"] = r.get("next_date") or ""
        d["release_mv_yi"] = _num(r.get("release_mv_yi"))
        d["release_circ_ratio"] = _num(r.get("circ_ratio"))
    return out


def _load_concepts():
    """概念反向映射 out/concept/concept_map.json → {code6: [概念名]}。缺库返回空。"""
    p = os.path.join(OUT_DIR, "concept", "concept_map.json")
    if not os.path.exists(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return (obj.get("data") or obj) if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _num(v):
    try:
        if v is None or (isinstance(v, float) and v != v):
            return None
        return float(v)
    except Exception:        return None


def _rank_pctile(xs, cur):
    """当前值在序列中的分位（≤当前值的占比×100）；序列空/当前值缺返回 None。"""
    xs = [x for x in xs if x is not None and x == x]
    if not xs or cur is None or cur != cur:
        return None
    below = sum(1 for x in xs if x <= cur)
    return round(below / len(xs) * 100, 1)


def _price_position(d, close, win=250):
    """当前收盘在近 win 日 [最低, 最高] 区间的位置 0~100。"""
    seg = d["close"].dropna().tail(win)
    if len(seg) < 2 or close is None:
        return None
    lo, hi = float(seg.min()), float(seg.max())
    if hi <= lo:
        return None
    return round((close - lo) / (hi - lo) * 100, 1)


def _valuation_pctile(d, close, eps, bps, win=250):
    """近 win 日静态 PE/PB 分位（以最新 EPS/BPS 不变近似回算历史估值）。

    历史 EPS/BPS 序列本地缺失，属静态近似口径；EPS≤0 / BPS≤0 留空放过。
    返回 (pe_pctile, pb_pctile)。
    """
    seg = [float(x) for x in d["close"].dropna().tail(win).tolist()]
    if len(seg) < 2 or close is None:
        return None, None
    pe_pct = pb_pct = None
    if eps and eps > 0:
        pe_pct = _rank_pctile([x / eps for x in seg], close / eps)
    if bps and bps > 0:
        pb_pct = _rank_pctile([x / bps for x in seg], close / bps)
    return pe_pct, pb_pct


def _rsi14(close):
    """Wilder 平滑 RSI(14)，返回末值；序列不足 14 根或全 NaN 返回 None。

    涨跌幅差：阳线涨幅、阴线跌幅各取非负部分；用 alpha=1/14 的指数递推
    （等价 Wilder RMA）平均。全涨 → 100，全跌 → 0，平盘附近留 None 放过。
    """
    try:
        s = pd.to_numeric(close, errors="coerce").dropna()
        if len(s) < 14:
            return None
        delta = s.diff().dropna()
        if len(delta) < 13:
            return None
        gain = delta.clip(lower=0.0)
        loss = (-delta.clip(upper=0.0))
        ag = gain.ewm(alpha=1 / 14, adjust=False, min_periods=13).mean().iloc[-1]
        al = loss.ewm(alpha=1 / 14, adjust=False, min_periods=13).mean().iloc[-1]
        if pd.isna(ag) or pd.isna(al):
            return None
        if al == 0 and ag > 0:
            return 100.0
        if ag == 0 and al > 0:
            return 0.0
        if al <= 0:
            return None
        return round(float(100 - 100 / (1 + ag / al)), 2)
    except Exception:
        return None


def _tech_extra(d):
    """第二批技术指标（本地日线现算，不联网）：MACD/KDJ/布林/年化波动率/跳空缺口。

    返回 dict；序列不足或异常留 None，判定侧缺值放过。
    MACD 12/26/9；KDJ 9/3/3（com=2 等价 1/3 平滑）；布林 20 日 ±2σ；
    年化波动率＝日收益标准差×√252；缺口＝当日开 / 前收 −1。
    """
    out = {}
    try:
        c = pd.to_numeric(d["close"], errors="coerce")
        h = pd.to_numeric(d["high"], errors="coerce")
        lo = pd.to_numeric(d["low"], errors="coerce")
        op = pd.to_numeric(d["open"], errors="coerce")
        n = len(c)
        # MACD(12,26,9)
        if n >= 26:
            ema12 = c.ewm(span=12, adjust=False).mean()
            ema26 = c.ewm(span=26, adjust=False).mean()
            dif = ema12 - ema26
            dea = dif.ewm(span=9, adjust=False).mean()
            d1, e1 = dif.iloc[-1], dea.iloc[-1]
            out["macd_dif"] = _num(d1)
            out["macd_dea"] = _num(e1)
            out["macd_hist"] = round(float((d1 - e1) * 2), 4) if pd.notna(d1) and pd.notna(e1) else None
            out["macd_bull"] = bool(d1 > e1) if pd.notna(d1) and pd.notna(e1) else None
            if n >= 2 and all(pd.notna(x) for x in (d1, e1, dif.iloc[-2], dea.iloc[-2])):
                out["macd_cross"] = bool(d1 > e1 and dif.iloc[-2] <= dea.iloc[-2])
            else:
                out["macd_cross"] = None
        # KDJ(9,3,3)
        if n >= 9:
            low9 = lo.rolling(9).min()
            high9 = h.rolling(9).max()
            rng = (high9 - low9).replace(0, pd.NA)
            rsv = (c - low9) / rng * 100
            k = rsv.ewm(com=2, adjust=False).mean()
            dd = k.ewm(com=2, adjust=False).mean()
            j = 3 * k - 2 * dd
            k1, d1 = k.iloc[-1], dd.iloc[-1]
            out["kdj_k"] = _num(k1)
            out["kdj_d"] = _num(d1)
            out["kdj_j"] = _num(j.iloc[-1])
            out["kdj_bull"] = bool(k1 > d1) if pd.notna(k1) and pd.notna(d1) else None
        # 布林(20,2)
        if n >= 20:
            mid = c.rolling(20).mean()
            std = c.rolling(20).std(ddof=0)
            up = mid + 2 * std
            lw = mid - 2 * std
            width = (up - lw) / mid * 100
            span = (up - lw).replace(0, pd.NA)
            pos = (c - lw) / span * 100
            out["boll_up"] = _num(up.iloc[-1])
            out["boll_mid"] = _num(mid.iloc[-1])
            out["boll_low"] = _num(lw.iloc[-1])
            out["boll_width"] = _num(width.iloc[-1])
            out["boll_pos"] = _num(pos.iloc[-1])
        # 年化波动率（20 / 60 日）
        ret = c.pct_change()
        s20 = ret.rolling(20).std().iloc[-1] if n >= 20 else None
        s60 = ret.rolling(60).std().iloc[-1] if n >= 60 else None
        out["vol20_ann"] = round(float(s20 * (252 ** 0.5) * 100), 2) if s20 is not None and pd.notna(s20) else None
        out["vol60_ann"] = round(float(s60 * (252 ** 0.5) * 100), 2) if s60 is not None and pd.notna(s60) else None
        # 跳空缺口（当日开 vs 前收）
        if n >= 2:
            pc = c.iloc[-2]
            if pd.notna(pc) and pc != 0 and pd.notna(op.iloc[-1]):
                out["gap_pct"] = round(float((op.iloc[-1] - pc) / pc * 100), 2)
                out["gap_up"] = bool(op.iloc[-1] > pc)
            else:
                out["gap_pct"] = None
                out["gap_up"] = None
    except Exception:
        pass
    return out


def _sequence(d):
    """序列派生（本地日线现算，不联网）：连跌/连涨天数、当日量/5日均量倍数、近3/5日涨幅。

    连跌/连涨按收盘价逐日对比前收（末根向前递推，平盘中断）；
    近 N 日涨幅＝末收 / N 日前收 −1；放量倍数＝当日量 / 5 日均量（>1 放量，<1 缩量）。
    序列不足或异常留 None，判定侧缺值放过。
    """
    out = {}
    try:
        c = pd.to_numeric(d["close"], errors="coerce").dropna().reset_index(drop=True)
        v = pd.to_numeric(d["volume"], errors="coerce")
        n = len(c)
        if n < 2:
            return out
        down = up = 0
        for i in range(n - 1, 0, -1):
            if c.iloc[i] < c.iloc[i - 1]:
                down += 1
            else:
                break
        for i in range(n - 1, 0, -1):
            if c.iloc[i] > c.iloc[i - 1]:
                up += 1
            else:
                break
        out["down_days"] = down
        out["up_days"] = up
        out["ret3"] = round(float((c.iloc[-1] / c.iloc[-4] - 1) * 100), 2) if n > 3 else None
        out["ret5"] = round(float((c.iloc[-1] / c.iloc[-6] - 1) * 100), 2) if n > 5 else None
        if len(v) >= 5:
            v5 = v.tail(5).mean()
            v_last = v.iloc[-1]
            if pd.notna(v5) and v5 and pd.notna(v_last):
                out["vol_ma5_ratio"] = round(float(v_last / v5), 2)
            else:
                out["vol_ma5_ratio"] = None
        else:
            out["vol_ma5_ratio"] = None
    except Exception:
        pass
    return out


def _atomic_write_json(path, obj):
    """v246：唯一临时文件（pid+时间戳）+ 回读 JSON 校验；失败丢弃 tmp、保留旧档，
    避免半写/并发交错把坏文件顶替成正式缓存。"""
    stamp = _dt.datetime.now().strftime("%H%M%S%f")
    tmp = f"{path}.{os.getpid()}.{stamp}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        with open(tmp, encoding="utf-8") as f:
            json.load(f)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False
    os.replace(tmp, path)
    return True


def build_section(progress=None):
    """遍历本地 K 线库，返回截面记录列表。progress(done, total, sym) 可选回调。"""
    factors, _fpath = _load_pool("data_*_lgb.csv", FACTOR_COLS)
    industry = _load_industry()
    basic = _load_basic()
    fin = _load_finance()
    spot = _load_spot()
    sent = _load_sentiment()
    conc = _load_concepts()

    files = [f for f in os.listdir(KLINE_DIR)
             if f.lower().endswith(".csv") and ki.sym_of(f[:-4])]
    total = len(files)
    rows = []
    for i, fn in enumerate(files, start=1):
        sym = ki.sym_of(fn[:-4])
        if progress:
            try:
                progress(i, total, sym)
            except Exception:
                pass
        p = os.path.join(KLINE_DIR, fn)
        try:
            df = _tail_df(p)
        except Exception:
            continue
        if df is None or len(df) < 2:
            continue
        try:
            d = ki.indicators(df)
            # 先派生长周期均线/均量列，再取末行快照（否则旧 last 不含新列）
            d["ma10"] = d["close"].rolling(10).mean()
            d["ma150"] = d["close"].rolling(150).mean()
            d["ma200"] = d["close"].rolling(200).mean()
            d["vol_ma5"] = d["volume"].rolling(5).mean()
            d["vol_ma10"] = d["volume"].rolling(10).mean()
            last = d.iloc[-1]
            prev = d.iloc[-2]
            close = _num(last["close"])
            prev_close = _num(prev["close"])
            if close is None:
                continue
            pct = (close / prev_close - 1) * 100 if prev_close else _num(last.get("pct_chg"))
            chg = (close - prev_close) if prev_close else None
            high, low = _num(last["high"]), _num(last["low"])
            amplitude = ((high - low) / prev_close * 100) if prev_close and high is not None and low is not None else None
            ret20 = (close / d["close"].iloc[-21] - 1) * 100 if len(d) > 21 else None
            ret65 = (close / d["close"].iloc[-66] - 1) * 100 if len(d) > 66 else None
            ret130 = (close / d["close"].iloc[-131] - 1) * 100 if len(d) > 131 else None
            rsi14 = _rsi14(d["close"])
            tech = _tech_extra(d)
            seq = _sequence(d)
            price_pos = _price_position(d, close)
            vol_ratio = _num(last.get("vol_ratio"))
            ma10 = _num(last.get("ma10"))
            above_ma10 = (close > ma10) if ma10 is not None else None
            ma20 = _num(last.get("ma20"))
            above = (close > ma20) if ma20 is not None else None
            ma20_up = None
            if len(d) >= 6 and ma20 is not None and not pd.isna(d["ma20"].iloc[-6]):
                ma20_up = bool(ma20 > _num(d["ma20"].iloc[-6]))
            amount = _num(last.get("amount"))
            turnover = _num(last.get("turnover"))

            f = factors.get(sym, {})
            date_s = str(last["date"])
            # v93：日K买点全部由本地日线现算（旧池这几列全空，join 不到）
            jk = kjc.from_df(df, date_s) if len(df) >= 30 else {}
            f5 = kjc.fund5(sym)
            code6 = ki.code6_of(sym)
            b = basic.get(code6, {})
            fn = fin.get(code6, {})
            sp = spot.get(code6, {})
            se = sent.get(code6, {})
            release_days = None
            if se.get("release_date"):
                try:
                    rd = _dt.datetime.strptime(se["release_date"], "%Y-%m-%d").date()
                    release_days = (rd - _dt.date.today()).days
                except Exception:
                    release_days = None

            # v161：估值字段快照优先；快照缺失时用财报 + 现价本地估算兜底（粗筛近似口径）
            eps_v = fn.get("eps")
            bps_v = fn.get("bps")
            pe_pct, pb_pct = _valuation_pctile(d, close, _num(eps_v), _num(bps_v))
            np_yi_v = fn.get("net_profit_yi")
            float_share_v = _num(b.get("float_share"))
            pe_v = sp.get("pe_ttm")
            if pe_v is None and eps_v and eps_v > 0:
                pe_v = close / eps_v
            pb_v = sp.get("pb")
            if pb_v is None and bps_v and bps_v > 0:
                pb_v = close / bps_v
            # 反推总股本（股）= 净利润元 / EPS = 净利亿×1e8 / EPS
            total_share = None
            if np_yi_v is not None and eps_v and eps_v > 0:
                total_share = np_yi_v * 1e8 / eps_v
            total_mv_v = sp.get("total_mv_yi")
            if total_mv_v is None and total_share and total_share > 0:
                total_mv_v = total_share * close / 1e8
            circ_mv_v = sp.get("circ_mv_yi")
            if circ_mv_v is None and float_share_v and float_share_v > 0:
                circ_mv_v = float_share_v * close / 1e8
            fr_v = sp.get("float_ratio")
            if fr_v is None and float_share_v and total_share and total_share > 0:
                fr_v = float_share_v / total_share * 100

            row = {
                "sym": sym,
                "code": code6,
                "name": f.get("name") or b.get("name") or "",
                "date": str(last["date"]),
                "close": close,
                "open": _num(last.get("open")),
                "high": high,
                "low": low,
                "pct_chg": pct,
                "chg": chg,
                "volume": _num(last.get("volume")),
                "amount": amount,
                "amount_yi": (amount / 1e8) if amount is not None else None,
                "turnover": turnover,
                "amplitude": amplitude,
                "vol_ratio": vol_ratio,
                "ret20": ret20,
                "ma10": _num(last.get("ma10")),
                "ma50": _num(last.get("ma50")),
                "ma150": _num(last.get("ma150")),
                "ma200": _num(last.get("ma200")),
                "ret65": ret65,
                "ret130": ret130,
                "vol_ma5": _num(last.get("vol_ma5")),
                "vol_ma10": _num(last.get("vol_ma10")),
                "vol_ma20": _num(last.get("vol_ma20")),
                "above_ma10": above_ma10,
                "above_ma20": above,
                "ma20_up": ma20_up,
                "bias20": _num(f.get("bias20")) if f.get("bias20") is not None else _num(last.get("bias20")),
                "smooth": _num(f.get("smooth")),
                "dd20": _num(f.get("dd20")),
                "upvol": _num(f.get("upvol")),
                "score": _num(f.get("lgb_score")),
                "lgb_pct": _num(f.get("lgb_pct")),
                "cmf20": _num(jk.get("cmf20")) if jk else _num(last.get("cmf20")),
                "kj_pullback": jk.get("kj_pullback"),
                "kj_break": jk.get("kj_break"),
                "fund5": f5,
                "kj_ok": bool(jk.get("kj_ok")) if jk.get("kj_ok") is not None else None,
                "industry": industry.get(code6) or b.get("industry") or "",
                "ipo_date": b.get("ipo_date") or "",
                "float_share": b.get("float_share"),
                # v111：盈利/成长/财务结构（finance 批量库）
                "gross_margin": fn.get("gross_margin"),
                "roe": fn.get("roe"),
                "eps": fn.get("eps"),
                "bps": fn.get("bps"),
                "net_profit_yi": fn.get("net_profit_yi"),
                "revenue_yi": fn.get("revenue_yi"),
                "net_margin": fn.get("net_margin"),
                "revenue_yoy": fn.get("revenue_yoy"),
                "profit_yoy": fn.get("profit_yoy"),
                "ocf_ps": fn.get("ocf_ps"),
                # v161：估值（spot 快照优先，缺失时本地估算兜底）
                "pe_ttm": pe_v,
                "pb": pb_v,
                "total_mv_yi": total_mv_v,
                "circ_mv_yi": circ_mv_v,
                "float_ratio": fr_v,
                # v11：估值历史分位（静态近似；EPS/BPS≤0 留空）
                "price_pos_250": price_pos,
                "pe_pctile": pe_pct,
                "pb_pctile": pb_pct,
                "rsi14": rsi14,
                # v9：第二批技术指标（本地现算）
                "macd_dif": tech.get("macd_dif"),
                "macd_dea": tech.get("macd_dea"),
                "macd_hist": tech.get("macd_hist"),
                "macd_bull": tech.get("macd_bull"),
                "macd_cross": tech.get("macd_cross"),
                "kdj_k": tech.get("kdj_k"),
                "kdj_d": tech.get("kdj_d"),
                "kdj_j": tech.get("kdj_j"),
                "kdj_bull": tech.get("kdj_bull"),
                "boll_up": tech.get("boll_up"),
                "boll_mid": tech.get("boll_mid"),
                "boll_low": tech.get("boll_low"),
                "boll_width": tech.get("boll_width"),
                "boll_pos": tech.get("boll_pos"),
                "vol20_ann": tech.get("vol20_ann"),
                "vol60_ann": tech.get("vol60_ann"),
                "gap_pct": tech.get("gap_pct"),
                "gap_up": tech.get("gap_up"),
                # v12：序列派生（连跌/连涨天数、放量倍数、近3/5日涨幅）
                "down_days": seq.get("down_days"),
                "up_days": seq.get("up_days"),
                "vol_ma5_ratio": seq.get("vol_ma5_ratio"),
                "ret3": seq.get("ret3"),
                "ret5": seq.get("ret5"),
                # v10：情绪批量库（两融/龙虎榜/解禁；缺库留空放过）
                "rzye_yi": se.get("rzye_yi"),
                "rzmre_yi": se.get("rzmre_yi"),
                "rzrqye_yi": se.get("rzrqye_yi"),
                "lhb_times": se.get("lhb_times"),
                "lhb_net_buy_yi": se.get("lhb_net_buy_yi"),
                "lhb_last_date": se.get("lhb_last_date"),
                "lhb_reason": se.get("lhb_reason"),
                "release_date": se.get("release_date"),
                "release_days": release_days,
                "release_mv_yi": se.get("release_mv_yi"),
                "release_circ_ratio": se.get("release_circ_ratio"),
                "concepts": conc.get(code6, []),
            }
            rows.append(row)
        except Exception:
            continue
    return rows


def main():
    ap = argparse.ArgumentParser(description="全市场本地 K 线截面现算")
    ap.add_argument("--out", default="", help="结果写 JSON 文件；不填只打印")
    args = ap.parse_args()

    def _prog(done, total, sym):
        if done % 500 == 0 or done == total:
            print(f"截面 {done}/{total} {sym}", flush=True)

    rows = build_section(_prog)
    if args.out:
        _atomic_write_json(args.out, rows)
    print(f"共 {len(rows)} 只")
    for r in rows[:5]:
        print(f"{r['sym']} {r['name']} 收 {r['close']} 涨跌 {r['pct_chg']} "
              f"额 {r['amount_yi']} 量比 {r['vol_ratio']} {r['industry']}")


if __name__ == "__main__":
    main()
