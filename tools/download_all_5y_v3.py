# -*- coding: utf-8 -*-
"""
download_all_5y.py —— 一键下载【全市场】个股近 5 年日线（AI 训练用）

和上一版的区别：
    1. 股票池不再只看最新那一天的 data_*.csv，而是把 out 目录下**所有** data_*.csv
       的代码合并去重（哪怕某天只下了 5 只，也不会把池子带偏）；
    2. 本地没有任何 data 文件时，自动拉一次全市场股票列表（约 5000+ 只）；
    3. 默认 5 年前复权，新浪为主、腾讯兜底；
    4. 断点续传：已下好的自动跳过，中断后重跑只补缺失；
    5. 全部跑完自动合并出 out/train_panel.csv，训练脚本直接读。

用法（在仓库根目录下）：
    python tools/download_all_5y_v3.py        # 全市场，5 年，跑完自动合并
    python tools/download_all_5y_v3.py --years 5
    python download_all_5y.py --limit 1500 --start 1      # 分批（可选）
    python download_all_5y.py --no-merge                 # 不合并，只要单只文件
    python download_all_5y.py --force                    # 忽略已有，全部重下

输出：
    out/kline/{code}.csv        每只股票一个文件
    out/kline/_summary.csv      成功清单（行数/起止/来源）
    out/kline/_failed.csv       失败清单（下次重跑自动补）
    out/train_panel.csv         合并后的训练面板（约 300 万行）
"""
import os
import sys
import time
import argparse
import warnings
import traceback

warnings.filterwarnings("ignore")
os.environ.setdefault("TQDM_DISABLE", "1")

import pandas as pd

# ---- 复用 MiniRacer（与 update_kline_v2 同一个补丁）----
# akshare 新浪接口每只股票新建一个 MiniRacer = 一条后台线程 + 一个 V8 实例，
# 全市场 5000 多只会堆到内存爆掉；这里全进程共用一个实例。
import threading
import py_mini_racer

_mr_inst = [None]
_mr_lock = threading.Lock()
_OrigMiniRacer = py_mini_racer.MiniRacer


def _shared_mini_racer(*_args, **_kwargs):
    with _mr_lock:
        if _mr_inst[0] is None:
            _mr_inst[0] = _OrigMiniRacer()
        return _mr_inst[0]


py_mini_racer.MiniRacer = _shared_mini_racer

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
KLINE_DIR = os.path.join(OUT_DIR, "kline")
os.makedirs(KLINE_DIR, exist_ok=True)

STD_COLS = ["code", "date", "open", "high", "low", "close",
            "volume", "amount", "turnover", "pct_chg", "src"]
DATA_COLS = [c for c in STD_COLS if c != "code"]

# ---------- 网络超时兜底（akshare 内部 requests 默认无超时）----------
try:
    import requests
    _orig_request = requests.Session.request

    def _request_with_timeout(self, method, url, **kw):
        kw.setdefault("timeout", 20)
        return _orig_request(self, method, url, **kw)

    requests.Session.request = _request_with_timeout
except Exception:
    pass

try:
    import akshare as ak
except Exception as e:
    print("未安装 akshare，请先执行： pip install akshare --upgrade")
    print("错误：", e)
    sys.exit(1)

HAS_SINA = hasattr(ak, "stock_zh_a_hist_sina")
HAS_TX = hasattr(ak, "stock_zh_a_hist_tx")

REN = {"日期": "date", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low",
       "成交量": "volume", "成交额": "amount", "换手率": "turnover", "涨跌幅": "pct_chg"}


def norm_code(code):
    """600000 / sh.600000 / sh600000 -> (sh600000, 600000)"""
    c = str(code).strip().lower().replace(" ", "")
    if not c:
        return None, None
    if "." in c:
        ex, num = c.split(".", 1)
    elif c[:2] in ("sh", "sz", "bj"):
        ex, num = c[:2], c[2:]
    else:
        num = c
        if num.startswith(("60", "68", "69", "90")):
            ex = "sh"
        elif num.startswith(("00", "30", "20")):
            ex = "sz"
        else:
            ex = ""
    num = "".join(ch for ch in num if ch.isdigit()).zfill(6)[:6]
    return (ex + num if ex else num), num


