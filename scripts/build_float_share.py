# -*- coding: utf-8 -*-
r"""
build_float_share.py —— 标定每只股票的流通股本，解决"换手率单位不一致"

背景：
    kline\*.csv 的 turnover 列（新浪）是按**总股本**算的换手率(小数)，
    v28 扫描数据 data_*.csv 的 turnover（baostock）是按**流通股本**算的换手率(%)，
    同一只股票两者相差 4~13 倍，导致 v28 里"换手率 2~15%"永远筛不到票。

做法：
    对每个已有 data_<日期>.csv（含 turnover%），拿该日 kline 的成交量 volume(股)，
    反推流通股本：float_share = volume / (turnover% / 100)
    多天取中位数，输出 out\_float_share.csv（code, float_share）

之后任何日期的换手率(%) = volume / float_share * 100，与 v28 口径一致。

用法：
    python 工具\build_float_share.py
"""
import os
import glob
import warnings

warnings.filterwarnings("ignore")
import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
KLINE_DIR = os.path.join(OUT_DIR, "kline")
CAL_PATH = os.path.join(OUT_DIR, "_float_share.csv")


def main():
    data_files = [p for p in sorted(glob.glob(os.path.join(OUT_DIR, "data_*.csv")))
                  if os.path.getsize(p) > 5000 and not os.path.basename(p).endswith("_lgb.csv")]
    if not data_files:
        print("没有可用的 data_*.csv（含 v28 换手率）用于标定")
        return 1
    print(f"用于标定的数据文件：{len(data_files)} 个")

    rows = []
    for p in data_files:
        d = pd.read_csv(p, dtype={"code": str}, usecols=lambda c: c in ("code", "date", "turnover"))
        if "turnover" not in d.columns or "date" not in d.columns:
            print(f"  跳过 {os.path.basename(p)}（缺 date/turnover）")
            continue
        d["code"] = d["code"].str.replace(".", "", regex=False).str.strip()
        d = d[pd.to_numeric(d["turnover"], errors="coerce") > 0]
        if d.empty:
            continue
        dates = sorted(set(d["date"].astype(str)))
        date_s = dates[-1]                     # 用文件里最新的一天
        print(f"  {os.path.basename(p)}：用 {date_s} 的 {len(d)} 条记录标定")

        # 逐只读该日 kline 的 volume
        for r in d.itertuples(index=False):
            kp = os.path.join(KLINE_DIR, f"{r.code}.csv")
            if not os.path.exists(kp):
                continue
            try:
                k = pd.read_csv(kp, usecols=["date", "volume"])
            except Exception:
                continue
            k["date"] = k["date"].astype(str)
            kk = k[k["date"] == date_s]
            if kk.empty:
                continue
            vol = float(kk["volume"].iloc[0])
            if vol <= 0:
                continue
            rows.append({"code": r.code, "float_share": vol / (float(r.turnover) / 100.0)})

    if not rows:
        print("标定失败：没有任何可匹配的记录")
        return 2
    df = pd.DataFrame(rows)
    cal = df.groupby("code", as_index=False)["float_share"].median()
    cal = cal[cal["float_share"] > 0]
    cal.to_csv(CAL_PATH, index=False, encoding="utf-8-sig", float_format="%.0f")
    print(f"\n标定完成：{len(cal)} 只 → {CAL_PATH}")
    print(f"流通股本中位数 {cal['float_share'].median()/1e8:.2f} 亿股"
          f"｜最小 {cal['float_share'].min()/1e8:.3f} 亿股"
          f"｜最大 {cal['float_share'].max()/1e8:.2f} 亿股")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
