# -*- coding: utf-8 -*-
r"""
kline_pattern_v2.py —— 经典 K 线形态识别（买入/卖出两侧，纯规则）

只做“形状 + 位置”判定，不做预测：
  * 位置门限：20 日涨幅 > 12% 或 偏离 MA20 > 8%   → 高位
              20 日跌幅 < -12% 或 偏离 MA20 < -8% → 低位
  * 卖出侧：高位十字星、长上影、射击之星、上吊线、看跌吞没、
            黄昏之星、三只乌鸦、放量破 20 日线、反抽 20 日线受阻
  * 买入侧：低位十字星、锤子线、看涨吞没、早晨之星、红三兵

返回：[{k, date, side, name, brief, mark, label, prio, pos}]
  k     : 在传入 DataFrame 中的行号（0 起）
  label : True = 图上写中文名，False = 只画小符号（避免图面拥挤）

CLI 自测：
    python kline_pattern_v2.py --code 601288
"""
import argparse

import pandas as pd

import kline_ind_v1 as ki

HIGH_CHG20 = 12.0      # 高位：20 日涨幅（%）
LOW_CHG20 = -12.0
HIGH_BIAS = 8.0        # 高位：偏离 MA20（%）
LOW_BIAS = -8.0
PRIO = {"三只乌鸦": 7, "黄昏之星": 6, "看跌吞没": 5, "上吊线": 4,
        "射击之星": 4, "锤子线": 4, "早晨之星": 6, "看涨吞没": 5,
        "红三兵": 5, "长上影": 2, "高位十字星": 1, "低位十字星": 1,
        "放量破20日线": 6, "反抽20日线受阻": 3}


def _pos_state(d, k):
    """返回 ('高位'/'低位'/'')"""
    try:
        close = float(d["close"].iloc[k])
        bias = float(d["bias20"].iloc[k])
        chg20 = (close / float(d["close"].iloc[k - 20]) - 1) * 100
    except Exception:
        return ""
    if chg20 > HIGH_CHG20 or bias > HIGH_BIAS:
        return "高位"
    if chg20 < LOW_CHG20 or bias < LOW_BIAS:
        return "低位"
    return ""


def _bar(r):
    o, h, l, c = (float(r["open"]), float(r["high"]),
                  float(r["low"]), float(r["close"]))
    rng = max(1e-9, h - l)
    body = abs(c - o)
    up = h - max(o, c)
    dn = min(o, c) - l
    return o, h, l, c, rng, body, up, dn


def _add(out, k, d, side, name, brief, mark, label, pos=""):
    out.append({"k": int(k), "date": str(d["date"].iloc[k])[:10], "side": side,
                "name": name, "brief": brief, "mark": mark,
                "label": bool(label), "prio": PRIO.get(name, 1), "pos": pos})