def to_std(df, src, percent_turnover):
    if df is None or len(df) == 0:
        return None
    df = df.copy()
    df = df.rename(columns={k: v for k, v in REN.items() if k in df.columns})
    for c in ("open", "high", "low", "close", "volume", "amount", "turnover", "pct_chg"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        else:
            df[c] = float("nan")
    if "date" not in df.columns:
        return None
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    df = df.dropna(subset=["date", "close"])
    if df.empty:
        return None
    if percent_turnover:
        df["turnover"] = df["turnover"] * 100.0
    calc = df["close"].pct_change() * 100.0
    df["pct_chg"] = df["pct_chg"].fillna(calc) if not df["pct_chg"].isna().all() else calc
    df["src"] = src
    return df[DATA_COLS].sort_values("date").reset_index(drop=True)


def fetch_sina(sym, start, end, adjust):
    if not HAS_SINA:
        raise RuntimeError("akshare 缺少 stock_zh_a_hist_sina，请升级 akshare")
    return to_std(ak.stock_zh_a_hist_sina(symbol=sym, start_date=start, end_date=end,
                                          adjust=adjust), "sina", True)


def fetch_tx(sym, start, end, adjust):
    if not HAS_TX:
        raise RuntimeError("akshare 缺少 stock_zh_a_hist_tx，请升级 akshare")
    return to_std(ak.stock_zh_a_hist_tx(symbol=sym, start_date=start, end_date=end,
                                        adjust=adjust), "tx", True)


SOURCES = [("sina", fetch_sina), ("tx", fetch_tx)]


def build_universe():
    """合并 out 下所有 data_*.csv 的代码；没有则拉全市场列表"""
    names, codes = {}, []

    if os.path.isdir(OUT_DIR):
        files = sorted(f for f in os.listdir(OUT_DIR)
                       if f.startswith("data_") and f.endswith(".csv"))
        if files:
            print(f"发现 {len(files)} 个本地数据文件，合并取股票池：")
            for f in files:
                try:
                    df = pd.read_csv(os.path.join(OUT_DIR, f), dtype={"code": str},
                                     usecols=lambda c: c in ("code", "name"))
                    codes.extend(df["code"].astype(str).tolist())
                    if "name" in df.columns:
                        for c, n in zip(df["code"].astype(str), df["name"]):
                            names[norm_code(c)[0]] = n
                    print(f"  {f}：{len(df)} 条")
                except Exception as e:
                    print(f"  {f}：读取失败（{e}），跳过")
            if not codes:
                codes = []

    if not codes:
        print("本地没有可用的 data_*.csv，改拉全市场股票列表…")
        info = ak.stock_info_a_code_name()
        codes = info["code"].astype(str).tolist()
        for c, n in zip(info["code"].astype(str), info["name"]):
            names[norm_code(c)[0]] = n

    out, seen = [], set()
    for c in codes:
        sym, num = norm_code(c)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append((sym, num, names.get(sym, "")))
    return out


def merge_existing(path, new_df):
    if not os.path.exists(path):
        return new_df
    try:
        old = pd.read_csv(path, dtype={"code": str})
        old["date"] = pd.to_datetime(old["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        comb = pd.concat([old, new_df], ignore_index=True)
        comb = comb.drop_duplicates(subset=["date"], keep="last")
        return comb.sort_values("date").reset_index(drop=True)[STD_COLS]
    except Exception:
        return new_df


def is_done(path, start_ts, today):
    try:
        dd = pd.to_datetime(pd.read_csv(path, usecols=["date"])["date"],
                            errors="coerce").dropna()
        if dd.empty:
            return False
        return (dd.max() >= today - pd.Timedelta(days=10)
                and dd.min() <= start_ts + pd.Timedelta(days=150))
    except Exception:
        return False


def download_one(sym, num, start_s, end_s, adjust):
    """返回 (df, src, err)"""
    err = ""
    for sname, fn in SOURCES:
        try:
            df = fn(sym, start_s, end_s, adjust)
            if df is not None and len(df) >= 30:
                return df, sname, ""
            err = f"{sname} 返回不足 30 行"
        except Exception as e:
            err = f"{sname}: {type(e).__name__}: {str(e)[:70]}"
        time.sleep(0.05)
    return None, "", err


def main():
    ap = argparse.ArgumentParser(description="全市场近 5 年日线一键下载")
    ap.add_argument("--years", type=int, default=5, help="年数，默认 5")
    ap.add_argument("--adjust", type=str, default="qfq", choices=["qfq", "hfq", ""])
    ap.add_argument("--start", type=int, default=1, help="从第几只开始")
    ap.add_argument("--limit", type=int, default=0, help="本次最多下多少只，0=全部")
    ap.add_argument("--sleep", type=float, default=0.12, help="每只间隔秒数")
    ap.add_argument("--force", action="store_true", help="忽略已有文件，全部重下")
    ap.add_argument("--no-merge", action="store_true", help="结束后不合并面板")
    args = ap.parse_args()

    today = pd.Timestamp.today().normalize()
    start_ts = today - pd.DateOffset(years=args.years)
    start_s, end_s = start_ts.strftime("%Y%m%d"), today.strftime("%Y%m%d")

    print("=" * 72)
    print(f"区间：{start_ts.strftime('%Y-%m-%d')} ~ {today.strftime('%Y-%m-%d')}"
          f"（{args.years} 年，{'前复权' if args.adjust == 'qfq' else '不复权/后复权'}）")
    print(f"输出：{KLINE_DIR}")

    items = build_universe()
    items = items[max(0, args.start - 1):]
    if args.limit > 0:
        items = items[:args.limit]
    if not items:
        print("股票池为空，退出。")
        return
    print(f"本次待下载：{len(items)} 只")
    print("=" * 72)

    ok, skip, fail = 0, 0, 0
    summary, failures = [], []
    t0 = time.time()

    for i, (sym, num, name) in enumerate(items, 1):
        path = os.path.join(KLINE_DIR, f"{sym}.csv")

        if not args.force and os.path.exists(path) and is_done(path, start_ts, today):
            skip += 1
            print(f"[{i}/{len(items)}] {sym} 已是最新，跳过")
            continue

        df, used, err = download_one(sym, num, start_s, end_s, args.adjust)
        if df is None:                       # 再试一次，过滤偶发网络抖动
            time.sleep(1.0)
            df, used, err = download_one(sym, num, start_s, end_s, args.adjust)
        if df is None:
            fail += 1
            failures.append({"code": sym, "name": name, "reason": err})
            print(f"[{i}/{len(items)}] {sym} {name} 失败：{err}")
            time.sleep(args.sleep)
            continue

        df["code"] = sym
        df = df[STD_COLS]
        merged = merge_existing(path, df)
        try:
            merged.to_csv(path, index=False, encoding="utf-8-sig")
        except Exception as e:
            fail += 1
            failures.append({"code": sym, "name": name, "reason": f"写文件失败: {e}"})
            print(f"[{i}/{len(items)}] {sym} 写文件失败：{e}")
            continue

        ok += 1
        summary.append({"code": sym, "name": name, "src": used, "rows": len(merged),
                        "start": merged["date"].iloc[0], "end": merged["date"].iloc[-1]})
        el = time.time() - t0
        done = ok + skip + fail
        eta = el / done * (len(items) - done) / 60 if done else 0
        print(f"[{i}/{len(items)}] {sym} {name} 新增 {len(df)} 行 / 合计 {len(merged)} 行"
              f"（{merged['date'].iloc[0]} ~ {merged['date'].iloc[-1]}，{used}）"
              f"｜已用 {el/60:.1f} 分，预计还需 {eta:.1f} 分")
        time.sleep(args.sleep)

    # ---- 汇总 ----
    if summary:
        pd.DataFrame(summary).to_csv(os.path.join(KLINE_DIR, "_summary.csv"),
                                     index=False, encoding="utf-8-sig")
    if failures:
        pd.DataFrame(failures).to_csv(os.path.join(KLINE_DIR, "_failed.csv"),
                                      index=False, encoding="utf-8-sig")

    print("=" * 72)
    print(f"完成：成功 {ok} 只，跳过 {skip} 只，失败 {fail} 只，用时 {(time.time()-t0)/60:.1f} 分")
    if failures:
        print(f"失败清单：{os.path.join(KLINE_DIR, '_failed.csv')}"
              "（直接重跑本脚本即可补下）")

    # ---- 合并训练面板（v3：流式逐只追加，不再把 5200 个 DataFrame 同时驻留）----
    if not args.no_merge:
        files = [f for f in os.listdir(KLINE_DIR)
                 if f.endswith(".csv") and not f.startswith("_")]
        if files:
            print(f"正在流式合并 {len(files)} 个文件…")
            out_path = os.path.join(OUT_DIR, "train_panel.csv")
            first_write = True
            n_rows, codes, dmin, dmax = 0, set(), None, None
            for f in files:
                try:
                    df = pd.read_csv(os.path.join(KLINE_DIR, f), dtype={"code": str})
                except Exception:
                    continue
                if df.empty or "date" not in df.columns:
                    continue
                # 单只内部按日期升序；一只一块连续聚集，兼容样本构建按 code 分组流式读取
                df = df.sort_values("date").reset_index(drop=True)
                df.to_csv(out_path, index=False, mode="w" if first_write else "a",
                          header=first_write, encoding="utf-8-sig")
                first_write = False
                n_rows += len(df)
                if "code" in df.columns:
                    codes.add(str(df["code"].iloc[0]))
                lo, hi = df["date"].iloc[0], df["date"].iloc[-1]
                dmin = lo if dmin is None else min(dmin, lo)
                dmax = hi if dmax is None else max(dmax, hi)
            if first_write:
                print("训练面板：没有可用的个股文件，未生成面板")
            else:
                print(f"训练面板：{out_path}")
                print(f"  {n_rows} 行｜{len(codes)} 只股票｜"
                      f"{os.path.getsize(out_path)/1024/1024:.1f} MB")
                print(f"  日期范围：{dmin} ~ {dmax}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已中断：已下载的文件都保留在 out/kline/ 下，重跑会跳过已完成的。")
    except Exception:
        traceback.print_exc()
