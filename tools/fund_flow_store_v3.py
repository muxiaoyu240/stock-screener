# -*- coding: utf-8 -*-
r"""主力资金本地库（v54：新浪为主源、东财兜底）

保存位置：<项目根>\out\fund_flow\<sh|sz|bj><6位>.csv
字段：date, main_net, main_pct, super_net, big_net, src（金额单位：元）
规则：
  1. 永久保存、只增不改——已有日期不覆盖，只补本地最后一天之后的部分；
  2. 主源新浪（fund_flow_sina_v1），失败才退回东财（fund_flow_v1）；
  3. src 记录口径（sina / em）。两口径数值不可混算：一旦换源，整库重灌为新源，
     不让同一条曲线里混着两种口径，5日/20日累计才不会莫名跳变。
"""
import os
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "out", "fund_flow")
COLS = ["date", "main_net", "main_pct", "super_net", "big_net", "src"]


def sym_of(code6):
    c = str(code6).strip()[-6:]
    if c.startswith(("60", "68", "90")):
        return "sh" + c
    if c.startswith(("00", "20", "30")):
        return "sz" + c
    return "bj" + c


def path_of(code6):
    return os.path.join(OUT_DIR, sym_of(code6) + ".csv")


def load(code6):
    """读本地资金库；没有就返回 None"""
    p = path_of(code6)
    if not os.path.exists(p):
        return None
    try:
        df = pd.read_csv(p, dtype={"date": str})
        if df is None or len(df) == 0:
            return None
        for c in COLS:
            if c not in df.columns:
                df[c] = None
        if "src" in df.columns:
            df["src"] = df["src"].fillna("").astype(str)
        df = df[COLS].sort_values("date").reset_index(drop=True)
        for c in COLS[1:5]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df
    except Exception:
        return None


def save(code6, df):
    if df is None or len(df) == 0:
        return ""
    os.makedirs(OUT_DIR, exist_ok=True)
    p = path_of(code6)
    out = df[COLS].sort_values("date").drop_duplicates("date", keep="last")
    out.to_csv(p, index=False, encoding="utf-8-sig")
    return p


def src_of(df):
    """本地库当前口径：sina / em / 空"""
    try:
        return str(df["src"].iloc[-1] or "")
    except Exception:
        return ""


def _last_date(df):
    """库/返回行末行日期（date 维度）；取不到返回 None"""
    try:
        import pandas as pd
        return pd.to_datetime(df["date"].iloc[-1]).date()
    except Exception:
        return None


def _merge(old, new, src):
    """同源则拼接；换源则整库替换为新源"""
    new = new.copy()
    new["src"] = src
    if old is not None and len(old) and src_of(old) == src:
        new = pd.concat([old[COLS], new[COLS]], ignore_index=True)
    return new[COLS].sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def refresh(code6, days=250):
    """联网拉最近 days 天并合并进本地库，返回 (df, err)"""
    old = load(code6)
    today = pd.Timestamp.now().date()
    # 1) 主源：新浪
    err_sina = ""
    try:
        import fund_flow_sina_v1 as fsn
        raw, err_sina = fsn.get_flow(str(code6), ttl_h=8, num=days)  # 先用缓存
        # v162 兜底：缓存末行早于今天（开盘初拉的旧缓存可能缺当日），强制联网刷新一次
        if raw is not None and len(raw) and _last_date(raw) is not None and _last_date(raw) < today:
            raw_net, err_net = fsn.get_flow(str(code6), ttl_h=0, num=days)
            if raw_net is not None and len(raw_net):
                raw, err_sina = raw_net, err_net
        if raw is None:
            raw, err_sina = fsn.get_flow(str(code6), ttl_h=0, num=days)  # 再强制联网
        if raw is not None and len(raw):
            merged = _merge(old, raw, "sina")
            save(code6, merged)
            return merged, ""
    except Exception as e:
        err_sina = f"{type(e).__name__}: {e}"
    # 2) 兜底：东财
    try:
        import fund_flow_v1 as ff
        raw2, err2 = ff.get_flow(str(code6), ttl_h=8)
        if raw2 is not None and len(raw2) and _last_date(raw2) is not None and _last_date(raw2) < today:
            raw2_net, err2_net = ff.get_flow(str(code6), ttl_h=0)
            if raw2_net is not None and len(raw2_net):
                raw2, err2 = raw2_net, err2_net
        if raw2 is None:
            raw2, err2 = ff.get_flow(str(code6), ttl_h=0)
        if raw2 is not None and len(raw2):
            merged = _merge(old, raw2, "em")
            save(code6, merged)
            return merged, f"新浪失败（{err_sina}），本条用东财兜底"
        return old, (err2 or err_sina or "两源均无返回")
    except Exception as e:
        return old, f"新浪失败（{err_sina}）；东财失败（{type(e).__name__}: {e}）"


def ensure(code6, max_age_days=2):
    """有本地库且不太旧就直接用，否则联网补一次"""
    df = load(code6)
    if df is not None and len(df) and not src_of(df):
        return refresh(code6)          # 旧库没有口径标记（东财时代），换新浪口径重灌
    if df is not None and len(df):
        try:
            last = pd.to_datetime(df["date"].iloc[-1]).date()
            age = (pd.Timestamp.now().date() - last).days
        except Exception:
            age = 99
        if age <= max_age_days:
            return df, ""
    return refresh(code6)


if __name__ == "__main__":
    import sys
    c6 = (sys.argv[1] if len(sys.argv) > 1 else "601288")[-6:]
    d, err = ensure(c6)
    print("库文件:", path_of(c6))
    if d is None:
        print("失败:", err)
    else:
        print("行数:", len(d), "范围:", d["date"].iloc[0], "~", d["date"].iloc[-1],
              "口径:", src_of(d))
        print("最新:", d.iloc[-1].to_dict())
