# -*- coding: utf-8 -*-
r"""实时行情（v51 新增；v87 起 v4 加批量取数；v95 起 v5 批量附带五档）

数据源：新浪 https://hq.sinajs.cn/list=sh601288（需 Referer，实测 200/0.3 秒）
只用于盘中把「今天那根未收盘的 K 线」实时更新、以及选股列表批量刷新；
历史日线仍来自本地 out\kline。

v4 → v5：``get_many`` 批量串解析出 bids/asks 五档（f10-f29），供盘中盘口落盘。
"""
import datetime as _dt
import requests

_H = {"Referer": "https://finance.sina.com.cn",
      "User-Agent": "Mozilla/5.0"}
_URL = "https://hq.sinajs.cn/list={}"


def sym_of(code6):
    c = str(code6).strip()[-6:]
    if c.startswith(("60", "68", "90")):
        return "sh" + c
    if c.startswith(("00", "20", "30")):
        return "sz" + c
    return "bj" + c


def market_open(now=None):
    """是否在连续竞价时段（用于拼当日实时 K 线）。

    9:15-9:25 集合竞价、9:25-9:30 静默期不判盘中：此阶段是虚拟撮合/参考价，
    不应提前生成当日 K 线实体。行情卡五档/最新价另有入口取数，不受此限制。
    保留午休前、午后开盘、尾盘几分钟缓冲。
    """
    now = now or _dt.datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)


def _pairs(f, i0):
    """新浪五档：量、价 交替，返回 [(价, 量)]"""
    out = []
    for k in range(5):
        try:
            v = float(f[i0 + 2 * k] or 0)
            p = float(f[i0 + 2 * k + 1] or 0)
        except Exception:
            v, p = 0.0, 0.0
        out.append([p, v])
    return out


def get(code6, timeout=6):
    """返回 (dict, err)。dict 含 现价/开高低/量额/时间 与五档 bids/asks"""
    sym = sym_of(code6)
    try:
        r = requests.get(_URL.format(sym), headers=_H, timeout=timeout)
        r.encoding = "gbk"
        txt = r.text or ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if '="' not in txt:
        return None, "接口返回异常"
    body = txt.split('="', 1)[1].split('"', 1)[0]
    f = body.split(",")
    if len(f) < 32:
        return None, "字段不足（可能停牌或代码有误）"
    try:
        return {
            "name": f[0],
            "open": float(f[1] or 0),
            "prev_close": float(f[2] or 0),
            "price": float(f[3] or 0),
            "high": float(f[4] or 0),
            "low": float(f[5] or 0),
            "volume": float(f[8] or 0),   # 股
            "amount": float(f[9] or 0),   # 元
            "date": f[30],
            "time": f[31],
            "bids": _pairs(f, 10),        # 买一~买五
            "asks": _pairs(f, 20),        # 卖一~卖五
        }, ""
    except Exception as e:
        return None, f"解析失败：{e}"


def get_many(code6s, timeout=6, batch=40):
    """批量报价，返回 {sym: quote_dict}；分批请求，单批异常跳过不影响其它。

    v5：批量串 f10-f29 同样带五档，解析出 bids/asks；其余字段同 ``get``：
    name/open/prev_close/price/high/low/volume/amount/date/time。
    sym 为 sh600000 形式。
    """
    out = {}
    syms = [sym_of(c) for c in code6s if sym_of(c)]
    for i in range(0, len(syms), batch):
        chunk = syms[i:i + batch]
        try:
            r = requests.get(_URL.format(",".join(chunk)), headers=_H, timeout=timeout)
            r.encoding = "gbk"
            txt = r.text or ""
        except Exception:
            continue
        for line in txt.split(";"):
            if '="' not in line:
                continue
            head, body = line.split('="', 1)
            sym = head.split("hq_str_")[-1].strip()
            f = body.split(",")
            if len(f) < 32:
                continue
            try:
                out[sym] = {
                    "name": f[0],
                    "open": float(f[1] or 0),
                    "prev_close": float(f[2] or 0),
                    "price": float(f[3] or 0),
                    "high": float(f[4] or 0),
                    "low": float(f[5] or 0),
                    "volume": float(f[8] or 0),
                    "amount": float(f[9] or 0),
                    "date": f[30],
                    "time": f[31],
                    "bids": _pairs(f, 10),
                    "asks": _pairs(f, 20),
                }
            except Exception:
                continue
    return out


if __name__ == "__main__":
    import sys
    c6 = (sys.argv[1] if len(sys.argv) > 1 else "601288")[-6:]
    q, err = get(c6)
    print("盘中:", market_open())
    print(err or q)