def detect(d, lookback=200):
    """d 需为 kline_ind_v1.indicators() 的输出（含 ma20/bias20/vol_ratio/pct）"""
    out = []
    if d is None or len(d) < 25:
        return out
    n = len(d)
    lo = max(25, n - int(lookback))
    for k in range(lo, n):
        pos = _pos_state(d, k)
        r = d.iloc[k]
        o, h, l, c, rng, body, up, dn = _bar(r)
        pct = float(r["pct"]) if r["pct"] == r["pct"] else 0.0
        vr = float(r["vol_ratio"]) if r["vol_ratio"] == r["vol_ratio"] else 0.0

        # ═════════ 卖出侧（只在高位有意义）═════════
        if pos == "高位":
            # 高位十字星 / 长上影 / 射击之星 / 上吊线
            if body / rng <= 0.12 and up >= 0.15 * rng and dn >= 0.15 * rng:
                _add(out, k, d, "sell", "高位十字星",
                     f"实体 {body/rng:.0%}，上影 {up/rng:.0%}", "◇", False, pos)
            elif body / rng <= 0.35 and up >= 0.6 * rng and up >= 2 * body:
                _add(out, k, d, "sell", "射击之星",
                     f"上影 {up/rng:.0%}，实体 {body/rng:.0%}", "▼", True, pos)
            elif up >= 2 * body and up >= 0.45 * rng:
                _add(out, k, d, "sell", "长上影",
                     f"上影 {up/rng:.0%}，实体 {body/rng:.0%}", "▽", False, pos)
            elif body / rng <= 0.35 and dn >= 0.6 * rng and dn >= 2 * body \
                    and c >= l + 0.6 * rng:
                _add(out, k, d, "sell", "上吊线",
                     f"下影 {dn/rng:.0%}，收在上部", "▼", True, pos)

            # 看跌吞没
            if k >= 1:
                pr = d.iloc[k - 1]
                po, ph, pl, pc, prng, pbody, pup, pdn = _bar(pr)
                if pc > po and c < o and o >= max(po, pc) and c <= min(po, pc) \
                        and rng > 0 and (h - l) >= (ph - pl):
                    _add(out, k, d, "sell", "看跌吞没",
                         "阴线实体包住前阳线，高位放量更佳", "▼", True, pos)

            # 黄昏之星（大阳 + 小实体 + 大阴）
            if k >= 2:
                b1, b2 = d.iloc[k - 2], d.iloc[k - 1]
                o1, h1, l1, c1, r1, bd1, u1, d1 = _bar(b1)
                o2, h2, l2, c2, r2, bd2, u2, d2 = _bar(b2)
                if c1 > o1 and bd1 >= 0.5 * r1 and bd2 <= 0.4 * r2 \
                        and h2 >= h1 and c < o and body >= 0.5 * rng \
                        and c <= (o1 + c1) / 2:
                    _add(out, k, d, "sell", "黄昏之星",
                         "大阳+小实体+大阴，收在前阳实体下半部", "▼", True, pos)

        # 三只乌鸦（不严格要求当前高位，但前面得有涨幅）
        if k >= 22:
            try:
                chg_before = (float(d["close"].iloc[k - 2]) /
                              float(d["close"].iloc[k - 22]) - 1) * 100
            except Exception:
                chg_before = 0.0
            if chg_before > 5:
                ok = True
                for j in (k - 2, k - 1, k):
                    bj = d.iloc[j]
                    oj, hj, lj, cj, rj, bdj, uj, dj = _bar(bj)
                    if not (cj < oj) or bdj < 0.45 * rj:
                        ok = False
                        break
                    if j > k - 2 and cj >= float(d["close"].iloc[j - 1]):
                        ok = False
                        break
                if ok:
                    _add(out, k, d, "sell", "三只乌鸦",
                         "连 3 根长阴、逐根收低，涨势后出现", "▼", True,
                         pos or "涨后")

        # 放量跌破 20 日线
        if k >= 1:
            try:
                pma = float(d["ma20"].iloc[k - 1])
                ma = float(d["ma20"].iloc[k])
                pclose = float(d["close"].iloc[k - 1])
                if c < ma and pclose >= pma and vr >= 1.5:
                    _add(out, k, d, "sell", "放量破20日线",
                         f"量比 {vr:.2f}，收 {c:.2f} < MA20 {ma:.2f}", "▼", False, pos)
            except Exception:
                pass

        # 反抽 20 日线受阻
        try:
            ma = float(d["ma20"].iloc[k])
            ma_prev = float(d["ma20"].iloc[k - 5]) if k >= 5 else ma
            if h >= ma and c < ma and ma <= ma_prev:
                _add(out, k, d, "sell", "反抽20日线受阻",
                     f"冲 {h:.2f} 触 MA20 {ma:.2f} 未过", "▽", False, pos)
        except Exception:
            pass

        # ═════════ 买入侧（只在低位有意义）═════════
        if pos == "低位":
            if body / rng <= 0.12 and up >= 0.15 * rng and dn >= 0.15 * rng:
                _add(out, k, d, "buy", "低位十字星",
                     f"实体 {body/rng:.0%}，多空分歧", "◆", False, pos)
            elif body / rng <= 0.35 and dn >= 0.6 * rng and dn >= 2 * body \
                    and c <= h - 0.3 * rng:
                _add(out, k, d, "buy", "锤子线",
                     f"下影 {dn/rng:.0%}，实体 {body/rng:.0%}", "▲", True, pos)

            if k >= 1:
                pr = d.iloc[k - 1]
                po, ph, pl, pc, prng, pbody, pup, pdn = _bar(pr)
                if pc < po and c > o and o <= min(po, pc) and c >= max(po, pc) \
                        and c > o:
                    _add(out, k, d, "buy", "看涨吞没",
                         "阳线实体包住前阴线，低位放量更佳", "▲", True, pos)

            if k >= 2:
                b1, b2 = d.iloc[k - 2], d.iloc[k - 1]
                o1, h1, l1, c1, r1, bd1, u1, d1 = _bar(b1)
                o2, h2, l2, c2, r2, bd2, u2, d2 = _bar(b2)
                if c1 < o1 and bd1 >= 0.5 * r1 and bd2 <= 0.4 * r2 \
                        and l2 <= l1 and c > o and body >= 0.5 * rng \
                        and c >= (o1 + c1) / 2:
                    _add(out, k, d, "buy", "早晨之星",
                         "大阴+小实体+大阳，收在前阴实体上半部", "▲", True, pos)

        # 红三兵（跌势之后）
        if k >= 22:
            try:
                chg_before = (float(d["close"].iloc[k - 3]) /
                              float(d["close"].iloc[k - 22]) - 1) * 100
            except Exception:
                chg_before = 0.0
            if chg_before < -5:
                ok = True
                for j in (k - 2, k - 1, k):
                    bj = d.iloc[j]
                    oj, hj, lj, cj, rj, bdj, uj, dj = _bar(bj)
                    if not (cj > oj) or bdj < 0.45 * rj:
                        ok = False
                        break
                    if j > k - 2 and cj <= float(d["close"].iloc[j - 1]):
                        ok = False
                        break
                if ok:
                    _add(out, k, d, "buy", "红三兵",
                         "连 3 根阳线、逐根收高，跌势后出现", "▲", True,
                         pos or "跌后")

    # 同名形态 5 根内只留一条，避免图面刷满同类标记
    kept, last = [], {}
    for p in out:
        prev = last.get(p["name"])
        if prev is not None and p["k"] - prev < 5:
            continue
        last[p["name"]] = p["k"]
        kept.append(p)
    return kept


def by_bar(pat_list):
    """按 K 线行号聚合，同一根只留优先级最高的 1~2 条（图上标注用）"""
    m = {}
    for p in pat_list:
        m.setdefault(p["k"], []).append(p)
    for k in m:
        m[k].sort(key=lambda x: -x["prio"])
        m[k] = m[k][:2]
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--lookback", type=int, default=200)
    a = ap.parse_args()
    df, sym, err = ki.load(a.code)
    if df is None:
        print("读取失败：", err)
        return 1
    d = ki.indicators(df)
    pats = detect(d, a.lookback)
    print(f"{sym} 共 {len(d)} 根，识别出 {len(pats)} 条（近 {a.lookback} 根）：")
    for p in pats[-12:]:
        print(f"  {p['date']}  [{'卖' if p['side']=='sell' else '买'}] "
              f"{p['name']}（{p['pos']}）{p['brief']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
