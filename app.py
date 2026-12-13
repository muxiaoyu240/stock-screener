# -*- coding: utf-8 -*-
"""
可视化选股器 v2（Tkinter，多数据源）
------------------------------------------------
数据源可切换：baostock / akshare-新浪 / akshare-腾讯 / akshare-东财
左栏：选股条件（勾选启用、可调上下限）
右栏：筛选结果列表 + 进度 + 日志
左栏下方：历史选股方案，双击加载
"""

import os
import re
import glob
import json
import csv
import time
import socket
import threading
import queue
import traceback
import datetime
import subprocess
import sys
import math
import pandas as pd

# v126：键盘精灵拼音首字母简拼（可选依赖，缺失时退化为仅代码匹配）
try:
    from pypinyin import pinyin as _py_pinyin, Style as _py_style
    HAS_PYPINYIN = True
except Exception:
    HAS_PYPINYIN = False

# 网络请求超时：避免某一只股票卡死导致界面看起来"停住"
socket.setdefaulttimeout(15)

# 静音第三方库的刷屏输出：tqdm 进度条、baostock 的 "you don't login."、warnings 红字
os.environ.setdefault("TQDM_DISABLE", "1")
try:
    import warnings
    warnings.filterwarnings("ignore")

    import contextlib
    import io

    @contextlib.contextmanager
    def quiet():
        """临时吞掉 stdout/stderr，用于调用会刷屏的库函数"""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            yield
except Exception:
    def quiet():
        class _Ctx:
            def __enter__(self):
                return None
            def __exit__(self, *a):
                return False
        return _Ctx()

# akshare 内部用 requests 且不带 timeout，网络卡住会无限等待 —— 这里统一补默认超时
try:
    import requests as _rq

    _orig_request = _rq.Session.request

    def _request_with_timeout(self, method, url, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = 20
        return _orig_request(self, method, url, **kwargs)

    _rq.Session.request = _request_with_timeout
except Exception:
    pass

# ---------- 可选依赖 ----------
# 复用 MiniRacer：akshare 新浪接口每只股票新建一个 MiniRacer = 一条后台线程 + 一个 V8 实例，
# 全市场扫描/补快照时会堆到几千条线程、爆 MemoryError（2026-12-04 拉K线实跑复现）。
# 这里在全进程共用一个实例，成本从「股票数」降到 1。
try:
    import py_mini_racer as _mr

    _mr_inst = [None]
    _mr_lock = threading.Lock()
    _OrigMiniRacer = _mr.MiniRacer

    class _LockedMiniRacer:
        """v137：共享单例的线程安全代理。V8 实例非线程安全，多个后台线程并发 eval
        会压出原生崩溃（0xc000012d）；这里把所有方法调用收进同一把锁串行执行。"""

        def __init__(self, inst, lock):
            object.__setattr__(self, "_mr_inst", inst)
            object.__setattr__(self, "_mr_lock", lock)

        def __getattr__(self, name):
            attr = getattr(self._mr_inst, name)
            if callable(attr):
                def _wrapped(*a, **k):
                    with self._mr_lock:
                        return attr(*a, **k)
                return _wrapped
            return attr

    def _shared_mini_racer(*_args, **_kwargs):
        with _mr_lock:
            if _mr_inst[0] is None:
                _mr_inst[0] = _LockedMiniRacer(_OrigMiniRacer(), _mr_lock)
            return _mr_inst[0]

    _mr.MiniRacer = _shared_mini_racer
except Exception:
    pass

try:
    import baostock as bs
    HAS_BS = True
except Exception:
    HAS_BS = False
    bs = None

try:
    import akshare as ak
    HAS_AK = True
except Exception:
    HAS_AK = False
    ak = None

import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

# ================== 路径 ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
COND_STATE_FILE = os.path.join(CACHE_DIR, "cond_state.json")   # v61 上次勾的选股条件
COND_PROFILE_FILE = os.path.join(CACHE_DIR, "cond_profiles.json")  # v110 命名条件组合方案
HIST_DIR = os.path.join(BASE_DIR, "history")
OUT_DIR = os.path.join(BASE_DIR, "out")
SECTION_BAD_DIR = os.path.join(OUT_DIR, "截面缓存归档")   # v165：损坏截面缓存隔离目录
INDEX_FILE = os.path.join(HIST_DIR, "index.json")
MODEL_DIR = os.path.join(OUT_DIR, "model")
WATCH_DIR = os.path.join(OUT_DIR, "自选")     # v88：自选名单保存目录（只存不载入）
NL_HIST_DIR = os.path.join(OUT_DIR, "AI选股历史")  # v195：AI 口语选股条件历史存档

for _d in (CACHE_DIR, HIST_DIR, OUT_DIR, WATCH_DIR, SECTION_BAD_DIR, NL_HIST_DIR):
    os.makedirs(_d, exist_ok=True)

# 工具目录加进 sys.path，界面里可直接 import kline_ind_v1 / fund_flow_v1
TOOL_DIR = os.path.join(BASE_DIR, "tools")
KLINE_DIR = os.path.join(OUT_DIR, "kline")
if TOOL_DIR not in sys.path:
    sys.path.insert(0, TOOL_DIR)
import strategy_score_v2 as ss
import nl_cond_v12 as nl
import data_hub_v1 as hub
import hot_picks_v1 as hot

# ================== 条件定义 ==================
# 条件分类（直白命名；v111 接入盈利能力/成长/估值/财务结构四类门槛，
# 缺对应数据的股票在该条件上放过、不误剔）
COND_CATEGORIES = ["常用", "价格", "量能技术", "盈利能力", "成长", "估值", "财务结构"]

# v149：经典 K 线形态释义表（是什么 / 怎么看 / 参考），供图上标签与左栏条目点击弹出说明
PATTERN_HELP = {
    "高位十字星": "【是什么】开盘价与收盘价几乎重合、上下影线都较长的小实体 K 线，出现在一段上涨之后的高位，多空双方在此明显分歧。\n【怎么看】高位出现十字星，说明上攻遇阻、获利盘开始犹豫，是涨势可能暂缓或见顶的提示信号。\n【参考】单根十字星可靠性有限，需结合后续阴线、成交量和所处位置一起看；仅作提示，不构成卖出建议。",
    "长上影": "【是什么】实体较小、上影线很长（超过实体两倍），盘中冲高后又被打回的 K 线。\n【怎么看】高位长上影表示上方卖压沉重、冲高受阻；上影越长、量能越大，受阻意味越强。\n【参考】若紧随一根放量阴线，转折可信度更高；出现在低位的长上影意义相反，偏弱参考。",
    "射击之星": "【是什么】高位出现的小实体、上影很长、下影极短的蜡烛，形态像一支向上射出的箭。\n【怎么看】高位射击之星是经典见顶提示：多头冲高无力，被抛压压回，转弱概率上升。\n【参考】需处于明显高位；配合放量、次日收阴，参考价值更高。",
    "上吊线": "【是什么】高位出现的小实体、下影很长（超过实体两倍）、实体靠在K线上部的蜡烛。\n【怎么看】形状与锤子线相同，但出现在高位：盘中下探后被拉回，高位是潜在回落警示。\n【参考】下影越长越要警惕；通常需次日走弱确认，单独一根不决定反转。",
    "看跌吞没": "【是什么】后一根阴线的实体，完全包住前一根阳线的实体。\n【怎么看】高位出现时，空方一根K线吃掉前一天的多头涨幅，是趋势转弱信号；放量吞没更有效。\n【参考】第二根阴线实体越深、量能越大，转弱力度越强；出现在低位时参考意义偏弱。",
    "黄昏之星": "【是什么】由三根K线组成：大阳线 + 中间一根小实体（星）+ 大阴线，且第三根收在前阳实体下半部。\n【怎么看】高位三连组合，多方先强、随后犹豫、再转弱，是经典顶部反转提示。\n【参考】中间星线实体越小、第三根阴线收得越低，形态越标准。",
    "三只乌鸦": "【是什么】连续三根较长阴线、逐根收盘走低，出现在一段上涨之后。\n【怎么看】连阴下行说明空方持续占优，原有涨势可能转为跌势。\n【参考】三根阴线实体越长越有效；前提是前面有一段涨幅，低位连阴性质不同。",
    "放量破20日线": "【是什么】收盘价跌破 20 日均线，且当日量比 ≥1.5（放量）。\n【怎么看】跌破中期趋势线同时放量，说明趋势走弱，均线由支撑转为压力。\n【参考】若随后不能快速站回，转弱概率上升；缩量跌破的参考意义较弱。",
    "反抽20日线受阻": "【是什么】下跌过程中反弹，盘中触及 20 日均线但收盘仍站在均线下方，且均线仍在下压。\n【怎么看】反抽不过均线，说明该均线构成压力、空头趋势尚未改变。\n【参考】反抽无量、触线回落，压力确认更明确；一旦放量站上均线，压力即解除。",
    "低位十字星": "【是什么】开盘收盘近重合、上下影较均的小实体，出现在一段下跌之后的低位。\n【怎么看】低位多空分歧、抛压衰竭，可能是跌势企稳、等待方向选择的提示。\n【参考】需后续阳线确认，单独一根十字星不代表已经见底。",
    "锤子线": "【是什么】低位小实体、下影很长（超过实体两倍）、实体靠在K线上部的蜡烛。\n【怎么看】低位锤子线盘中下探后被买盘拉回，是潜在企稳反弹提示。\n【参考】下影越长、随后接放量阳线，企稳可信度越高；同一形态出现在高位则称为上吊线。",
    "看涨吞没": "【是什么】后一根阳线的实体，完全包住前一根阴线的实体。\n【怎么看】低位出现时，多头一根K线收复前一天失地，是趋势转强信号；放量吞没更有效。\n【参考】阳线实体越深、量能越大，转强力度越强。",
    "早晨之星": "【是什么】由三根K线组成：大阴线 + 中间一根小实体（星）+ 大阳线，且第三根收在前阴实体上半部。\n【怎么看】低位三连组合，空方先强、随后犹豫、再转多，是经典底部反转提示。\n【参考】中间星线实体越小、第三根阳线收得越高，形态越标准。",
    "红三兵": "【是什么】连续三根较长阳线、逐根收盘走高，出现在一段下跌之后。\n【怎么看】连阳上行说明多方持续占优，原有跌势可能转为升势。\n【参考】三根阳线实体越稳健越有效；若短期涨幅过大、乖离偏高，需防范短线回调。",
}

COND_SPEC = [
    # ---- 常用（排除 / 大盘）----
    {"key": "not_st",      "label": "排除 ST/退市风险",    "type": "bool",   "cat": "常用",
     "hint": "【是什么】股票简称带 ST、*ST、退市等字样，是交易所对财务或其他状况异常公司的风险警示标记。\n【怎么用】勾选后名称含这些字样的票直接剔除，规避财务异常与退市风险。"},
    {"key": "no_limitup",   "label": "排除涨停板(买不进)",  "type": "bool",   "cat": "常用",
     "hint": "【是什么】当日涨幅逼近涨停（主板≥9.5%，科创/创业/北交所按各自涨停幅度）。\n【怎么用】涨停板通常买不进、次日追高风险大；勾选后剔除这类票，避免只看到无法成交的标的。"},
    {"key": "idx_above",   "label": "大盘在50日线上",      "type": "bool",   "default": False, "cat": "常用",
     "hint": "【是什么】以上证指数等主要指数收盘价对照其 50 日均线，判断中期大盘趋势。\n【怎么用】指数站上 50 日线视为中期环境偏多；勾选后只在大盘趋势向上时选股，不满足说明环境偏弱。本地日K现算。"},
    # ---- 价格 ----
    {"key": "close",       "label": "收盘价(元)",          "type": "range",  "lo": 3.0,  "hi": 50.0,  "cat": "价格", "field": "close", "scale_lo": 0.0, "scale_hi": 500.0, "digits": 2,
     "hint": "【是什么】当日最后一笔成交价（元）。\n【怎么用】只用来圈定价格档位（低价/中价/高价），和估值贵贱、公司好坏无关。\n【参考】保守默认 3~50 元，中低价为主、规避高价股波动。"},
    {"key": "pct_chg",     "label": "当日涨跌幅(%)",       "type": "range",  "lo": 1.0,  "hi": 7.0,   "cat": "价格", "field": "pct_chg", "scale_lo": -20, "scale_hi": 20, "digits": 1,
     "hint": "【是什么】当日相对昨收的涨跌幅百分比，正为涨、负为跌。\n【怎么看】区间内保留当日表现适中的票，可避开跌票，也能控制不追过高。\n【参考】常取 1%~7%，兼顾强势与不追高；轨道 -20%~20% 覆盖双创涨跌停。"},
    {"key": "amplitude",   "label": "当日振幅(%)",          "type": "range",  "lo": 3.0,  "hi": 12.0,  "cat": "价格", "field": "amplitude", "scale_lo": 0, "scale_hi": 30, "digits": 1,
     "hint": "【是什么】(当日最高−最低)/昨收×100，反映当天股价震荡幅度。\n【怎么看】振幅大=多空分歧剧烈、波动大；小=走势平稳。\n【参考】3%~12%，兼顾适度活跃与不过度震荡；轨道 0~30%。"},
    {"key": "ret20",        "label": "20日涨幅(%)",          "type": "range",  "lo": 0.0,  "hi": 25.0,  "cat": "价格", "field": "ret20", "scale_lo": -60, "scale_hi": 100, "digits": 1,
     "hint": "【是什么】近 20 个交易日的累计涨幅。\n【怎么看】衡量中期一段走势，区间内保留有一定涨幅但未过热的票。\n【参考】0%~25%。"},
    {"key": "ret20_cap",    "label": "20日涨幅上限(防追高)", "type": "max",    "lo": 30.0, "hi": None,  "cat": "价格", "field": "ret20", "scale_lo": 0, "scale_hi": 100, "digits": 1,
     "hint": "【是什么】近 20 日涨幅的上限，超过即剔除。\n【怎么用】防追高，避开短期已大涨、回调风险大的票。\n【参考】保守默认 ≤30%，短期涨幅超 30% 偏过热；轨道 0~100%。"},
    {"key": "bias20_cap",   "label": "偏离20日线(%)上限",    "type": "max",    "lo": 8.0,  "hi": None,  "cat": "价格", "field": "bias20", "scale_lo": 0, "scale_hi": 50, "digits": 1,
     "hint": "【是什么】现价偏离 20 日均线的百分比。\n【怎么看】偏离过大属短线超买，回踩概率高；超过上限即剔除。\n【参考】偏离 8% 以内相对温和；轨道 0~50%。"},
    {"key": "ma50",   "label": "50日均价(元)",   "type": "range", "lo": 3.0,  "hi": 200.0, "default": False, "cat": "价格", "field": "ma50",  "scale_lo": 0, "scale_hi": 500, "hint": "【是什么】过去 50 个交易日收盘价的均值（季线）。\n【怎么看】股价站上 MA50 视为中期偏强；本条件按价位区间筛，不是强弱判断本身。\n【参考】价位 3~200 元，强势股多站上 MA50。"},
    {"key": "ma150",  "label": "150日均价(元)",  "type": "range", "lo": 3.0,  "hi": 200.0, "default": False, "cat": "价格", "field": "ma150", "scale_lo": 0, "scale_hi": 500, "hint": "【是什么】过去 150 个交易日均价（半年线）。\n【怎么看】中期趋势分界，站上为中期走强。\n【参考】价位 3~200 元。"},
    {"key": "ma200",  "label": "200日均价(元)",  "type": "range", "lo": 3.0,  "hi": 200.0, "default": False, "cat": "价格", "field": "ma200", "scale_lo": 0, "scale_hi": 500, "hint": "【是什么】过去 200 个交易日均价（年线）。\n【怎么看】长期强弱分界，站上年线属长期强势。\n【参考】价位 3~200 元。"},
    {"key": "ret65",  "label": "13周涨幅(%)",    "type": "range", "lo": -10.0, "hi": 40.0, "default": False, "cat": "价格", "field": "ret65",  "scale_lo": -60, "scale_hi": 100, "hint": "【是什么】约 65 个交易日（13 周）累计涨幅。\n【怎么看】中期涨幅位置。\n【参考】-10%~40%，追高可压上限。"},
    {"key": "ret130", "label": "26周涨幅(%)",    "type": "range", "lo": -15.0, "hi": 60.0, "default": False, "cat": "价格", "field": "ret130", "scale_lo": -80, "scale_hi": 150, "hint": "【是什么】约 130 个交易日（26 周）累计涨幅。\n【怎么看】中长期涨幅位置。\n【参考】-15%~60%。"},
    # ---- 量能技术 ----
    {"key": "amount_yi",    "label": "成交额(亿元)",          "type": "min",    "lo": 2.0,  "hi": None,  "cat": "量能技术", "field": "amount_yi", "scale_lo": 0, "scale_hi": 500, "digits": 1,
     "hint": "【是什么】当日成交金额（亿元）。\n【怎么看】反映流动性与活跃度，低于下限剔除，保证便于进出、避开冷门无量票。\n【参考】≥2 亿属较活跃；轨道 0~500 亿。"},
    {"key": "turnover",     "label": "换手率(%)",            "type": "range",  "lo": 2.0,  "hi": 15.0,  "cat": "量能技术", "field": "turnover", "scale_lo": 0, "scale_hi": 100, "digits": 1,
     "hint": "【是什么】当日成交量/流通股本×100，即股票转手买卖的频率。\n【怎么看】过低无人气，过高换手剧烈、投机重。\n【参考】2%~15%；轨道 0~100%。"},
    {"key": "upvol",       "label": "连续放量天数",         "type": "min",    "lo": 1,    "hi": None,  "cat": "量能技术", "scale_lo": 0, "scale_hi": 20, "digits": 0,
     "hint": "【是什么】近几日成交量持续放大的天数。\n【怎么看】达到下限表示量能连续走强，而非单日脉冲。\n【参考】≥1 天起；轨道 0~20 天。"},
    {"key": "above_ma20",  "label": "站上20日均线",         "type": "bool",   "cat": "量能技术",
     "hint": "【是什么】现价位于 20 日均线之上。\n【怎么看】作为中期趋势走多的过滤条件。"},
    {"key": "ma20_up",     "label": "20日均线向上",         "type": "bool",   "cat": "量能技术",
     "hint": "【是什么】20 日均线数值较前几日上行。\n【怎么看】与站上 20 日线配合，判断均线是否多头向上。"},
    {"key": "smooth",      "label": "趋势顺滑度(涨幅/波动)", "type": "min",    "lo": 0.8,  "hi": None,  "cat": "量能技术", "scale_lo": 0, "scale_hi": 3, "digits": 1,
     "hint": "【是什么】按一段涨幅与波动幅度算出的走势顺滑程度（|20日涨幅|/20日波动率，3 封顶）。\n【怎么看】越高走势越平稳，越低说明上下颠簸剧烈；下限剔除颠簸剧烈的票。"},
    {"key": "dd20",        "label": "20日最大回撤(%)",      "type": "max",    "lo": -8.0, "hi": None,  "cat": "量能技术", "scale_lo": -30, "scale_hi": 0, "digits": 0, "hint": "【是什么】近 20 日从阶段高点最大回落幅度（负值）。\n【怎么看】回撤越浅越接近 0 越好。勾选后按本行阈值筛；右侧「兜底≤」是全局硬上限，不勾本条也生效。\n【参考】回撤 -12% 以内较稳。"},
    {"key": "kj_pullback", "label": "回踩缩量不破20日线",   "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】日K回踩 20 日线时成交量萎缩、且未跌破 20 日线。\n【怎么看】回踩不破+缩量，属回踩买点信号。本地日K现算，缺K线数据时放过。"},
    {"key": "kj_cmf",      "label": "CMF20>0(资金转正)",    "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】20 日 Chaikin 资金流量（CMF20）。\n【怎么看】为正代表近期资金净流入；本地日K算，缺数据时放过。"},
    {"key": "kj_break",    "label": "突破20日新高且放量",    "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】现价突破近 20 日新高且当日放量。\n【怎么看】突破买点信号。本地日K现算，缺K线时放过。"},
    {"key": "kj_fund5",    "label": "5日主力净流入>0",       "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】近 5 日主力资金净额。\n【怎么看】为正表示近期主力资金净流入；资金面辅助条件，读本地资金库，缺库时放过。"},
    {"key": "volume",    "label": "当日成交量(万股)",     "type": "range", "lo": 100.0, "hi": 30000.0, "default": False, "cat": "量能技术", "field": "volume",   "div": 10000, "scale_lo": 0, "scale_hi": 30000, "digits": 0, "hint": "【是什么】当日成交股数折成万股。\n【怎么看】绝对成交活跃度，配合 20 日均量看当日是放量还是缩量。\n【参考】区间按自身策略设；活跃股通常 >500 万股。"},
    {"key": "vol_ma5",   "label": "5日均量(万股)",       "type": "range", "lo": 0.0, "hi": 30000.0, "default": False, "cat": "量能技术", "field": "vol_ma5",  "div": 10000, "scale_lo": 0, "scale_hi": 30000, "digits": 0, "hint": "【是什么】近 5 日平均成交量（万股）。\n【怎么看】短期均量水平。"},
    {"key": "vol_ma10",  "label": "10日均量(万股)",      "type": "range", "lo": 0.0, "hi": 30000.0, "default": False, "cat": "量能技术", "field": "vol_ma10", "div": 10000, "scale_lo": 0, "scale_hi": 30000, "digits": 0, "hint": "【是什么】近 10 日平均成交量（万股）。\n【怎么看】中期均量水平。"},
    {"key": "vol_ma20",  "label": "20日均量(万股)",       "type": "range", "lo": 100.0, "hi": 30000.0, "default": False, "cat": "量能技术", "field": "vol_ma20",  "div": 10000, "scale_lo": 0, "scale_hi": 30000, "digits": 0, "hint": "【是什么】近 20 日平均成交量（万股），即常态成交水平。\n【怎么看】用当日量对照 20 日均量，判断当日放量/缩量；区间按策略设。"},
    {"key": "rsi14",     "label": "RSI(14)强弱",          "type": "range", "lo": 30.0, "hi": 70.0, "default": False, "cat": "量能技术", "field": "rsi14", "scale_lo": 0, "scale_hi": 100, "digits": 0, "hint": "【是什么】RSI(14) 相对强弱指标，取值 0~100，按近 14 个交易日上涨与下跌幅度的平均比值衡量行情强弱。\n【怎么看】>70 偏超买（短期涨多、回调风险上升），<30 偏超卖（跌多、可能反弹），30~70 为中性区间。属摆动指标，要配合趋势与量能一起看，不能单独当买卖依据。\n【参考】保守取 30~70 过滤超买过热；做超卖反弹思路可放宽下限。本地日线现算，K 线不足 14 根留空放过。"},
    {"key": "macd_bull",  "label": "MACD 多头(DIF>DEA)",   "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】MACD(12,26,9) 中 DIF（快慢线差值）位于 DEA（信号线）之上，属中期多头排列。\n【怎么看】DIF>DEA 表示中期动量偏多；死叉在下为偏空。MACD 是趋势滞后指标，需结合量价与位置看，不单凭它入场。\n【参考】勾选后只留 DIF 在 DEA 上方的票；本地日线现算，数据不足留空放过。"},
    {"key": "kdj_bull",   "label": "KDJ 多头(K>D)",         "type": "bool",   "default": False, "cat": "量能技术",
     "hint": "【是什么】KDJ(9,3,3) 中 K 线位于 D 线之上，属短期多头；J 值为 3K−2D，反应更灵敏。\n【怎么看】K>D 短期偏强；高位 K、D 双双回落或 J 过高（>90）提示短线过热。KDJ 抖动快，震荡市易反复金叉死叉，需配合趋势。\n【参考】勾选后只留 K>D 的票；本地日线现算，数据不足留空放过。"},
    {"key": "boll_pos",  "label": "布林位置(0~100)",       "type": "range", "lo": 0.0, "hi": 100.0, "default": False, "cat": "量能技术", "field": "boll_pos", "scale_lo": 0, "scale_hi": 100, "digits": 0, "hint": "【是什么】股价在布林通道（20 日 ±2 倍标准差）中的相对位置，0＝贴下轨、100＝贴上轨。\n【怎么看】位置低（靠近下轨）偏弱势或超跌，位置高（靠近上轨）偏强势或超买；通道收窄（带宽小）常对应变盘前的蓄势。\n【参考】回踩思路可取偏低区间，突破思路可取中高位；本地日线现算，不足 20 日留空放过。"},
    {"key": "vol20_ann",  "label": "20日年化波动率上限%",    "type": "max",    "lo": 40.0, "hi": None, "default": False, "cat": "量能技术", "field": "vol20_ann", "scale_lo": 0, "scale_hi": 120, "digits": 1, "hint": "【是什么】近 20 日日收益标准差折算成年化波动率，衡量股价波动剧烈程度。\n【怎么看】数值越高波动越大、持仓体验越颠；低波动走势更平稳。年化口径＝日波动×√252。\n【参考】稳健思路设上限（如 ≤40%）剔除高波动票；本地日线现算，数据不足留空放过。"},
    {"key": "gap_pct",    "label": "跳空缺口(%)",          "type": "range", "lo": -10.0, "hi": 10.0, "default": False, "cat": "量能技术", "field": "gap_pct", "scale_lo": -10, "scale_hi": 10, "digits": 2, "hint": "【是什么】当日开盘价相对前收盘的跳空幅度＝(开盘/前收−1)×100，正值向上跳空、负值向下跳空。\n【怎么看】向上跳空常代表情绪转强或消息刺激，向下跳空偏弱；缺口后续可能回补。单日事件信号，需结合量能与位置判断。\n【参考】区间按策略设；只想留向上跳空可把下限设 0；本地日线现算，数据不足留空放过。"},
    # ---- 资金情绪（sentiment 批量库；事件型缺值放过，不置灰）----
    {"key": "rzye_yi",   "label": "融资余额(亿)",          "type": "range", "lo": 0.0,  "hi": 500.0, "default": False, "cat": "资金情绪", "field": "rzye_yi", "scale_lo": 0, "scale_hi": 500, "digits": 2, "hint": "【是什么】最新一个交易日的融资余额（元→亿），即散户/杠杆资金借钱买入尚未偿还的规模。\n【怎么看】融资余额高代表杠杆情绪浓、波动放大；过低则参与度弱。属情绪参考，需结合股价位置，不单独判定好坏。\n【参考】按策略设区间；两融库缺该票数据时放过，不误剔。"},
    {"key": "lhb_times", "label": "近20日上榜次数",        "type": "min",    "lo": 1.0,  "hi": None,  "default": False, "cat": "资金情绪", "field": "lhb_times", "scale_lo": 0, "scale_hi": 20, "digits": 0, "hint": "【是什么】近 20 个自然日上龙虎榜的次数，反映游资/席位资金博弈的活跃度。\n【怎么看】多次上榜说明短线资金关注、波动剧烈；从未上榜不代表走坏，只是无事件记录。\n【参考】做事件驱动可设下限（≥1 或 ≥2）；无上榜记录的票缺值放过。"},
    {"key": "lhb_net_buy_yi", "label": "龙虎榜净买额(亿)", "type": "min",  "lo": 0.0,  "hi": None,  "default": False, "cat": "资金情绪", "field": "lhb_net_buy_yi", "scale_lo": -10, "scale_hi": 10, "digits": 2, "hint": "【是什么】近 20 日龙虎榜累计净买入额（买入−卖出，元→亿），正值为资金净流入、负值为净流出。\n【怎么看】持续净买入偏强，大额净流出偏弱；榜单为短线席位行为，波动大，需结合趋势。\n【参考】可设下限只留上榜净买入为正的票；无上榜记录缺值放过。"},
    {"key": "release_mv_yi", "label": "未来解禁市值(亿)",  "type": "max",   "lo": 0.0,  "hi": 100.0, "default": False, "cat": "资金情绪", "field": "release_mv_yi", "scale_lo": 0, "scale_hi": 500, "digits": 2, "hint": "【是什么】未来 90 天内最近一批限售股解禁的实际市值（亿），代表潜在抛压。\n【怎么看】解禁市值大、占流通比高，解禁前后抛压与股价压力通常更大；无解禁记录为 0/空。\n【参考】稳健思路设上限剔除大额解禁；无解禁计划的票放过。"},
    {"key": "release_circ_ratio", "label": "解禁占流通比(%)", "type": "max", "lo": 0.0, "hi": 30.0, "default": False, "cat": "资金情绪", "field": "release_circ_ratio", "scale_lo": 0, "scale_hi": 100, "digits": 2, "hint": "【是什么】最近一批解禁股占解禁前流通市值的比例(%)，比例越高相对盘子的抛压越重。\n【怎么看】比解禁绝对市值更能反映对该股的冲击程度；小盘股即便绝对额不大，占比也可能很高。\n【参考】可设上限（如 ≤10%）；无解禁记录缺值放过。"},
    # ---- 估值位置（本地 K 线现算分位；静态近似，缺值放过）----
    {"key": "price_pos_250", "label": "近一年价格位置",      "type": "range", "lo": 0.0,  "hi": 100.0, "default": False, "cat": "估值位置", "field": "price_pos_250", "scale_lo": 0, "scale_hi": 100, "digits": 1, "hint": "【是什么】当前收盘价在近 250 个交易日（约一年）最低~最高区间中的位置，0＝贴一年最低、100＝贴一年最高。\n【怎么看】位置低处于年内相对低位，位置高处于年内高位；这是价格位置，不等于估值贵贱，需结合基本面。\n【参考】低位思路可选 0~40，突破思路可选 60~100；本地日线现算，K 线不足留空放过。"},
    {"key": "pe_pctile",  "label": "PE 历史分位",           "type": "range", "lo": 0.0,  "hi": 100.0, "default": False, "cat": "估值位置", "field": "pe_pctile", "scale_lo": 0, "scale_hi": 100, "digits": 1, "hint": "【是什么】当前静态 PE 在近一年按最新 EPS 回算的 PE 序列中的分位（≤当前值的占比），0＝年内最低估、100＝最高估。\n【怎么看】分位低代表相对自身历史偏便宜，分位高偏贵；因历史 EPS 缺失，以最新 EPS 不变静态回算，属近似口径，亏损/EPS≤0 留空。\n【参考】价值思路可选低分位（如 ≤30）；需同行业横向对照，单看历史分位不构成买入依据。"},
    {"key": "pb_pctile",  "label": "PB 历史分位",           "type": "range", "lo": 0.0,  "hi": 100.0, "default": False, "cat": "估值位置", "field": "pb_pctile", "scale_lo": 0, "scale_hi": 100, "digits": 1, "hint": "【是什么】当前静态 PB 在近一年按最新每股净资产回算的 PB 序列中的分位，0＝年内最低、100＝最高。\n【怎么看】PB 分位低代表股价相对净资产处于历史低位，高分位偏贵；净资产≤0 留空。静态近似口径，需结合 ROE 与行业。\n【参考】价值/破净思路可选低分位；重资产行业参考意义更强，轻资产行业 PB 天然偏高。"},
    # ---- 盈利能力（finance 批量库；缺值放过）----
    {"key": "gross_margin", "label": "毛利率(%)",          "type": "range",  "lo": 0.0,  "hi": 100.0, "default": False, "cat": "盈利能力", "field": "gross_margin", "scale_lo": -50, "scale_hi": 100, "digits": 1,
     "hint": "【是什么】(营业收入−营业成本)/营业收入×100，即每 100 元营收扣除直接成本后剩下的毛利比例，反映产品/服务本身的盈利空间与定价能力。\n【怎么看】毛利率高说明产品附加值强；过低甚至为负说明主业不赚钱。注意行业差异大（消费/软件偏高，制造/贸易偏低），不宜跨行业硬比。\n【参考】按自身策略设区间；轨道 -50%~100%；缺财报数据时放过，不误剔。"},
    {"key": "roe",           "label": "ROE(%)",             "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "盈利能力", "field": "roe", "scale_lo": 0, "scale_hi": 50, "digits": 1,
     "hint": "【是什么】净资产收益率＝净利润/净资产×100，衡量股东投入的钱一年赚回多少回报，是核心盈利效率指标。\n【怎么看】ROE 越高资本回报越好；长期维持 15% 以上属优秀，低于 0 为亏损，持续低迷说明盈利能力弱。\n【参考】下限取 0 剔亏损；看重回报可设 ≥10%~15%；轨道 0~50%。缺数据放过。"},
    {"key": "eps",           "label": "每股收益(元)",        "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "盈利能力", "field": "eps", "scale_lo": 0, "scale_hi": 20, "digits": 2,
     "hint": "【是什么】每股收益＝净利润/总股本，即每持有一股当年分到的账面盈利。\n【怎么看】EPS 为正才有每股盈利，负值=每股亏损；绝对值要结合股价、配合市盈率看。\n【参考】下限取 0 剔每股亏损票；轨道 0~20 元。缺数据放过。"},
    {"key": "bps",           "label": "每股净资产(元)",      "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "盈利能力", "field": "bps", "scale_lo": 0, "scale_hi": 50, "digits": 2,
     "hint": "【是什么】每股净资产＝净资产/总股本，即每股对应的账面股东权益。\n【怎么看】常与市净率配合；股价跌破每股净资产（PB<1）属破净。\n【参考】按账面安全边际筛；轨道 0~50 元。缺数据放过。"},
    {"key": "net_profit",    "label": "净利润(亿)",          "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "盈利能力", "field": "net_profit_yi", "scale_lo": 0, "scale_hi": 1000, "digits": 2,
     "hint": "【是什么】最新报告期归属于公司的净利润（亿元）。\n【怎么看】下限剔盈利规模过小的票；注意净利润含非经常性损益，需结合扣非净利与经营现金流一起看。\n【参考】≥0 剔亏损，规模偏好按策略；轨道 0~1000 亿。缺财报数据放过。"},
    {"key": "revenue_yi", "label": "主营收入(亿)",        "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "盈利能力", "field": "revenue_yi", "scale_lo": 0, "scale_hi": 1000, "digits": 0, "hint": "【是什么】最新报告期营业总收入（亿元），反映公司经营盘子大小。\n【怎么看】营收过小抗风险能力弱；与净利润配合看盈利质量。\n【参考】≥1 亿可剔除过小盘。缺数据放过。"},
    {"key": "net_margin", "label": "净利率(%)",            "type": "range",  "lo": 0.0,  "hi": 100.0, "default": False, "cat": "盈利能力", "field": "net_margin", "scale_lo": -100, "scale_hi": 100, "hint": "【是什么】净利率＝净利润/营业收入×100，即每 100 元营收扣除成本、费用、税后最终留下的净利润。\n【怎么看】毛利率看产品空间，净利率看最终赚钱能力；负值为亏损。行业差异大。\n【参考】0%~50%，负值亏损。缺数据放过。"},
    # ---- 成长（finance 批量库；缺值放过）----
    {"key": "revenue_yoy",   "label": "营收同比(%)",        "type": "range",  "lo": -50.0, "hi": 100.0, "default": False, "cat": "成长", "field": "revenue_yoy", "scale_lo": -100, "scale_hi": 200, "digits": 1,
     "hint": "【是什么】本期营收相对去年同期的增速百分比。\n【怎么看】正增长说明收入扩张，大幅下滑说明需求萎缩；成长股看重营收持续增长。基数变化会影响读数。\n【参考】-50%~100%，看重成长可取 >0；轨道 -100%~200%。缺数据放过。"},
    {"key": "profit_yoy",    "label": "净利同比(%)",        "type": "range",  "lo": -50.0, "hi": 100.0, "default": False, "cat": "成长", "field": "profit_yoy", "scale_lo": -100, "scale_hi": 200, "digits": 1,
     "hint": "【是什么】本期净利润相对去年同期的增速。\n【怎么看】利润增速快于营收说明盈利改善；注意基数小会导致同比波动放大。\n【参考】-50%~100%；轨道 -100%~200%。缺数据放过。"},
    # ---- 估值（spot 快照；缺值放过）----
    {"key": "pe_ttm",        "label": "市盈率(动)",          "type": "range",  "lo": 0.0,  "hi": 100.0, "default": False, "cat": "估值", "field": "pe_ttm", "scale_lo": 0, "scale_hi": 300, "digits": 1,
     "hint": "【是什么】市盈率(TTM)＝股价/近 12 个月每股收益：通俗讲，按当前盈利水平，靠公司利润多少年能收回股价，是最常用的估值高低指标。\n【怎么看】PE 低=相对便宜（但可能盈利下滑或处周期顶部），PE 高=市场给了成长预期（也可能偏贵）；亏损股 EPS 为负时 PE 无意义。务必同行业横向比，不能跨行业一刀切。\n【参考】常见 0~100；轨道 0~300；成熟行业 10~20 倍偏合理，成长股可容忍更高，过高偏贵、为负不适用。无快照时按现价/期末 EPS 估算（非严格 TTM，仅粗筛）；EPS≤0 留空放过。"},
    {"key": "pb",            "label": "市净率",              "type": "range",  "lo": 0.0,  "hi": 10.0,  "default": False, "cat": "估值", "field": "pb", "scale_lo": 0, "scale_hi": 50, "digits": 1,
     "hint": "【是什么】市净率＝股价/每股净资产，即市值相对账面净资产的倍数。\n【怎么看】PB<1 为破净（股价低于账面净资产），常见于重资产/周期行业；PB 高说明市场预期资产未来增值或盈利能力强。银行、地产等重资产股常用 PB 估值，轻资产行业 PB 天然偏高。注意低 PB 配合低 ROE 可能是价值陷阱。\n【参考】0~10；轨道 0~50。无快照时按现价/每股净资产估算；净资产≤0 留空放过。"},
    {"key": "total_mv",      "label": "总市值(亿)",          "type": "range",  "lo": 0.0,  "hi": 5000.0, "default": False, "cat": "估值", "field": "total_mv_yi", "scale_lo": 0, "scale_hi": 10000, "digits": 0,
     "hint": "【是什么】总市值＝全部股本×股价，即公司整体盘子大小（亿元）。\n【怎么看】大盘股稳健但弹性小，小盘股弹性大但风险高；按风格选大盘/中盘/小盘。\n【参考】0~5000 亿；轨道 0~10000 亿。无快照时按净利润反推总股本×现价估算，股本口径有偏差、仅粗筛；净利≤0 留空放过。"},
    {"key": "circ_mv",       "label": "流通市值(亿)",        "type": "range",  "lo": 0.0,  "hi": 5000.0, "default": False, "cat": "估值", "field": "circ_mv_yi", "scale_lo": 0, "scale_hi": 10000, "digits": 0,
     "hint": "【是什么】流通市值＝可自由交易股本×股价，即可流通盘子大小（亿元）。\n【怎么看】流通盘小易被拉动、波动大；流通盘大更稳。与总市值配合看限售占比。\n【参考】0~5000 亿；轨道 0~10000 亿。无快照时按流通股×现价估算；缺流通股数据留空放过。"},
    {"key": "float_ratio", "label": "流通比例(%)",        "type": "range",  "lo": 30.0, "hi": 100.0, "default": False, "cat": "估值", "field": "float_ratio", "scale_lo": 0, "scale_hi": 100, "hint": "【是什么】流通比例＝流通市值/总市值×100，即流通盘占全部市值的比例。\n【怎么看】比例低说明限售股占比大，未来解禁可能形成抛压；比例高筹码更自由流通。\n【参考】30%~100%。无快照时按流通股/反推总股本估算；股本反推不出留空放过。"},
    # ---- 财务结构（finance 批量库；缺值放过）----
    {"key": "ocf_ps",        "label": "每股经营现金流(元)",  "type": "min",    "lo": 0.0,  "hi": None,  "default": False, "cat": "财务结构", "field": "ocf_ps", "scale_lo": 0, "scale_hi": 20, "digits": 2,
     "hint": "【是什么】每股经营现金流＝经营活动现金流净额/总股本，即每股对应的净现金流入。\n【怎么看】净利润是账面数字，经营现金流是真金白银；每股经营现金流为负、或长期低于 EPS，说明利润含金量差（可能赊账多、存货压货）。\n【参考】下限取 0 剔现金流为负的票；轨道 0~20 元。缺数据放过。"},
]

KJ_KEYS = ("kj_pullback", "kj_cmf", "kj_break", "kj_fund5")

# v111：盈利/成长/估值/财务结构门槛条件（缺对应数据时该行放过，不判死）
FIN_KEYS = ("gross_margin", "roe", "eps", "bps", "net_profit",
            "revenue_yoy", "profit_yoy", "pe_ttm", "pb",
            "total_mv", "circ_mv", "ocf_ps",
            # v113 新增：主营收入/净利率/流通比例 + 长周期均线/周涨幅/均量
            "revenue_yi", "net_margin", "float_ratio",
            "ma50", "ma150", "ma200", "ret65", "ret130",
            "volume", "vol_ma5", "vol_ma10", "vol_ma20")

# v116：条件区字体 + 数据源分组（整组缺数据时置灰停用）
COND_FONT = ("Microsoft YaHei", 11)
COND_FONT_BOLD = ("Microsoft YaHei", 11, "bold")
COND_SOURCE_GROUP = {"盈利能力": "finance", "成长": "finance", "财务结构": "finance",
                     "估值": "spot"}
COND_SOURCE_NAME = {"finance": "财报库", "spot": "估值快照/本地估算"}
# v182：条件源 → data_hub 状态元数据 kind（用于在缺源提示里带出取不到的原因）
COND_SOURCE_META_KIND = {"finance": "finance", "spot": "spot"}
_COND_MIN_KNOWN = 0.05   # 组内任一字段覆盖率 ≥5% 才判该源可用，否则整组停用

# 老硬编码段已单独判定的数值条件（通用段不再重复处理）
OLD_NUM_KEYS = ("close", "amount_yi", "turnover", "pct_chg", "amplitude",
                "ret20", "smooth", "dd20", "upvol",
                "ret20_cap", "bias20_cap")

RESULT_COLS = [
    ("score", "评分", 54), ("code", "代码", 78), ("name", "名称", 70),
    ("close", "收盘", 58), ("pct_chg", "涨跌幅%", 68),
    ("amount_yi", "成交额(亿)", 76), ("turnover", "换手率%", 66),
    ("amplitude", "振幅%", 56), ("ret20", "20日涨幅%", 72),
    ("vol_ratio", "量比", 54), ("smooth", "顺滑度", 60), ("dd20", "回撤%", 56),
    ("cmf20", "CMF20", 64), ("kj_pullback", "回踩缩量", 70),
    ("fund5", "5日资金(亿)", 82),
]

# v184：打分权重预设档位（仅影响排序、不剔除；event 组当前无批量因子，默认 0）
# v186：五组手工打分权重预设已整体移除（门槛条件与模型分 lgb_score 保留）

# v87：选股页主表改用同花顺行情列；模型分/质量因子收进右键「查看因子」
# v91：按同花顺口径补第一批本地可算列（开盘/昨收/最高/最低/振幅/金额）；估值·盘口·内外盘·市值列缺数据源，暂不占位
PICK_COLS = [
    ("seq", "#", 44), ("code", "代码", 76), ("name", "名称", 78),
    ("pct_chg", "涨幅%", 70), ("close", "现价", 60),
    ("open", "开盘", 56), ("prev_close", "昨收", 56),
    ("high", "最高", 56), ("low", "最低", 56),
    ("chg", "涨跌额", 60), ("volume", "总手", 74),
    ("amount_yi", "金额(亿)", 74), ("turnover", "换手%", 62),
    ("amplitude", "振幅%", 54), ("vol_ratio", "量比", 56),
    ("rsi14", "RSI14", 60),
    ("macd_hist", "MACD柱", 64), ("kdj_j", "KDJ-J", 58),
    ("boll_pos", "布林位", 58), ("vol20_ann", "波动%", 58), ("gap_pct", "缺口%", 56),
    ("rzye_yi", "融资亿", 60), ("lhb_net_buy_yi", "龙虎榜净亿", 70), ("release_mv_yi", "解禁亿", 60),
    ("price_pos_250", "年价位", 58), ("pe_pctile", "PE分位", 60), ("pb_pctile", "PB分位", 60),
    ("roe", "ROE%", 58), ("gross_margin", "毛利率%", 64),
    ("net_profit_yi", "净利(亿)", 68), ("revenue_yoy", "营收同比%", 70),
    ("profit_yoy", "净利同比%", 70), ("pe_ttm", "市盈率", 58),
    ("pb", "市净率", 52), ("total_mv_yi", "总市值(亿)", 74),
    ("industry", "所属行业", 120),
]

# v134：自选表在行情列右侧追加两个冻结状态列（不随横向滚动消失）
WATCH_COLS = PICK_COLS + [
    ("ai_done", "AI", 48),
    ("risk_done", "排查", 48),
]
WATCH_FROZEN = {"ai_done", "risk_done"}
# v140：自选表左侧固定 代码/名称/涨幅%，横滚时贴左常驻
WATCH_LEFT = {"code", "name", "pct_chg"}


class PickTable(ttk.Frame):
    """v89 选股行情表：Canvas 自绘，逐格上色（代码黄 / 名称白 / 涨跌红绿 / 总手·量比青蓝 /
    行业白 / 纯黑底），表头固定 + 虚拟滚动；表头点击排序回调、左键选中跳转、右键菜单回调。
    ttk.Treeview 只能整行一个字色，做不到参考图的逐格分色，故用 Canvas 自绘。"""

    ROW_H = 26
    HEAD_H = 30
    BG = "#000000"
    BG_ALT = "#0b0d10"
    HEAD_BG = "#161a1f"
    HEAD_FG = "#d9d9d9"
    SEL_BG = "#2b3a67"
    UP = "#ff4d4f"
    DOWN = "#00d084"
    FLAT = "#c8cdd2"
    CODE_FG = "#f5c542"
    NAME_FG = "#ffffff"
    NUM_FG = "#e8eaed"
    CYAN_FG = "#39c5c8"
    SEQ_FG = "#8a929c"
    # 左对齐的文本列；其余数值列右对齐
    LEFT_COLS = {"code", "name", "industry"}
    CYAN_COLS = {"volume", "vol_ratio", "amount_yi"}

    def __init__(self, master, cols, on_head=None, on_click=None, on_right=None,
                 multi_select=False, on_double=None, frozen_cols=None, left_cols=None):
        super().__init__(master, style="Pick.TFrame")
        self.cols = list(cols)
        self.on_head = on_head
        self.on_click = on_click
        self.on_right = on_right
        self.on_double = on_double
        self.multi_select = multi_select
        self.right_keys = set(frozen_cols or [])
        self.left_keys = set(left_cols or [])
        self.frozen_keys = self.left_keys | self.right_keys
        self.rows = []
        self.texts = []
        self.codes = []
        self.empty_text = ""
        self.sort_col = None
        self.sort_rev = True
        self.sel_index = -1
        self.sel_set = set()
        self.anchor = -1
        self._drag = None
        self.y_offset = 0
        self.x_offset = 0
        self._build_canvas()

    def _build_canvas(self):
        self.canvas = tk.Canvas(self, bg=self.BG, highlightthickness=0, bd=0)
        self.vs = ttk.Scrollbar(self, orient="vertical", command=self._on_scrollbar)
        self.hs = ttk.Scrollbar(self, orient="horizontal", command=self._on_hscrollbar)
        # v167：本表为 Canvas 自绘虚拟滚动，画布自身从不做系统滚动（内容全画在可视坐标内），
        # 不再把画布 y/xscrollcommand 接到滚动条——否则画布视图恒为 (0,1)，每次布局/重绘把
        # 滑块回写覆盖回顶部，手动算的滑块位置被冲掉、拖动不跟手。滑块位置只由 _redraw 末尾
        # 手动 vs.set/hs.set 驱动；滚动条 command 回调（拖动/翻页）仍保留。
        # v93：先固定右侧纵条、底部横条，最后画布占中间；否则先 expand 的画布会把滚动条挤到边角
        self.vs.pack(side="right", fill="y")
        self.hs.pack(side="bottom", fill="x")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._left)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._dbl)
        self.canvas.bind("<Button-3>", self._right)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Configure>", lambda e: self._redraw())

    # ---- 几何 ----
    def _col_widths(self):
        return [w for _, _, w in self.cols]

    def _col_x(self, i):
        return sum(self._col_widths()[:i])

    def _col_at(self, x):
        win_w = self.canvas.winfo_width() or self._total_w()
        lw, rw = self._left_w(), self._frozen_w()
        if x < lw:  # 左冻结段：不随横滚平移
            for i, _k, _t, w in self._left_cols():
                if x < w:
                    return i
                x -= w
            return -1
        if x >= win_w - rw:  # 右冻结段
            rx = x - (win_w - rw)
            for i, _k, _t, w in self._frozen_cols():
                if rx < w:
                    return i
                rx -= w
            return -1
        # 普通段：画布坐标还原为普通区相对坐标（不含左冻结前缀）
        raw = x - lw + self.x_offset
        nx = 0
        for i, w in enumerate(self._col_widths()):
            key = self.cols[i][0]
            if key in self.left_keys or key in self.right_keys:
                continue
            if raw < nx + w:
                return i
            nx += w
        return -1

    def _total_h(self):
        return self.HEAD_H + len(self.rows) * self.ROW_H

    def _total_w(self):
        return sum(self._col_widths())

    def _left_w(self):
        return sum(w for k, _, w in self.cols if k in self.left_keys)

    def _frozen_w(self):
        return sum(w for k, _, w in self.cols if k in self.right_keys)

    def _normal_w(self):
        return self._total_w() - self._left_w() - self._frozen_w()

    def selected_indices(self):
        if self.multi_select:
            idx = sorted(self.sel_set)
            if idx:
                return idx
            return [self.sel_index] if self.sel_index >= 0 else []
        return [self.sel_index] if self.sel_index >= 0 else []

    def selected_codes(self):
        return [self.codes[i] for i in self.selected_indices()
                if 0 <= i < len(self.codes)]

    # ---- 对外数据接口 ----
    def render(self, rows, fmt):
        prev_sel = {self.codes[i] for i in self.sel_set} if self.multi_select else set()
        self.rows = list(rows or [])
        self.texts = [[fmt(r, k, i) for k, _, _ in self.cols]
                      for i, r in enumerate(self.rows)]
        self.codes = [str(r.get("code") or r.get("sym") or "") for r in self.rows]
        if self.sel_index >= len(self.rows):
            self.sel_index = -1
        if self.multi_select:
            self.sel_set = {i for i, c in enumerate(self.codes) if c in prev_sel}
            if self.sel_index not in self.sel_set:
                self.sel_index = next(iter(self.sel_set), -1)
        self._clamp_offset()
        self._redraw()

    def set_sort(self, col, rev):
        self.sort_col, self.sort_rev = col, rev
        self._redraw()

    def row_code(self, idx):
        return self.codes[idx] if 0 <= idx < len(self.codes) else ""

    def row_name(self, idx):
        if 0 <= idx < len(self.rows):
            return str((self.rows[idx] or {}).get("name") or "")
        return ""

    def clear(self):
        self.render([], lambda *a: "")

    def set_empty_text(self, text):
        """v232：空表占位文案（未输入条件 / 无命中）；空串则不画。"""
        self.empty_text = text or ""
        self._redraw()

    # ---- 旧快照链路留档兼容（界面已不可达，仅防 AttributeError）----
    def delete(self, *a):
        self.clear()

    def get_children(self):
        return []

    def insert(self, *a, **k):
        pass

    # ---- 滚动 ----
    def _clamp_offset(self):
        vis_h = self.canvas.winfo_height() or self.ROW_H * 10
        maxoff = max(0, self._total_h() - vis_h)
        self.y_offset = int(max(0, min(self.y_offset, maxoff)))
        cw = self.canvas.winfo_width()
        if cw:
            vis_w = max(0, cw - self._left_w() - self._frozen_w())
        else:
            vis_w = self._normal_w()
        maxx = max(0, self._normal_w() - vis_w)
        self.x_offset = int(max(0, min(self.x_offset, maxx)))

    def _on_scrollbar(self, *args):
        if args and args[0] == "moveto":
            frac = float(args[1])
            # v94：moveto 的 frac 与 set 同口径（按总内容归一化），乘总高；再由 clamp 夹到可滚范围
            self.y_offset = int(frac * self._total_h())
        else:
            amt = int(float(args[1])) if len(args) > 1 else 1
            unit = args[2] if len(args) > 2 else "units"
            vis_h = self.canvas.winfo_height() or self.ROW_H * 10
            step = self.ROW_H if unit == "units" else max(1, vis_h - self.HEAD_H)
            self.y_offset += amt * step
        self._clamp_offset()
        self._redraw()

    def _on_hscrollbar(self, *args):
        if args and args[0] == "moveto":
            frac = float(args[1])
            # v94：与 hs.set 同口径（按总内容宽归一化），乘总宽；clamp 再夹到可滚范围，否则拖 grip 到最右到不了头
            self.x_offset = int(frac * self._normal_w())
        else:
            amt = int(float(args[1])) if len(args) > 1 else 1
            unit = args[2] if len(args) > 2 else "units"
            vis_w = max(0, (self.canvas.winfo_width() or self._total_w()) - self._left_w() - self._frozen_w())
            step = 60 if unit == "units" else max(1, vis_w)
            self.x_offset += amt * step
        self._clamp_offset()
        self._redraw()

    def _wheel(self, e):
        if e.state & 1:  # 按住 Shift → 横向滚动
            self.x_offset -= int(e.delta / 120) * 60
        else:
            self.y_offset -= int(e.delta / 120) * self.ROW_H
        self._clamp_offset()
        self._redraw()

    # ---- 配色 ----
    def _cell_fg(self, key, raw, text):
        if key in self.right_keys:
            return self.DOWN if "✓" in str(text) else self.UP
        if key == "seq":
            return self.SEQ_FG
        if key == "code":
            return self.CODE_FG
        if key in self.CYAN_COLS:
            return self.CYAN_FG
        if key in ("pct_chg", "chg"):
            try:
                v = float(raw.get(key))
                if v > 0:
                    return self.UP
                if v < 0:
                    return self.DOWN
            except Exception:
                pass
            return self.FLAT
        return self.NUM_FG if key != "industry" else "#d9d9d9"

    # ---- 绘制 ----
    def _normal_cols(self):
        return [(i, k, t, w) for i, (k, t, w) in enumerate(self.cols)
                if k not in self.frozen_keys]

    def _normal_layout(self):
        """普通段列在普通区（从 0 起）的相对 x：{列序号: 相对起点}。
        v145：双冻结下普通列不能用全列前缀和 _col_x（含左冻结宽），
        否则普通列整体右移一个左冻结宽、右侧列被推出可视区被右冻结盖住。"""
        out, nx = {}, 0
        for i, _k, _t, w in self._normal_cols():
            out[i] = nx
            nx += w
        return out

    def _left_cols(self):
        return [(i, k, t, w) for i, (k, t, w) in enumerate(self.cols)
                if k in self.left_keys]

    def _frozen_cols(self):
        return [(i, k, t, w) for i, (k, t, w) in enumerate(self.cols)
                if k in self.right_keys]

    def _col_index(self, key):
        for i, (k, _, _w) in enumerate(self.cols):
            if k == key:
                return i
        return -1

    def _redraw(self):
        cv = self.canvas
        # v166：每次重绘前先按当前画布真实宽高校正纵/横偏移；行数变少或面板尺寸变化后
        # 残留的越界偏移在此自愈，普通行列不再被裁出可视区黑屏，滚动条滑块仍在也能滚回。
        self._clamp_offset()
        cv.delete("all")
        vis = cv.winfo_height() or self.ROW_H * 10
        win_w = cv.winfo_width() or self._total_w()
        lw = self._left_w()
        rw = self._frozen_w()
        normal_vis = win_w - lw - rw          # 普通段可视宽度（横向滚动条比例用）
        normal_right = win_w - rw               # 普通段可视右缘坐标（列判定 / 底色右界用）
        nlay = self._normal_layout()
        # 表头底色三段：左冻结 / 普通（随横滚）/ 右冻结
        if lw > 0:
            cv.create_rectangle(0, 0, lw, self.HEAD_H, fill=self.HEAD_BG, outline="")
        cv.create_rectangle(lw, 0, normal_right, self.HEAD_H, fill=self.HEAD_BG, outline="")
        if rw > 0:
            cv.create_rectangle(win_w - rw, 0, win_w, self.HEAD_H,
                                 fill=self.HEAD_BG, outline="")
        # 左冻结表头（贴左常驻）
        lx = 0
        for _i, key, title, w in self._left_cols():
            self._draw_text(cv, lx, w, self.HEAD_H / 2, title, self.HEAD_FG, "center")
            lx += w
        # 普通表头（随横滚平移）
        for i, key, title, w in self._normal_cols():
            arrow = ""
            if key == self.sort_col:
                arrow = " ▼" if self.sort_rev else " ▲"
            x0 = lw + nlay[i] - self.x_offset
            if x0 + w < lw or x0 >= normal_right:
                continue
            self._draw_text(cv, x0, w,
                             self.HEAD_H / 2, title + arrow, self.HEAD_FG, "center")
        # 右冻结表头（重画底色垫底，盖住越界透出的普通表头字）
        if rw > 0:
            cv.create_rectangle(win_w - rw, 0, win_w, self.HEAD_H,
                                 fill=self.HEAD_BG, outline="")
        fx = win_w - rw
        for _i, key, title, w in self._frozen_cols():
            self._draw_text(cv, fx, w, self.HEAD_H / 2, title, self.HEAD_FG, "center")
            fx += w
        # v232：空表占位（未输入条件 / 无命中），数据区居中提示
        if not self.rows and self.empty_text:
            cv.create_text(win_w / 2, self.HEAD_H + vis / 2, text=self.empty_text,
                           fill="#9aa4af", font=("Microsoft YaHei", 11),
                           anchor="center", justify="center")
        # 数据行（虚拟滚动，只画可视区；表头常驻不随滚动，数据行一律夹在表头之下）
        vis_bottom = self.HEAD_H + vis
        start = max(0, int(-(-self.y_offset // self.ROW_H)))  # ceil(y_offset/ROW_H)
        end = min(len(self.rows), int((vis + self.y_offset) // self.ROW_H))
        for idx in range(start, end):
            y = self.HEAD_H + idx * self.ROW_H - self.y_offset
            y_top = max(y, self.HEAD_H)
            y_bot = min(y + self.ROW_H, vis_bottom)
            if y_bot <= y_top:
                continue
            raw = self.rows[idx]
            is_sel = idx in self.sel_set or idx == self.sel_index
            bg = self.SEL_BG if is_sel else (self.BG_ALT if idx % 2 else self.BG)
            if lw > 0:
                cv.create_rectangle(0, y_top, lw, y_bot, fill=bg, outline="")
            cv.create_rectangle(lw, y_top, normal_right, y_bot, fill=bg, outline="")
            if rw > 0:
                cv.create_rectangle(win_w - rw, y_top, win_w, y_bot,
                                    fill=bg, outline="")
            baseline = max(y + self.ROW_H / 2, self.HEAD_H + self.ROW_H / 2)
            # 左冻结数据（贴左常驻）
            lx = 0
            for _i, key, _t, w in self._left_cols():
                fg = self._cell_fg(key, raw, self.texts[idx][_i])
                if is_sel:
                    fg = "#ffffff"
                self._draw_text(cv, lx, w, baseline, self.texts[idx][_i], fg,
                                 "left" if key in self.LEFT_COLS else "right")
                lx += w
            # 普通数据（随横滚平移）
            for i, key, _t, w in self._normal_cols():
                x0 = lw + nlay[i] - self.x_offset
                if x0 + w < lw or x0 >= normal_right:
                    continue
                fg = self._cell_fg(key, raw, self.texts[idx][i])
                if is_sel:
                    fg = "#ffffff"
                self._draw_text(cv, x0, w, baseline, self.texts[idx][i], fg,
                                 "left" if key in self.LEFT_COLS else "right")
            # 右冻结数据（贴右常驻）
            fx = win_w - rw
            for _i, key, _t, w in self._frozen_cols():
                fg = self._cell_fg(key, raw, self.texts[idx][_i])
                if is_sel:
                    fg = "#ffffff"
                self._draw_text(cv, fx, w, baseline, self.texts[idx][_i], fg, "center")
                fx += w
        # 滚动条比例（纵向）
        total = self._total_h()
        if total <= vis:
            self.vs.set(0, 1)
        else:
            self.vs.set(self.y_offset / total, (self.y_offset + vis) / total)
        # 滚动条比例（横向，只按普通列宽度）
        total_n = self._normal_w()
        if total_n <= normal_vis:
            self.hs.set(0, 1)
        else:
            self.hs.set(self.x_offset / total_n, (self.x_offset + normal_vis) / total_n)

    def _draw_text(self, cv, x0, w, baseline, text, fg, anchor):
        if anchor == "left":
            x, anc = x0 + 8, "w"
        elif anchor == "center":
            x, anc = x0 + w / 2, "center"
        else:
            x, anc = x0 + w - 8, "e"
        cv.create_text(x, baseline, anchor=anc, text=str(text), fill=fg,
                       font=("Microsoft YaHei", 10))

    def _text(self, cv, i, baseline, text, fg, anchor):
        lay = self._normal_layout()
        x0 = self._left_w() + lay.get(i, 0) - self.x_offset
        self._draw_text(cv, x0, self._col_widths()[i], baseline, text, fg, anchor)

    # ---- 命中 ----
    def _row_index_at(self, y):
        if y < self.HEAD_H:
            return -1
        idx = int((y - self.HEAD_H + self.y_offset) // self.ROW_H)
        return idx if 0 <= idx < len(self.rows) else -1

    def _left(self, e):
        if e.y < self.HEAD_H:
            ci = self._col_at(e.x)
            if ci >= 0 and self.on_head:
                self.on_head(self.cols[ci][0])
            return
        idx = self._row_index_at(e.y)
        if idx < 0:
            return
        if self.multi_select:
            ctrl = bool(e.state & 4)
            shift = bool(e.state & 1)
            if shift and self.anchor >= 0:
                a, b = sorted((self.anchor, idx))
                self.sel_set = set(range(a, b + 1))
            elif ctrl:
                if idx in self.sel_set:
                    self.sel_set.discard(idx)
                else:
                    self.sel_set.add(idx)
            else:
                self.sel_set = {idx}
            self.sel_index = idx
            self.anchor = idx
            self._drag = (e.y, e.y)
            self._redraw()
        else:
            self.sel_index = idx
            self._redraw()
            if self.on_click:
                self.on_click(idx)

    def _dbl(self, e):
        idx = self._row_index_at(e.y)
        if idx < 0:
            return
        cb = self.on_double or self.on_click
        if cb:
            cb(idx)

    def _on_motion(self, e):
        if not self.multi_select or self._drag is None:
            return
        self._drag = (self._drag[0], e.y)
        self._redraw()

    def _on_release(self, e):
        if not self.multi_select or self._drag is None:
            return
        y0, y1 = self._drag
        self._drag = None
        if abs(y1 - y0) < 4:
            return
        i0 = self._row_index_at(y0)
        i1 = self._row_index_at(y1)
        if i0 < 0 or i1 < 0:
            return
        a, b = sorted((i0, i1))
        rng = set(range(a, b + 1))
        if e.state & 4:
            self.sel_set |= rng
        else:
            self.sel_set = rng
        self.sel_index = b
        self.anchor = a
        self._redraw()

    def _right(self, e):
        idx = self._row_index_at(e.y)
        if idx < 0:
            return
        if self.multi_select and self.sel_set and idx not in self.sel_set:
            self.sel_set = {idx}
            self.sel_index = idx
            self.anchor = idx
            self._redraw()
        if self.on_right:
            self.on_right(idx, e.x_root, e.y_root)


SOURCES = ["baostock", "akshare-新浪", "akshare-腾讯", "akshare-东财"]
DEFAULT_SOURCE = "akshare-新浪"   # v64：默认数据源；所选源不可用/超时回退到这里

LB_DIR = os.path.join(OUT_DIR, "lianban")      # 连续在榜榜单保存目录（风险排查页读这里）
RISK_DIR = os.path.join(OUT_DIR, "风险排查")    # v132：风险排查结果存档目录（历史多份，启动载最新）

# 风险排查「条件分组」：界面上每组一个勾选框，勾上＝这一类不计入负面（人工放过）
# (组名, 组内关键词, 组档位)  组档位 bad=负面 / warn=注意
CHECK_GROUPS = [
    ("ST / 退市风险", ["ST", "退市", "终止上市", "暂停上市", "强制退市", "风险警示"], "bad"),
    ("立案 / 调查 / 留置", ["立案", "调查", "被查", "留置", "逮捕", "涉嫌"], "bad"),
    ("处罚 / 违规", ["处罚", "罚款", "违法违规", "违法"], "bad"),
    ("冻结 / 查封 / 拍卖", ["冻结", "查封", "拍卖"], "bad"),
    ("破产 / 违约", ["破产", "重整", "违约", "资不抵债"], "bad"),
    ("审计意见非标", ["无法表示意见", "保留意见", "否定意见", "非标"], "bad"),
    ("造假 / 失信", ["造假", "虚假", "舞弊", "失信", "爆雷"], "bad"),
    ("业绩亏损 / 预亏", ["预亏", "首亏", "亏损", "业绩预减", "大幅下滑"], "bad"),
    ("减持 / 解禁 / 持股变动", ["减持", "解禁", "持股变动"], "warn"),
    ("股权质押", ["质押"], "warn"),
    ("诉讼 / 仲裁", ["诉讼", "仲裁"], "warn"),
    ("对外担保", ["担保"], "warn"),
    ("关联交易 / 重组", ["关联交易", "资产重组"], "warn"),
    ("问询函 / 监管函", ["问询", "关注函", "警示函", "监管函"], "warn"),
    ("财务亏损", ["财报亏损"], "bad"),
    ("财务下滑 / 现金流", ["净利润大幅下滑", "营收大幅下滑", "经营现金流为负"], "warn"),
    ("其它提示", ["更正", "修正", "减值", "商誉", "停牌", "延期",
                  "变更会计", "风险提示"], "warn"),
]
CHECK_WORD_KIND = {}
CHECK_WORD_GROUP = {}
for _gi, (_gn, _gws, _gk) in enumerate(CHECK_GROUPS):
    for _w in _gws:
        CHECK_WORD_KIND[_w] = _gk
        CHECK_WORD_GROUP[_w] = _gi

# 财务摘要指标：字段 → 中文标 / 单位（yi=元→亿, pct=%, yuan=每股元, x=倍, days=天）
FIN_LABEL = {
    "net_profit": "净利润", "net_profit_deducted": "扣非净利",
    "gross_margin": "毛利率", "net_margin": "净利率", "roe": "ROE",
    "debt_ratio": "资产负债率", "ocf": "经营现金流净额", "bps": "每股净资产",
    "revenue_yoy": "营收同比", "profit_yoy": "净利同比",
    # v108 综合评分补充字段
    "revenue": "营业总收入", "eps": "基本每股收益", "goodwill": "商誉",
    "equity": "净资产", "current_ratio": "流动比率", "quick_ratio": "速动比率",
    "ar_days": "应收周转天数", "inv_days": "存货周转天数",
    "ocf_to_np": "现金含量", "ocf_ps": "每股经营现金流",
}
FIN_UNIT = {"net_profit": "yi", "net_profit_deducted": "yi", "ocf": "yi",
            "gross_margin": "pct", "net_margin": "pct", "roe": "pct",
            "debt_ratio": "pct", "revenue_yoy": "pct", "profit_yoy": "pct",
            "bps": "yuan", "revenue": "yi", "eps": "yuan", "goodwill": "yi",
            "equity": "yi", "ocf_ps": "yuan",
            "current_ratio": "x", "quick_ratio": "x", "ocf_to_np": "x",
            "ar_days": "days", "inv_days": "days"}
# 财务类命中词（与公告标题命中区分，明细里单列财务块）
FIN_WORDS = {"财报亏损", "净利润大幅下滑", "营收大幅下滑", "经营现金流为负"}

# ===== v108 综合财务评分（19 项，通用经验阈值；非行业对标，金融/地产/周期需单独看）=====
# 组 → 权重（PE/PB 计入估值组；流通市值为规模项，仅展示不计分）
FIN_GROUP_WEIGHT = {"盈利": 0.30, "成长": 0.15, "偿债": 0.20,
                    "现金流": 0.20, "营运": 0.10, "估值": 0.05}
# 每项: (key, 中文, 组, 方向 pos=越大越好 / neg=越小越好 / size=规模展示不计分, 单位)
FIN_RULES = [
    ("net_profit_deducted", "扣非净利", "盈利", "pos", "yi"),
    ("gross_margin", "毛利率", "盈利", "pos", "pct"),
    ("net_margin", "净利率", "盈利", "pos", "pct"),
    ("roe", "ROE", "盈利", "pos", "pct"),
    ("eps", "基本EPS", "盈利", "pos", "yuan"),
    ("revenue_yoy", "营收同比", "成长", "pos", "pct"),
    ("profit_yoy", "净利同比", "成长", "pos", "pct"),
    ("debt_ratio", "资产负债率", "偿债", "neg", "pct"),
    ("current_ratio", "流动比率", "偿债", "pos", "x"),
    ("quick_ratio", "速动比率", "偿债", "pos", "x"),
    ("ocf", "经营现金流净额", "现金流", "pos", "yi"),
    ("ocf_to_np", "现金含量(经营现金/净利)", "现金流", "pos", "x"),
    ("ocf_ps", "每股经营现金流", "现金流", "pos", "yuan"),
    ("ar_days", "应收周转天数", "营运", "neg", "days"),
    ("inv_days", "存货周转天数", "营运", "neg", "days"),
    ("goodwill_ratio", "商誉占净资产", "营运", "neg", "pct"),
    ("pe_ttm", "市盈率PE(TTM)", "估值", "neg", "x"),
    ("pb", "市净率PB", "估值", "neg", "x"),
    ("circ_mv", "流通市值", "估值", "size", "yi"),
]
# 档位子分：优 / 良 / 差
FIN_SCORE = {"good": 90, "warn": 65, "bad": 30}
FIN_GRADE_LABEL = {"good": "优", "warn": "良", "bad": "差", "none": "—"}
# 硬风险一票降档字段：扣非亏损 / 经营现金流为负 / 负债率过高 / 资不抵债
FIN_HARD_RISK_KEYS = ["net_profit_deducted", "ocf", "debt_ratio", "bps"]


# 利好公告分类的展示顺序（名称要与 工具\notice_scan_v3.py 的 POS_GROUPS 一致）
POS_ORDER = ["中标签约", "业绩预增 / 扭亏", "回购 / 增持 / 激励", "分红派息",
             "扩产 / 投产 / 募投", "获批 / 资质 / 专利", "并购 / 重组",
             "解除质押 / 解禁风险", "涨价 / 提价", "其它经营向好"]

# 流程文书（律师意见 / 自查 / 公示 / 核查类）：界面利好列表隐藏，文末附录链接仍保留
PROC_DOC_RE = re.compile(r"法律意见书|律师事务所|自查表|自查报告|公示情况说明|"
                         r"审核意见|核查意见|独立意见|薪酬与考核委员会")

# 扫描范围（代码前缀）
SCOPE_MAP = {
    "全部": None,
    "沪市主板": "sh.60",
    "深市主板": "sz.00",
    "创业板": "sz.30",
    "科创板": "sh.688",
}

# 后台落盘的列（全部扫描过的股票，含未命中与取数失败）
RAW_COLS = ["code", "name", "date", "close", "pct_chg", "amount_yi", "turnover",
            "amplitude", "ret20", "vol_ratio", "above_ma20", "ma20_up",
            "smooth", "dd20", "upvol", "bias20",
            "cmf20", "kj_pullback", "kj_break", "fund5", "kj_ok",
            "matched", "source", "note"]


# ================== 数据层 ==================
def _fmt_date(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def sina_code(bs_code):
    """sh.600000 -> sh600000"""
    return bs_code.replace(".", "")


def em_code(bs_code):
    """sh.600000 -> 600000"""
    return bs_code.split(".")[1] if "." in bs_code else bs_code


def to_ts_code(six):
    six = str(six).zfill(6)
    if six.startswith("6"):
        return "sh." + six
    if six.startswith(("0", "3")):
        return "sz." + six
    return None


def login_baostock():
    """带重试的登录：网络抖动/服务端临时拒绝时连续重试 3 次"""
    if not HAS_BS:
        return False, "未安装 baostock"
    last_msg = "未知"
    for attempt in range(3):
        try:
            lg = bs.login()
            if lg.error_code == "0":
                return True, "ok"
            last_msg = lg.error_msg
        except Exception as e:
            last_msg = f"{type(e).__name__}: {e}"
        # 登录失败先把可能残留的会话释放掉，再等一会儿重试
        try:
            bs.logout()
        except Exception:
            pass
        if attempt < 2:
            time.sleep(8)
    return False, last_msg


def logout_baostock():
    try:
        bs.logout()
    except Exception:
        pass


# ---------- 股票池 ----------
def universe_baostock():
    with quiet():
        rs = bs.query_stock_basic()
    if rs.error_code != "0":
        raise RuntimeError(f"baostock 股票池查询失败：{rs.error_msg}")
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    cols = list(rs.fields) if rs.fields else []
    df = pd.DataFrame(rows, columns=cols) if cols else pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError("baostock 股票池返回 0 行（可能未登录成功或被服务端拒绝）")
    if "type" not in df.columns or "status" not in df.columns:
        raise RuntimeError(f"baostock 股票池字段异常：{list(df.columns)}")
    df = df[(df["type"].astype(str) == "1") & (df["status"].astype(str) == "1")]
    df = df.rename(columns={"code": "ts_code", "code_name": "name"})
    return df[["ts_code", "name"]]


def universe_akshare():
    with quiet():
        df = ak.stock_info_a_code_name()
    df = df.rename(columns={"code": "six", "name": "name"})
    df["ts_code"] = df["six"].apply(to_ts_code)
    df = df.dropna(subset=["ts_code"])
    return df[["ts_code", "name"]]


def get_universe(source):
    """baostock 股票池失败时自动改用 akshare，不再整段崩掉"""
    if source.startswith("baostock"):
        try:
            df = universe_baostock()
            if df is not None and not df.empty:
                return df
        except Exception:
            pass
        return universe_akshare()
    return universe_akshare()


# ---------- 单只行情（统一输出：date/close/high/low/volume/amount/turn/pctChg）----------
def hist_baostock(ts_code, start, end):
    rs = bs.query_history_k_data_plus(
        ts_code, "date,close,high,low,volume,amount,turn,pctChg",
        start_date=start, end_date=end, frequency="d", adjustflag="3",
    )
    if rs.error_code != "0":
        raise RuntimeError(rs.error_msg)
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    df = pd.DataFrame(rows, columns=rs.fields)
    for c in ["close", "high", "low", "volume", "amount", "turn", "pctChg"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def hist_sina(ts_code, start, end):
    """新浪日线：兼容 akshare 1.20.46+ 改名后的 stock_zh_a_hist_sina"""
    sym = sina_code(ts_code)
    s8, e8 = start.replace("-", ""), end.replace("-", "")
    fn = getattr(ak, "stock_zh_a_hist_sina", None)
    with quiet():
        if fn is not None:
            df = fn(symbol=sym, start_date=s8, end_date=e8, adjust="")
        else:
            df = ak.stock_zh_a_daily(symbol=sym, start_date=start, end_date=end, adjust="")
    df = _normalize_sina_like(df)
    # 新浪对少数股票（如 CDR、退市整理股）没有股本数据，换手率为空 → 用腾讯补
    if not df.empty and df["turn"].isna().all():
        try:
            alt = hist_tx(ts_code, start, end)
            if not alt.empty:
                df = df.drop(columns=["turn"]).merge(
                    alt[["date", "turn"]], on="date", how="left")
        except Exception:
            pass
    return df


def hist_tx(ts_code, start, end):
    """腾讯日线：push2 被限流时的第三条路"""
    with quiet():
        df = ak.stock_zh_a_hist_tx(
            symbol=sina_code(ts_code),
            start_date=start.replace("-", ""),
            end_date=end.replace("-", ""),
            adjust="",
        )
    return _normalize_sina_like(df)


def _normalize_sina_like(df):
    """统一成 date/close/high/low/volume/amount/turn/pctChg"""
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    for c in ["close", "high", "low", "volume", "amount"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    # 换手率：新版给 turnover（小数，需乘100），旧版给 outstanding_share（股数）
    if "turnover" in df.columns:
        df["turn"] = pd.to_numeric(df["turnover"], errors="coerce") * 100
    elif "outstanding_share" in df.columns:
        outs = pd.to_numeric(df["outstanding_share"], errors="coerce")
        df["turn"] = df["volume"] / outs * 100
    else:
        df["turn"] = float("nan")
    df["pctChg"] = df["close"].pct_change() * 100
    return df[["date", "close", "high", "low", "volume", "amount", "turn", "pctChg"]]


def hist_em(ts_code, start, end):
    with quiet():
        df = ak.stock_zh_a_hist_em(
        symbol=em_code(ts_code),
        period="daily",
        start_date=start.replace("-", ""),
        end_date=end.replace("-", ""),
            adjust="",
        )
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.rename(columns={
        "日期": "date", "收盘": "close", "最高": "high", "最低": "low",
        "成交量": "volume", "成交额": "amount", "换手率": "turn", "涨跌幅": "pctChg",
    })
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    for c in ["close", "high", "low", "volume", "amount", "turn", "pctChg"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df[["date", "close", "high", "low", "volume", "amount", "turn", "pctChg"]]


def fetch_hist(source, ts_code, start, end):
    if source == "baostock":
        return hist_baostock(ts_code, start, end)
    if source == "akshare-新浪":
        return hist_sina(ts_code, start, end)
    if source == "akshare-腾讯":
        return hist_tx(ts_code, start, end)
    return hist_em(ts_code, start, end)


def metrics_from_hist(df, trade_date):
    """由窗口数据算指标；当日无数据返回 None"""
    if df is None or df.empty:
        return None
    d = _fmt_date(trade_date)
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    if df.empty or df["date"].iloc[-1] != d:
        return None
    if len(df) < 30:
        return None

    close, high, low = df["close"], df["high"], df["low"]
    vol = df["volume"].replace(0, float("nan"))

    ma20 = close.rolling(20).mean()
    if pd.isna(ma20.iloc[-1]) or len(ma20.dropna()) < 25:
        return None

    prev20_vol = vol.iloc[-21:-1].mean()
    vol_ratio = (vol.iloc[-1] / prev20_vol) if prev20_vol and prev20_vol > 0 else 0.0
    ret20 = (close.iloc[-1] / close.iloc[-21] - 1) * 100 if len(close) >= 21 else 0.0

    prev_close = close.iloc[-2] if len(close) >= 2 else close.iloc[-1]
    amp = (high.iloc[-1] - low.iloc[-1]) / prev_close * 100 if prev_close else 0.0

    # ---- 趋势质量因子 ----
    # 顺滑度：20日涨幅 / 20日日涨跌幅标准差，越大说明趋势越平滑（不是暴力急拉）
    rets = close.pct_change() * 100
    vol20 = rets.iloc[-20:].std()
    smooth = float(abs(ret20) / vol20) if pd.notna(vol20) and vol20 and vol20 > 0.001 else 0.0

    # 20日最大回撤（负值百分比）
    seg = close.iloc[-21:]
    run_max = seg.cummax()
    dd20 = float(((seg - run_max) / run_max).min() * 100) if len(seg) > 1 else 0.0

    # 连续放量天数：从最后一天往前数，成交量逐日递增的连续天数
    upvol = 0
    for i in range(len(vol) - 1, 0, -1):
        a, b = vol.iloc[i], vol.iloc[i - 1]
        if pd.notna(a) and pd.notna(b) and b > 0 and a > b:
            upvol += 1
        else:
            break

    r = df.iloc[-1]
    return {
        "code": df.get("ts_code", pd.Series([""])).iloc[-1] if "ts_code" in df else "",
        "date": d,
        "close": float(r["close"]),
        "pct_chg": float(r["pctChg"]) if pd.notna(r["pctChg"]) else 0.0,
        "amount_yi": float(r["amount"]) / 1e8 if pd.notna(r["amount"]) else 0.0,
        "turnover": float(r["turn"]) if pd.notna(r["turn"]) else 0.0,
        "amplitude": float(amp),
        "ret20": float(ret20),
        "vol_ratio": float(vol_ratio),
        "above_ma20": bool(close.iloc[-1] > ma20.iloc[-1]),
        "ma20_up": bool(ma20.iloc[-1] > ma20.iloc[-6]) if len(ma20) >= 6 and pd.notna(ma20.iloc[-6]) else False,
        "smooth": smooth,
        "dd20": dd20,
        "upvol": upvol,
        "bias20": float((close.iloc[-1] / ma20.iloc[-1] - 1) * 100),
    }


class _Tip:
    """条件名悬停提示：显示指标含义与建议范围。"""
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text or ""
        self.tip = None
        self._id = None
        if self.text:
            widget.bind("<Enter>", self._enter)
            widget.bind("<Leave>", self._leave)

    def _enter(self, _):
        if self._id:
            self.widget.after_cancel(self._id)
        self._id = self.widget.after(300, self._show)

    def _leave(self, _):
        if self._id:
            self.widget.after_cancel(self._id)
            self._id = None
        self._hide()

    def _show(self):
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + 24
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry(f"+{x}+{y}")
            ttk.Label(self.tip, text=self.text, background="#2b2f36", foreground="#e6e9ed",
                      wraplength=230, justify="left", padding=6,
                      font=("Microsoft YaHei", 9)).pack()
        except Exception:
            pass

    def _hide(self):
        if self.tip:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


class RangeSlider(ttk.Frame):
    """单轨双把手区间滑块：左把手=下限、右把手=上限，互不越界。
    过程中只刷新画面，松手回写 lo_var/hi_var 并回调 on_change（接防抖重筛）。"""

    def __init__(self, parent, lo_var, hi_var, lo, hi, digits=2,
                 on_change=None, width=150):
        super().__init__(parent, style="Pick.TFrame")
        self.lo_var, self.hi_var = lo_var, hi_var
        self.lo, self.hi = float(lo), float(hi)
        self.digits = digits
        self.on_change = on_change
        self._drag = None
        self._enabled = True
        pad = 10
        self._X0, self._X1 = pad, width - pad
        self.cv = tk.Canvas(self, width=width, height=26, bg="#1a1d21",
                            highlightthickness=0, bd=0)
        self.cv.pack(side="left", fill="x", expand=True)
        self.lbl = ttk.Label(self, text="", width=13, anchor="e", style="Pick.TLabel",
                             font=COND_FONT)
        self.lbl.pack(side="left", padx=(4, 0))
        self.cv.bind("<Button-1>", self._press)
        self.cv.bind("<B1-Motion>", self._move_event)
        self.cv.bind("<ButtonRelease-1>", self._release)
        try:
            self._lo_v = float(lo_var.get())
        except (TypeError, ValueError):
            self._lo_v = self.lo
        try:
            self._hi_v = float(hi_var.get())
        except (TypeError, ValueError):
            self._hi_v = self.hi
        self._clamp()
        self._render()
        self._sync_label()

    def _x(self, v):
        return self._X0 + (v - self.lo) / (self.hi - self.lo) * (self._X1 - self._X0)

    def _v(self, x):
        return self.lo + (x - self._X0) / (self._X1 - self._X0) * (self.hi - self.lo)

    def _clamp(self):
        self._lo_v = max(self.lo, min(self._hi_v, self._lo_v))
        self._hi_v = min(self.hi, max(self._lo_v, self._hi_v))

    def _fmt(self, v):
        return str(round(v, self.digits)) if self.digits > 0 else str(int(round(v)))

    def _render(self):
        c = self.cv
        c.delete("all")
        track = "#2b3138" if self._enabled else "#222529"
        fill = "#4a86c8" if self._enabled else "#3a4048"
        head = "#e6e9ed" if self._enabled else "#5b636c"
        c.create_line(self._X0, 13, self._X1, 13, fill=track, width=4)
        c.create_line(self._x(self._lo_v), 13, self._x(self._hi_v), 13,
                      fill=fill, width=4)
        for v, tag in ((self._lo_v, "lo"), (self._hi_v, "hi")):
            x = self._x(v)
            c.create_oval(x - 6, 7, x + 6, 19, fill=head,
                           outline=fill, width=2, tags=tag)
        self.lbl.configure(foreground="#e6e9ed" if self._enabled else "#5b636c")

    def _sync_label(self):
        self.lbl.configure(text=f"{self._fmt(self._lo_v)} ~ {self._fmt(self._hi_v)}")

    def set_enabled(self, flag):
        self._enabled = bool(flag)
        self._render()

    def _press(self, e):
        if not self._enabled:
            return
        xl, xh = self._x(self._lo_v), self._x(self._hi_v)
        if abs(e.x - xl) <= 8:
            self._drag = "lo"
        elif abs(e.x - xh) <= 8:
            self._drag = "hi"
        else:
            self._drag = "lo" if abs(e.x - xl) <= abs(e.x - xh) else "hi"
            self._move(e.x)
        self._render()

    def _move(self, x):
        v = self._v(x)
        if self._drag == "lo":
            self._lo_v = max(self.lo, min(self._hi_v, v))
        else:
            self._hi_v = min(self.hi, max(self._lo_v, v))
        self._clamp()
        self._render()
        self._sync_label()

    def _move_event(self, e):
        if self._drag:
            self._move(e.x)

    def _release(self, _):
        self._drag = None
        self.lo_var.set(self._fmt(self._lo_v))
        self.hi_var.set(self._fmt(self._hi_v))
        if self.on_change:
            self.on_change()

    def set_lo(self, v):
        try:
            self._lo_v = float(v)
            self._clamp()
            self.lo_var.set(self._fmt(self._lo_v))
            self._render()
            self._sync_label()
        except (TypeError, ValueError):
            pass

    def set_hi(self, v):
        try:
            self._hi_v = float(v)
            self._clamp()
            self.hi_var.set(self._fmt(self._hi_v))
            self._render()
            self._sync_label()
        except (TypeError, ValueError):
            pass

    def set_range(self, lo, hi):
        """v195：一次性回写双边/单边区间；None 侧放开到量程端点。
        后台变量保留传入原始值（可能略超滑块量程），把手仅按量程贴边显示，不回写夹过的值。"""
        try:
            raw_lo = float(lo) if lo is not None else None
            raw_hi = float(hi) if hi is not None else None
            self._lo_v = raw_lo if raw_lo is not None else self.lo
            self._hi_v = raw_hi if raw_hi is not None else self.hi
            self._clamp()
            self.lo_var.set(self._fmt(raw_lo) if raw_lo is not None else "")
            self.hi_var.set(self._fmt(raw_hi) if raw_hi is not None else "")
            self._render()
            if raw_lo is not None and raw_hi is None:
                self.lbl.configure(text=f"≥ {self._fmt(raw_lo)}")
            elif raw_hi is not None and raw_lo is None:
                self.lbl.configure(text=f"≤ {self._fmt(raw_hi)}")
            else:
                self._sync_label()
        except (TypeError, ValueError):
            pass


def _atomic_write_json(path, obj):
    """v246：唯一临时文件（pid+线程+纳秒）+ 回读 JSON 校验。
    写完读回解析失败则丢弃临时文件、保留旧档，避免半写/并发交错顶替正式缓存。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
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


def _rescue_section_rows(text):
    """v165：缓存 JSON 被写坏时，按 ``{"sym":`` 记录段尽力抢救；返回可解析行列表（可能为空）。"""
    rows = []
    for chunk in text.split('{"sym":')[1:]:
        end = chunk.rfind("}")
        if end < 0:
            continue
        try:
            rows.append(json.loads('{"sym":' + chunk[:end + 1]))
        except Exception:
            continue
    return rows


def _known(r, key):
    """该行是否有这个字段且不为空（老数据缺列时用于跳过对应条件）"""
    return key in r and r.get(key) not in (None, "") and pd.notna(r.get(key))


def _in_range(val, lo, hi):
    """v195：单边/双边区间判定；lo/hi 为 None 表示该侧不设限。"""
    if lo is not None and val < lo:
        return False
    if hi is not None and val > hi:
        return False
    return True


def pass_cond(r, conds):
    if r is None:
        return False
    c = conds
    if c.get("not_st") and "ST" in str(r.get("name", "")).upper():
        return False
    if c.get("no_limitup"):
        pct = r.get("pct_chg", 0) or 0
        if pct >= 9.5:
            return False
    if "close" in c and _known(r, "close") and not _in_range(r["close"], c["close"][0], c["close"][1]):
        return False
    if "amount_yi" in c and _known(r, "amount_yi") and r["amount_yi"] < c["amount_yi"]:
        return False
    if "turnover" in c and _known(r, "turnover") and not _in_range(r["turnover"], c["turnover"][0], c["turnover"][1]):
        return False
    if "pct_chg" in c and _known(r, "pct_chg") and not _in_range(r["pct_chg"], c["pct_chg"][0], c["pct_chg"][1]):
        return False
    if "amplitude" in c and _known(r, "amplitude"):
        amp_cond = c["amplitude"]
        if isinstance(amp_cond, tuple):
            if not _in_range(r["amplitude"], amp_cond[0], amp_cond[1]):
                return False
        elif r["amplitude"] < amp_cond:
            return False
    if "ret20" in c and _known(r, "ret20") and not _in_range(r["ret20"], c["ret20"][0], c["ret20"][1]):
        return False
    if c.get("above_ma20") and not r["above_ma20"]:
        return False
    if c.get("ma20_up") and not r["ma20_up"]:
        return False
    if c.get("macd_bull") and r.get("macd_bull") is not None and not r.get("macd_bull"):
        return False
    if c.get("kdj_bull") and r.get("kdj_bull") is not None and not r.get("kdj_bull"):
        return False
    if "smooth" in c and _known(r, "smooth") and r["smooth"] < c["smooth"]:
        return False
    if "dd20" in c and _known(r, "dd20") and r["dd20"] < c["dd20"]:
        return False
    if "upvol" in c and _known(r, "upvol") and r["upvol"] < c["upvol"]:
        return False
    # ---- v25 三条防追高上限（老数据缺列时自动跳过）----
    if "ret20_cap" in c and _known(r, "ret20") and r["ret20"] > c["ret20_cap"]:
        return False
    if "bias20_cap" in c and _known(r, "bias20") and r["bias20"] > c["bias20_cap"]:
        return False
    # ---- v57 日K买点（本地K线算；缺K线/日期不符时自动跳过，不判死）----
    if c.get("kj_pullback") and r.get("kj_ok") and not r.get("kj_pullback"):
        return False
    if c.get("kj_cmf") and r.get("kj_ok"):
        _cmf = r.get("cmf20")
        if _cmf is None or _cmf != _cmf or not (float(_cmf) > 0):
            return False
    if c.get("kj_break") and r.get("kj_ok") and not r.get("kj_break"):
        return False
    if c.get("kj_fund5"):
        _f5 = r.get("fund5")
        if _f5 is not None and _f5 == _f5 and not (float(_f5) > 0):
            return False
    if c.get("idx_above"):
        try:
            import kj_cond_v2 as _kj
            _v = _kj.idx_ok()
            if _v is False:
                return False
        except Exception:
            pass
    # ---- v111 起：数值门槛统一走通用段（缺值放过，不判死）；老硬编码段与 KJ 条件除外 ----
    for _s in COND_SPEC:
        _key = _s["key"]
        if _s["type"] == "bool" or _key in KJ_KEYS or _key in OLD_NUM_KEYS:
            continue
        if _key not in c:
            continue
        _fld = _s.get("field", _key)
        if not _known(r, _fld):
            continue  # 该股缺该项数据，跳过本条件
        try:
            _val = float(r.get(_fld))
            _div = _s.get("div")
            if _div:
                _val = _val / _div
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        _cond = c[_key]
        if _s["type"] == "range":
            if not _in_range(_val, _cond[0], _cond[1]):
                return False
        elif _s["type"] == "max":
            if _val > _cond:
                return False
        else:  # min
            if _val < _cond:
                return False
    return True


def pass_extra(r, extra):
    """v187：AI 扩展直筛（截面已有、界面无控件的指标）。缺值放过，不判死。
    extra 项：{on, lo, hi, type, field, label, text}；与白名单门槛同样按 AND 叠加。
    v196：type=text 为行业/概念关键词包含匹配（industry 剥字母数字代码前缀，concepts 按列表/顿号串匹配）。"""
    if not extra:
        return True
    for _k, c in extra.items():
        if not isinstance(c, dict) or not c.get("on", True):
            continue
        fld = c.get("field")
        t = c.get("type", "range")
        if t == "text":
            kw = str(c.get("text") or "").strip()
            if not kw:
                continue
            target = r.get(fld)
            if target is None or str(target).strip() == "":
                continue  # 缺行业/概念数据，放过不判死
            if fld == "concepts":
                vals = target if isinstance(target, list) else re.split(r"[、,，/；;]", str(target))
                vals = [str(x) for x in vals if str(x).strip()]
                if not vals:
                    continue  # 概念库空 / 未标注，放过不判死
                if not any(kw in str(x) for x in vals):
                    return False
            else:
                ind = re.sub(r"^[A-Z]\d+", "", str(target or "")).strip()
                if not ind:
                    continue  # 行业缺失，放过
                if kw not in ind:
                    return False
            continue
        if not fld or not _known(r, fld):
            continue
        try:
            val = float(r.get(fld))
        except (TypeError, ValueError):
            continue
        if t == "bool":
            if not r.get(fld):
                return False
        elif t == "max":
            if c.get("lo") is not None and val > float(c["lo"]):
                return False
        elif t == "min":
            if c.get("lo") is not None and val < float(c["lo"]):
                return False
        else:
            lo, hi = c.get("lo"), c.get("hi")
            if lo is not None and val < float(lo):
                return False
            if hi is not None and val > float(hi):
                return False
    return True


# v194：序列派生现算——本地日线收盘价缓存（code6 -> list[float] | None），一轮筛选内复用
_SEQ_CLOSE_CACHE = {}


def _seq_code6(raw):
    s = str(raw or "")
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits[-6:].rjust(6, "0") if digits else ""


def _seq_load_close(code6):
    """读本地日线收盘价序列；读不到/异常返回 None。进程级缓存，截面重载后清空。"""
    code6 = _seq_code6(code6)
    if not code6:
        return None
    if code6 in _SEQ_CLOSE_CACHE:
        return _SEQ_CLOSE_CACHE[code6]
    closes = None
    try:
        import kline_ind_v1 as ki
        df, _sym, _err = ki.load(code6)
        if df is not None and len(df):
            closes = [float(x) for x in df["close"].dropna().tolist()]
    except Exception:
        closes = None
    _SEQ_CLOSE_CACHE[code6] = closes
    return closes


def pass_seq(r, seqs):
    """v194：序列派生现算（本地日线尾部现场算，不依赖快照列）。缺票/根数不足/读不到 → 放过，不剔。"""
    if not seqs:
        return True
    closes = _seq_load_close(r.get("code") or r.get("sym") or "")
    for _k, c in seqs.items():
        if not isinstance(c, dict) or not c.get("on", True):
            continue
        kind = c.get("kind", "ma")
        period = c.get("period")
        if kind == "ma":
            if not period or closes is None or len(closes) < int(period):
                continue  # 缺值/根数不足：放过
            n = int(period)
            ma = sum(closes[-n:]) / n
            above = closes[-1] > ma
            ok = (not above) if c.get("dir") == "below" else above
            if not ok:
                return False
        else:
            continue
    return True


QUAL_KEYS = ("smooth", "dd20", "upvol")

# v187：OR 组下拉默认显示「独立」（视觉占位），内部仍按空组名处理（独立条件 AND）
GROUP_INDEP = "独立"


def _grp_norm(v):
    """组名归一：空 / 「独立」都返回 ""（独立条件，不进 OR 组）。"""
    s = str(v or "").strip()
    return "" if s in ("", GROUP_INDEP) else s


def gate_conds(conds, mode="AND"):
    """v114：取消两段式，所有勾上的条件一律 AND 硬门槛（mode 形参保留兼容旧调用）。"""
    return dict(conds)


PCT_W = {"amount_yi": 10.0, "vol_ratio": 15.0, "smooth": 30.0, "dd20": 30.0, "upvol": 15.0}


def attach_pct_scores(rows):
    """按当日全市场截面分位数归一化打分（0~100），缺列的因子自动剔除并重新归一化权重"""
    if not rows:
        return rows
    usable = {}
    for k in PCT_W:
        vals = [_num(r.get(k)) for r in rows]
        if any(v == v for v in vals):      # 至少有一个非 NaN
            usable[k] = pd.Series(vals, dtype="float64").rank(
                pct=True, na_option="keep").fillna(0.5)
    if not usable:
        for r in rows:
            r["score"] = 0.0
        return rows
    wsum = sum(PCT_W[k] for k in usable)
    for i, r in enumerate(rows):
        sc = 0.0
        for k, rk in usable.items():
            p = float(rk.iloc[i])
            if k == "dd20":                # 回撤越浅（越接近 0）越好 → 反向
                p = 1.0 - p
            sc += PCT_W[k] * p
        r["score"] = round(sc / wsum * 100, 1) if wsum else 0.0
    return rows


def score_of(r):
    """综合评分 0~100：量能、量比、趋势顺滑、回撤控制、放量连续 五项加权"""
    def cap(v, lo, hi):
        return max(lo, min(hi, v))

    amt = cap(float(r.get("amount_yi") or 0), 0, 10) / 10.0        # 成交额 10亿封顶
    vr = cap(float(r.get("vol_ratio") or 0), 0, 3.0) / 3.0         # 量比 3封顶
    sm = cap(float(r.get("smooth") or 0), 0, 3.0) / 3.0            # 顺滑度 3封顶
    dd = float(r.get("dd20") or 0)                                  # 回撤负值
    dds = cap((dd + 20) / 20.0, 0, 1)                               # -20%~0 映射 0~1
    uv = cap(float(r.get("upvol") or 0), 0, 3) / 3.0
    score = (amt * 20 + vr * 25 + sm * 30 + dds * 15 + uv * 10)
    return round(max(0.0, min(100.0, score)), 1)


def _decode_line(raw):
    """子进程输出按字节读进来，先按 utf-8 解，失败再按 gbk 解，最后兜底替换
    —— 避免中文控制台脚本写 GBK、界面按 utf-8 读时整行变成方块"""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _num(v):
    try:
        return float(v)
    except Exception:
        return float("nan")


def _bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "是")


# ================== 主界面 ==================
class ScreenerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("智能选股 · 可视化选股器（数据与模型 / 选股 / 自选 / 截面数据选股 / 风险排查 / AI 个股分析 / 综合裁决 / 日K线 / AI 每日复盘）")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        # 取「工作区」尺寸（扣掉任务栏），并按标题栏/边框预留边距，保证窗口完整落在屏幕内
        try:
            import ctypes
            from ctypes import wintypes
            _r = wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(_r), 0)  # SPI_GETWORKAREA
            if _r.right - _r.left > 400 and _r.bottom - _r.top > 300:
                sw, sh = _r.right - _r.left, _r.bottom - _r.top
                _wx, _wy = _r.left, _r.top
            else:
                _wx, _wy = 0, 0
        except Exception:
            sw, sh, _wx, _wy = sw, sh, 0, 0
        w = min(1380, max(1000, sw - 30))   # 16 ≈ 左右边框
        h = min(880, max(520, sh - 56))      # 45 ≈ 标题栏 + 边框，留出让窗口完整显示
        self._avail_h = h            # 供条件面板高度自适应，保证整体不超出屏幕
        self.root.geometry("%dx%d+%d+%d" % (w, h,
                          _wx + max(0, (sw - w) // 2),
                          _wy + max(0, (sh - h) // 2 - 8)))
        self.root.minsize(980, 560)
        self._setup_style()

        self.cond_vars = {}
        self.cond_widgets = {}
        self.cond_group_vars = {}   # v178：每条条件的 OR 组名（""=独立条件，AND）
        self._nl_extra = {}         # v187：AI 扩展直筛条件（截面已有、无界面控件），缺值放过
        self._nl_seq = {}           # v194：AI 序列派生条件（本地日线现算），缺值/根数不足放过
        self._all_market = False    # v233：是否为「全市场无门槛」意图（列出全部，区别于纯空白）
        self._cond_disabled_src = {}
        # v124：当前条件来源标识 default(内置默认)/profile(命名组合)/template(模板)/custom(手动改后自定义)；匿名记忆档已停用
        self._cond_source = "default"
        self._cond_profile_name = ""
        self._restoring = False   # v238：程序化恢复条件期间为 True，期间手动改动回调不切换来源
        # v240：热门组合话术（内置 + 热搜 + 板块），当日缓存，后台静默刷新
        self._hot_picks = []
        self._hot_refreshing = False
        self._hot_fresh = False
        self.results = []
        # v200：裁决专用收件箱——只放本次显式「送综合裁决」的命中名单；
        # 不再直接读全局 results（载入历史方案/旧扫描残留会污染候选），候选 = 自选 ∪ inbox。
        self._vd_inbox = []
        # v87：全市场本地 K 线截面缓存 + 选股即时筛选 + 盘中批量刷新
        self._section_rows = None
        self._section_loading = False
        self._section_stale = False
        self._section_auto_busy = False   # v165：自动链路截面子进程在跑，内存 worker 让路
        self._section_recheck_busy = False  # v245：截面形态/买点逐票回查线程在跑，防重复拉起
        self._pick_rescan_job = None
        self._pick_rt_job = None
        self._pick_rt_on = False
        # v119：自选页盘中 5 秒轮询（只回填清单内股票显示列，不重新入围）
        self._watch_rt_job = None
        self._watch_rt_on = False
        # v88：表头点击排序（默认涨幅降序）
        self._pick_sort_col = "pct_chg"
        self._pick_sort_rev = True
        self.queue = queue.Queue()
        self.running = False
        self.stop_flag = threading.Event()
        self._auto_kline_running = False
        self._auto_kline_proc = None
        self._backtest_running = False   # v179：策略回测子进程守卫
        self._backtest_proc = None
        # v105：盘中全市场批次流水（独立后台线程，写 out\realtime\full_<日期>.csv）
        self._full_tick_on = False
        self._full_tick_job = None
        self._full_tick_busy = False
        # v128：挂机日线增量守护（周期唤起增量脚本，源端无新交易日时脚本自判空过）
        self._kline_guard_on = False
        self._kline_guard_job = None
        self._kline_guard_busy = False
        self._kline_guard_proc = None
        self._last_scan = None
        # v126：全局键盘精灵候选索引 + 浮层状态
        self._lookup_idx = None
        self._lookup_win = None
        self._lookup_list = None
        self._lookup_var = None
        self._lookup_hits = []
        self._history = []
        self._bs_logged = False
        self._last_tick = time.time()
        self._stall_warned = False
        self._stall_limit = 40        # 看门狗默认阈值，任务启动时按类型调整

        self._build_status()          # 先建底部栏，否则被 body 的 expand 挤成 0 高度而看不见
        self._build_log()             # 底部全局日志：两个页签共用一块
        self._build_tabs()            # 「数据与模型」/「选股」两个页签
        self._refresh_model_list()    # 模型下拉：默认最新
        self.refresh_local_files()

        # 周期训练：读回上次设置，起定时器
        _cfg = self._load_train_cfg()
        _days = int(_cfg.get("interval_days", 7) or 0)
        self.cyc_var.set({0: "关闭", 7: "每 7 天", 14: "每 14 天",
                          30: "每 30 天"}.get(_days, "每 7 天"))
        self.cyc_mode_var.set("自动训练" if _cfg.get("mode") == "auto" else "仅提醒")
        self._start_train_timer()
        self.root.after(3000, lambda: self._check_train_schedule(at_startup=True))

        self._sync_log_visibility()     # 启动按默认页对齐日志栏显隐
        self.root.after(200, self._fit_window)

        self.root.after(120, self._poll_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # v126：全局键盘精灵——非输入控件聚焦时按数字/字母唤起联想
        self.root.bind("<Key>", self._global_key)

        self.log_line("环境自检：baostock=%s，akshare=%s"
                      % ("已安装" if HAS_BS else "未安装",
                         "已安装" if HAS_AK else "未安装"))
        if not HAS_BS and not HAS_AK:
            self.log_line("两个数据源都不可用，请先安装：pip install baostock akshare")

        # v103：启动后后台自动跑全部本地增量（K线/基础表/快照/截面/资金/财务，
        # 不跑打分/训练；打分池维持手动）
        self.root.after(1500, self._auto_kline_start)

        # v105：盘中全市场批次流水（仅连续竞价时段写 full_<日期>.csv，非交易时段自动空转）
        self.root.after(1500, self._full_tick_start)
        # v128：挂机日线增量守护——周期跟到源端最新交易日，收盘后自动补当天正式日线
        self.root.after(1500, self._kline_guard_start)

    # ---------- 启动自动增量补 K 线（v102） ----------
    def _auto_kline_start(self):
        if self._auto_kline_running:
            return
        if self.running:                      # 手动任务进行中，本次不抢资源
            return
        self._auto_kline_running = True
        threading.Thread(target=self._auto_kline_worker, daemon=True).start()

    def _auto_kline_worker(self):
        # 启动后后台串行跑全部本地增量（不跑打分/训练；打分池维持手动）。
        # 顺序：K线 → 基础资料 → 指数板块快照 → 当日估值快照 → 截面预现算 → 主力资金补增量 → 财务库。
        # 每步失败只记日志、不阻断后续；全部为本地库存增量，可在数据页手动重跑。
        prog = os.path.dirname(os.path.abspath(__file__))
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            env[k] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        out_dir = os.path.join(BASE_DIR, "out")
        cache_dir = os.path.join(BASE_DIR, "cache")
        os.makedirs(out_dir, exist_ok=True)
        os.makedirs(cache_dir, exist_ok=True)
        steps = [
            ("K线增量", [sys.executable, os.path.join("tools", "update_kline_v5.py"),
                          "--workers", "6", "--days", "90"]),
            ("基础资料表", [sys.executable, os.path.join("tools", "stock_basic_v1.py")]),
            ("指数板块快照", [sys.executable, os.path.join("tools", "market_snapshot_v2.py"),
                          "--out", os.path.join(cache_dir, "market_snapshot.json")]),
            ("当日估值快照", [sys.executable, os.path.join("tools", "market_spot_v2.py")]),
            ("情绪批量库", [sys.executable, os.path.join("tools", "sentiment_store_v2.py"),
                          "--margin", "--lhb", "--release"]),
            ("概念映射", [sys.executable, os.path.join("tools", "concept_store_v2.py"),
                          "--section", "--limit", "300"]),
            ("截面预现算", [sys.executable, os.path.join("tools", "scan_kline_v14.py"),
                          "--out", os.path.join(out_dir, "scan_section.json")]),
            ("主力资金补增量", [sys.executable, os.path.join("tools", "fund_flow_backfill_v3.py"),
                          "--workers", "4", "--stale-days", "0"]),
            ("财务库增量", [sys.executable, os.path.join("tools", "finance_store_v1.py")]),
            ("深度财务(活跃票)", [sys.executable, os.path.join("tools", "finance_deep_store_v2.py"),
                          "--section", "--limit", "300"]),
        ]
        for title, cmd in steps:
            if self.stop_flag.is_set():
                break
            auto_sec = title == "截面预现算"
            if auto_sec:
                self._section_auto_busy = True   # v165：截面子进程在跑，内存 worker 让路不重复写
            self.queue.put(("log", f"【自动增量】{title} 开始…"))
            try:
                p = subprocess.Popen(cmd, cwd=prog, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=1,
                                     creationflags=flags, env=env)
                self._auto_kline_proc = p
                for raw in p.stdout:
                    line = _decode_line(raw).rstrip()
                    if line:
                        self.queue.put(("log", "  [自动] " + line[-300:]))
                rc = p.wait()
                self._auto_kline_proc = None
                if rc == 0:
                    self.queue.put(("log", f"【自动增量】{title} 完成"))
                else:
                    self.queue.put(("log", f"【自动增量】{title} 退出码 {rc}（不阻断后续）"))
            except Exception as e:
                self.queue.put(("log", f"【自动增量】{title} 失败：{type(e).__name__}: {e}"))
            finally:
                if auto_sec:
                    self._section_auto_busy = False
                    self.queue.put(("section_auto_done", None))
        self.queue.put(("log", "后台本地增量链路结束（打分池 / 训练仍需手动发起）"))
        self._auto_kline_running = False

    # ---------- v105：全市场盘中批次流水 ----------
    FULL_TICK_INTERVAL = 15000   # 一轮间隔（毫秒）；实测全市场一轮并发 6 约 14~18s
    FULL_TICK_WORKERS = 6
    FULL_TICK_KEEP_DAYS = 3      # full_*.csv 保留天数，启动时清理更旧的
    # v128：日线增量守护间隔 30 分钟；非盘中/源端无新交易日时子进程自判空过
    KLINE_GUARD_INTERVAL = 30 * 60 * 1000
    KL_RT_REOPEN_INTERVAL = 30000   # 非盘中重判开盘间隔（毫秒）；盘中为 5 秒

    def _full_tick_start(self):
        if self._full_tick_on:
            return
        self._full_tick_on = True
        try:
            import tick_store_v3 as ts2
            removed = ts2.cleanup_old(self.FULL_TICK_KEEP_DAYS)
            if removed:
                self.queue.put(("log", f"【全市场流水】清理 {len(removed)} 份旧流水"))
        except Exception:
            pass
        self._schedule_full_tick()

    def _stop_full_tick(self):
        self._full_tick_on = False
        if self._full_tick_job:
            try:
                self.root.after_cancel(self._full_tick_job)
            except Exception:
                pass
            self._full_tick_job = None

    def _schedule_full_tick(self):
        if self._full_tick_job:
            try:
                self.root.after_cancel(self._full_tick_job)
            except Exception:
                pass
        self._full_tick_job = self.root.after(self.FULL_TICK_INTERVAL, self._full_tick_tick)

    def _full_tick_tick(self):
        self._full_tick_job = None
        if not self._full_tick_on:
            return
        try:
            import realtime_quote_v3 as rq
            in_session = rq.market_open()
        except Exception:
            in_session = True
        # 资源让步：上一轮未结束 / 手动任务 / 后台增量链路运行中，本轮跳过；关窗退出
        if (in_session and not self._full_tick_busy and not self.running
                and not self._auto_kline_running and not self.stop_flag.is_set()):
            threading.Thread(target=self._full_tick_worker, daemon=True).start()
        self._schedule_full_tick()

    def _full_tick_worker(self):
        self._full_tick_busy = True
        t0 = time.time()
        try:
            import concurrent.futures as cf
            import realtime_quote_v5 as rq5
            import tick_store_v3 as ts2
            syms = ts2.list_syms()
            if not syms:
                return
            c6 = [s[2:] for s in syms]
            batches = [c6[i:i + 120] for i in range(0, len(c6), 120)]
            qmap = {}
            with cf.ThreadPoolExecutor(max_workers=self.FULL_TICK_WORKERS) as ex:
                for q in ex.map(lambda ss: rq5.get_many(ss, timeout=6, batch=40), batches):
                    if q:
                        qmap.update(q)
            n, err = ts2.append_full(qmap)
            dt_s = time.time() - t0
            if err:
                self.queue.put(("log", f"【全市场流水】落盘失败：{err}"))
            else:
                self.queue.put(("log", f"【全市场流水】一轮 {n} 只，耗时 {dt_s:.1f}s"))
        except Exception as e:
            self.queue.put(("log", f"【全市场流水】异常：{type(e).__name__}: {e}"))
        finally:
            self._full_tick_busy = False

    # ---------- v128：挂机日线增量守护 ----------
    def _kline_guard_start(self):
        if self._kline_guard_on:
            return
        self._kline_guard_on = True
        self._schedule_kline_guard()

    def _stop_kline_guard(self):
        self._kline_guard_on = False
        if self._kline_guard_job:
            try:
                self.root.after_cancel(self._kline_guard_job)
            except Exception:
                pass
            self._kline_guard_job = None
        try:
            if self._kline_guard_proc is not None:
                self._kline_guard_proc.terminate()
        except Exception:
            pass
        self._kline_guard_proc = None

    def _schedule_kline_guard(self):
        if self._kline_guard_job:
            try:
                self.root.after_cancel(self._kline_guard_job)
            except Exception:
                pass
        self._kline_guard_job = self.root.after(self.KLINE_GUARD_INTERVAL,
                                                self._kline_guard_tick)

    def _kline_guard_tick(self):
        self._kline_guard_job = None
        if not self._kline_guard_on:
            return
        # 让步：手动任务 / 启动链路 / 上一轮守护忙 / 关窗，本轮跳过
        if (not self._kline_guard_busy and not self.running
                and not self._auto_kline_running and not self.stop_flag.is_set()):
            threading.Thread(target=self._kline_guard_worker, daemon=True).start()
        self._schedule_kline_guard()

    def _kline_guard_worker(self):
        self._kline_guard_busy = True
        try:
            prog = os.path.dirname(os.path.abspath(__file__))
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
                env[k] = "1"

            def _run(cmd, tag):
                p = subprocess.Popen(cmd, cwd=prog, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=1,
                                     creationflags=flags, env=env)
                self._kline_guard_proc = p
                summary = ""
                for raw in p.stdout:
                    line = _decode_line(raw).rstrip()
                    if line and ("待更新" in line or "全部已是最新" in line or "完成" in line
                                 or "基准" in line or "⚠" in line):
                        summary = line[-200:]
                rc = p.wait()
                self._kline_guard_proc = None
                if rc == 0:
                    self.queue.put(("log", f"【日线守护·{tag}】{summary or '增量完成'}"))
                else:
                    self.queue.put(("log", f"【日线守护·{tag}】退出码 {rc}（不阻断）"))
                return rc

            _run([sys.executable, os.path.join("tools", "update_kline_v5.py"),
                  "--workers", "6", "--days", "90"], "K线")
            # v162：守护顺带补一轮主力资金增量（stale=1，已到当日的票秒跳过）
            _run([sys.executable, os.path.join("tools", "fund_flow_backfill_v3.py"),
                  "--workers", "4", "--stale-days", "0"], "资金")
        except Exception as e:
            self.queue.put(("log", f"【日线守护】异常：{type(e).__name__}: {e}"))
        finally:
            self._kline_guard_busy = False

    # ---------- 模式联动 ----------
    def _on_mode_change(self, event=None):
        # v114：两段式已取消，所有条件均为 AND 硬门槛，不再有置灰/模式联动；保留空壳兼容旧调用
        return

    # ---------- 外观样式 ----------
    def _setup_style(self):
        try:
            self.root.configure(bg="#f2f4f7")
        except Exception:
            pass
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        btn_font = ("Microsoft YaHei", 10)
        lbl_font = ("Microsoft YaHei", 10)
        bg = "#f2f4f7"
        st.configure(".", font=lbl_font)
        st.configure("TFrame", background=bg)
        st.configure("TLabel", background=bg, font=lbl_font, foreground="#243447")
        st.configure("TButton", font=btn_font, padding=(8, 4))
        st.configure("Small.TButton", font=("Microsoft YaHei", 9), padding=(6, 2))
        # v65：停止按钮用红色高亮，避免看着像置灰；空闲/运行中都保持可点
        st.configure("Stop.TButton", font=btn_font, padding=(8, 4),
                     foreground="#b3261e", background="#fbe9e7")
        st.map("Stop.TButton", foreground=[("active", "#8c1d18"), ("pressed", "#8c1d18")],
               background=[("active", "#f6d6d2"), ("pressed", "#f2c4bf")])
        st.configure("Stop.Small.TButton", font=("Microsoft YaHei", 9), padding=(6, 2),
                     foreground="#b3261e", background="#fbe9e7")
        st.map("Stop.Small.TButton", foreground=[("active", "#8c1d18"), ("pressed", "#8c1d18")],
               background=[("active", "#f6d6d2"), ("pressed", "#f2c4bf")])
        st.configure("TCombobox", padding=3)
        st.configure("TSpinbox", padding=3)
        st.configure("TCheckbutton", background=bg, font=lbl_font)
        st.configure("TRadiobutton", background=bg, font=lbl_font)
        st.configure("TLabelframe", background=bg, bordercolor="#c9d3df", relief="solid")
        st.configure("TLabelframe.Label", background=bg,
                     font=("Microsoft YaHei", 10, "bold"), foreground="#2f5c8f")
        st.configure("Treeview", font=lbl_font, rowheight=29,
                     background="#ffffff", fieldbackground="#ffffff",
                     bordercolor="#d5dde6")
        st.configure("Treeview.Heading", font=("Microsoft YaHei", 10, "bold"),
                     background="#e8eef5", foreground="#274162", relief="flat")
        st.map("Treeview", background=[("selected", "#cfe3fa")],
               foreground=[("selected", "#1b2b3a")])
        # v88：选股页行情表独立深色行情风（参考同花顺；其它三张表仍用上面的浅色 Treeview）
        st.configure("Pick.Treeview", font=lbl_font, rowheight=27,
                     background="#15181c", fieldbackground="#15181c",
                     bordercolor="#333942")
        st.configure("Pick.Treeview.Heading", font=("Microsoft YaHei", 10, "bold"),
                     background="#2b2f36", foreground="#e8eaed", relief="flat")
        st.map("Pick.Treeview", background=[("selected", "#2b3a67")],
               foreground=[("selected", "#ffffff")])
        # v88：选股页左栏条件面板深色专用样式（Pick.* 不影响其它页签）
        _db, _dp, _df, _ds, _dborder = "#1a1d21", "#22262c", "#e6e9ed", "#9aa4af", "#333942"
        st.configure("Pick.TFrame", background=_db)
        st.configure("Pick.TLabel", background=_db, foreground=_df)
        st.configure("Pick.TLabelframe", background=_db, bordercolor=_dborder, relief="solid")
        st.configure("Pick.TLabelframe.Label", background=_db, foreground=_df,
                     font=("Microsoft YaHei", 10, "bold"))
        st.configure("Pick.TButton", font=btn_font, padding=(8, 4),
                     background=_dp, foreground=_df, bordercolor=_dborder)
        st.map("Pick.TButton", background=[("active", "#2e343c"), ("pressed", "#343b44")])
        st.configure("Pick.Small.TButton", font=("Microsoft YaHei", 9), padding=(6, 2),
                     background=_dp, foreground=_df, bordercolor=_dborder)
        st.map("Pick.Small.TButton", background=[("active", "#2e343c"), ("pressed", "#343b44")])
        # v231：醒目主按钮（蓝底白字加粗）：翻译并筛选 / 保存策略 / 我的策略
        st.configure("Pick.Primary.Small.TButton", font=("Microsoft YaHei", 9, "bold"),
                     padding=(6, 2), background="#2f6fb0", foreground="#ffffff",
                     bordercolor="#2f6fb0")
        st.map("Pick.Primary.Small.TButton",
               background=[("active", "#3d82c9"), ("pressed", "#275d96")],
               foreground=[("active", "#ffffff"), ("pressed", "#ffffff")])
        st.configure("Pick.TCombobox", padding=3, fieldbackground="#0f1215", foreground=_df)
        st.map("Pick.TCombobox",
               fieldbackground=[("readonly", "#0f1215"), ("focus", "#0f1215"),
                                ("active", "#0f1215")],
               foreground=[("readonly", _df), ("focus", _df), ("active", _df)])
        st.configure("Pick.TSpinbox", padding=3, fieldbackground="#0f1215", foreground=_df)
        st.map("Pick.TSpinbox",
               fieldbackground=[("readonly", "#0f1215"), ("focus", "#0f1215")],
               foreground=[("readonly", _df), ("focus", _df)])
        st.configure("Pick.TEntry", fieldbackground="#0f1215", foreground=_df,
                     insertcolor="#e6e9ed", insertwidth=2)
        st.configure("Pick.TPanedwindow", background=_db)

    # ---------- v99：快照池入口已撤 ----------
    def _build_snapshot_box(self, parent):
        # 选股 v87 起改走本地 K 线库全量现算截面，不再依赖「下载当日非模型快照」；
        # 旧下载链路（start_download / _do_download / _download_worker）留档不删。
        # 下面仅实例化占位变量/按钮，供旧 worker 的状态复位代码引用，不建可见控件、不 pack。
        self.date_var = tk.StringVar(value="")
        self.scope_var = tk.StringVar(value="全部")
        self.limit_var = tk.StringVar(value="300")
        self.start_var = tk.StringVar(value="1")
        self.btn_download = ttk.Button(parent, command=self.start_download)
        return None

    # ---------- 选股页：顶部 = 本地数据 + 开始/停止 ----------
    def _build_scan_bar(self, parent):
        bar = ttk.Frame(parent, padding=(10, 8, 10, 0), style="Pick.TFrame")
        # v185：撤下左侧「筛选股票」标题与右上「重刷截面」按钮（用户确认不再需要）；
        # btn_stop/btn_run 对象保留占位，仅供旧快照链路 worker 状态复位代码引用，不 pack 即不可见。
        self.btn_stop = ttk.Button(bar, text="停止", command=self.stop_scan,
                                   state="normal", style="Stop.TButton")
        self.btn_run = ttk.Button(bar, text="重刷截面", command=self._on_refresh_section,
                                   style="Pick.Small.TButton")

        # v89：本地快照池选择行已撤下——选股统一走本地 K 线库全量现算截面，不再选池。
        # local_var 变量保留，供截面页「用于选股」与旧快照链路留档代码引用；下拉/标签/按钮不再创建。
        self.local_var = tk.StringVar(value="")
        self.local_cb = None
        self.local_info = None

    # ---------- 本地数据文件 ----------
    def refresh_local_files(self):
        files = []
        if os.path.isdir(OUT_DIR):
            files = sorted(
                [f for f in os.listdir(OUT_DIR)
                 if f.lower().endswith(".csv")
                 and (f.startswith("data_") or f.startswith("scan_"))],
                reverse=True,
            )
        if self.local_cb is not None:
            self.local_cb["values"] = files
        if files and not self.local_var.get():
            self.local_var.set(files[0])
        self._update_local_info()

    def _rows_of(self, p):
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                n = sum(1 for _ in f) - 1
            return max(0, n)
        except Exception:
            return -1

    def _selected_local_file(self):
        v = self.local_var.get().strip()
        if not v:
            return None
        if os.path.exists(v):
            return v
        p = os.path.join(OUT_DIR, v)
        return p if os.path.exists(p) else None

    def _date_from_name(self, p):
        """从文件名取 8 位交易日：data_20261204_lgb.csv / scan_20261204_120000.csv 都能识别"""
        b = os.path.basename(p)
        m = re.match(r"^(?:data|scan)_(\d{8})", b)
        return m.group(1) if m else None

    def _pool_trade_date(self, p):
        """选股只认所选池文件自身的日期：优先读池内 date 列的最大值，其次文件名里的日期；
           取不到返回 None。不再拿界面上的“今天”去套池里的股票。"""
        try:
            df = pd.read_csv(p, usecols=["date"], dtype=str)
            vals = df["date"].dropna().astype(str).tolist()
            norm = [v.strip().replace("-", "").replace("/", "")[:8] for v in vals]
            norm = [v for v in norm if len(v) == 8 and v.isdigit()]
            if norm:
                return max(norm)
        except Exception:
            pass
        return self._date_from_name(p)

    def _update_local_info(self):
        if self.local_info is None:
            return
        sel = self._selected_local_file()
        if not sel:
            self.local_info.configure(text="")
            return
        n = self._rows_of(sel)
        self.local_info.configure(text=f"（该文件 {n} 条）" if n >= 0 else "")

    def pick_local_file(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择本地扫描数据", initialdir=OUT_DIR,
            filetypes=[("CSV 文件", "*.csv"), ("全部文件", "*.*")],
        )
        if p:
            self.local_var.set(p)

    # ---------- 页签骨架 ----------
    def _build_tabs(self):
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(side="top", fill="both", expand=True, padx=8, pady=(6, 4))
        self.tab_data = ttk.Frame(self.nb, padding=(10, 8))
        self.tab_pick = ttk.Frame(self.nb)
        self.tab_watch = ttk.Frame(self.nb)
        self.tab_xdata = ttk.Frame(self.nb)
        self.tab_check = ttk.Frame(self.nb)
        self.tab_stock = ttk.Frame(self.nb)
        self.tab_kline = ttk.Frame(self.nb)
        self.tab_review = ttk.Frame(self.nb)
        self.tab_verdict = ttk.Frame(self.nb)
        self.nb.add(self.tab_data, text="  数据与模型  ")
        self.nb.add(self.tab_pick, text="  选股  ")
        self.nb.add(self.tab_watch, text="  自选  ")
        self.nb.add(self.tab_xdata, text="  截面数据选股  ")
        self.nb.add(self.tab_check, text="  风险排查  ")
        self.nb.add(self.tab_stock, text="  AI 个股分析  ")
        self.nb.add(self.tab_verdict, text="  综合裁决  ")
        self.nb.add(self.tab_kline, text="  日 K 线  ")
        self.nb.add(self.tab_review, text="  AI 每日复盘  ")
        self._build_data_tab(self.tab_data)
        self._build_pick_tab(self.tab_pick)
        self._build_watch_tab(self.tab_watch)
        self._build_xdata_tab(self.tab_xdata)
        self._build_check_tab(self.tab_check)
        self._build_stock_tab(self.tab_stock)
        self._build_verdict_tab(self.tab_verdict)
        self._build_kline_tab(self.tab_kline)
        self._build_review_tab(self.tab_review)
        self._render_watchlist()
        self._refresh_watch_export_state()
        self.refresh_xdata_files(quiet=True)
        self.refresh_lb_pools(quiet=True)
        self._t_refresh_files(quiet=True)
        # v187：风险排查页默认载入当前真实自选（与自选清单同步）；旧榜单/旧存档左栏手动回看
        self._t_load_watchlist(quiet=True)
        # v197：综合裁决页默认按当前自选加载左栏（跳转送入的命中名单随后并入）
        self._vd_refresh_list()
        # 「连续在榜」页一打开就载入最近保存的那份榜单（有就载，没有就空着）
        self.lb_load_board(quiet=True)
        # 切到「截面数据」页时自动重新扫一遍 out 目录，刚打分出来的新池立刻能看到
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _on_tab_changed(self, event=None):
        sel = None
        try:
            sel = str(self.nb.select())
            self._stop_watch_rt()
            # v137：离开日K页后释放批量清单、翻页范围归默认 A 股；再回来不困在上一批票里
            if sel != str(self.tab_kline):
                self._kl_reset_nav_default()
            if sel == str(self.tab_pick):
                self._ensure_section()
            elif sel == str(self.tab_watch):
                if self._section_rows is None:
                    self._load_section_cache()
                self._render_watchlist()
                self._start_watch_rt()
            elif sel == str(self.tab_xdata):
                self.refresh_xdata_files(quiet=True)
                # v129：连续在榜已并入本页子标签，进页一并刷新池列表，空表载入最新榜单
                self.refresh_lb_pools(quiet=True)
                if not self.lb_tree.get_children():
                    self.lb_load_board(quiet=True)
            elif sel == str(self.tab_check):
                self._t_refresh_files(quiet=True)
                self._t_refresh_archive()
                if not getattr(self, "_t_rows", None):
                    self._t_load_watchlist(quiet=True)
            elif sel == str(self.tab_verdict):
                self._vd_refresh_list()
            elif sel == str(self.tab_kline):
                self._kl_auto_load_watch()
            elif sel == str(self.tab_review):
                self._rv_try_load_latest()
        except Exception:
            pass
        finally:
            # v153：无论前面分支是否抛异常，都按当前页对齐日志栏显隐，避免日志栏停在上一次被隐藏状态
            self._sync_log_visibility(sel)

    def _build_log(self):
        """底部全局状态条：替代原多行日志框，单行显示最新一条；历史留在内存备查"""
        log_box = ttk.LabelFrame(self.root, text="运行日志", padding=6)
        self._log_box = log_box
        log_box.pack(side="bottom", fill="x", padx=8, pady=(0, 6))
        self._log_history = []
        # v121：单行 Label → 只读多行 Text + 纵向滚动条，历史可上翻
        log_scroll = ttk.Scrollbar(log_box, orient="vertical")
        self.log = tk.Text(log_box, height=5, wrap="word", state="disabled",
                           font=("Microsoft YaHei", 9), foreground="#33414f",
                           background="#ffffff", yscrollcommand=log_scroll.set,
                           cursor="arrow")
        log_scroll.configure(command=self.log.yview)
        log_scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _sync_log_visibility(self, sel=None):
        """v153：仅「数据与模型」「风险排查」两页保留底部全局日志栏，其余页签隐藏。
        显示时重排 pack 顺序：先给日志栏分底部固定高度，再让 Notebook 占剩余，
        避免 expand 的主面板在日志栏 forget 后重新 pack 时把它压成 0 高度；
        各页内部专属状态栏（个股分析 / 复盘等）不受影响。"""
        try:
            box = getattr(self, "_log_box", None)
            if box is None:
                return
            if sel is None:
                try:
                    sel = str(self.nb.select())
                except Exception:
                    return
            keep = {str(self.tab_data), str(self.tab_check)}
            if sel in keep:
                if not box.winfo_manager():
                    # 先让主面板让位，日志栏按底部固定高度入列，再把主面板铺回剩余空间
                    self.nb.pack_forget()
                    box.pack(side="bottom", fill="x", padx=8, pady=(0, 6))
                    self.nb.pack(side="top", fill="both", expand=True, padx=8, pady=(6, 4))
            elif box.winfo_manager():
                box.pack_forget()
        except Exception:
            pass

    # ---------- 页签一：数据与模型 ----------
    def _build_data_tab(self, parent):
        parent.columnconfigure(0, weight=0)
        parent.columnconfigure(1, weight=1)

        # v64：数据源下拉 + 停止按钮移到本页右上侧（选股页的停止仍留在选股页，不动）
        head = ttk.Frame(parent)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        self.btn_stop_snap = ttk.Button(head, text="停止", style="Stop.Small.TButton",
                                        command=self.stop_scan, state="normal")
        self.btn_stop_snap.pack(side="right", padx=(4, 0))
        self.source_var = tk.StringVar(value=SOURCES[1])   # 默认新浪
        ttk.Combobox(head, textvariable=self.source_var, values=SOURCES,
                     width=10, state="readonly").pack(side="right", padx=(4, 10))
        ttk.Label(head, text="数据源").pack(side="right")

        col = ttk.Frame(parent)
        col.grid(row=1, column=0, sticky="nw")

        upd_box = ttk.LabelFrame(col, text="数据更新（拉K线 → 打分出池）", padding=8)
        upd_box.pack(side="top", fill="x", pady=(0, 10))
        upd_row = ttk.Frame(upd_box)
        upd_row.pack(side="top", fill="x")
        self.btn_pipe_all = ttk.Button(upd_row, text="一键更新全部", style="Small.TButton",
                                       command=lambda: self.start_pipeline(None))
        self.btn_pipe_all.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_pipe_kline = ttk.Button(upd_row, text="只拉K线", style="Small.TButton",
                                         command=lambda: self.start_pipeline("kline"))
        self.btn_pipe_kline.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_pipe_score = ttk.Button(upd_row, text="只打分", style="Small.TButton",
                                         command=lambda: self.start_pipeline("score"))
        self.btn_pipe_score.pack(side="left", fill="x", expand=True)
        upd_row2 = ttk.Frame(upd_box)
        upd_row2.pack(side="top", fill="x", pady=(4, 0))
        self.btn_pipe_full = ttk.Button(upd_row2, text="全量补K线（5年）", style="Small.TButton",
                                        command=lambda: self.start_pipeline("full"))
        self.btn_pipe_full.pack(side="left")
        ttk.Label(upd_row2, text="  补全 5 年历史用；本地已到最新的股票自动跳过",
                  foreground="#7a8794").pack(side="left")
        upd_row3 = ttk.Frame(upd_box)
        upd_row3.pack(side="top", fill="x", pady=(4, 0))
        self.btn_pipe_fund = ttk.Button(upd_row3, text="补全量资金", style="Small.TButton",
                                        command=lambda: self.start_pipeline("fund"))
        self.btn_pipe_fund.pack(side="left")
        ttk.Label(upd_row3, text="  全市场逐只补主力资金库（新浪 MoneyFlow），约 5 分钟；已最新自动跳过",
                  foreground="#7a8794").pack(side="left")
        ttk.Label(upd_box, text="一键 = 增量补K线 → 模型打分 → 生成 data_*_lgb.csv",
                  foreground="#7a8794").pack(side="top", anchor="w", pady=(4, 0))

        upd_row4 = ttk.Frame(upd_box)
        upd_row4.pack(side="top", fill="x", pady=(4, 0))
        self.btn_test = ttk.Button(upd_row4, text="自检", style="Small.TButton",
                                   command=self.self_test)
        self.btn_test.pack(side="left")
        ttk.Label(upd_row4, text="  探测当前数据源能否取到行情（诊断用，不下载快照）",
                  foreground="#7a8794").pack(side="left")

        # v99：快照池（下载当日非模型快照）入口已撤；此行仅实例化占位变量/按钮供旧留档链路引用，不展示
        self._build_snapshot_box(head)

        tr_box = ttk.LabelFrame(col, text="训练模型（本地 K 线重建面板 → 样本 → 训练）",
                                padding=8)
        tr_box.pack(side="top", fill="x")
        tr_row = ttk.Frame(tr_box)
        tr_row.pack(side="top", fill="x")
        ttk.Label(tr_row, text="当前模型").pack(side="left")
        self.model_var = tk.StringVar()
        self.model_cb = ttk.Combobox(tr_row, textvariable=self.model_var, width=30,
                                     state="readonly")
        self.model_cb.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.model_cb.bind("<<ComboboxSelected>>", lambda e: self._on_model_pick())
        self.btn_model_refresh = ttk.Button(tr_row, text="刷新", width=5,
                                            style="Small.TButton",
                                            command=self._refresh_model_list)
        self.btn_model_refresh.pack(side="left", padx=(0, 4))
        self.btn_train = ttk.Button(tr_row, text="训练模型", style="Small.TButton",
                                    command=lambda: self.start_pipeline("train"))
        self.btn_train.pack(side="left")
        self._model_files = []
        ttk.Label(tr_box, text="默认用最新模型；训练完自动切到新模型。"
                               "换模型只影响打分，不回溯历史结果",
                  foreground="#7a8794").pack(side="top", anchor="w", pady=(4, 0))
        ttk.Label(tr_box, text="训练前自动备份 rank_model.txt / train_meta.json；"
                               "面板旧的保留为 train_panel_prev.csv",
                  foreground="#7a8794").pack(side="top", anchor="w", pady=(2, 0))

        cyc_row = ttk.Frame(tr_box)
        cyc_row.pack(side="top", fill="x", pady=(6, 0))
        ttk.Label(cyc_row, text="周期").pack(side="left")
        self.cyc_var = tk.StringVar(value="每 7 天")
        self.cyc_cb = ttk.Combobox(cyc_row, textvariable=self.cyc_var, width=8,
                                   state="readonly",
                                   values=["关闭", "每 7 天", "每 14 天", "每 30 天"])
        self.cyc_cb.pack(side="left", padx=(4, 8))
        self.cyc_cb.bind("<<ComboboxSelected>>", lambda e: self._on_cyc_change())
        ttk.Label(cyc_row, text="到期").pack(side="left")
        self.cyc_mode_var = tk.StringVar(value="仅提醒")
        self.cyc_mode_cb = ttk.Combobox(cyc_row, textvariable=self.cyc_mode_var, width=9,
                                        state="readonly",
                                        values=["仅提醒", "自动训练"])
        self.cyc_mode_cb.pack(side="left", padx=4)
        self.cyc_mode_cb.bind("<<ComboboxSelected>>", lambda e: self._on_cyc_change())
        self.train_state_lbl = ttk.Label(tr_box, text="", foreground="#5b6b80",
                                         font=("Microsoft YaHei", 9))
        self.train_state_lbl.pack(side="top", anchor="w", pady=(4, 0))

        # v179：策略级回测（2b）——后台子进程跑 strategy_backtest_v1，报告落 out\backtest\strategy
        bt_row = ttk.Frame(tr_box)
        bt_row.pack(side="top", fill="x", pady=(6, 0))
        self.btn_backtest = ttk.Button(bt_row, text="跑策略回测", style="Small.TButton",
                                       command=self._start_backtest)
        self.btn_backtest.pack(side="left")
        self.btn_bt_report = ttk.Button(bt_row, text="回看回测报告", style="Small.TButton",
                                         command=self._open_backtest_report)
        self.btn_bt_report.pack(side="left", padx=(6, 0))
        self.bt_state_lbl = ttk.Label(bt_row, text="", foreground="#5b6b80",
                                      font=("Microsoft YaHei", 9))
        self.bt_state_lbl.pack(side="left", padx=(8, 0))
        ttk.Label(tr_box, text="Top20 / 10 日轮动，扣佣金印花税滑点；分段看样本内·验证·样本外胜率/盈亏比/回撤/超额",
                  foreground="#7a8794").pack(side="top", anchor="w", pady=(2, 0))

        # 右侧说明区：把数据流和日常顺序写清楚，免得再问「训练是不是要下K线」
        hint = ttk.LabelFrame(parent, text="这一页管什么", padding=12)
        hint.grid(row=1, column=1, sticky="nw", padx=(18, 0))
        tk.Label(hint, justify="left", anchor="w", bg="#f2f4f7",
                 font=("Microsoft YaHei", 9), fg="#33414f", wraplength=460,
                 text=(
                     "① 数据更新：补 K 线、用模型打分出池（全部走子进程，日志在窗口底部）\n"
                     "② 自检：探测当前数据源能否取到行情（诊断用，不下载快照）\n"
                     "③ 训练模型：本地 K 线 → 训练面板 → 训练样本 → 模型，全程不联网\n\n"
                     "日常顺序：只拉K线 → 训练模型（低频）→ 只打分 → 切到「选股」页签筛股\n"
                     "「一键更新全部」= 只拉K线 + 只打分（不训练，用当前模型）\n"
                     "选股页只负责：选本地池 + 条件 + 开始选股 + 结果\n\n"
                     "训练三步：\n"
                     "  · 重建面板 out\\train_panel.csv（5~10 分）\n"
                     "  · 造样本 out\\train_sample.csv（30~120 分）\n"
                     "  · LightGBM 训练 rank_model.txt（5~10 分）\n"
                     "训练前自动备份模型与 meta；失败不会破坏现有模型"
                 )).pack(side="top", anchor="w")

    # ---------- 页签：自选（v98，固定清单，同花顺深色行情表）----------
    def _build_watch_tab(self, parent):
        top = ttk.Frame(parent, style="Pick.TFrame")
        top.pack(side="top", fill="x", padx=8, pady=(6, 4))
        self.watch_title = ttk.Label(top, text="自选：共 0 只",
                                     font=("Microsoft YaHei", 12, "bold"),
                                     foreground="#e6e9ed", style="Pick.TLabel")
        self.watch_title.pack(side="left")
        ttk.Label(top, text="点表头排序｜单击选中，Ctrl/Shift/拖拽框选，双击→日K线｜右键批量：分析 / 排查 / K线 / 因子 / 移出",
                  foreground="#9aa4af", style="Pick.TLabel",
                  font=("Microsoft YaHei", 8)).pack(side="left", padx=(8, 0))
        self.btn_watch_export = ttk.Button(top, text="⬇ 导出同花顺",
                                          command=self.export_ths_codes, state="disabled",
                                          style="Pick.Small.TButton")
        self.btn_watch_export.pack(side="right", padx=(0, 6))
        ttk.Button(top, text="刷新", command=self._render_watchlist,
                   style="Pick.Small.TButton").pack(side="right", padx=(0, 6))

        wrap = ttk.Frame(parent, style="Pick.TFrame")
        wrap.pack(side="top", fill="both", expand=True, padx=8, pady=(0, 6))
        self.watch_table = PickTable(wrap, WATCH_COLS,
                                     on_head=self._on_watch_head,
                                     on_double=self._watch_row_click,
                                     on_right=self._watch_row_right,
                                     multi_select=True,
                                     frozen_cols=WATCH_FROZEN,
                                     left_cols=WATCH_LEFT)
        self.watch_table.pack(side="left", fill="both", expand=True)
        self._watch_rows = []
        self._watch_sort_col, self._watch_sort_rev = "pct_chg", False

    def _watch_section_map(self):
        m = {}
        for r in (self._section_rows or []):
            c = self._plain_code(r.get("code") or r.get("sym"))
            if c:
                m[c] = r
        return m

    def _code_from_filename(self, fn):
        """从存档文件名（如 sh600993_马应龙_20261209_122341.txt）提取 6 位代码：
        去市场前缀后取首段，再取前 6 位数字；避免末 6 位落到时间戳上。"""
        stem = os.path.splitext(str(fn or ""))[0].lower()
        for p in ("sh.", "sz.", "bj.", "sh", "sz", "bj"):
            if stem.startswith(p):
                stem = stem[len(p):]
                break
        head = re.split(r"[_\-\s]", stem)[0]
        digits = "".join(ch for ch in head if ch.isdigit())
        return digits[:6].zfill(6) if digits else ""

    def _watch_status_sets(self):
        """v134：以本地存档为准，返回 (已AI分析集合, 已风险排查集合)，均为 6 位代码。"""
        ai, risk = set(), set()
        d1 = os.path.join(OUT_DIR, "个股分析")
        if os.path.isdir(d1):
            for fn in os.listdir(d1):
                if fn.lower().endswith(".json"):
                    c6 = None
                    try:
                        with open(os.path.join(d1, fn), encoding="utf-8") as f:
                            payload = json.load(f)
                        c6 = self._plain_code(payload.get("code") or payload.get("sym"))
                    except Exception:
                        c6 = None
                    if not c6:
                        c6 = self._code_from_filename(fn)
                else:
                    c6 = self._code_from_filename(fn)
                if c6:
                    ai.add(c6)
        d2 = RISK_DIR
        if os.path.isdir(d2):
            for fn in os.listdir(d2):
                if not fn.lower().endswith(".json"):
                    continue
                try:
                    with open(os.path.join(d2, fn), encoding="utf-8") as f:
                        payload = json.load(f)
                    for r in (payload.get("rows") or []):
                        cc = self._plain_code(r if isinstance(r, str)
                                               else r.get("code") or r.get("sym"))
                        if cc:
                            risk.add(cc)
                    for c in (payload.get("scan") or {}).keys():
                        cc = self._plain_code(c)
                        if cc:
                            risk.add(cc)
                except Exception:
                    pass
        return ai, risk

    def _render_watchlist(self):
        if not hasattr(self, "watch_table"):
            return
        watch = self._watchlist_read()
        sec = self._watch_section_map()
        ai_set, risk_set = self._watch_status_sets()
        # 自选表回截面补全的字段口径，跟随主表 PICK_COLS 全部数据列（剔除序号列），
        # 再并入打分/因子扩展列；不再手写白名单，避免主表加列后自选表漏显「—」
        sec_keys = {k for k, _, _ in PICK_COLS if k != "seq"} | {
            "score", "lgb_pct", "smooth", "dd20", "upvol", "bias20",
            "cmf20", "fund5", "ret20", "kj_ok"}
        recs = []
        for w in watch:
            c6 = self._plain_code(w["代码"]) or w["代码"]
            rec = {"code": c6, "name": w.get("名称", ""),
                   "industry": w.get("行业", ""), "close": w.get("现价", "")}
            s = sec.get(c6)
            if s:
                for k in sec_keys:
                    if k in s and s[k] is not None:
                        rec[k] = s[k]
            rec["ai_done"] = "✓" if c6 in ai_set else "✗"
            rec["risk_done"] = "✓" if c6 in risk_set else "✗"
            recs.append(rec)
        self._watch_rows = self._sort_watch(recs)
        self.watch_table.render(self._watch_rows, self._fmt_pick_cell)
        self.watch_table.set_sort(self._watch_sort_col, self._watch_sort_rev)
        self.watch_title.configure(text=f"自选：共 {len(self._watch_rows)} 只")
        self._refresh_watch_export_state()

    def _sort_watch(self, rows):
        col, rev = self._watch_sort_col, self._watch_sort_rev

        def keyf(r):
            v = r.get(col)
            if col in self._PICK_NUM_COLS:
                try:
                    return (0, float(v))
                except Exception:
                    return (1, 0.0)
            return (0, str(v if v is not None else ""))

        return sorted(rows, key=keyf, reverse=rev)

    def _on_watch_head(self, key):
        if key == "seq":
            return
        if self._watch_sort_col == key:
            self._watch_sort_rev = not self._watch_sort_rev
        else:
            self._watch_sort_col = key
            self._watch_sort_rev = key not in ("code", "name", "industry")
        self._watch_rows = self._sort_watch(self._watch_rows)
        self.watch_table.render(self._watch_rows, self._fmt_pick_cell)
        self.watch_table.set_sort(self._watch_sort_col, self._watch_sort_rev)

    def _watch_row_click(self, idx):
        code = self.watch_table.row_code(idx)
        if code:
            self.goto_kline(code, "watch")

    def _watch_selected_pairs(self):
        """当前选中的 (code6, name) 列表；多选集合优先，回退到主选中行。"""
        pairs = []
        for i in self.watch_table.selected_indices():
            if 0 <= i < len(self._watch_rows):
                r = self._watch_rows[i]
                c6 = self._plain_code(r.get("code", ""))
                if c6:
                    pairs.append((c6, r.get("name", "")))
        return pairs

    def _watch_row_right(self, idx, x, y):
        pairs = self._watch_selected_pairs()
        if not pairs and 0 <= idx < len(self._watch_rows):
            r = self._watch_rows[idx]
            pairs = [(self._plain_code(r.get("code", "")), r.get("name", ""))]
        if not pairs:
            return
        codes = [p[0] for p in pairs]
        n = len(pairs)
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label=f"AI 个股分析（{n} 只）",
                       command=lambda: self.goto_stock_many(pairs))
        m.add_command(label=f"风险排查（{n} 只）",
                       command=lambda: self.goto_risk_many(pairs))
        m.add_command(label=f"在 K 线页打开（{n} 只）",
                       command=lambda: self.goto_kline_many(codes))
        m.add_command(label="查看因子",
                       command=lambda: self._show_factors_code(codes[0]))
        m.add_separator()
        m.add_command(label=f"移出自选（{n} 只）",
                       command=lambda: self._watch_remove_many(codes))
        try:
            m.tk_popup(x, y)
        except Exception as e:
            self.log_line(f"右键菜单失败：{type(e).__name__}: {e}")
        finally:
            try:
                m.grab_release()
            except Exception:
                pass

    def _watch_remove_many(self, codes):
        codes = [self._plain_code(c) for c in codes if self._plain_code(c)]
        if not codes:
            return
        if not messagebox.askyesno("移出自选", f"把选中的 {len(codes)} 只移出自选清单？"):
            return
        for c in codes:
            self._watchlist_remove(c)
        self.log_line(f"已移出自选 {len(codes)} 只")
        self._render_watchlist()

    def _watch_remove(self, code):
        self._watch_remove_many([code])

    def _refresh_watch_tab(self):
        if hasattr(self, "watch_table"):
            try:
                self._render_watchlist()
            except Exception:
                pass

    # ---------- 页签二：选股 ----------
    def _build_pick_tab(self, parent):
        self._build_scan_bar(parent)

        body = ttk.PanedWindow(parent, orient="horizontal", style="Pick.TPanedwindow")
        body.pack(side="top", fill="both", expand=True, padx=8, pady=(2, 6))

        left = ttk.Frame(body, padding=(0, 0, 10, 0), style="Pick.TFrame")
        body.add(left, weight=0)

        # v88：模式/条件/预设整套内联左栏（不再弹独立窗口）；历史方案列表界面入口取消，
        # 旧 save/load/delete 代码与 history 文件保留留档，不再从主界面进入。
        self._cond_win = None
        self._build_cond_dialog(left)
        # v124：取消匿名记忆的启动自动恢复；未载入命名组合方案时直接用内置默认条件。
        # _restore_cond_state / _save_cond_state 方法体留档但不再被调用。
        self._update_cond_summary()



        right = ttk.Frame(body, style="Pick.TFrame")
        body.add(right, weight=1)

        title_bar = ttk.Frame(right, style="Pick.TFrame")
        title_bar.pack(side="top", fill="x", pady=(0, 6))
        self.result_title = ttk.Label(title_bar, text="筛选结果：共 0 只",
                                      font=("Microsoft YaHei", 12, "bold"),
                                      foreground="#e6e9ed", style="Pick.TLabel")
        self.result_title.pack(side="left")
        ttk.Label(title_bar, text="点表头可升/降序排序｜单击行→日K线",
                  foreground="#9aa4af", style="Pick.TLabel",
                  font=("Microsoft YaHei", 8)).pack(side="left", padx=(8, 0))
        # 右上角：导出同花顺自选（纯代码 txt）+ 保存自选名单到本地目录（结果出来后才可点）
        self.btn_ths_top = ttk.Button(title_bar, text="⬇ 导出同花顺自选",
                                      command=self.export_ths_codes, state="disabled",
                                      style="Pick.Small.TButton")
        self.btn_ths_top.pack(side="right", padx=(0, 6))
        self.btn_export_top = ttk.Button(title_bar, text="⭐ 保存自选",
                                         command=self.save_watchlist, state="disabled",
                                         style="Pick.Small.TButton")
        self.btn_export_top.pack(side="right", padx=(0, 6))
        # v181：当前命中名单批量送综合裁决（候选并入裁决页；未跑 AI/排查的显示待补门控）
        self.btn_verdict_top = ttk.Button(title_bar, text="⚖ 送综合裁决",
                                          command=self.goto_verdict, state="disabled",
                                          style="Pick.Small.TButton")
        self.btn_verdict_top.pack(side="right", padx=(0, 6))

        # v122：结果区左上角第二行——当前勾上的选股条件摘要（随结果/条件变更刷新）
        cond_bar = ttk.Frame(right, style="Pick.TFrame")
        cond_bar.pack(side="top", fill="x", pady=(0, 4))
        self.result_cond_lbl = ttk.Label(cond_bar, text="",
                                         foreground="#9aa4af", style="Pick.TLabel",
                                         font=("Microsoft YaHei", 9), wraplength=720,
                                         justify="left")
        self.result_cond_lbl.pack(side="left")
        self._refresh_result_cond()

        table_wrap = ttk.Frame(right, style="Pick.TFrame")
        table_wrap.pack(side="top", fill="both", expand=True)

        # v89：行情表改为 Canvas 自绘组件（逐格分色），内部自带表头/滚动条/选中/右键
        self.pick_table = PickTable(table_wrap, PICK_COLS,
                                    on_head=self._on_pick_head,
                                    on_click=self._pick_row_click,
                                    on_right=self._pick_row_right)
        self.pick_table.pack(side="left", fill="both", expand=True)
        self.tree = self.pick_table   # 别名：兼容旧快照链路留档代码的 delete/insert 调用

    # ---------- v87：本地 K 线全量截面 + 即时筛选 + 盘中批量刷新 ----------
    def _on_refresh_section(self):
        """手动按钮：用当前本地 K 线库重新现算全量截面并即时重筛。"""
        if self._section_loading:
            self.log_line("截面正在后台重算，请稍候…")
            return
        self._ensure_section()

    def _section_cache_path(self):
        return os.path.join(OUT_DIR, "scan_section.json")

    def _ensure_section(self):
        """进选股页：先吃本地截面缓存秒开；后台异步重算全量截面。"""
        if self._section_rows is None:
            self._load_section_cache()
        if self._section_rows is not None:
            # 已预载（如先在自选页吃过缓存）也要按当前条件重筛上屏，避免进页空表
            self._filter_section()
            self._start_pick_rt()   # v90：吃缓存秒开即启动盘中刷新，不必等后台重算回调
        # v165：自动链路截面子进程在跑时，内存 worker 让路，不重复现算/双写；
        # 待子进程写完磁盘缓存，由 section_auto_done 事件回主线程重读上屏。
        if not self._section_loading and not self._section_auto_busy:
            self._section_loading = True
            threading.Thread(target=self._section_worker, daemon=True).start()

    # v162：旧截面缓存（v5 产物）估值五字段全空，识别后触发后台 v6 重算，不一直判灰
    _SECTION_VAL_FIELDS = ("pe_ttm", "pb", "total_mv_yi", "circ_mv_yi", "float_ratio")

    def _section_is_stale(self, rows):
        """估值五字段覆盖率全为 0 → 旧 schema 缓存（v6 估算字段未进表），判过期。"""
        if not rows:
            return False
        n = len(rows)
        for f in self._SECTION_VAL_FIELDS:
            if any(_known(r, f) for r in rows):
                return False
        return True

    def _archive_bad_section(self, p):
        """v165：损坏缓存移入隔离目录，避免下次进页再次读坏、反复空表。"""
        try:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            dst = os.path.join(SECTION_BAD_DIR, f"scan_section_bad_{ts}.json")
            os.replace(p, dst)
            self.log_line(f"截面缓存已损坏并隔离到 out\\截面缓存归档\\，后台重算后覆盖")
        except Exception:
            pass

    def _load_section_cache(self):
        p = self._section_cache_path()
        if not os.path.exists(p):
            return
        rows = None
        rescued = False
        try:
            with open(p, encoding="utf-8") as f:
                obj = json.load(f)
            rows = obj.get("rows") if isinstance(obj, dict) else obj
        except Exception:
            # v165：整份解码失败（曾被双写穿插），按记录段尽力抢救；救不出再隔离坏档
            try:
                raw = open(p, "rb").read().decode("utf-8", errors="ignore")
                rows = _rescue_section_rows(raw)
                rescued = bool(rows)
            except Exception:
                rows = None
        if isinstance(rows, list) and rows:
            self._section_rows = rows
            self._section_stale = self._section_is_stale(rows)
            if rescued:
                self.log_line(f"截面缓存损坏，已抢救 {len(rows)} 只，后台重算后自动覆盖")
            self._refresh_cond_availability()
        else:
            self._section_rows = None
            self._archive_bad_section(p)

    def _section_worker(self):
        # v165：双重保险——自动链路截面子进程在跑时不重复现算/双写，交回包事件处理
        if self._section_auto_busy:
            self._section_loading = False
            return
        try:
            import scan_kline_v14 as sk
            rows = sk.build_section()
            try:
                _atomic_write_json(self._section_cache_path(),
                                   {"schema": 6, "rows": rows})
            except Exception:
                pass
            self.queue.put(("section", rows))
        except Exception as e:
            self.queue.put(("section_err", f"截面现算失败：{type(e).__name__}: {e}"))

    def _apply_section(self, rows):
        self._section_loading = False
        self._section_rows = rows or []
        self._section_stale = self._section_is_stale(self._section_rows)
        _SEQ_CLOSE_CACHE.clear()   # v194：截面刷新后清日线序列缓存，避免沿用旧收盘
        self.log_line(f"本地 K 线截面：{len(self._section_rows)} 只")
        self._refresh_cond_availability()
        self._filter_section()
        self._start_pick_rt()
        self._refresh_watch_tab()

    def _schedule_pick_rescan(self):
        """条件变化防抖 1 秒后重筛；截面未就绪则等截面回调再筛。"""
        if self._pick_rescan_job:
            try:
                self.root.after_cancel(self._pick_rescan_job)
            except Exception:
                pass
        self._pick_rescan_job = self.root.after(1000, self._filter_section)

    def _filter_section(self):
        if self._section_rows is None:
            return
        # v232：判定是否输入了条件（界面勾选 + AI 扩展直筛 + AI 序列派生）；
        # v233：「所有A股/全部」这类全市场意图也算有效输入，放行列出全部截面；纯空白才拦截。
        n, _kj = self._cond_on_count()
        has_nl = bool(getattr(self, "_nl_extra", {})) or bool(getattr(self, "_nl_seq", {}))
        all_mkt = bool(getattr(self, "_all_market", False))
        if n <= 0 and not has_nl and not all_mkt:
            self.results = []
            self.pick_table.set_empty_text("暂无相关选股结果，请重新输入条件")
            self._render_pick()
            return
        try:
            conds = self.gather_conditions()
        except Exception:
            if has_nl or all_mkt:
                conds = {}          # 仅 AI 条件 / 全市场意图：界面门槛留空，靠 extra/seq 或全量放行
            else:
                # 阈值非法 / 条件解析失败：同样不列全市场，按空结果 + 提示处理
                self.results = []
                self.pick_table.set_empty_text("条件有误，请重新输入条件")
                self._render_pick()
                return
        gate = gate_conds(conds)
        groups = self._collect_groups() if self.cond_group_vars else {}
        has_or = any(groups.get(k) for k in gate)
        try:
            ddcap = float(self.ddcap_var.get())
        except Exception:
            ddcap = 0.0
        # v245：日K买点必须逐票读本地K线回查；先按非回查门槛收敛候选，
        # 未回查的交后台线程补字段，回包后再完整判定；不含这类条件时维持内存直筛。
        recheck_keys = set(KJ_KEYS)
        need_kj = any(k in gate for k in KJ_KEYS)
        base_gate = {k: v for k, v in gate.items() if k not in recheck_keys}

        def _pass_base(m):
            try:
                if has_or:
                    matched = {k: pass_cond(m, {k: v}) for k, v in base_gate.items()}
                    return ss.aggregate_gate(matched, groups)
                return pass_cond(m, base_gate)
            except Exception:
                return False

        cand = []
        for m in self._section_rows:
            if m.get("close") is None:
                continue
            if not _pass_base(m):
                continue
            if ddcap and _known(m, "dd20") and m["dd20"] < ddcap:
                continue
            if not pass_extra(m, getattr(self, "_nl_extra", {})):
                continue
            if not pass_seq(m, getattr(self, "_nl_seq", {})):
                continue
            cand.append(m)

        if need_kj:
            def _recheck_done(m):
                if need_kj and not m.get("_kj_checked"):
                    return False
                return True

            pending = [m for m in cand if not _recheck_done(m)]
            if pending:
                if not self._section_recheck_busy:
                    self._section_recheck_busy = True
                    self.log_line(f"买点回查：{len(pending)} 只候选读本地K线算字段…")
                    _fallback_date = self.date_var.get().strip()
                    threading.Thread(
                        target=self._section_recheck_worker,
                        args=(pending, need_kj, _fallback_date),
                        daemon=True,
                    ).start()
                # v246：回查进行中先把过了非回查门槛的候选上屏打底，避免长时间空表被误认为卡死；
                # 回包后本方法被再次调用，终判 hits 收紧覆盖。
                self.results = self._sort_results(cand)
                self._render_pick()
                self.log_line(f"买点回查中：先列候选 {len(cand)} 只，回查完成后自动按条件收紧…")
                return  # 回查线程在跑，等回包再完整判定，避免重复读文件

        hits = []
        for m in cand:
            try:
                if has_or:
                    matched = {k: pass_cond(m, {k: v}) for k, v in gate.items()}
                    ok = ss.aggregate_gate(matched, groups)
                else:
                    ok = pass_cond(m, gate)
            except Exception:
                ok = False
            if ok:
                hits.append(m)

        # v186：五组手工打分已移除，命中名单按默认列（涨幅%）排序；模型分 lgb_score 仍在右键因子弹窗
        hits = self._sort_results(hits)
        # v89：去掉「取前 N」截断，结果列表保留全部命中，标题显示实际总量
        self.results = hits
        self._render_pick()

    def _section_recheck_worker(self, pending, need_kj, fallback_date=""):
        """v245：后台逐票读本地K线，补日K买点字段并写回截面行；完成后回主线程重筛。
        注意：本方法跑在后台线程，禁止读取任何 tkinter 变量；日期由主线程取值经参数传入。"""
        t0 = time.time()
        try:
            kjf = None
            if need_kj:
                try:
                    import kj_cond_v2 as kjf
                except Exception as _e:
                    self.queue.put(("log", f"日K买点模块不可用（{_e}），相关条件按缺数据跳过"))

            miss_kj = 0
            total = len(pending)
            for j, m in enumerate(pending, start=1):
                if self.stop_flag.is_set():
                    break
                code = m.get("code") or m.get("sym") or ""
                date_s = m.get("date") or fallback_date
                if need_kj:
                    if kjf is not None:
                        try:
                            f = kjf.from_local(code, date_s)
                        except Exception:
                            f = {}
                        if f:
                            m.update(f)
                        else:
                            m["kj_ok"] = False
                            miss_kj += 1
                        m["_kj_checked"] = True
                    # kjf 不可用：不打标，pass_cond 按缺数据跳过、不剔票（与旧链路口径一致）
                if j % 200 == 0:
                    self.queue.put(("log", f"  回查 {j}/{total}"))
            self.queue.put(("log",
                f"买点回查完成：候选 {total} 只，缺买点 {miss_kj} 只，用时 {time.time() - t0:.1f} 秒"))
        except Exception as _e:
            self.queue.put(("log", f"买点回查异常：{type(_e).__name__}: {_e}"))
        finally:
            # 无论成功/异常都回包，避免忙标志卡住、结果表一直不刷新
            self.queue.put(("section_recheck_done", None))

    _PICK_NUM_COLS = {"close", "chg", "pct_chg", "volume", "amount",
                      "amount_yi", "turnover", "vol_ratio", "ret20", "amplitude",
                      "open", "high", "low", "prev_close"}

    def _sort_results(self, rows):
        """按当前排序列排序；数值列按数值、文本列按字符串；取不到值的排末尾。"""
        col, rev = self._pick_sort_col, self._pick_sort_rev

        def keyf(r):
            v = r.get(col)
            if col in self._PICK_NUM_COLS:
                try:
                    return (0, float(v))
                except Exception:
                    return (1, 0.0)
            return (0, str(v if v is not None else ""))

        return sorted(rows, key=keyf, reverse=rev)

    def _on_pick_head(self, key):
        """表头点击：同列反转升降序，换列则文本升序 / 数值降序，类同花顺。"""
        if key == "seq":
            return
        if self._pick_sort_col == key:
            self._pick_sort_rev = not self._pick_sort_rev
        else:
            self._pick_sort_col = key
            self._pick_sort_rev = key not in ("code", "name", "industry")
        self.results = self._sort_results(self.results)
        self._render_pick()
        self._refresh_pick_headings()

    def _refresh_pick_headings(self):
        try:
            self.pick_table.set_sort(self._pick_sort_col, self._pick_sort_rev)
        except Exception:
            pass

    def _render_pick(self):
        self.pick_table.render(self.results, self._fmt_pick_cell)
        self.pick_table.set_sort(self._pick_sort_col, self._pick_sort_rev)
        self.result_title.configure(text=f"筛选结果：共 {len(self.results)} 只")
        # v232：有结果清空占位；无结果保留拦截分支提示，否则补默认无命中文案
        if self.results:
            self.pick_table.set_empty_text("")
        elif not self.pick_table.empty_text:
            self.pick_table.set_empty_text("暂无符合条件的选股结果")
        self._refresh_result_cond()
        self.set_export_state("normal" if self.results else "disabled")

    @staticmethod
    def _pick_tag(r, i):
        pct = r.get("pct_chg")
        try:
            if pct is not None and pct == pct:
                if pct > 0:
                    return "up"
                if pct < 0:
                    return "down"
        except Exception:
            pass
        return "even" if i % 2 else "odd"

    def _fmt_pick_cell(self, r, key, i=0):
        if key == "seq":
            return str(i + 1)
        # 昨收：旧缓存未存 prev_close，用现价−涨跌额反推兜底
        if key == "prev_close":
            v = r.get("prev_close")
            if v is None or (isinstance(v, float) and v != v):
                close, chg = r.get("close"), r.get("chg")
                if close is not None and chg is not None:
                    try:
                        v = float(close) - float(chg)
                    except Exception:
                        v = None
            if v is None or (isinstance(v, float) and v != v):
                return "—"
            try:
                return f"{float(v):.2f}"
            except Exception:
                return str(v)
        v = r.get(key)
        if v is None or (isinstance(v, float) and v != v):
            return "—"
        if key == "volume":
            try:
                hands = float(v) / 100.0
                return f"{hands/10000:.2f}万手" if hands >= 10000 else f"{hands:.0f}"
            except Exception:
                return "—"
        if key == "amount_yi":
            try:
                return f"{float(v):.2f}亿"
            except Exception:
                return str(v)
        if key in ("net_profit_yi", "total_mv_yi"):
            try:
                return f"{float(v):.2f}亿"
            except Exception:
                return str(v)
        if key in ("close", "chg", "pct_chg", "turnover", "vol_ratio",
                   "open", "high", "low", "amplitude",
                   "roe", "gross_margin", "revenue_yoy", "profit_yoy",
                   "pe_ttm", "pb",
                   "rsi14", "macd_hist", "kdj_j", "boll_pos", "vol20_ann",
                   "gap_pct", "price_pos_250", "pe_pctile", "pb_pctile"):
            try:
                return f"{float(v):.2f}"
            except Exception:
                return str(v)
        # 金额亿列：列名已带「亿」、数值口径为亿，统一两位小数，不重复加后缀
        if key in ("rzye_yi", "lhb_net_buy_yi", "release_mv_yi"):
            try:
                return f"{float(v):.2f}"
            except Exception:
                return str(v)
        # 兜底：其它浮点一律两位小数，避免裸长浮点挤在一起
        if isinstance(v, float):
            try:
                if v != v:
                    return "—"
                return f"{v:.2f}"
            except Exception:
                return str(v)
        return v

    # ---- 盘中批量刷新当前命中名单 ----
    def _start_pick_rt(self):
        self._pick_rt_on = True
        self._schedule_pick_rt()

    def _stop_pick_rt(self):
        self._pick_rt_on = False
        if self._pick_rt_job:
            try:
                self.root.after_cancel(self._pick_rt_job)
            except Exception:
                pass
            self._pick_rt_job = None

    def _schedule_pick_rt(self):
        if self._pick_rt_job:
            try:
                self.root.after_cancel(self._pick_rt_job)
            except Exception:
                pass
        self._pick_rt_job = self.root.after(5000, self._pick_rt_tick)

    def _pick_rt_tick(self):
        self._pick_rt_job = None
        if not self._pick_rt_on:
            return
        try:
            import realtime_quote_v3 as rq
            in_session = rq.market_open()
        except Exception:
            in_session = True
        if in_session:
            codes = [r["sym"] for r in self.results if r.get("sym")]
            if codes:
                threading.Thread(target=self._pick_rt_worker,
                                 args=(codes,), daemon=True).start()
        self._schedule_pick_rt()

    def _pick_rt_worker(self, codes):
        try:
            import realtime_quote_v5 as rq4
            q = rq4.get_many(codes)
            self.queue.put(("pick_rt", q))
        except Exception as e:
            self.queue.put(("log", f"盘中刷新失败：{type(e).__name__}: {e}"))

    def _apply_pick_rt(self, qmap):
        if not qmap:
            return
        by_sym = {r.get("sym"): r for r in self.results}
        for sym, q in qmap.items():
            r = by_sym.get(sym)
            if not r:
                continue
            prev = q.get("prev_close") or r.get("close")
            price = q.get("price") or r.get("close")
            if q.get("prev_close"):
                r["prev_close"] = q["prev_close"]
            if price:
                r["close"] = price
                r["chg"] = (price - prev) if prev else None
                r["pct_chg"] = ((price / prev - 1) * 100) if prev else r.get("pct_chg")
            if q.get("open"):
                r["open"] = q["open"]
            if q.get("high"):
                r["high"] = q["high"]
            if q.get("low"):
                r["low"] = q["low"]
            if q.get("volume"):
                r["volume"] = q["volume"]
            if q.get("amount"):
                r["amount"] = q["amount"]
                r["amount_yi"] = q["amount"] / 1e8
            if q.get("name"):
                r["name"] = q["name"]
        # v95：盘中批次顺手落盘五档/价量额到 out\realtime\当日.csv；失败不影响刷新
        try:
            import tick_store_v1 as ts
            ts.append_batch(qmap)
        except Exception:
            pass
        self._render_pick()

    # ---------- v119：自选页盘中 5 秒轮询（只回填清单内显示列，不重新入围） ----------
    def _start_watch_rt(self):
        self._watch_rt_on = True
        self._schedule_watch_rt()

    def _stop_watch_rt(self):
        self._watch_rt_on = False
        if self._watch_rt_job:
            try:
                self.root.after_cancel(self._watch_rt_job)
            except Exception:
                pass
            self._watch_rt_job = None

    def _schedule_watch_rt(self):
        if self._watch_rt_job:
            try:
                self.root.after_cancel(self._watch_rt_job)
            except Exception:
                pass
        self._watch_rt_job = self.root.after(5000, self._watch_rt_tick)

    def _watch_rt_tick(self):
        self._watch_rt_job = None
        if not self._watch_rt_on:
            return
        try:
            import realtime_quote_v3 as rq
            in_session = rq.market_open()
        except Exception:
            in_session = True
        if in_session:
            codes = [r["code"] for r in getattr(self, "_watch_rows", []) if r.get("code")]
            if codes:
                threading.Thread(target=self._watch_rt_worker,
                                 args=(codes,), daemon=True).start()
        self._schedule_watch_rt()

    def _watch_rt_worker(self, codes):
        try:
            import realtime_quote_v5 as rq5
            q = rq5.get_many(codes)
            self.queue.put(("watch_rt", q))
        except Exception as e:
            self.queue.put(("log", f"自选盘中刷新失败：{type(e).__name__}: {e}"))

    def _apply_watch_rt(self, qmap):
        if not qmap:
            return
        rows = getattr(self, "_watch_rows", [])
        by_code = {self._plain_code(r.get("code")): r for r in rows}
        for sym, q in qmap.items():
            r = by_code.get(self._plain_code(sym))
            if not r:
                continue
            prev = q.get("prev_close") or r.get("close")
            price = q.get("price") or r.get("close")
            if q.get("prev_close"):
                r["prev_close"] = q["prev_close"]
            if price:
                r["close"] = price
                r["chg"] = (price - prev) if prev else None
                r["pct_chg"] = ((price / prev - 1) * 100) if prev else r.get("pct_chg")
            if q.get("open"):
                r["open"] = q["open"]
            if q.get("high"):
                r["high"] = q["high"]
            if q.get("low"):
                r["low"] = q["low"]
            if q.get("volume"):
                r["volume"] = q["volume"]
            if q.get("amount"):
                r["amount"] = q["amount"]
                r["amount_yi"] = q["amount"] / 1e8
            if q.get("name"):
                r["name"] = q["name"]
        if hasattr(self, "watch_table"):
            self.watch_table.render(rows, self._fmt_pick_cell)
            self.watch_table.set_sort(self._watch_sort_col, self._watch_sort_rev)

    # ---------- 页签三：截面数据（out 里按日期生成的那些池） ----------
    XDATA_PREFIXES = ("data_", "scan_")

    def _xdata_date_key(self, name):
        """data_20261204_lgb.csv → ('20261204', 'lgb')；取不到日期就用修改时间兜底"""
        base = os.path.splitext(name)[0]
        for pre in self.XDATA_PREFIXES:
            if base.startswith(pre):
                base = base[len(pre):]
                break
        parts = base.split("_")
        if parts and len(parts[0]) == 8 and parts[0].isdigit():
            return parts[0], "_".join(parts[1:])
        try:
            p = os.path.join(OUT_DIR, name)
            return datetime.datetime.fromtimestamp(
                os.path.getmtime(p)).strftime("%Y%m%d"), ""
        except Exception:
            return "00000000", ""

    def refresh_xdata_files(self, quiet=False):
        names = []
        if os.path.isdir(OUT_DIR):
            for f in os.listdir(OUT_DIR):
                if not f.lower().endswith(".csv"):
                    continue
                if not any(f.startswith(p) for p in self.XDATA_PREFIXES):
                    continue
                names.append(f)
        # 自然按日期排序：日期新的在上，同一天带后缀的（lgb）在前
        names.sort(key=lambda n: self._xdata_date_key(n), reverse=True)
        self._xdata_files = names
        cur = self._xdata_selected()
        self.xdata_listbox.delete(0, "end")
        for n in names:
            d, suffix = self._xdata_date_key(n)
            rows = self._rows_of(os.path.join(OUT_DIR, n))
            label = f"{d}  {suffix or '快照'}    {rows}只"
            self.xdata_listbox.insert("end", label)
        if names:
            idx = names.index(cur) if cur in names else 0
            self.xdata_listbox.selection_set(idx)
            self.xdata_listbox.see(idx)
            self.load_xdata(names[idx])
            if not quiet:
                self.log_line(f"截面数据：共 {len(names)} 个池文件，已显示 {names[idx]}")
        else:
            self._clear_xdata_table()
            self.xdata_foot.configure(text="out 目录里还没有 data_*.csv")

    def _xdata_selected(self):
        try:
            sel = self.xdata_listbox.curselection()
            files = getattr(self, "_xdata_files", [])
            if sel and 0 <= sel[0] < len(files):
                return files[sel[0]]
        except Exception:
            pass
        return None

    def _clear_xdata_table(self):
        self.xdata_tree.delete(*self.xdata_tree.get_children())
        for c in self.xdata_tree["columns"]:
            self.xdata_tree.heading(c, text="")

    XDATA_WIDTHS = {"code": 120, "name": 130, "date": 125, "close": 100,
                    "pct_chg": 100, "amount_yi": 112, "turnover": 105,
                    "amplitude": 100, "ret20": 105, "vol_ratio": 90,
                    "above_ma20": 112, "ma20_up": 108, "smooth": 105,
                    "dd20": 155, "upvol": 128, "bias20": 142, "matched": 92,
                    "source": 92, "note": 84, "lgb_score": 90,
                    "lgb_pct": 95}

    # 表头英文 → 中文（中文名以 说明文档\数据字典.md 为准；查不到的就原样显示）
    XDATA_TITLES = {
        "code": "代码", "name": "名称", "date": "交易日", "close": "收盘价",
        "pct_chg": "涨跌幅%", "amount_yi": "成交额(亿)", "turnover": "换手率%",
        "amplitude": "振幅%", "ret20": "20日涨幅%", "vol_ratio": "量比",
        "above_ma20": "站上20日线", "ma20_up": "20日线向上",
        "smooth": "趋势顺滑度", "dd20": "20日最大回撤%",
        "upvol": "连续放量天数", "bias20": "偏离20日线%",
        "matched": "命中条件", "source": "数据源", "note": "备注",
        "lgb_score": "模型分", "lgb_pct": "模型分位",
    }

    # 数值列保留几位小数（不在这里的列原样显示，比如代码/名称/日期/备注）
    XDATA_DECIMALS = {
        "close": 2, "pct_chg": 2, "amount_yi": 2, "turnover": 2,
        "amplitude": 2, "ret20": 2, "vol_ratio": 2, "smooth": 2,
        "dd20": 2, "bias20": 2, "lgb_score": 3, "lgb_pct": 2,
        "rsi14": 2, "macd_hist": 2, "kdj_j": 2, "boll_pos": 2,
        "vol20_ann": 2, "gap_pct": 2, "price_pos_250": 2,
        "pe_pctile": 2, "pb_pctile": 2, "roe": 2, "gross_margin": 2,
        "revenue_yoy": 2, "profit_yoy": 2, "pe_ttm": 2, "pb": 2,
        "rzye_yi": 2, "lhb_net_buy_yi": 2, "release_mv_yi": 2,
        "net_profit_yi": 2, "total_mv_yi": 2,
    }

    @staticmethod
    def _fmt_xcell(col, val):
        """把 CSV 里的原始值修得能看：小数按列截位，True/False 变 是/否"""
        v = (val or "").strip()
        if v == "":
            return ""
        if v in ("True", "true"):
            return "是"
        if v in ("False", "false"):
            return "否"
        nd = ScreenerApp.XDATA_DECIMALS.get(col)
        if nd is not None:
            try:
                return f"{float(v):.{nd}f}"
            except ValueError:
                return v
        return v

    def load_xdata(self, name=None):
        """读一个池文件填到右侧表格；行数上限取「显示行数」输入框，0 表示全部"""
        name = name or self._xdata_selected()
        if not name:
            return
        p = os.path.join(OUT_DIR, name)
        try:
            limit = int(str(self.xdata_n_var.get()).strip() or "500")
        except Exception:
            limit = 500
        try:
            with open(p, "r", encoding="utf-8-sig", newline="") as f:
                rd = csv.reader(f)
                header = next(rd)
                rows = []
                total = 0
                for r in rd:
                    if not r:
                        continue
                    total += 1
                    if limit <= 0 or len(rows) < limit:
                        rows.append(r)
        except Exception as e:
            self.log_line(f"读截面数据失败：{e}")
            return

        # 重建列（列数按表头走，缺列补空）
        cols = [c.strip() or f"c{i}" for i, c in enumerate(header)]
        self.xdata_tree.configure(columns=cols, show="headings")
        for c in cols:
            self.xdata_tree.heading(c, text=self.XDATA_TITLES.get(c, c),
                                    anchor="center")
            self.xdata_tree.column(c, width=self.XDATA_WIDTHS.get(c, 92),
                                   anchor="center", stretch=False,
                                   minwidth=60)
        self.xdata_tree.delete(*self.xdata_tree.get_children())
        for i, r in enumerate(rows):
            vals = list(r) + [""] * (len(cols) - len(r))
            vals = [self._fmt_xcell(cols[j], vals[j]) for j in range(len(cols))]
            self.xdata_tree.insert("", "end", values=vals,
                                   tags=("odd" if i % 2 == 0 else "even",))
        shown = len(rows)
        d, suffix = self._xdata_date_key(name)
        tip = ("按文件内顺序（打分降序）" if "lgb" in name
               else "按文件内原顺序")
        try:
            self.xdata_foot.configure(
                text=f"{name}｜共 {total} 条｜显示 {shown} 行｜{tip}｜单击行 → 日K线")
        except Exception:
            pass
        self._xdata_loaded = name

    def _xdata_apply_limit(self):
        n = str(self.xdata_n_var.get()).strip()
        if not n.isdigit():
            self.xdata_n_var.set("500")
        self.load_xdata()
    def _xdata_to_pick(self):
        """把这个池送到「选股」页的本地数据下拉，直接用它的评分选股"""
        name = self._xdata_selected()
        if not name:
            return
        self.local_var.set(name)
        self._update_local_info()
        self.nb.select(self.tab_pick)
        self.log_line(f"已把这个池设为选股数据源：{name}")

    def _build_xdata_tab(self, parent):
        # v129：原外层「连续在榜」页签并入本页，内部用子标签切换 单池浏览 / 连续在榜
        self.x_lb_nb = ttk.Notebook(parent)
        self.x_lb_nb.pack(side="top", fill="both", expand=True, padx=6, pady=6)
        self.xdata_sub = ttk.Frame(self.x_lb_nb)
        self.lb_sub = ttk.Frame(self.x_lb_nb)
        self.x_lb_nb.add(self.xdata_sub, text="  单池浏览  ")
        self.x_lb_nb.add(self.lb_sub, text="  连续在榜  ")

        body = ttk.PanedWindow(self.xdata_sub, orient="horizontal")
        body.pack(side="top", fill="both", expand=True, padx=6, pady=6)

        left = ttk.Frame(body)
        body.add(left, weight=0)
        ttk.Label(left, text="截面数据池（按日期排序）",
                  font=("Microsoft YaHei", 10, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w", pady=(0, 2))
        ttk.Label(left, text="单击任一行 → 日K线", foreground="#7a8794",
                  font=("Microsoft YaHei", 8)).pack(side="top", anchor="w",
                                                        pady=(0, 4))
        lb_wrap = ttk.Frame(left)
        lb_wrap.pack(side="top", fill="both", expand=True)
        self.xdata_listbox = tk.Listbox(
            lb_wrap, width=26, height=12, activestyle="none",
            borderwidth=1, relief="solid", highlightthickness=0,
            font=("Consolas", 10), selectbackground="#cfe3fa",
            selectforeground="#1b2b3a")
        s = ttk.Scrollbar(lb_wrap, orient="vertical",
                          command=self.xdata_listbox.yview)
        self.xdata_listbox.configure(yscrollcommand=s.set)
        self.xdata_listbox.pack(side="left", fill="both", expand=True)
        s.pack(side="right", fill="y")
        self.xdata_listbox.bind("<<ListboxSelect>>", lambda e: self.load_xdata())
        self._xdata_files = []

        xrow = ttk.Frame(left)
        xrow.pack(side="top", fill="x", pady=(6, 0))
        ttk.Button(xrow, text="刷新列表", style="Small.TButton",
                   command=self.refresh_xdata_files).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(xrow, text="用于选股", style="Small.TButton",
                   command=self._xdata_to_pick).pack(
            side="left", fill="x", expand=True)

        right = ttk.Frame(body)
        body.add(right, weight=1)
        tr = ttk.Frame(right)
        tr.pack(side="top", fill="x", pady=(0, 6))
        ttk.Label(tr, text="显示行数", foreground="#666").pack(side="left")
        self.xdata_n_var = tk.StringVar(value="500")
        ent = ttk.Entry(tr, textvariable=self.xdata_n_var, width=6)
        ent.pack(side="left", padx=(4, 2))
        ent.bind("<Return>", lambda e: self._xdata_apply_limit())
        ttk.Button(tr, text="应用", style="Small.TButton",
                   command=self._xdata_apply_limit).pack(side="left", padx=2)
        ttk.Label(tr, text="（0＝全部，大池全量显示会慢）",
                  foreground="#999", font=("Microsoft YaHei", 8)).pack(side="left")
        self.xdata_foot = ttk.Label(right, text="", foreground="#666",
                                    font=("Microsoft YaHei", 8))
        self.xdata_foot.pack(side="top", anchor="w", pady=(0, 4))
        wrap = ttk.Frame(right)
        wrap.pack(side="top", fill="both", expand=True)
        self.xdata_tree = ttk.Treeview(wrap, columns=[], show="headings",
                                       selectmode="browse")
        self.xdata_tree.tag_configure("odd", background="#ffffff")
        self.xdata_tree.tag_configure("even", background="#f3f7fb")
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.xdata_tree.yview)
        hs = ttk.Scrollbar(wrap, orient="horizontal", command=self.xdata_tree.xview)
        self.xdata_tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        self.xdata_tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.xdata_tree.bind("<Button-1>",
                             lambda e: self._tree_goto_stock(self.xdata_tree, e))
        self.xdata_tree.bind("<Button-3>",
                             lambda e: self._tree_menu(self.xdata_tree, e))

        # v129：连续在榜控件构建到「连续在榜」子页
        self._build_lianban_tab(self.lb_sub)

    # ---------- 页签四：连续在榜（多池取交集） ----------
    @staticmethod
    def _norm_code(c):
        return str(c or "").strip().lower().replace(".", "")

    def _scan_pool_files(self):
        names = []
        if os.path.isdir(OUT_DIR):
            for f in os.listdir(OUT_DIR):
                if f.lower().endswith(".csv") and any(
                        f.startswith(p) for p in self.XDATA_PREFIXES):
                    names.append(f)
        names.sort(key=lambda n: self._xdata_date_key(n), reverse=True)
        return names

    def refresh_lb_pools(self, quiet=False):
        names = self._scan_pool_files()
        prev = self._lb_selected()
        self.lb_files = names
        self.lb_listbox.delete(0, "end")
        for n in names:
            d, suffix = self._xdata_date_key(n)
            rows = self._rows_of(os.path.join(OUT_DIR, n))
            self.lb_listbox.insert("end", f"{d}  {suffix or '快照'}    {rows}只")
        # 默认全选（用户要的是「连续几个池」一起比）
        keep = [i for i, n in enumerate(names) if n in prev] or list(range(len(names)))
        for i in keep:
            self.lb_listbox.selection_set(i)
        self.lb_info.configure(text=f"已选 {len(self.lb_listbox.curselection())} 个池")
        if not quiet and names:
            self.log_line(f"连续在榜：可选池 {len(names)} 个，当前全选")

    def _lb_selected(self):
        try:
            return [self.lb_files[i] for i in self.lb_listbox.curselection()]
        except Exception:
            return []

    def _lb_on_select(self, event=None):
        self.lb_info.configure(text=f"已选 {len(self.lb_listbox.curselection())} 个池")

    def _lb_select_all(self):
        self.lb_listbox.selection_set(0, "end")
        self._lb_on_select()

    def _lb_select_none(self):
        self.lb_listbox.selection_clear(0, "end")
        self._lb_on_select()

    def _lb_read_top(self, name, topn):
        """读一个池的前 topn 行 → {规范化代码: (名次, 名称)}；行序即名次（lgb 池就是打分降序）"""
        p = os.path.join(OUT_DIR, name)
        out = {}
        try:
            with open(p, "r", encoding="utf-8-sig", newline="") as f:
                rd = csv.reader(f)
                header = [h.strip() for h in next(rd)]
                ci = header.index("code") if "code" in header else 0
                ni = header.index("name") if "name" in header else None
                rank = 0
                for r in rd:
                    if not r:
                        continue
                    rank += 1
                    if rank > topn:
                        break
                    code = self._norm_code(r[ci] if ci < len(r) else "")
                    if not code:
                        continue
                    nm = r[ni] if (ni is not None and ni < len(r)) else ""
                    out.setdefault(code, (rank, nm))
        except Exception as e:
            self.log_line(f"读池失败 {name}：{e}")
        return out

    def run_lianban(self):
        names = self._lb_selected()
        if len(names) < 2:
            self.lb_result_info.configure(text="至少选 2 个池")
            return
        try:
            topn = int(str(self.lb_top_var.get()).strip() or "30")
        except Exception:
            topn = 30
        try:
            tol = int(str(self.lb_tol_var.get()).strip() or "0")
        except Exception:
            tol = 0
        tol = max(0, min(tol, len(names) - 1))

        pools = {n: self._lb_read_top(n, topn) for n in names}
        # 统计每只票在几个池里出现、各池名次
        agg = {}
        for n in names:
            for code, (rank, nm) in pools[n].items():
                rec = agg.setdefault(code, {"code": code, "name": nm,
                                            "ranks": {}, "cnt": 0})
                rec["ranks"][n] = rank
                rec["cnt"] += 1
        need = len(names) - tol
        rows = [r for r in agg.values() if r["cnt"] >= need]

        # 列：基础 5 列 + 风险列 + 每个池一列名次
        cols = ["code", "name", "cnt", "best", "worst", "avg", "risk"] + names
        self.lb_tree.configure(columns=cols, show="headings")
        titles = {"code": "代码", "name": "名称", "cnt": "上榜",
                  "best": "最好名次", "worst": "最差名次", "avg": "平均名次",
                  "risk": "风险标记"}
        base_w = {"code": 104, "name": 112, "cnt": 74, "best": 94,
                  "worst": 94, "avg": 94, "risk": 212}
        for c in cols:
            if c in titles:
                text, w = titles[c], base_w[c]
            else:
                d, suffix = self._xdata_date_key(c)
                text, w = f"{d[4:]} {suffix or '快照'}", 84
            self.lb_tree.heading(c, text=text, anchor="center")
            self.lb_tree.column(c, width=w, anchor="center", stretch=False,
                                minwidth=60)
        self.lb_tree.delete(*self.lb_tree.get_children())

        def key(r):
            present = [v for v in r["ranks"].values()]
            return (-r["cnt"], sum(present) / len(present), min(present))
        rows.sort(key=key)
        self._lb_all_codes = [r["code"] for r in rows]
        self._lb_last_meta = {"pools": names, "topn": topn, "need": need}
        for i, r in enumerate(rows):
            present = list(r["ranks"].values())
            vals = [
                r["code"],
                r["name"],
                f"{r['cnt']}/{len(names)}",
                min(present),
                max(present),
                f"{sum(present) / len(present):.1f}",
                "—",
            ] + [str(r["ranks"].get(n, "—")) for n in names]
            self.lb_tree.insert("", "end", iid=r["code"], values=vals,
                                tags=("odd" if i % 2 == 0 else "even",))
        miss = len(names) - tol
        self.lb_result_info.configure(
            text=f"选出 {len(rows)} 只｜每池取前 {topn} 名｜"
                 f"需在 {miss}/{len(names)} 个池中上榜")
        self.log_line(f"连续在榜：{len(names)} 个池 × 前 {topn} 名 → 交集 {len(rows)} 只")

    # ---------- 连续在榜：读取已保存的榜单（启动自动载入最新） ----------
    LB_TITLES = {"code": "代码", "name": "名称", "cnt": "上榜",
                 "best": "最好名次", "worst": "最差名次",
                 "avg": "平均名次", "risk": "风险标记"}
    LB_WIDTHS = {"code": 104, "name": 112, "cnt": 74, "best": 94,
                 "worst": 94, "avg": 94, "risk": 212}

    def _lb_col_title(self, c):
        if c in self.LB_TITLES:
            return self.LB_TITLES[c]
        if str(c).startswith(self.XDATA_PREFIXES):
            d, suffix = self._xdata_date_key(str(c))
            return f"{d[4:]} {suffix or '快照'}"
        return str(c)

    def _lb_json_files(self):
        try:
            files = [os.path.join(LB_DIR, f) for f in os.listdir(LB_DIR)
                     if f.lower().endswith(".json")]
        except Exception:
            return []
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return files

    def lb_load_board(self, path=None, quiet=False):
        """把 out\\lianban 里保存的榜单读回「连续在榜」表格；不给 path 就取最新的"""
        if not path:
            files = self._lb_json_files()
            if not files:
                if not quiet:
                    messagebox.showinfo(
                        "提示", "还没有保存过榜单。\n先在左边选池点「开始筛选」，"
                                "结果出来后点「保存榜单」。")
                return False
            path = files[0]
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            self.log_line(f"读榜单失败 {os.path.basename(path)}：{type(e).__name__}: {e}")
            if not quiet:
                messagebox.showerror("读不了", f"{path}\n{type(e).__name__}: {e}")
            return False
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not rows:
            if not quiet:
                messagebox.showwarning("提示", "这份榜单里没有股票（rows 为空）")
            return False

        # 列顺序：先固定 7 列，剩下的池列按原顺序跟在后头
        keys = []
        for r in rows:
            if isinstance(r, str):
                r = {"code": r}
            for k in r.keys():
                if k not in keys:
                    keys.append(k)
        order = ["code", "name", "cnt", "best", "worst", "avg", "risk"]
        cols = [k for k in order if k in keys] + [k for k in keys if k not in order]
        if "code" not in cols:
            cols.insert(0, "code")
        self.lb_tree.configure(columns=cols, show="headings")
        for c in cols:
            self.lb_tree.heading(c, text=self._lb_col_title(c), anchor="center")
            self.lb_tree.column(c, width=self.LB_WIDTHS.get(c, 84),
                                anchor="center", stretch=False, minwidth=60)
        for iid in list(self.lb_tree.get_children()):
            self.lb_tree.delete(iid)

        codes, seen = [], set()
        for i, r in enumerate(rows):
            if isinstance(r, str):
                r = {"code": r}
            code = str(r.get("code", "")).strip()
            if not code or code in seen:
                continue                    # iid 不能重复
            seen.add(code)
            codes.append(code)
            vals = [str(r.get(c, "")) for c in cols]
            self.lb_tree.insert("", "end", iid=code, values=vals,
                                tags=("odd" if i % 2 == 0 else "even",))
        self._lb_all_codes = codes
        self._lb_last_meta = {"pools": payload.get("pools") or [],
                              "topn": payload.get("topn", ""),
                              "need": payload.get("need", "")}
        self._lb_board_path = path
        base = payload.get("name") or os.path.splitext(os.path.basename(path))[0]
        saved = payload.get("saved_at") or ""
        self.lb_result_info.configure(
            text=f"已载入 {base}（{len(codes)} 只）")
        if not quiet:
            self.log_line(f"连续在榜：载入 {os.path.basename(path)}，{len(codes)} 只")
        return True

    def lb_load_latest(self):
        self.lb_load_board(None, quiet=False)

    def lb_load_dialog(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择保存过的榜单（json）", initialdir=LB_DIR,
            filetypes=[("榜单 json", "*.json"), ("全部", "*.*")])
        if p:
            self.lb_load_board(p, quiet=False)

    # ---------- 连续在榜：保存榜单 / 导出同花顺 ----------
    def _lb_codes(self):
        """全部结果代码"""
        codes = getattr(self, "_lb_all_codes", None)
        return list(codes) if codes else list(self.lb_tree.get_children())

    def lb_save_board(self):
        """把当前连续在榜结果存到本地硬盘（out\\lianban\\*.json + *.csv），供风险排查页读取"""
        codes = self._lb_codes()
        if not codes:
            messagebox.showinfo("提示", "先点「开始筛选」得到股票列表")
            return
        cols = list(self.lb_tree.cget("columns"))
        rows = []
        for code in codes:
            if not self.lb_tree.exists(code):
                continue
            row = {"code": code}
            for c in cols:
                if c != "code":
                    row[c] = self.lb_tree.set(code, c)
            rows.append(row)
        if not rows:
            messagebox.showinfo("提示", "表格是空的，没什么可保存")
            return
        try:
            os.makedirs(LB_DIR, exist_ok=True)
        except Exception as e:
            messagebox.showerror("保存失败", f"建不了目录：{LB_DIR}\n{e}")
            return
        now = datetime.datetime.now()
        meta = getattr(self, "_lb_last_meta", {}) or {}
        base = f"连续在榜_{now:%Y%m%d_%H%M}_{len(rows)}只"
        payload = {"name": base,
                   "saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                   "pools": meta.get("pools", []),
                   "topn": meta.get("topn", ""),
                   "need": meta.get("need", ""),
                   "rows": rows}
        jpath = os.path.join(LB_DIR, base + ".json")
        cpath = os.path.join(LB_DIR, base + ".csv")
        try:
            with open(jpath, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            heads = [self.lb_tree.heading(c).get("text", c) for c in cols]
            with open(cpath, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(heads)
                for r in rows:
                    w.writerow([r.get(c, "") for c in cols])
        except Exception as e:
            messagebox.showerror("保存失败", f"{type(e).__name__}: {e}")
            return
        self.log_line(f"榜单已保存：{base}（{len(rows)} 只）")
        self._t_refresh_files(quiet=True)
        messagebox.showinfo("保存成功",
                            f"已存 {len(rows)} 只到：\n{jpath}\n（同目录还有同名 .csv 可看）\n\n"
                            "点「去风险排查」就能选这份榜单做排查。")

    def _goto_check_tab(self):
        self._t_refresh_files(quiet=True)
        self.nb.select(self.tab_check)

    # ---------- 列表 → 个股分析（所有页签共用一条入口） ----------
    def goto_stock(self, raw):
        """从任意列表拿到代码/名称，切到「个股分析」页；不自动跑，等手动点「开始分析」"""
        s = str(raw or "").strip()
        if not s:
            return
        plain = self._plain_code(s) or s
        self.goto_stock_many([(plain, self._name_of(plain))])

    def goto_stock_many(self, pairs):
        """v134：把多选票送入个股分析页，左/右栏清单逐只切换，结果按代码_名称存档。"""
        clean, seen = [], set()
        for c, n in pairs or []:
            c6 = self._plain_code(c)
            if c6 and c6 not in seen:
                seen.add(c6)
                clean.append((c6, str(n or "").strip()))
        self._st_queue = clean
        try:
            self._refresh_queue()
            self.nb.select(self.tab_stock)
            if clean:
                code = clean[0][0]
                self.st_input_var.set(code)
                self._st_try_load_latest(code)
            else:
                self._st_try_load_latest("")
        except Exception as e:
            self.log_line(f"跳转 AI 个股分析失败：{type(e).__name__}: {e}")

    def _refresh_queue(self):
        tree = getattr(self, "st_queue_tree", None)
        if tree is None:
            return
        tree.delete(*tree.get_children())
        cur = self._plain_code(self.st_input_var.get())
        for c, n in self._st_queue:
            tree.insert("", "end", iid=c, text=c, values=(n,))
        if cur and tree.exists(cur):
            tree.selection_set(cur)

    def _st_queue_select(self):
        tree = getattr(self, "st_queue_tree", None)
        if tree is None:
            return
        sel = tree.selection()
        if not sel:
            return
        code = sel[0]
        if code == self._plain_code(self.st_input_var.get()):
            return
        self.st_input_var.set(code)
        self._st_try_load_latest(code)

    def goto_risk(self, raw, name=""):
        """从任意列表把单票送入「风险排查」页；只载入名单，不自动跑，等手动点「开始排查」"""
        s = str(raw or "").strip()
        if not s:
            return
        c6 = self._plain_code(s) or s
        self.goto_risk_many([(c6, name)])

    def _risk_name_fallback(self, c6):
        r = self._find_result(c6)
        if r:
            return str(r.get("name") or "")
        for w in getattr(self, "_watch_rows", []):
            if self._plain_code(w.get("code") or w.get("sym")) == c6:
                return str(w.get("name") or "")
        return ""

    def goto_risk_many(self, pairs):
        """v134：把多选票批量送入风险排查页，只载入名单，不自动跑。"""
        clean, seen = [], set()
        for c, n in pairs or []:
            c6 = self._plain_code(c)
            if c6 and c6 not in seen:
                seen.add(c6)
                clean.append((c6, str(n or "").strip()))
        rows = []
        for c6, nm in clean:
            if not nm:
                nm = self._risk_name_fallback(c6)
            rows.append({"code": c6, "name": nm, "extra": {}})
        try:
            self._t_rows = rows
            self._t_scan = {}
            self._t_scanning = False
            self._t_loaded_path = None
            self.t_src_label.configure(text=f"右键送入：{len(rows)} 只")
            self.nb.select(self.tab_check)
            self._t_render()
            self.log_line(f"风险排查：已载入 {len(rows)} 只，点「开始排查」运行")
        except Exception as e:
            self.log_line(f"风险排查载入失败：{type(e).__name__}: {e}")

    def goto_verdict(self):
        """v181：把当前命中名单批量送入综合裁决页刷新评估；未跑 AI/排查的票显示待补门控。
        v200：名单快照存入专用收件箱 _vd_inbox，不直接引用会被历史方案/旧结果污染的全局 results。"""
        rows = getattr(self, "results", []) or []
        if not rows:
            messagebox.showinfo("提示", "当前没有命中名单，先筛选出结果再送裁决")
            return
        try:
            self._vd_inbox = [dict(r) for r in rows]
            self.nb.select(self.tab_verdict)
            self._vd_refresh_list()
            self.log_line(f"综合裁决：已载入当前名单 {len(rows)} 只（并入自选候选）")
        except Exception as e:
            self.log_line(f"送综合裁决失败：{type(e).__name__}: {e}")

    def _tree_row_code(self, tree, event=None):
        """取点击那行的代码：优先 code 列，其次第一列/ iid；点表头/分隔条不取行、不跳转"""
        try:
            if event is not None:
                try:
                    if tree.identify_region(event.x, event.y) == "heading":
                        return ""
                except Exception:
                    pass
                iid = tree.identify_row(event.y)
            else:
                sel = tree.selection()
                iid = sel[0] if sel else ""
            if not iid or not tree.exists(iid):
                return ""
            try:
                v = str(tree.set(iid, "code") or "").strip()
            except Exception:
                v = ""
            if v:
                return v
            vals = tree.item(iid, "values") or []
            return str(vals[0]).strip() if vals else iid
        except Exception:
            return ""

    def _tree_menu(self, tree, event):
        """四张列表共用的右键菜单：个股分析 / 在 K 线页打开（风险排查再加公告明细）"""
        m = None
        try:
            iid = tree.identify_row(event.y)
            if not iid:
                return
            tree.selection_set(iid)
            code = self._tree_row_code(tree, event)
            try:
                nm = str(tree.set(iid, "name") or "").strip()
            except Exception:
                nm = ""
            m = tk.Menu(self.root, tearoff=0)
            if code:
                m.add_command(label="AI 个股分析",
                              command=lambda: self.goto_stock(code))
                if tree is not getattr(self, "t_tree", None):
                    m.add_command(label="风险排查",
                                  command=lambda: self.goto_risk(code, nm))
                m.add_command(label="在 K 线页打开",
                              command=lambda: self.goto_kline(code, "a"))
                if tree is getattr(self, "tree", None):
                    m.add_command(label="查看因子",
                                  command=lambda: self._show_factors(tree, event))
            if tree is getattr(self, "t_tree", None):
                if code:
                    m.add_separator()
                m.add_command(label="公告明细", command=self._t_show_detail)
            if not code and tree is not getattr(self, "t_tree", None):
                return
            m.tk_popup(event.x_root, event.y_root)
        except Exception as e:
            self.log_line(f"右键菜单失败：{type(e).__name__}: {e}")
        finally:
            try:
                if m is not None:
                    m.grab_release()
            except Exception:
                pass

    def _tree_goto_stock(self, tree, event=None):
        code = self._tree_row_code(tree, event)
        if code:
            self.goto_kline(code, "a")

    # ---- v89 自绘行情表回调 ----
    def _pick_row_click(self, idx):
        code = self.pick_table.row_code(idx)
        if code:
            self.goto_kline(code, "a")

    def _pick_row_right(self, idx, x, y):
        code = self.pick_table.row_code(idx)
        if not code:
            return
        nm = self.pick_table.row_name(idx)
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="AI 个股分析", command=lambda: self.goto_stock(code))
        m.add_command(label="风险排查", command=lambda: self.goto_risk(code, nm))
        m.add_command(label="在 K 线页打开", command=lambda: self.goto_kline(code, "a"))
        m.add_command(label="查看因子", command=lambda: self._show_factors_code(code))
        m.add_command(label="批量送综合裁决（当前名单）", command=self.goto_verdict)
        try:
            m.tk_popup(x, y)
        except Exception as e:
            self.log_line(f"右键菜单失败：{type(e).__name__}: {e}")
        finally:
            try:
                m.grab_release()
            except Exception:
                pass

    def _find_result(self, code):
        c6 = self._plain_code(code)
        for r in self.results:
            if self._plain_code(r.get("code") or r.get("sym")) == c6:
                return r
        for r in (self._section_rows or []):
            if self._plain_code(r.get("code") or r.get("sym")) == c6:
                return r
        return None

    def _show_factors(self, tree, event):
        """选股表右键：弹窗查看模型分与质量因子（主表只放行情列，因子收这里）"""
        code = self._tree_row_code(tree, event)
        self._show_factors_code(code)

    def _show_factors_code(self, code):
        r = self._find_result(code) if code else None
        if not r:
            messagebox.showinfo("提示", "未找到该票的因子数据")
            return
        pairs = [
            ("代码", r.get("code") or r.get("sym")),
            ("名称", r.get("name")),
            ("所属行业", r.get("industry")),
            ("模型分(lgb)", r.get("score")),
            ("全市场分位", r.get("lgb_pct")),
            ("顺滑度", r.get("smooth")),
            ("20日回撤%", r.get("dd20")),
            ("放量", r.get("upvol")),
            ("乖离20", r.get("bias20")),
            ("CMF20", r.get("cmf20")),
            ("5日资金(亿)", r.get("fund5")),
            ("20日涨幅%", r.get("ret20")),
            ("振幅%", r.get("amplitude")),
            ("换手%", r.get("turnover")),
            ("量比", r.get("vol_ratio")),
            ("日K条件命中", r.get("kj_ok")),
        ]
        win = tk.Toplevel(self.root)
        win.title(f"因子详情｜{r.get('name') or code}")
        win.transient(self.root)
        win.grab_set()
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)
        for i, (k, v) in enumerate(pairs):
            ttk.Label(body, text=k, width=12, foreground="#5a6672").grid(
                row=i, column=0, sticky="w", pady=2)
            if v is None or (isinstance(v, float) and v != v):
                txt = "—"
            elif isinstance(v, float):
                txt = f"{v:.3f}"
            else:
                txt = str(v)
            ttk.Label(body, text=txt).grid(row=i, column=1, sticky="w", pady=2)
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=8)

    @staticmethod
    def _plain_code(raw):
        """把 sz.000001 / SH600000 / 600000.SH 之类的写法统一成纯 6 位代码"""
        s = str(raw or "").strip().lower()
        for p in ("sh.", "sz.", "bj.", "sh", "sz", "bj"):
            if s.startswith(p) and any(ch.isdigit() for ch in s):
                s = s[len(p):]
                break
        s = s.split(".")[0]
        digits = "".join(ch for ch in s if ch.isdigit())
        return digits[-6:].rjust(6, "0") if digits else ""

    def _export_ths_rows(self, rows, default_name, note):
        """rows=[(code,name)] → 同花顺认的 .xls / .txt（首行必须有「股票代码 股票名称」）"""
        from tkinter import filedialog
        if not rows:
            messagebox.showwarning("提示", "没有可导出的股票")
            return
        path = filedialog.asksaveasfilename(
            title="导出同花顺自选（xls / txt）", defaultextension=".xls",
            initialdir=OUT_DIR,
            initialfile=datetime.datetime.now().strftime(default_name) + ".xls",
            filetypes=[("Excel 97-2003 工作簿 (*.xls)", "*.xls"),
                       ("文本文件 (*.txt)", "*.txt")])
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".xls", ".txt"):
            path += ".xls"
            ext = ".xls"
        try:
            if ext == ".txt":
                lines = ["股票代码\t股票名称"] + [f"{c}\t{n}" for c, n in rows]
                with open(path, "w", encoding="utf-8", newline="\r\n") as f:
                    f.write("\n".join(lines) + "\n")
            else:
                try:
                    import xlwt
                except ImportError:
                    messagebox.showerror("缺少组件",
                                         "没有安装 xlwt，无法生成 .xls。\n请先执行：pip install xlwt")
                    return
                wb = xlwt.Workbook(encoding="utf-8")
                ws = wb.add_sheet("自选股")
                hdr = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour ice_blue;"
                                  " align: horiz center, vert center")
                cell_fmt = xlwt.easyxf("align: horiz center")
                ws.write(0, 0, "股票代码", hdr)
                ws.write(0, 1, "股票名称", hdr)
                ws.col(0).width = 3600
                ws.col(1).width = 7000
                for i, (c, n) in enumerate(rows, start=1):
                    ws.write(i, 0, c, cell_fmt)
                    ws.write(i, 1, n, cell_fmt)
                wb.save(path)
        except Exception as e:
            messagebox.showerror("导出失败", f"{type(e).__name__}: {e}")
            return
        self.log_line(f"已导出同花顺自选：{os.path.basename(path)}（{len(rows)} 只）")
        messagebox.showinfo("导出成功",
                            f"已导出 {len(rows)} 只到：\n{path}\n\n{note}\n"
                            "第一行「股票代码」别删，同花顺用「手动上传」导入。")

    def lb_export_all(self):
        rows = [(self._plain_code(c), str(self.lb_tree.set(c, "name")))
                for c in self._lb_codes() if self.lb_tree.exists(c)]
        self._export_ths_rows(rows, "连续在榜_全部_%m%d_%H%M",
                              "这是本次连续在榜的全部股票。")

    def lb_delete_pools(self):
        """删除左栏选中的池文件（out 下 data_*/scan_*.csv），磁盘文件一并删除；
        删除前弹确认框列出文件名。仅允许删 OUT_DIR 内、前缀匹配的 csv，拒绝路径穿越。"""
        names = self._lb_selected()
        if not names:
            self.lb_info.configure(text="先在左栏勾选要删除的池（可 Ctrl 多选）")
            return
        targets = []
        for n in names:
            if not n or "/" in n or "\\" in n or ".." in n:
                continue
            if not n.lower().endswith(".csv"):
                continue
            if not any(n.startswith(p) for p in self.XDATA_PREFIXES):
                continue
            p = os.path.join(OUT_DIR, n)
            if os.path.isfile(p):
                targets.append((n, p))
        if not targets:
            messagebox.showinfo("提示", "选中项里没有可删除的池文件")
            return
        ask = messagebox.askyesno(
            "删除池文件",
            f"确定删除以下 {len(targets)} 个池文件吗？\n"
            "（删除后不可恢复；仅删 out 里的池 csv，不影响本地 K 线库）\n\n"
            + "\n".join("· " + n for n, _ in targets[:15])
            + ("\n…" if len(targets) > 15 else ""))
        if not ask:
            return
        ok, fail = 0, []
        for n, p in targets:
            try:
                os.remove(p)
                ok += 1
            except Exception as e:
                fail.append(f"{n}（{type(e).__name__}: {e}）")
        self.refresh_lb_pools(quiet=True)
        self.lb_result_info.configure(text=f"已删除 {ok} 个池")
        self.log_line(f"连续在榜：删除池文件 {ok} 个"
                      + (f"，失败 {len(fail)}：{'; '.join(fail[:3])}" if fail else ""))
        if fail:
            messagebox.showwarning("部分删除失败", "\n".join(fail[:10]))

    def lb_export_watchlist(self):
        """把当前连续在榜全部名单追加进固定自选清单（去重、不覆盖原有行）。"""
        codes = [c for c in self._lb_codes() if self.lb_tree.exists(c)]
        if not codes:
            messagebox.showinfo("提示", "当前连续在榜列表为空，没什么可加入自选")
            return
        items = [{"code": self._plain_code(c),
                  "name": str(self.lb_tree.set(c, "name"))} for c in codes]
        added, dup = self._watchlist_add(items)
        total = len(self._watchlist_read())
        self.log_line(f"自选（连续在榜）：追加 {len(added)} 只，已存在 {len(dup)} 只，清单共 {total} 只")
        messagebox.showinfo("已加入自选",
                            f"新增 {len(added)} 只，已在清单 {len(dup)} 只。\n"
                            f"清单共 {total} 只：\n{self._watchlist_path()}")
        self._refresh_watch_tab()

    def _build_lianban_tab(self, parent):
        body = ttk.PanedWindow(parent, orient="horizontal")
        body.pack(side="top", fill="both", expand=True, padx=6, pady=6)

        left = ttk.Frame(body)
        body.add(left, weight=0)
        ttk.Label(left, text="连续在榜（按住 Ctrl 多选池）",
                  font=("Microsoft YaHei", 10, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w", pady=(0, 4))
        lb_wrap = ttk.Frame(left)
        lb_wrap.pack(side="top", fill="x")          # 不抢高度，下面按钮在小屏也放得下
        self.lb_listbox = tk.Listbox(
            lb_wrap, width=26, height=10, activestyle="none",
            selectmode="extended", exportselection=False,
            borderwidth=1, relief="solid", highlightthickness=0,
            font=("Consolas", 10), selectbackground="#cfe3fa",
            selectforeground="#1b2b3a")
        s = ttk.Scrollbar(lb_wrap, orient="vertical",
                          command=self.lb_listbox.yview)
        self.lb_listbox.configure(yscrollcommand=s.set)
        self.lb_listbox.pack(side="left", fill="both", expand=True)
        s.pack(side="right", fill="y")
        self.lb_listbox.bind("<<ListboxSelect>>", self._lb_on_select)
        self.lb_files = []

        row1 = ttk.Frame(left)
        row1.pack(side="top", fill="x", pady=(6, 0))
        ttk.Button(row1, text="刷新", style="Small.TButton",
                   command=self.refresh_lb_pools).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(row1, text="全选", style="Small.TButton",
                   command=self._lb_select_all).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(row1, text="清空", style="Small.TButton",
                   command=self._lb_select_none).pack(
            side="left", fill="x", expand=True)

        row2 = ttk.Frame(left)
        row2.pack(side="top", fill="x", pady=(4, 0))
        ttk.Label(row2, text="取每池前").pack(side="left")
        self.lb_top_var = tk.StringVar(value="30")
        ttk.Combobox(row2, textvariable=self.lb_top_var, width=5,
                     state="readonly",
                     values=("10", "20", "30", "50", "100")).pack(
            side="left", padx=(4, 2))
        ttk.Label(row2, text="名").pack(side="left")
        ttk.Label(row2, text="　允许缺席").pack(side="left", padx=(6, 0))
        self.lb_tol_var = tk.StringVar(value="0")
        e = ttk.Entry(row2, textvariable=self.lb_tol_var, width=3)
        e.pack(side="left", padx=(2, 2))
        ttk.Label(row2, text="个池").pack(side="left")

        row3 = ttk.Frame(left)
        row3.pack(side="top", fill="x", pady=(6, 0))
        self.btn_lb_run = ttk.Button(row3, text="开始筛选", command=self.run_lianban)
        self.btn_lb_run.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_lb_save = ttk.Button(row3, text="保存榜单", style="Small.TButton",
                                      command=self.lb_save_board)
        self.btn_lb_save.pack(side="left", fill="x", expand=True)

        row4 = ttk.Frame(left)
        row4.pack(side="top", fill="x", pady=(4, 0))
        ttk.Button(row4, text="去风险排查", style="Small.TButton",
                   command=self._goto_check_tab).pack(side="left", fill="x", expand=True)

        row6 = ttk.Frame(left)
        row6.pack(side="top", fill="x", pady=(4, 0))
        ttk.Button(row6, text="🗑 删除所选池", style="Small.TButton",
                   command=self.lb_delete_pools).pack(
            side="left", fill="x", expand=True)

        self.lb_info = ttk.Label(left, text="", foreground="#666")
        self.lb_info.pack(side="top", anchor="w", pady=(4, 0))

        right = ttk.Frame(body)
        body.add(right, weight=1)
        tr = ttk.Frame(right)
        tr.pack(side="top", fill="x", pady=(0, 6))
        ttk.Label(tr, text="连续在榜结果",
                  font=("Microsoft YaHei", 11, "bold"),
                  foreground="#1c3a5e").pack(side="left")
        ttk.Label(tr, text="单击行 → 日K线", foreground="#7a8794",
                  font=("Microsoft YaHei", 8)).pack(side="left", padx=(8, 0))
        self.lb_result_info = ttk.Label(
            tr, text="启动自动载入最新榜单；选池点「开始筛选」可重算",
            foreground="#666")
        self.lb_result_info.pack(side="left", padx=(10, 0))
        # v132：导出同花顺 / 加入自选移到结果列表右上侧
        ttk.Button(tr, text="⭐ 加入自选（全部）", style="Small.TButton",
                   command=self.lb_export_watchlist).pack(side="right", padx=(4, 0))
        ttk.Button(tr, text="导出同花顺（全部）", style="Small.TButton",
                   command=self.lb_export_all).pack(side="right", padx=(0, 4))

        wrap = ttk.Frame(right)
        wrap.pack(side="top", fill="both", expand=True)
        self.lb_tree = ttk.Treeview(wrap, columns=[], show="headings",
                                    selectmode="browse")
        self.lb_tree.tag_configure("odd", background="#ffffff")
        self.lb_tree.tag_configure("even", background="#f3f7fb")
        self.lb_tree.tag_configure("ok", background="#eaf7ee")       # 干净
        self.lb_tree.tag_configure("warn", background="#fff6dd")     # 注意
        self.lb_tree.tag_configure("bad", background="#ffe9e9")      # 负面
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.lb_tree.yview)
        hs = ttk.Scrollbar(wrap, orient="horizontal", command=self.lb_tree.xview)
        self.lb_tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        self.lb_tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.lb_tree.bind("<Button-1>", lambda e: self._tree_goto_stock(self.lb_tree, e))
        self.lb_tree.bind("<Button-3>", lambda e: self._tree_menu(self.lb_tree, e))

    # ---------- 页签五：风险排查（读本地榜单 → 勾选条件排查 → 导出同花顺） ----------
    def _build_check_tab(self, parent):
        body = ttk.PanedWindow(parent, orient="horizontal")
        body.pack(side="top", fill="both", expand=True, padx=6, pady=6)

        left = ttk.Frame(body)
        body.add(left, weight=0)
        # 左栏内容较高（榜单 + 16 组条件 + 按钮），放进可滚动区域，小屏也不会顶出窗口
        canvas = tk.Canvas(left, width=372, highlightthickness=0, bg="#f2f4f7",
                           borderwidth=0)
        vsb = ttk.Scrollbar(left, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        _win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(_win, width=e.width))

        def _wheel(e):
            canvas.yview_scroll(int(-e.delta / 120), "units")
        canvas.bind_all("<MouseWheel>", _wheel) if False else None
        for w in (canvas, inner):
            w.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _wheel))
            w.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        ttk.Label(inner, text="风险排查（公告 + 财报，规则判定）",
                  font=("Microsoft YaHei", 10, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w", pady=(0, 4))

        ttk.Label(inner, text="① 排查池：当前自选 / 「连续在榜」保存的榜单",
                  foreground="#333").pack(side="top", anchor="w")

        fw = ttk.Frame(inner)
        fw.pack(side="top", fill="x", pady=(2, 0))
        self.t_list = tk.Listbox(
            fw, width=36, height=5, activestyle="none", exportselection=False,
            borderwidth=1, relief="solid", highlightthickness=0,
            font=("Consolas", 9), selectbackground="#cfe3fa",
            selectforeground="#1b2b3a")
        ts = ttk.Scrollbar(fw, orient="vertical", command=self.t_list.yview)
        self.t_list.configure(yscrollcommand=ts.set)
        self.t_list.pack(side="left", fill="both", expand=True)
        ts.pack(side="right", fill="y")
        self.t_list.bind("<<ListboxSelect>>", self._t_on_pick)
        self.t_list.bind("<MouseWheel>",
                         lambda e: self.t_list.yview_scroll(int(-e.delta / 120), "units"))
        self._t_files = []

        fr = ttk.Frame(inner)
        fr.pack(side="top", fill="x", pady=(4, 0))
        ttk.Button(fr, text="刷新", style="Small.TButton",
                   command=lambda: self._t_refresh_files(False)).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(fr, text="打开其它文件…", style="Small.TButton",
                   command=self._t_open_file).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(fr, text="🗑 删除所选", style="Small.TButton",
                   command=self.t_delete_board).pack(
            side="left", fill="x", expand=True)
        fw2 = ttk.Frame(inner)
        fw2.pack(side="top", fill="x", pady=(4, 0))
        ttk.Button(fw2, text="⭐ 载入当前自选", style="Small.TButton",
                   command=lambda: self._t_load_watchlist()).pack(
            side="left", fill="x", expand=True)
        self.t_src_label = ttk.Label(inner, text="未选择榜单", foreground="#666")
        self.t_src_label.pack(side="top", anchor="w", pady=(3, 0))

        # v133：排查存档（已排查结果可回看 / 载入 / 删除）
        ttk.Label(inner, text="排查存档（已排查结果，可回看 / 删除）",
                  foreground="#333").pack(side="top", anchor="w", pady=(6, 0))
        fa = ttk.Frame(inner)
        fa.pack(side="top", fill="x", pady=(2, 0))
        self.t_archive_list = tk.Listbox(
            fa, width=36, height=4, activestyle="none", exportselection=False,
            borderwidth=1, relief="solid", highlightthickness=0,
            font=("Consolas", 9), selectbackground="#cfe3fa",
            selectforeground="#1b2b3a")
        asb = ttk.Scrollbar(fa, orient="vertical", command=self.t_archive_list.yview)
        self.t_archive_list.configure(yscrollcommand=asb.set)
        self.t_archive_list.pack(side="left", fill="both", expand=True)
        asb.pack(side="right", fill="y")
        self.t_archive_list.bind("<Double-Button-1>",
                                 lambda e: self._t_load_archive_selected())
        self.t_archive_list.bind("<MouseWheel>",
                                lambda e: self.t_archive_list.yview_scroll(int(-e.delta / 120), "units"))
        self._t_archive_files = []
        fa_btn = ttk.Frame(inner)
        fa_btn.pack(side="top", fill="x", pady=(2, 0))
        ttk.Button(fa_btn, text="💾 保存当前结果", style="Small.TButton",
                   command=self._t_save_archive_manual).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(fa_btn, text="📂 载入所选", style="Small.TButton",
                   command=self._t_load_archive_selected).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(fa_btn, text="🗑 删除所选", style="Small.TButton",
                   command=self._t_delete_archive_selected).pack(
            side="left", fill="x", expand=True)

        ttk.Separator(inner).pack(side="top", fill="x", pady=6)
        ttk.Label(inner, text="② 剔除条件（勾上 ＝ 命中这一类就判未通过）",
                  foreground="#333").pack(side="top", anchor="w")
        cw = ttk.LabelFrame(inner, text="勾选＝剔除（不通过）；不勾＝这一类放过",
                            padding=4)
        cw.pack(side="top", fill="x", pady=(3, 0))
        self.t_excl_vars = {}
        for i, (gname, gwords, gkind) in enumerate(CHECK_GROUPS):
            v = tk.BooleanVar(value=(gkind == "bad"))   # 默认只剔除 8 个负面档
            self.t_excl_vars[i] = v
            color = "#b03a3a" if gkind == "bad" else "#8a6a1f"
            tk.Checkbutton(cw, text=gname, variable=v, command=self._t_render,
                           bg="#f2f4f7", activebackground="#f2f4f7",
                           selectcolor="#ffffff", fg=color,
                           font=("Microsoft YaHei", 9), anchor="w",
                           highlightthickness=0).grid(
                row=i // 2, column=i % 2, sticky="w", padx=(0, 6))
        cb_row = ttk.Frame(inner)
        cb_row.pack(side="top", fill="x", pady=(3, 0))
        ttk.Button(cb_row, text="默认（只剔除负面类）", style="Small.TButton",
                   command=self._t_set_default).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(cb_row, text="全部剔除", style="Small.TButton",
                   command=lambda: self._t_set_all(True)).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(cb_row, text="全部放过", style="Small.TButton",
                   command=lambda: self._t_set_all(False)).pack(
            side="left", fill="x", expand=True)

        ttk.Separator(inner).pack(side="top", fill="x", pady=6)
        pr = ttk.Frame(inner)
        pr.pack(side="top", fill="x")
        ttk.Label(pr, text="③ 公告回看").pack(side="left")
        self.t_days_var = tk.StringVar(value="180")
        ttk.Entry(pr, textvariable=self.t_days_var, width=5).pack(
            side="left", padx=(3, 2))
        ttk.Label(pr, text="天").pack(side="left")

        ar = ttk.Frame(inner)
        ar.pack(side="top", fill="x", pady=(6, 0))
        self.t_btn_run = ttk.Button(ar, text="开始排查", command=self._t_run)
        self.t_btn_run.pack(side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(ar, text="按条件重算", style="Small.TButton",
                   command=self._t_render).pack(side="left", fill="x", expand=True)

        fl = ttk.Frame(inner)
        fl.pack(side="top", fill="x", pady=(4, 0))
        self.t_show_fail_var = tk.BooleanVar(value=False)
        tk.Checkbutton(fl, text="显示未通过（被剔除的）", variable=self.t_show_fail_var,
                       command=self._t_render, bg="#f2f4f7",
                       activebackground="#f2f4f7", selectcolor="#ffffff",
                       font=("Microsoft YaHei", 9), anchor="w",
                       highlightthickness=0).pack(side="left")
        self.t_fin_bad_var = tk.BooleanVar(value=False)
        tk.Checkbutton(fl, text="仅看财务评级「差」", variable=self.t_fin_bad_var,
                       command=self._t_render, bg="#f2f4f7",
                       activebackground="#f2f4f7", selectcolor="#ffffff",
                       font=("Microsoft YaHei", 9), anchor="w",
                       highlightthickness=0).pack(side="left", padx=(16, 0))

        self.t_info = ttk.Label(inner, text="", foreground="#666",
                                wraplength=350)
        self.t_info.pack(side="top", anchor="w", pady=(4, 2))
        ttk.Label(inner, text="单击结果行 → 日K线；右键 → AI 个股分析 / 在K线页打开 / 公告明细",
                  foreground="#999").pack(side="top", anchor="w", pady=(0, 8))

        right = ttk.Frame(body)
        body.add(right, weight=1)
        tr = ttk.Frame(right)
        tr.pack(side="top", fill="x", pady=(0, 6))
        ttk.Label(tr, text="排查结果",
                  font=("Microsoft YaHei", 11, "bold"),
                  foreground="#1c3a5e").pack(side="left")
        self.t_result_info = ttk.Label(tr, text="先在上面选一份榜单", foreground="#666")
        self.t_result_info.pack(side="left", padx=(10, 0))
        # v132：导出同花顺 / 加入自选移到结果列表右上侧
        ttk.Button(tr, text="⭐ 加入自选（全部）", style="Small.TButton",
                   command=lambda: self._t_export_watchlist(False)).pack(
            side="right", padx=(4, 0))
        ttk.Button(tr, text="⭐ 加入自选（通过）", style="Small.TButton",
                   command=lambda: self._t_export_watchlist(True)).pack(
            side="right", padx=(0, 4))
        ttk.Button(tr, text="导出同花顺（全部）", style="Small.TButton",
                   command=lambda: self._t_export(False)).pack(
            side="right", padx=(4, 0))
        ttk.Button(tr, text="导出同花顺（通过）", style="Small.TButton",
                   command=lambda: self._t_export(True)).pack(
            side="right", padx=(0, 4))

        wrap = ttk.Frame(right)
        wrap.pack(side="top", fill="both", expand=True)
        self.t_tree = ttk.Treeview(wrap, columns=[], show="headings",
                                   selectmode="browse")
        self.t_tree.tag_configure("ok", background="#eaf7ee")
        self.t_tree.tag_configure("warn", background="#fff6dd")
        self.t_tree.tag_configure("bad", background="#ffe9e9")
        self.t_tree.tag_configure("unknown", background="#ffffff")
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.t_tree.yview)
        hs = ttk.Scrollbar(wrap, orient="horizontal", command=self.t_tree.xview)
        self.t_tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        self.t_tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.t_tree.bind("<Button-1>", lambda e: self._tree_goto_stock(self.t_tree, e))
        self.t_tree.bind("<Button-3>", lambda e: self._tree_menu(self.t_tree, e))

        self._t_rows = []
        self._t_scan = {}
        self._t_scanning = False
        self._t_loaded_path = None

    # 榜单文件目录
    def _t_refresh_files(self, quiet=False):
        try:
            os.makedirs(LB_DIR, exist_ok=True)
            files = [os.path.join(LB_DIR, f) for f in os.listdir(LB_DIR)
                     if f.lower().endswith(".json")]
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        except Exception:
            files = []
        self._t_files = files
        self.t_list.delete(0, "end")
        for p in files:
            self.t_list.insert("end", os.path.splitext(os.path.basename(p))[0])
        if not quiet:
            self.log_line(f"排查页：找到 {len(files)} 份已保存榜单")
        if files and self.t_list.curselection() == ():
            self.t_list.selection_set(0)

    def _t_on_pick(self, event=None):
        sel = self.t_list.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(self._t_files):
            return
        self._t_load_path(self._t_files[idx])

    def _t_open_file(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选一份榜单 JSON", initialdir=LB_DIR if os.path.isdir(LB_DIR) else OUT_DIR,
            filetypes=[("榜单 JSON", "*.json"), ("所有文件", "*.*")])
        if p:
            self._t_load_path(p)

    def t_delete_board(self):
        """删除左栏选中的已保存榜单（lianban 下 json + 同名 csv），磁盘文件一并删除；
        删除前弹确认。仅允许删 LB_DIR 内的文件。"""
        sel = self.t_list.curselection()
        if not sel:
            messagebox.showinfo("提示", "先在左边选一份要删除的榜单")
            return
        idx = sel[0]
        if idx >= len(self._t_files):
            return
        path = self._t_files[idx]
        try:
            real = os.path.realpath(path)
            base = os.path.realpath(LB_DIR)
            if not (real == base or real.startswith(base + os.sep)):
                messagebox.showerror("删除失败", "文件不在榜单目录内，拒绝删除")
                return
        except Exception:
            pass
        if not path.lower().endswith(".json"):
            return
        csv_path = os.path.splitext(path)[0] + ".csv"
        name = os.path.basename(path)
        ask = messagebox.askyesno(
            "删除榜单",
            f"确定删除榜单「{name}」吗？\n（删除后不可恢复；同名 .csv 一并删除）")
        if not ask:
            return
        deleted, fail = [], []
        for p in (path, csv_path):
            try:
                if os.path.isfile(p):
                    os.remove(p)
                    deleted.append(os.path.basename(p))
            except Exception as e:
                fail.append(f"{os.path.basename(p)}：{type(e).__name__}: {e}")
        # 若删的正是当前载入榜单，清空右侧结果
        cur = getattr(self, "_t_loaded_path", None)
        if cur and os.path.realpath(cur) == real:
            self._t_rows = []
            self._t_scan = {}
            self._t_loaded_path = None
            for iid in list(self.t_tree.get_children()):
                self.t_tree.delete(iid)
            self.t_src_label.configure(text="未选择榜单")
            self.t_result_info.configure(text="先在上面选一份榜单")
        self._t_refresh_files(quiet=True)
        self.log_line(f"风险排查：删除榜单 {len(deleted)} 个文件（{', '.join(deleted)}）")
        if fail:
            messagebox.showwarning("部分删除失败", "\n".join(fail[:10]))

    def _t_load_path(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            messagebox.showerror("读不了", f"{path}\n{type(e).__name__}: {e}")
            return
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not rows:
            messagebox.showwarning("提示", "这个文件里没有榜单数据（rows 为空）")
            return
        norm, seen = [], set()
        for r in rows:
            if isinstance(r, str):
                r = {"code": r}
            code = str(r.get("code", "")).strip()
            if not code or code in seen:
                continue          # 同一代码只能一行（Treeview 的 iid 不能重复）
            seen.add(code)
            norm.append({"code": code,
                         "name": str(r.get("name", "") or ""),
                         "extra": r})
        if not norm:
            messagebox.showwarning("提示", "文件里没有可用代码")
            return
        self._t_rows = norm
        self._t_scan = {}
        self._t_loaded_path = path
        self.t_src_label.configure(text=f"{os.path.basename(path)}（{len(norm)} 只）")
        self.log_line(f"排查页：载入 {os.path.basename(path)}，{len(norm)} 只")
        self._t_render()

    # ===== v132/v133：排查结果落盘存档（历史多份）+ 启动/列表载入 =====
    def _t_save_risk_archive(self):
        """把本次排查结果（rows + scan + 来源 + 时间戳）写到 out\\风险排查\\，历史多份不覆盖；返回路径或 None。"""
        if not getattr(self, "_t_rows", None) or not getattr(self, "_t_scan", None):
            return None
        try:
            os.makedirs(RISK_DIR, exist_ok=True)
            now = datetime.datetime.now()
            base = f"排查_{now:%Y%m%d_%H%M}_{len(self._t_rows)}只"
            payload = {"saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                       "source_path": self._t_loaded_path or "",
                       "days": str(self.t_days_var.get()),
                       "rows": self._t_rows,
                       "scan": self._t_scan}
            jpath = os.path.join(RISK_DIR, base + ".json")
            with open(jpath, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            return jpath
        except Exception as e:
            self.log_line(f"排查结果存档失败：{type(e).__name__}: {e}")
            return None

    def _t_archive_list_files(self):
        try:
            os.makedirs(RISK_DIR, exist_ok=True)
            files = [os.path.join(RISK_DIR, f) for f in os.listdir(RISK_DIR)
                     if f.lower().endswith(".json")]
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        except Exception:
            files = []
        return files

    def _t_load_risk_archive(self, path):
        """读一份排查存档，恢复 rows + scan 并渲染；成功返回 True。"""
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            messagebox.showerror("读不了", f"{path}\n{type(e).__name__}: {e}")
            return False
        rows = payload.get("rows")
        scan = payload.get("scan")
        if not rows or not isinstance(scan, dict):
            messagebox.showwarning("提示", "这份存档里没有排查结果")
            return False
        norm, seen = [], set()
        for r in rows:
            if isinstance(r, str):
                r = {"code": r}
            code = str(r.get("code", "")).strip()
            if not code or code in seen:
                continue
            seen.add(code)
            norm.append({"code": code,
                         "name": str(r.get("name", "") or ""),
                         "extra": r})
        if not norm:
            messagebox.showwarning("提示", "这份存档里没有可用代码")
            return False
        self._t_rows = norm
        self._t_scan = scan
        self._t_loaded_path = path
        saved = payload.get("saved_at") or ""
        self.t_src_label.configure(
            text=f"排查存档（{os.path.basename(path)}）" + (f"｜{saved}" if saved else ""))
        self._t_render()
        self.log_line(f"风险排查：载入存档 {os.path.basename(path)}，{len(norm)} 只")
        return True

    def _t_load_watchlist(self, quiet=False):
        """v187：以当前真实自选清单为默认排查池；随自选增删实时同步。
        旧连续在榜榜单、旧排查存档仍可在左栏手动点选回看。"""
        watch = self._watchlist_read()
        norm, seen = [], set()
        for w in watch:
            code = self._plain_code(w.get("代码", ""))
            if not code or code in seen:
                continue
            seen.add(code)
            norm.append({"code": code, "name": str(w.get("名称", "") or ""), "extra": w})
        self._t_rows = norm
        self._t_scan = {}
        self._t_loaded_path = None
        if norm:
            self.t_src_label.configure(text=f"当前自选（{len(norm)} 只）")
        else:
            self.t_src_label.configure(text="当前自选为空，先到自选页加入")
        if not quiet:
            self.log_line(f"排查页：载入当前自选 {len(norm)} 只")
        self._t_render()

    def _t_try_load_latest_risk(self):
        """启动时载入最近一份排查存档，恢复上次排查结果。"""
        files = self._t_archive_list_files()
        if not files:
            return
        self._t_load_risk_archive(files[0])

    def _t_refresh_archive(self):
        """刷新左栏排查存档列表。"""
        self._t_archive_files = self._t_archive_list_files()
        if not hasattr(self, "t_archive_list"):
            return
        self.t_archive_list.delete(0, "end")
        for p in self._t_archive_files:
            self.t_archive_list.insert("end", os.path.splitext(os.path.basename(p))[0])

    def _t_save_archive_manual(self):
        if not getattr(self, "_t_rows", None) or not getattr(self, "_t_scan", None):
            messagebox.showinfo("提示", "还没有排查结果，先点「开始排查」")
            return
        jpath = self._t_save_risk_archive()
        if jpath:
            self._t_refresh_archive()
            messagebox.showinfo("保存成功", f"已保存排查结果：\n{jpath}")
        else:
            messagebox.showwarning("保存失败", "结果没能写入存档目录")

    def _t_load_archive_selected(self):
        sel = self.t_archive_list.curselection()
        if not sel:
            messagebox.showinfo("提示", "先在存档列表选一份")
            return
        idx = sel[0]
        if idx >= len(self._t_archive_files):
            return
        self._t_load_risk_archive(self._t_archive_files[idx])

    def _t_delete_archive_selected(self):
        sel = self.t_archive_list.curselection()
        if not sel:
            messagebox.showinfo("提示", "先在存档列表选一份")
            return
        idx = sel[0]
        if idx >= len(self._t_archive_files):
            return
        path = self._t_archive_files[idx]
        try:
            real = os.path.realpath(path)
            base = os.path.realpath(RISK_DIR)
            if not (real == base or real.startswith(base + os.sep)):
                messagebox.showerror("删除失败", "文件不在存档目录内，拒绝删除")
                return
        except Exception:
            pass
        if not path.lower().endswith(".json"):
            return
        name = os.path.basename(path)
        ask = messagebox.askyesno("删除排查存档", f"确定删除存档「{name}」吗？\n删除后不可恢复。")
        if not ask:
            return
        try:
            os.remove(path)
        except Exception as e:
            messagebox.showwarning("删除失败", f"{type(e).__name__}: {e}")
            return
        cur = getattr(self, "_t_loaded_path", None)
        if cur and os.path.realpath(cur) == real:
            self._t_rows = []
            self._t_scan = {}
            self._t_loaded_path = None
            for iid in list(self.t_tree.get_children()):
                self.t_tree.delete(iid)
            self.t_src_label.configure(text="未选择榜单")
            self.t_result_info.configure(text="先在上面选一份榜单")
        self._t_refresh_archive()
        self.log_line(f"风险排查：删除存档 {name}")

    # 勾选的组 → 要被「剔除」的关键词集合（命中即判未通过）
    def _t_excl(self):
        ex = set()
        for i, (_n, words, _k) in enumerate(CHECK_GROUPS):
            v = self.t_excl_vars.get(i)
            if v is not None and v.get():
                ex.update(words)
        return ex

    def _t_set_all(self, val):
        for v in self.t_excl_vars.values():
            v.set(bool(val))
        self._t_render()

    def _t_set_default(self):
        """恢复默认：8 个负面档全勾（剔除），注意档不勾（放过）"""
        for i, (_n, _w, k) in enumerate(CHECK_GROUPS):
            self.t_excl_vars[i].set(k == "bad")
        self._t_render()

    def _fin_normalize(self, fin):
        """兼容旧存档字段（归母净利润 / 净利润同比% / 营收同比%）归一到新键"""
        f = dict(fin)
        if f.get("net_profit") is None and f.get("归母净利润") is not None:
            f["net_profit"] = f["归母净利润"]
        if f.get("profit_yoy") is None and f.get("净利润同比%") is not None:
            f["profit_yoy"] = f["净利润同比%"]
        if f.get("revenue_yoy") is None and f.get("营收同比%") is not None:
            f["revenue_yoy"] = f["营收同比%"]
        return f

    def _fmt_fin_val(self, key, v):
        if v is None:
            return "—"
        try:
            v = float(v)
        except Exception:
            return str(v)
        unit = FIN_UNIT.get(key)
        if unit == "yi":
            return f"{v / 1e8:.2f}亿"
        if unit == "yuan":
            return f"{v:.2f}元"
        if unit == "pct":
            return ("+" if v >= 0 else "") + f"{v:.1f}%"
        if unit == "x":
            return f"{v:.2f}"
        if unit == "days":
            return f"{v:.0f}天"
        return f"{v}"

    def _t_fin_summary(self, fin):
        """结果表「财务」列短摘要：净利润｜净利同比｜ROE"""
        if not fin or fin.get("error"):
            return "—"
        f = self._fin_normalize(fin)
        parts = []
        if f.get("net_profit") is not None:
            parts.append("净利 " + self._fmt_fin_val("net_profit", f["net_profit"]))
        if f.get("profit_yoy") is not None:
            parts.append("同比 " + self._fmt_fin_val("profit_yoy", f["profit_yoy"]))
        if f.get("roe") is not None:
            parts.append("ROE " + self._fmt_fin_val("roe", f["roe"]))
        return "｜".join(parts) if parts else "—"

    def _t_fin_lines(self, fin):
        """明细弹窗财务摘要块：全套指标分行"""
        if not fin:
            return []
        if fin.get("error"):
            return [f"财务摘要：{fin['error']}"]
        f = self._fin_normalize(fin)
        out = [f"报告期：{f.get('报告期') or '—'}"]
        for key, label in FIN_LABEL.items():
            out.append(f"{label}：{self._fmt_fin_val(key, f.get(key))}")
        return out

    # ===== v108 综合财务评分 =====
    def _fin_num(self, fin, key):
        v = fin.get(key) if fin else None
        if v is None:
            return None
        try:
            x = float(v)
            return None if (x != x) else x  # NaN
        except Exception:
            return None

    def _load_spot_map(self):
        """懒加载最新一份 out/spot_*.csv，建 code→{pe_ttm,pb,total_mv,circ_mv}"""
        if hasattr(self, "_spot_map") and self._spot_map is not None:
            return self._spot_map
        self._spot_map = {}
        try:
            files = sorted(glob.glob(os.path.join(OUT_DIR, "spot_*.csv")))
            if not files:
                return self._spot_map
            with open(files[-1], "r", encoding="utf-8-sig", newline="") as fp:
                for row in csv.DictReader(fp):
                    c6 = str(row.get("code") or row.get("代码") or "").strip().zfill(6)[-6:]
                    if not c6:
                        continue

                    def _f(k):
                        try:
                            return float(row[k]) if row.get(k) not in (None, "", "—") else None
                        except Exception:
                            return None
                    self._spot_map[c6] = {"pe_ttm": _f("pe_ttm"), "pb": _f("pb"),
                                          "total_mv": _f("total_mv"), "circ_mv": _f("circ_mv")}
        except Exception:
            pass
        return self._spot_map

    def _fin_judge(self, key, v, f):
        """返回 (grade, band)；grade∈good/warn/bad/none，band 区间文案"""
        if v is None:
            return "none", "数据不足"
        try:
            v = float(v)
        except Exception:
            return "none", "数据不足"
        if key == "net_profit_deducted":
            g = "bad" if v < 0 else "good"
        elif key == "gross_margin":
            g = "good" if v >= 30 else ("warn" if v >= 15 else ("warn" if v >= 0 else "bad"))
        elif key == "net_margin":
            g = "good" if v >= 10 else ("warn" if v >= 3 else ("warn" if v >= 0 else "bad"))
        elif key == "roe":
            g = "good" if v >= 15 else ("warn" if v >= 8 else ("warn" if v >= 0 else "bad"))
        elif key == "eps":
            g = "good" if v > 0 else "bad"
        elif key == "revenue_yoy":
            g = "good" if v >= 0 else ("warn" if v >= -20 else "bad")
        elif key == "profit_yoy":
            g = "good" if v >= 0 else ("warn" if v >= -30 else "bad")
        elif key == "debt_ratio":
            g = "good" if v <= 60 else ("warn" if v <= 70 else "bad")
        elif key == "current_ratio":
            g = "good" if v >= 1.5 else ("warn" if v >= 1 else "bad")
        elif key == "quick_ratio":
            g = "good" if v >= 1 else ("warn" if v >= 0.5 else "bad")
        elif key == "ocf":
            g = "good" if v > 0 else ("warn" if v == 0 else "bad")
        elif key == "ocf_to_np":
            npv = self._fin_num(f, "net_profit")
            if npv is None or npv <= 0:
                return "none", "净利为负，该指标失真"
            g = "good" if v >= 1 else ("warn" if v >= 0.5 else "bad")
        elif key == "ocf_ps":
            g = "good" if v > 0 else "bad"
        elif key == "ar_days":
            g = "good" if v <= 60 else ("warn" if v <= 120 else "bad")
        elif key == "inv_days":
            g = "good" if v <= 90 else ("warn" if v <= 150 else "bad")
        elif key == "goodwill_ratio":
            g = "good" if v < 10 else ("warn" if v <= 30 else "bad")
        elif key == "pe_ttm":
            if v <= 0:
                return "none", "亏损/无PE，不计分"
            g = "good" if v <= 15 else ("warn" if v <= 30 else "bad")
        elif key == "pb":
            g = "good" if v <= 1.5 else ("warn" if v <= 3 else "bad")
        else:
            g = "none"
        band = {"good": "安全区间", "warn": "观察区间", "bad": "风险区间", "none": "数据不足"}[g]
        return g, band

    def _fin_item_value(self, key, f, spot):
        """返回 (raw, display)；估值项从快照取，goodwill_ratio 现算"""
        if key == "pe_ttm":
            raw = (spot or {}).get("pe_ttm")
            return raw, (f"{raw:.1f}倍" if raw is not None else "—")
        if key == "pb":
            raw = (spot or {}).get("pb")
            return raw, (f"{raw:.2f}倍" if raw is not None else "—")
        if key == "circ_mv":
            raw = (spot or {}).get("circ_mv")
            if raw is None:
                return None, "—"
            yi = raw / 1e8
            tag = "大盘" if yi >= 1000 else ("中盘" if yi >= 200 else "小盘")
            return raw, f"{yi:.0f}亿（{tag}）"
        if key == "goodwill_ratio":
            gw = self._fin_num(f, "goodwill")
            eq = self._fin_num(f, "equity")
            if gw is None or eq is None or eq <= 0:
                return None, "—"
            ratio = gw / eq * 100.0
            return ratio, f"{ratio:.1f}%"
        return self._fin_num(f, key), None

    def _fin_assess(self, fin, code):
        """综合财务评分。返回 dict: score/grade/items/group_scores/n_scored/hard_risks/note"""
        f = self._fin_normalize(fin) if fin else {}
        spot = self._load_spot_map().get(str(code)[-6:], {})
        items, group_scores, hard = [], {}, []
        for key, label, group, direction, unit in FIN_RULES:
            raw, disp = self._fin_item_value(key, f, spot)
            if direction == "size":
                grade, band, score = "none", "规模项，不计分", None
            else:
                grade, band = self._fin_judge(key, raw, f)
                score = FIN_SCORE.get(grade)
            if disp is None:
                disp = self._fmt_fin_val(key, raw)
            items.append({"key": key, "label": label, "group": group, "raw": raw,
                          "value": disp, "grade": grade, "score": score, "band": band})
            if score is not None:
                group_scores.setdefault(group, []).append(score)
        # 硬风险一票降档
        nd = self._fin_num(f, "net_profit_deducted")
        if nd is not None and nd < 0:
            hard.append("扣非净利为负（主业亏损）")
        oc = self._fin_num(f, "ocf")
        if oc is not None and oc < 0:
            hard.append("经营现金流净额为负")
        dr = self._fin_num(f, "debt_ratio")
        if dr is not None and dr > 70:
            hard.append(f"资产负债率 {dr:.0f}% 过高")
        bps = self._fin_num(f, "bps")
        if bps is not None and bps <= 0:
            hard.append("每股净资产≤0（资不抵债）")
        # 组均分 → 组间加权（权重按可得组归一）
        group_avg, w_sum, score_sum = {}, 0.0, 0.0
        for g, vals in group_scores.items():
            group_avg[g] = sum(vals) / len(vals)
            w = FIN_GROUP_WEIGHT.get(g, 0.0)
            score_sum += group_avg[g] * w
            w_sum += w
        n_scored = sum(len(v) for v in group_scores.values())
        if n_scored < 5 or w_sum <= 0:
            grade, score = "数据不足", None
        else:
            score = round(score_sum / w_sum, 1)
            grade = "优" if score >= 80 else ("良" if score >= 60 else "差")
            if len(hard) >= 2:
                grade = "差"
            elif len(hard) == 1 and grade == "优":
                grade = "良"
        note = ("硬风险：" + "；".join(hard)) if hard else ""
        return {"score": score, "grade": grade, "items": items,
                "group_scores": group_avg, "n_scored": n_scored,
                "hard_risks": hard, "note": note, "spot": spot}

    def _t_eval(self, rec):
        """勾选＝剔除条件。返回 (状态, 被剔除的关键词, 保留的关键词, 保留命中列表, 剔除命中列表)
        状态：ok＝通过且没有任何命中 / warn＝通过但命中的都在未勾选组 / bad＝命中勾选组（未通过）
        """
        ex = self._t_excl()
        _d, keep_h, drop_h, drop_w, keep_w = set(), [], [], set(), set()
        for h in (rec.get("hits") or []):
            ws = [w for w in (h.get("words") or [h.get("why", "")]) if w]
            if not ws:
                continue
            hit_drop = [w for w in ws if w in ex]
            hit_keep = [w for w in ws if w not in ex]
            if hit_drop:
                drop_h.append(h)
                drop_w.update(hit_drop)
            if hit_keep:
                keep_h.append(h)
                keep_w.update(hit_keep)
        if drop_w:
            st = "bad"
        elif keep_w:
            st = "warn"
        else:
            st = "unknown" if (rec.get("error") and not rec.get("hits")) else "ok"
        return st, drop_w, keep_w, keep_h, drop_h

    def _t_render(self):
        if not getattr(self, "_t_rows", None):
            self.t_result_info.configure(text="先在上面选一份榜单")
            return
        titles = {"code": "代码", "name": "名称", "res": "结果",
                  "grade": "档位", "fgrade": "财务评级", "fin": "财务摘要",
                  "cut": "剔除类别", "keep": "保留类别", "detail": "最近一条"}
        widths = {"code": 96, "name": 100, "res": 60, "grade": 60, "fgrade": 88,
                  "fin": 200, "cut": 200, "keep": 180, "detail": 300}
        cols = list(titles)
        self.t_tree.configure(columns=cols, show="headings")
        for c in cols:
            self.t_tree.heading(c, text=titles[c], anchor="center")
            self.t_tree.column(c, width=widths[c], anchor="center",
                               stretch=False, minwidth=52)
        for iid in list(self.t_tree.get_children()):
            self.t_tree.delete(iid)
        self._t_fin_assess = {}
        show_fail = bool(self.t_show_fail_var.get())
        only_fin_bad = bool(self.t_fin_bad_var.get())
        n_pass = n_fail = n_clean = n_warn = n_un = 0
        for r in self._t_rows:
            code = r["code"]
            rec = self._t_scan.get(code)
            if not rec:
                res, grade, fgrade, cut, keep, detail, fin = "未排查", "—", "—", "", "", "", "—"
            else:
                st, dw, kw, _kh, _dh = self._t_eval(rec)
                fin = self._t_fin_summary(rec.get("fin"))
                assess = self._fin_assess(rec.get("fin"), code)
                self._t_fin_assess[code] = assess
                fgrade = (f"{assess['grade']} {assess['score']:.0f}"
                          if assess["score"] is not None else assess["grade"])
                if st == "bad":
                    res = "未通过"
                    kind_bad = any(CHECK_WORD_KIND.get(w) == "bad" for w in dw)
                    grade = "负面" if kind_bad else "注意"
                    n_fail += 1
                elif st == "ok":
                    res, grade, n_pass, n_clean = "通过", "干净", n_pass + 1, n_clean + 1
                elif st == "warn":
                    res, grade, n_pass, n_warn = "通过", "注意", n_pass + 1, n_warn + 1
                else:
                    res, grade = "取数失败", "—"
                    n_un += 1
                cut = "、".join(sorted(dw))[:40]
                keep = "、".join(sorted(kw))[:34]
                if st == "bad":
                    detail = (_dh[0].get("text") if _dh else "")[:42]
                else:
                    detail = (_kh[0].get("text") if _kh else "")[:42]
            if rec is None:
                tag = "unknown"
            elif res == "通过":
                tag = "warn" if grade == "注意" else "ok"
            elif res == "未通过":
                tag = "bad"
            else:
                tag = "unknown"
            if self.t_tree.exists(code):          # 防重复 iid（重算/连点时会撞）
                self.t_tree.delete(code)
            self.t_tree.insert("", "end", iid=code,
                               values=[code, r.get("name", ""), res, grade, fgrade, fin, cut, keep, detail],
                               tags=(tag,))
            if res == "未通过" and not show_fail:
                self.t_tree.detach(code)
            if only_fin_bad:
                _a = self._t_fin_assess.get(code)
                if not _a or _a["grade"] != "差":
                    self.t_tree.detach(code)
        self.t_result_info.configure(
            text=f"共 {len(self._t_rows)} 只｜通过 {n_pass}（干净 {n_clean}｜注意 {n_warn}）"
                 f"｜未通过 {n_fail}" + (f"｜失败 {n_un}" if n_un else ""))
        if self._t_rows and not self._t_scan:
            self.t_info.configure(text="还没排查：点「开始排查」")
        elif show_fail:
            self.t_info.configure(text="当前显示全部（含未通过）；勾选条件会立即重算，不联网")
        else:
            self.t_info.configure(text="默认只显示通过；勾选条件会立即重算，不联网")

    def _t_show_detail(self, event=None):
        sel = self.t_tree.selection()
        if not sel:
            return
        code = sel[0]
        rec = self._t_scan.get(code) or {}
        if not rec:
            messagebox.showinfo("明细", "这只还没排查")
            return
        st, dw, kw, kh, dh = self._t_eval(rec)
        assess = getattr(self, "_t_fin_assess", {}).get(code) or \
            self._fin_assess(rec.get("fin"), code)

        def _is_fin(h):
            ws = set(h.get("words") or [h.get("why", "")])
            return bool(ws & FIN_WORDS)

        notice_hits = [h for h in (kh + dh) if not _is_fin(h)]
        fin_hits = [h for h in (kh + dh) if _is_fin(h)]

        win = tk.Toplevel(self.root)
        win.title("风险排查明细")
        win.geometry("720x560")
        txt = tk.Text(win, wrap="word", font=("Microsoft YaHei", 12),
                      padx=12, pady=10, relief="flat", bg="#ffffff")
        sb = ttk.Scrollbar(win, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.tag_configure("head", font=("Microsoft YaHei", 13, "bold"),
                          foreground="#1c3a5e", spacing3=4)
        txt.tag_configure("sec", font=("Microsoft YaHei", 12, "bold"),
                          foreground="#33506e", spacing1=6)
        txt.tag_configure("gray", foreground="#777777")
        txt.tag_configure("good", foreground="#1a7f4b")
        txt.tag_configure("warn", foreground="#b8860b")
        txt.tag_configure("bad", foreground="#c0392b")
        txt.tag_configure("grade_good", font=("Microsoft YaHei", 13, "bold"), foreground="#1a7f4b")
        txt.tag_configure("grade_warn", font=("Microsoft YaHei", 13, "bold"), foreground="#b8860b")
        txt.tag_configure("grade_bad", font=("Microsoft YaHei", 13, "bold"), foreground="#c0392b")
        txt.tag_configure("grade_none", font=("Microsoft YaHei", 13, "bold"), foreground="#777777")
        lnk = {"i": 0}

        def add_link(text, url):
            if not url:
                txt.insert("end", text)
                return
            tid = f"tlnk{lnk['i']}"
            lnk["i"] += 1
            txt.insert("end", text, tid)
            txt.tag_configure(tid, foreground="#1a5fb4", underline=True)
            txt.tag_bind(tid, "<Button-1>",
                         lambda e, u=url: self._st_open_url(u))
            txt.tag_bind(tid, "<Enter>",
                         lambda e: txt.configure(cursor="hand2"))
            txt.tag_bind(tid, "<Leave>",
                         lambda e: txt.configure(cursor="xterm"))

        txt.insert("end", f"{code} {self.t_tree.set(code, 'name')}　"
                          f"结果：{self.t_tree.set(code, 'res')}\n", "head")
        txt.insert("end", f"剔除类别：{'、'.join(sorted(dw)) or '无'}\n")
        txt.insert("end", f"保留类别：{'、'.join(sorted(kw)) or '无'}\n")

        txt.insert("end", "■ 公告风险\n", "sec")
        if notice_hits:
            for h in notice_hits[:25]:
                mark = "剔除" if h in dh else "保留"
                txt.insert("end", f"[{h.get('date', '')}] ({mark}) "
                                  f"{h.get('why', '')}  ")
                add_link(h.get("text", ""), h.get("url", ""))
                txt.insert("end", "\n")
        else:
            txt.insert("end", "（无公告命中）\n", "gray")

        txt.insert("end", "■ 综合财务评分（19 项，通用经验阈值，非行业对标）\n", "sec")
        grade = assess["grade"]
        score = assess["score"]
        if score is None:
            txt.insert("end", f"综合评级：{grade}（仅取得 {assess['n_scored']} 项，数据不足）\n", "grade_none")
        else:
            gtag = {"优": "grade_good", "良": "grade_warn", "差": "grade_bad"}.get(grade, "grade_none")
            txt.insert("end", f"综合评级：{grade}　加权得分 {score:.1f}（计入 {assess['n_scored']} 项）\n", gtag)
        if assess["note"]:
            txt.insert("end", assess["note"] + "\n", "bad")
        items_by = {}
        for it in assess["items"]:
            items_by.setdefault(it["group"], []).append(it)
        for g in ["盈利", "成长", "偿债", "现金流", "营运", "估值"]:
            if g not in items_by:
                continue
            ga = assess["group_scores"].get(g)
            head = f"【{g}】" + (f" 组均 {ga:.0f}" if ga is not None else "")
            txt.insert("end", head + "\n", "sec")
            for it in items_by[g]:
                glabel = FIN_GRADE_LABEL.get(it["grade"], "—")
                gtag = it["grade"] if it["grade"] in ("good", "warn", "bad") else "gray"
                txt.insert("end", f"  {it['label']}：{it['value']}　")
                txt.insert("end", f"[{glabel}] ", gtag)
                txt.insert("end", f"{it['band']}\n", "gray")
        if fin_hits:
            for h in fin_hits:
                mark = "剔除" if h in dh else "保留"
                txt.insert("end", f"[{h.get('date', '')}] ({mark}) "
                                  f"{h.get('why', '')}  {h.get('text', '')}\n")
        txt.configure(state="disabled")

    def _t_run(self):
        if not getattr(self, "_t_rows", None):
            messagebox.showinfo("提示", "先在左边选一份榜单（或在「截面数据选股·连续在榜」保存一份）")
            return
        if self._t_scanning:
            return
        try:
            days = max(30, int(str(self.t_days_var.get()).strip() or "180"))
        except Exception:
            days = 180
        codes = [r["code"] for r in self._t_rows]
        self._t_scanning = True
        self.t_btn_run.configure(state="disabled", text="排查中…")
        self.log_line(f"风险排查：{len(codes)} 只，公告回看 {days} 天"
                      f"（勾选剔除条件可随时重算）")
        threading.Thread(target=self._t_worker, args=(codes, days), daemon=True).start()

    def _t_worker(self, codes, days):
        out = os.path.join(BASE_DIR, "cache", "check_scan_last.json")
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if os.path.exists(out):
                os.remove(out)          # 防旧结果冒充
        except Exception:
            pass
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "notice_scan_v6.py"),
               "--codes", ",".join(codes), "--days", str(days), "--out", out]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        tail = ""
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                tail = line[-200:]
                if line.startswith("["):
                    self.queue.put(("t_scan_progress", line))
            rc = p.wait()
            err = None if rc == 0 else (rc, tail)
            if rc != 0:
                self.queue.put(("t_scan_progress", f"排查子进程异常退出（{rc}）：{tail}"))
        except Exception as e:
            err = (-1, f"{type(e).__name__}: {e}")
        data = None
        try:
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        self.queue.put(("t_scan_done", (data, err)))

    def _t_apply(self, data, err):
        self._t_scanning = False
        self.t_btn_run.configure(state="normal", text="开始排查")
        if not data:
            self.log_line(f"风险排查失败：{err}")
            messagebox.showwarning("排查失败", f"没拿到结果：{err}")
            return
        self._t_scan = {r.get("code"): r for r in data}
        self._t_render()
        self._t_save_risk_archive()
        self._t_refresh_archive()
        self.log_line(f"风险排查完成：{self.t_result_info.cget('text')}"
                      "（勾选条件可即时重算，点「导出」取名单）")

    def _t_export(self, only_pass):
        if not self._t_rows:
            messagebox.showinfo("提示", "还没载入榜单")
            return
        if not self._t_scan:
            messagebox.showinfo("提示", "还没排查，先点「开始排查」")
            return
        rows = []
        for r in self._t_rows:
            rec = self._t_scan.get(r["code"])
            if not rec:
                continue
            st, _dw, _kw, _kh, _dh = self._t_eval(rec)
            if only_pass and st == "bad":
                continue
            rows.append((self._plain_code(r["code"]), r.get("name", "")))
        if not rows:
            messagebox.showinfo("提示",
                                "按当前勾选条件没有通过的股票。\n"
                                "少数条件勾得太严的话，取消几组剔除条件再试。")
            return
        tag = "通过" if only_pass else "全部"
        self._export_ths_rows(rows, f"排查_{tag}_%m%d_%H%M",
                              f"这批按当前勾选的剔除条件导出（{'只含通过' if only_pass else '含未通过'}）。")

    def _t_export_watchlist(self, only_pass):
        """把排查结果按通过/全部追加进固定自选清单（去重、不覆盖原有行）。"""
        if not self._t_rows:
            messagebox.showinfo("提示", "还没载入榜单")
            return
        if not self._t_scan:
            messagebox.showinfo("提示", "还没排查，先点「开始排查」")
            return
        items = []
        for r in self._t_rows:
            rec = self._t_scan.get(r["code"])
            if not rec:
                continue
            st, _dw, _kw, _kh, _dh = self._t_eval(rec)
            if only_pass and st == "bad":
                continue
            c6 = self._plain_code(r["code"])
            if c6:
                items.append({"code": c6, "name": r.get("name", "")})
        if not items:
            messagebox.showinfo("提示",
                                "按当前勾选条件没有可加入自选的股票。\n"
                                "少数条件勾得太严的话，取消几组剔除条件再试。")
            return
        added, dup = self._watchlist_add(items)
        total = len(self._watchlist_read())
        tag = "通过" if only_pass else "全部"
        self.log_line(f"自选（风险排查·{tag}）：追加 {len(added)} 只，"
                      f"已存在 {len(dup)} 只，清单共 {total} 只")
        messagebox.showinfo("已加入自选",
                            f"按「{tag}」新增 {len(added)} 只，已在清单 {len(dup)} 只。\n"
                            f"清单共 {total} 只：\n{self._watchlist_path()}")
        self._refresh_watch_tab()

    # ---------- 页签：综合裁决 ----------
    _VD_VERDICT_COLOR = {"buy": "#1a7f4b", "watch": "#b8860b",
                         "avoid": "#c0392b", "pending": "#777777"}
    _VD_LEVEL_LABEL = {"fatal": "致命", "warn": "注意", "pos": "正面"}

    def _build_verdict_tab(self, parent):
        import verdict_engine_v2 as ve
        self._vd_ve = ve
        self._vd_current = None
        self._vd_result = None
        self._vd_rows = []

        top = ttk.Frame(parent, padding=(8, 6))
        top.pack(side="top", fill="x")
        ttk.Label(top, text="综合裁决：风险排查 + AI 个股分析 → 可买 / 观望 / 禁买",
                  font=("Microsoft YaHei", 12, "bold")).pack(side="left")
        ttk.Button(top, text="刷新", command=self._vd_refresh_list).pack(side="right")
        ttk.Label(top, text="（左栏默认当前自选，送入的命中名单并入；两块材料齐备才出结论；不利因素可人工复核排除）",
                  foreground="#777").pack(side="right", padx=12)

        paned = ttk.PanedWindow(parent, orient="horizontal")
        paned.pack(side="top", fill="both", expand=True, padx=8, pady=6)

        # 左栏：候选清单
        left = ttk.Frame(paned, width=230)
        paned.add(left, weight=1)
        lcols = [("code", "代码", 80), ("name", "名称", 90),
                 ("ai", "AI", 40), ("risk", "排查", 40), ("verdict", "裁决", 60)]
        self._vd_tree = ttk.Treeview(left, columns=[c[0] for c in lcols],
                                     show="headings", selectmode="browse")
        for key, txt, w in lcols:
            self._vd_tree.heading(key, text=txt)
            self._vd_tree.column(key, width=w, anchor="center")
        self._vd_tree.pack(side="left", fill="both", expand=True)
        vsb = ttk.Scrollbar(left, orient="vertical", command=self._vd_tree.yview)
        vsb.pack(side="right", fill="y")
        self._vd_tree.configure(yscrollcommand=vsb.set)
        self._vd_tree.bind("<<TreeviewSelect>>", self._vd_on_select)

        # 中栏：不利因素清单 + 行内复核
        mid = ttk.Frame(paned)
        paned.add(mid, weight=3)
        head_row = ttk.Frame(mid)
        head_row.pack(anchor="w", fill="x")
        ttk.Label(head_row, text="不利因素（排查 + AI 归并去重）",
                  font=("Microsoft YaHei", 10, "bold")).pack(side="left")
        ttk.Label(head_row,
                  text="  单击「复核」列＝排除/恢复；单击因素＝看来源；右键＝填备注",
                  foreground="#888").pack(side="left", padx=8)
        mcols = [("cat", "类别", 90), ("item", "因素", 260),
                 ("src", "来源", 110), ("level", "档位", 56), ("review", "复核", 76)]
        midwrap = ttk.Frame(mid)
        midwrap.pack(fill="both", expand=True)
        self._vd_mid = ttk.Treeview(midwrap, columns=[c[0] for c in mcols],
                                    show="headings", selectmode="browse")
        for key, txt, w in mcols:
            self._vd_mid.heading(key, text=txt)
            self._vd_mid.column(key, width=w, anchor="center")
        self._vd_mid.pack(side="left", fill="both", expand=True)
        mb = ttk.Scrollbar(midwrap, orient="vertical", command=self._vd_mid.yview)
        mb.pack(side="right", fill="y")
        self._vd_mid.configure(yscrollcommand=mb.set)
        self._vd_mid.bind("<ButtonRelease-1>", self._vd_mid_click)

        # 右栏：结论卡
        right = ttk.Frame(paned, width=280)
        paned.add(right, weight=2)
        self._vd_concl = ttk.Label(right, text="—", font=("Microsoft YaHei", 16, "bold"),
                                   anchor="center")
        self._vd_concl.pack(anchor="center", pady=(6, 2))
        self._vd_gate = ttk.Label(right, text="", foreground="#777", wraplength=260,
                                  justify="left")
        self._vd_gate.pack(anchor="w", padx=8)
        ttk.Label(right, text="打分明细", font=("Microsoft YaHei", 10, "bold")).pack(
            anchor="w", padx=8, pady=(8, 2))
        self._vd_detail = ttk.Treeview(right, columns=("label", "delta"),
                                        show="headings", height=8)
        self._vd_detail.heading("label", text="项目")
        self._vd_detail.heading("delta", text="加减")
        self._vd_detail.column("label", width=190)
        self._vd_detail.column("delta", width=56, anchor="center")
        self._vd_detail.pack(fill="both", expand=True, padx=8)
        ttk.Label(right, text="三块 AI 结论", font=("Microsoft YaHei", 10, "bold")).pack(
            anchor="w", padx=8, pady=(8, 2))
        self._vd_ai_box = ttk.Frame(right)
        self._vd_ai_box.pack(fill="x", padx=8)
        refill = ttk.Frame(right)
        refill.pack(fill="x", padx=8, pady=(6, 0))
        self._vd_refill_tip = ttk.Label(refill, text="", foreground="#c0392b",
                                         wraplength=170, justify="left")
        self._vd_refill_tip.pack(side="left")
        self._vd_refill_btn = ttk.Button(refill, text="重新分析补齐三块",
                                         command=self._vd_refill_run)
        self._vd_refill_btn.pack(side="right")
        ttk.Label(right, text="利好条目", font=("Microsoft YaHei", 10, "bold")).pack(
            anchor="w", padx=8, pady=(8, 2))
        self._vd_pos_box = ttk.Frame(right)
        self._vd_pos_box.pack(fill="x", padx=8)

    # ---- 数据组装 ----
    def _vd_ai_report(self, code6):
        """读该票最新一份 AI 分析存档，返回 rep dict；无档返回 None。"""
        entries = self._st_scan_reports(code6)
        for e in entries:
            if e.get("json") and os.path.exists(e["json"]):
                try:
                    with open(e["json"], encoding="utf-8") as f:
                        d = json.load(f)
                    rep = d.get("rep") if isinstance(d.get("rep"), dict) else d
                    if isinstance(rep, dict):
                        return rep
                except Exception:
                    pass
        return None

    def _vd_find_rec(self, code6):
        """排查记录：内存优先，兜底扫排查存档目录。"""
        rec = self._t_scan.get(code6) if hasattr(self, "_t_scan") else None
        if rec:
            return rec
        if os.path.isdir(RISK_DIR):
            for fn in sorted(os.listdir(RISK_DIR), reverse=True):
                if not fn.lower().endswith(".json"):
                    continue
                try:
                    with open(os.path.join(RISK_DIR, fn), encoding="utf-8") as f:
                        payload = json.load(f)
                    scan = payload.get("scan") or {}
                    if code6 in scan:
                        return scan[code6]
                    for r in (payload.get("rows") or []):
                        cc = self._plain_code(r if isinstance(r, str)
                                               else r.get("code") or r.get("sym"))
                        if cc == code6:
                            return {"hits": [], "fin": {}}
                except Exception:
                    pass
        return None

    def _vd_candidates(self):
        """v200：候选票 = 当前自选 ∪ 本次显式送入裁决的收件箱名单（_vd_inbox）。
        全局 results（载入历史方案/旧扫描残留）不再并入裁决；历史 AI 分析 / 风险排查存档
        只作为裁决时读取的材料，不驱动左栏；已移出自选的票不残留，加回自选后才重新进入。"""
        names = self._st_load_names()
        out, seen = {}, set()

        def add(code, name=""):
            c6 = self._plain_code(code) or self._st_six(code)
            if not c6 or c6 in seen:
                return
            seen.add(c6)
            out[c6] = name or names.get(c6, "")

        for w in self._watchlist_read():
            add(w.get("代码"), w.get("名称", ""))
        for r in getattr(self, "_vd_inbox", []) or []:
            add(r.get("code") or r.get("sym"), r.get("name", ""))
        return [{"code": c, "name": n} for c, n in out.items()]

    def _vd_build_bundle(self, code6, name=""):
        ve = self._vd_ve
        rep = self._vd_ai_report(code6)
        ai = {}
        notices = {}
        ai_done = False
        if rep:
            ai = {"tech": rep.get("tech") or {}, "basic": rep.get("basic") or {},
                  "noticeagent": rep.get("noticeagent") or {}}
            notices = rep.get("notices") or {}
            ai_done = any(isinstance(ai[k], dict) and ai[k].get("sections")
                           for k in ai) or any(
                isinstance(ai[k], dict) and ai[k].get("verdict") for k in ai)

        rec = self._vd_find_rec(code6)
        risk_done = bool(rec and (rec.get("hits") or rec.get("fin")))

        fin_grade = ""
        if rec and rec.get("fin"):
            try:
                assess = self._fin_assess(rec.get("fin"), code6)
                fin_grade = assess.get("grade") or ""
            except Exception:
                fin_grade = ""

        review = ve.load_review(code6)
        return {"code": code6, "name": name, "ai_done": ai_done,
                "risk_done": risk_done, "ai": ai, "notices": notices,
                "rec": rec, "fin_grade": fin_grade, "review": review}

    def _vd_eval(self, code6, name=""):
        bundle = self._vd_build_bundle(code6, name)
        return self._vd_ve.evaluate(bundle)

    # ---- 左栏列表 ----
    def _vd_refresh_list(self):
        if not hasattr(self, "_vd_tree"):
            return
        self._vd_rows = []
        for item in self._vd_candidates():
            res = self._vd_eval(item["code"], item["name"])
            self._vd_rows.append({"code": item["code"], "name": item["name"],
                                  "ai": res["gate"]["ai_done"],
                                  "risk": res["gate"]["risk_done"],
                                  "verdict": res["verdict"],
                                  "label": res["verdict_label"],
                                  "score": res["score"]})
        self._vd_tree.delete(*self._vd_tree.get_children())
        order = {"avoid": 0, "watch": 1, "pending": 2, "buy": 3}
        self._vd_rows.sort(key=lambda r: (order.get(r["verdict"], 9), -r["score"]))
        for r in self._vd_rows:
            self._vd_tree.insert("", "end", iid=r["code"],
                                  values=(r["code"], r["name"],
                                          "✓" if r["ai"] else "✗",
                                          "✓" if r["risk"] else "✗", r["label"]))
        # 颜色标记裁决档
        for r in self._vd_rows:
            tag = r["verdict"]
            self._vd_tree.item(r["code"], tags=(tag,))
            self._vd_tree.tag_configure(tag, foreground=self._VD_VERDICT_COLOR[tag])
        if self._vd_current:
            self._vd_tree.selection_set(self._vd_current)

    def _vd_on_select(self, event=None):
        sel = self._vd_tree.selection()
        if not sel:
            return
        code6 = sel[0]
        row = next((r for r in self._vd_rows if r["code"] == code6), None)
        self._vd_show(code6, row["name"] if row else "")

    def _vd_refill_run(self):
        """旧档缺结构化结论时，复用个股分析三块链路重跑；跑完自动覆盖最新旧档落盘。"""
        code6 = self._vd_current
        if not code6:
            return
        running = getattr(self, "_st_running", None)
        if running and any(running.values()):
            messagebox.showinfo("提示", "该票正在分析中，请稍候")
            return
        name = (self._vd_result or {}).get("name", "")
        self.st_input_var.set(code6)
        self._st_auto_save = True
        self.log_line(f"裁决：{code6} {name} 缺结论，重新跑三块 agent…")
        self.st_run()

    # ---- 中右栏渲染 ----
    def _vd_show(self, code6, name=""):
        self._vd_current = code6
        res = self._vd_eval(code6, name)
        self._vd_result = res

        # 结论卡
        color = self._VD_VERDICT_COLOR[res["verdict"]]
        self._vd_concl.configure(text=f"{res['verdict_label']}　{res['score']} 分",
                                 foreground=color)
        if res["gate"]["missing"]:
            self._vd_gate.configure(text="待补：" + "、".join(res["gate"]["missing"]))
        else:
            self._vd_gate.configure(text=res["summary"])

        # 打分明细
        self._vd_detail.delete(*self._vd_detail.get_children())
        for d in res["score_detail"]:
            sign = "+" if d["delta"] > 0 else ""
            self._vd_detail.insert("", "end", values=(d["label"], f"{sign}{d['delta']}"))

        # 三块 AI 结论
        for w in self._vd_ai_box.winfo_children():
            w.destroy()
        vd_label = {"good": "偏正面", "neutral": "中性", "risk": "偏风险",
                    "unknown": "无结论"}
        vd_color = {"good": "#1a7f4b", "neutral": "#777", "risk": "#c0392b",
                     "unknown": "#999"}
        for blk, info in res["ai_scores"].items():
            ttk.Label(self._vd_ai_box, text=f"{info['label']}：", width=12).pack(
                anchor="w")
            if info["verdict"] == "unknown":
                tail = "无结论"
            elif info.get("score") is not None:
                tail = f"{vd_label.get(info['verdict'], info['verdict'])} {info['score']} 分"
            else:
                tail = vd_label.get(info["verdict"], info["verdict"])
            lab = ttk.Label(self._vd_ai_box,
                            text=tail,
                            foreground=vd_color.get(info["verdict"], "#777"))
            lab.pack(anchor="w", padx=(10, 0))

        # 利好
        for w in self._vd_pos_box.winfo_children():
            w.destroy()
        if not res["positives"]:
            ttk.Label(self._vd_pos_box, text="无标注利好", foreground="#999").pack(anchor="w")
        for p in res["positives"][:8]:
            ttk.Label(self._vd_pos_box, text="· " + p["item"], wraplength=260).pack(anchor="w")

        # 不利因素表
        self._vd_mid.delete(*self._vd_mid.get_children())
        for r in res["risks"]:
            rv = r["review"]["status"]
            review_txt = "✓ 已排除" if rv == "excluded" else "○ 保留"
            self._vd_mid.insert("", "end", iid=r["id"],
                                values=(r["cat_label"], r["item"],
                                        "/".join(r["sources"]),
                                        self._VD_LEVEL_LABEL.get(r["level"], r["level"]),
                                        review_txt))
            self._vd_mid.item(r["id"], tags=(rv,))
        self._vd_mid.tag_configure("excluded", foreground="#999")
        self._vd_mid.tag_configure("keep", foreground="#222")

        # 重跑补齐入口：存在无结论块时提示并启用按钮
        unknown = [info["label"] for info in res["ai_scores"].values()
                   if info["verdict"] == "unknown"]
        if unknown:
            self._vd_refill_tip.configure(
                text=f"缺结论：{'、'.join(unknown)}，点右侧重跑三块")
            self._vd_refill_btn.configure(state="normal",
                                           text="重新分析补齐三块")
        else:
            self._vd_refill_tip.configure(text="")
            self._vd_refill_btn.configure(state="disabled",
                                           text="重新分析补齐三块")

        # 右键菜单：排除/恢复、填备注、看来源
        self._vd_risk_menu = tk.Menu(self._vd_mid, tearoff=0)
        self._vd_risk_menu.add_command(label="排除 / 恢复",
                                       command=lambda: self._vd_menu_toggle())
        self._vd_risk_menu.add_command(label="填写备注…",
                                        command=lambda: self._vd_menu_note())
        self._vd_risk_menu.add_command(label="查看来源",
                                        command=lambda: self._vd_menu_follow())
        self._vd_mid.bind("<Button-3>", self._vd_risk_popup)

    def _vd_risk_by_id(self, item_id):
        if not self._vd_result:
            return None
        return next((r for r in self._vd_result["risks"] if r["id"] == item_id), None)

    def _vd_risk_popup(self, event):
        row = self._vd_mid.identify_row(event.y)
        if not row:
            return
        self._vd_mid.selection_set(row)
        self._vd_risk_menu.tk_popup(event.x_root, event.y_root)

    def _vd_mid_click(self, event):
        """单击：复核列切换排除；其余列溯源跳转。"""
        if not self._vd_result:
            return
        row = self._vd_mid.identify_row(event.y)
        if not row:
            return
        col = self._vd_mid.identify_column(event.x)  # #1..#5
        risk = self._vd_risk_by_id(row)
        if not risk:
            return
        if col == "#5":  # 复核列
            self._vd_toggle_row(row)
        else:
            self._vd_follow(risk)

    def _vd_toggle_row(self, item_id):
        if not self._vd_current or not self._vd_result:
            return
        risk = self._vd_risk_by_id(item_id)
        if not risk:
            return
        ve = self._vd_ve
        review = ve.load_review(self._vd_current)
        cur = (review.get(item_id) or {}).get("status", "keep")
        nxt = "excluded" if cur != "excluded" else "keep"
        note = (risk["review"].get("note") or "")
        review[item_id] = {"status": nxt, "note": note,
                           "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        ve.save_review(self._vd_current, self._vd_result["name"], review)
        self.log_line(f"复核：{self._vd_current} {risk['item'][:20]} → {'已排除' if nxt=='excluded' else '保留'}")
        self._vd_show(self._vd_current, self._vd_result["name"])

    def _vd_persist_note(self, item_id, note):
        if not self._vd_current or not self._vd_result:
            return
        ve = self._vd_ve
        review = ve.load_review(self._vd_current)
        old = review.get(item_id) or {}
        review[item_id] = {"status": old.get("status", "keep"), "note": note.strip(),
                           "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        ve.save_review(self._vd_current, self._vd_result["name"], review)
        self._vd_show(self._vd_current, self._vd_result["name"])

    def _vd_follow(self, risk):
        """溯源：优先公告原文链接；否则跳 AI 个股分析页对应块。"""
        if not risk:
            return
        urls = risk.get("urls") or []
        if urls:
            self._st_open_url(urls[0])
            return
        if risk.get("agent_block"):
            self.goto_stock(self._vd_current)
            return
        messagebox.showinfo("提示", "这条因素没有可打开的来源链接")

    def _vd_menu_toggle(self):
        sel = self._vd_mid.selection()
        if sel:
            self._vd_toggle_row(sel[0])

    def _vd_menu_follow(self):
        sel = self._vd_mid.selection()
        if sel:
            self._vd_follow(self._vd_risk_by_id(sel[0]))

    def _vd_menu_note(self):
        sel = self._vd_mid.selection()
        if not sel:
            return
        risk = self._vd_risk_by_id(sel[0])
        if not risk:
            return
        dlg = tk.Toplevel(self)
        dlg.title("复核备注")
        dlg.geometry("360x150")
        dlg.transient(self)
        ttk.Label(dlg, text=risk["item"], wraplength=330).pack(anchor="w", padx=10, pady=(10, 4))
        var = tk.StringVar(value=risk["review"].get("note", ""))
        ttk.Entry(dlg, textvariable=var, width=44).pack(padx=10, fill="x")

        def _ok():
            self._vd_persist_note(sel[0], var.get())
            dlg.destroy()

        ttk.Button(dlg, text="保存备注", command=_ok).pack(pady=10)
        dlg.bind("<Escape>", lambda e: dlg.destroy())

    # ---------- 页签六：个股分析 ----------
    def _build_stock_tab(self, parent):
        top = ttk.Frame(parent)
        top.pack(side="top", fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="AI 个股分析（模型 + 筛选条件 + 公告财报）",
                  font=("Microsoft YaHei", 10, "bold"),
                  foreground="#2f5c8f").pack(side="left")
        ttk.Label(top, text="   代码/名称").pack(side="left")
        self.st_input_var = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.st_input_var, width=16)
        e.pack(side="left", padx=(3, 6))
        e.bind("<Return>", lambda ev: self.st_run())
        e.bind("<KeyRelease>", lambda ev: self._st_refresh_report_list())
        ttk.Label(top, text="公告回看").pack(side="left")
        self.st_days_var = tk.StringVar(value="180")
        ttk.Entry(top, textvariable=self.st_days_var, width=5).pack(
            side="left", padx=(3, 2))
        ttk.Label(top, text="天").pack(side="left")
        self.st_btn = ttk.Button(top, text="开始分析", command=self.st_run)
        self.st_btn.pack(side="left", padx=(8, 4))
        ttk.Button(top, text="保存报告", style="Small.TButton",
                   command=self.st_save).pack(side="left")
        ttk.Button(top, text="看 K 线", style="Small.TButton",
                   command=self._st_goto_kline).pack(side="left", padx=(4, 0))
        self.st_info = ttk.Label(top, text="输入代码或名称，回车开始", foreground="#666")
        self.st_info.pack(side="left", padx=(8, 0))

        # ---- 大模型配置行（无 Key / 调用失败时，三块 agent 自动回退本地规则） ----
        llm_bar = ttk.Frame(parent)
        llm_bar.pack(side="top", fill="x", padx=8, pady=(0, 4))
        ttk.Label(llm_bar, text="分析模型").pack(side="left")
        self.st_llm_var = tk.StringVar()
        self.st_llm_options = ["本地规则（不走模型）",
                               "DeepSeek-V3（deepseek-chat）",
                               "DeepSeek-R1（deepseek-reasoner）",
                               "自定义 OpenAI 兼容接口"]
        cb = ttk.Combobox(llm_bar, textvariable=self.st_llm_var,
                          values=self.st_llm_options, width=22, state="readonly")
        cb.pack(side="left", padx=(4, 6))
        cb.bind("<<ComboboxSelected>>", lambda ev: self._st_llm_sync_state())
        ttk.Label(llm_bar, text="接口").pack(side="left")
        self.st_llm_base_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.st_llm_base_var, width=26).pack(
            side="left", padx=(3, 4))
        ttk.Label(llm_bar, text="模型").pack(side="left")
        self.st_llm_model_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.st_llm_model_var, width=18).pack(
            side="left", padx=(3, 4))
        ttk.Label(llm_bar, text="Key").pack(side="left")
        self.st_llm_key_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.st_llm_key_var, width=22,
                  show="*").pack(side="left", padx=(3, 4))
        ttk.Button(llm_bar, text="保存配置", style="Small.TButton",
                   command=self._st_llm_save).pack(side="left", padx=(4, 2))
        ttk.Button(llm_bar, text="测试连接", style="Small.TButton",
                   command=self._st_llm_test).pack(side="left", padx=(2, 6))
        self.st_llm_state = ttk.Label(llm_bar, text="", foreground="#666")
        self.st_llm_state.pack(side="left")

        # ---- 本页专属状态栏：体检 / 公告解析 / 基本面 / 技术面 四块 + 右侧汇总 ----
        # 先 pack 到底部，内容区再 expand 占剩余高度
        st_bar = ttk.Frame(parent)
        st_bar.pack(side="bottom", fill="x", padx=8, pady=(0, 6))
        self.st_bar_notice = ttk.Label(st_bar, text="● 公告体检 —",
                                       foreground="#777777")
        self.st_bar_notice.pack(side="left", padx=(0, 14))
        self.st_bar_nag = ttk.Label(st_bar, text="● 公告解析 —",
                                    foreground="#777777")
        self.st_bar_nag.pack(side="left", padx=(0, 14))
        self.st_bar_basic = ttk.Label(st_bar, text="● 基本面 —",
                                      foreground="#777777")
        self.st_bar_basic.pack(side="left", padx=(0, 14))
        self.st_bar_tech = ttk.Label(st_bar, text="● 技术面 —",
                                     foreground="#777777")
        self.st_bar_tech.pack(side="left", padx=(0, 14))
        self.st_bar_summary = ttk.Label(st_bar, text="",
                                         foreground="#33506e")
        self.st_bar_summary.pack(side="right")

        wrap = ttk.Frame(parent)
        wrap.pack(side="top", fill="both", expand=True, padx=8, pady=(0, 8))

        # 左：报告正文
        left = ttk.Frame(wrap)
        left.pack(side="left", fill="both", expand=True)
        self.st_text = tk.Text(left, wrap="word", font=("Microsoft YaHei", 12),
                               bg="#ffffff", fg="#26313d", relief="solid",
                               borderwidth=1, padx=10, pady=8,
                               highlightthickness=0)
        vs = ttk.Scrollbar(left, orient="vertical", command=self.st_text.yview)
        self.st_text.configure(yscrollcommand=vs.set)
        self.st_text.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")

        # 右：上段 待分析清单（多选票逐只切换），下段 历史报告（双击回看，选中可删除）
        right = ttk.Frame(wrap, width=196)
        right.pack(side="right", fill="y", padx=(8, 0))
        right.pack_propagate(False)
        ttk.Button(right, text="删除所选", style="Small.TButton",
                   command=self._st_on_report_delete).pack(side="bottom",
                                                           pady=(6, 0))
        ttk.Label(right, text="待分析清单", font=("Microsoft YaHei", 9, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w")
        self.st_queue_tree = ttk.Treeview(right, columns=("name",),
                                          show="tree", selectmode="browse",
                                          height=6)
        self.st_queue_tree.heading("#0", text="代码")
        self.st_queue_tree.column("#0", width=70, stretch=False)
        self.st_queue_tree.heading("name", text="名称")
        self.st_queue_tree.column("name", width=110, stretch=True)
        self.st_queue_tree.pack(side="top", fill="x", pady=(2, 8))
        self.st_queue_tree.bind("<<TreeviewSelect>>",
                                 lambda e: self._st_queue_select())
        ttk.Label(right, text="历史报告", font=("Microsoft YaHei", 9, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w")
        self.st_reports_tree = ttk.Treeview(right, columns=("time",),
                                            show="tree", selectmode="browse",
                                            height=14)
        self.st_reports_tree.heading("#0", text="名称 代码 / 时间")
        self.st_reports_tree.column("#0", width=196, stretch=True)
        self.st_reports_tree.pack(side="top", fill="both", expand=True)
        self.st_reports_tree.bind("<Double-1>",
                                  lambda e: self._st_on_report_double())
        ttk.Button(right, text="删除所选", style="Small.TButton",
                   command=self._st_on_report_delete).pack(side="bottom",
                                                           pady=(6, 0))

        self.st_text.tag_configure("h1", font=("Microsoft YaHei", 13, "bold"),
                                   foreground="#1c3a5e", spacing1=8, spacing3=3)
        self.st_text.tag_configure("h2", font=("Microsoft YaHei", 12, "bold"),
                                   foreground="#33506e", spacing1=6, spacing3=2)
        self.st_text.tag_configure("ok", foreground="#1e7b3c")
        self.st_text.tag_configure("bad", foreground="#c0392b")
        self.st_text.tag_configure("warn", foreground="#a0701a")
        self.st_text.tag_configure("gray", foreground="#777777")
        self.st_text.configure(state="disabled")
        self._st_rep = None
        self._st_running = {"notice": False, "basic": False, "tech": False,
                            "noticeagent": False}
        self._st_report_entries = []     # 当前代码的历史报告条目缓存
        self._st_queue = []              # v134：待分析清单 [(code,name),...]
        self._st_loaded_key = None        # 当前回看的存档条目键（txt/json 同键）
        self._lnk_n = 0                  # 每次重画都重置，避免 tag 名越积越多
        self._st_llm_load_into()
        self._st_refresh_report_list()

    def _name_of(self, c6):
        """代码→名称：容忍 601288 / 601288.SH / sh601288 几种写法"""
        try:
            mp = self._st_load_names()
        except Exception:
            return ""
        c6 = str(c6 or "")[-6:]
        v = mp.get(c6)
        if v:
            return v
        for k, v2 in mp.items():
            if str(k)[-6:] == c6:
                return v2
        return ""

    def _st_load_names(self):
        """代码→名称：优先 out\\_names.csv，没有就从 data_*.csv 现攒"""
        cache = getattr(self, "_st_names", None)
        if cache:
            return cache
        mp = {}
        p = os.path.join(OUT_DIR, "_names.csv")
        try:
            if os.path.exists(p):
                df = pd.read_csv(p, dtype={"code": str})
                # v145：键归一为纯 6 位代码，与候选/查询口径一致（原键带 sh/sz 前缀导致匹配落空名）
                keys = (self._plain_code(x) for x in df["code"].astype(str))
                mp.update({k: str(v) for k, v in zip(keys, df["name"]) if k})
        except Exception:
            pass
        try:
            for fp in sorted(glob.glob(os.path.join(OUT_DIR, "data_*.csv")))[-8:]:
                if os.path.getsize(fp) < 5000:
                    continue
                df = pd.read_csv(fp, usecols=["code", "name"], dtype={"code": str})
                for c, n in zip(df["code"].astype(str), df["name"].astype(str)):
                    k = self._plain_code(c)
                    if k and n and n.lower() not in ("nan", "none"):
                        mp[k] = n
        except Exception:
            pass
        self._st_names = mp
        return mp

    def _st_resolve(self, raw):
        """输入 → (code, name)；认不出返回 (None, None)"""
        s = str(raw or "").strip()
        if not s:
            return None, None
        names = self._st_load_names()
        digits = "".join(ch for ch in s if ch.isdigit())
        # 纯数字或带 sh/sz 前缀的写法
        if digits and len(digits) <= 6:
            code6 = digits[-6:].rjust(6, "0")
            for pre in ("sh", "sz", "bj"):
                cand = pre + code6
                if cand in names:
                    return cand, names[cand]
            for k, v in names.items():
                if k[-6:] == code6:
                    return k, v
            return code6, ""
        # 名称
        low = s.lower()
        exact = [(k, v) for k, v in names.items() if v == s]
        if exact:
            return exact[0]
        part = [(k, v) for k, v in names.items() if s in v]
        if part:
            return part[0]
        return None, None

    def _st_pools(self, limit=6):
        files = sorted(glob.glob(os.path.join(OUT_DIR, "data_*_lgb.csv")))
        return list(reversed(files[-limit:]))

    @staticmethod
    def _pool_date(path):
        m = re.search(r"data_(\d{8})", os.path.basename(path))
        return m.group(1) if m else ""

    def _section_row_by_code(self, code6):
        """按纯 6 位代码在本地截面缓存里找行情行（全市场截面，未进打分池也有）。"""
        if getattr(self, "_section_rows", None) is None:
            self._load_section_cache()
        for r in (self._section_rows or []):
            if self._plain_code(r.get("code") or r.get("sym") or "") == code6:
                return r
        return None

    def _st_local(self, code, hint_name=""):
        """本地部分：打分池行情/指标/模型分/名次 + 在榜记录；未进打分池时回退本地截面补行情。

        code 容忍带前缀（sz300094）或纯 6 位，统一归一为纯 6 位后再匹配；
        名称兜底链：行内名 → 调用方带入名 → 名称表。
        """
        code6 = self._plain_code(code) or str(code or "")[-6:].rjust(6, "0")
        rep = {"code": code6, "name": "", "pools": [], "pool_date": "",
               "row": None, "rank": None, "total": None, "history": [],
               "source": "pool"}
        files = self._st_pools()
        for fp in files:
            try:
                df = pd.read_csv(fp, dtype={"code": str})
            except Exception:
                continue
            norm = df["code"].astype(str).map(self._plain_code)
            hit = df.index[norm == code6]
            if len(hit) == 0:
                continue
            pos = int(hit[0])
            if rep["row"] is None:
                rep["row"] = df.iloc[pos].to_dict()
                rep["pool_date"] = self._pool_date(fp)
                rep["rank"] = pos + 1
                rep["total"] = len(df)
            rep["history"].append({"date": self._pool_date(fp), "rank": pos + 1,
                                   "total": len(df)})
        # 打分池没命中：回退全市场本地截面补行情行（无当日模型名次）
        if rep["row"] is None:
            sec = self._section_row_by_code(code6)
            if sec is not None:
                row = dict(sec)
                if row.get("lgb_score") is None and row.get("score") is not None:
                    row["lgb_score"] = row.get("score")
                rep["row"] = row
                rep["source"] = "section"
                rep["pool_date"] = str(sec.get("date") or "")
        # 名称回填兜底链
        nm = ""
        if rep["row"] is not None:
            nm = str(rep["row"].get("name", "") or "")
        if not nm:
            nm = str(hint_name or "").strip()
        if not nm:
            nm = self._name_of(code6)
        rep["name"] = nm
        return rep

    @staticmethod
    def _st_cond_one(r, key, val):
        """单条条件判定 → (是否满足, 实际值说明)"""
        if key == "not_st":
            ok = "ST" not in str(r.get("name", "")).upper()
            return ok, ("名称含 ST" if not ok else "非 ST")
        if key == "no_limitup":
            pct = float(r.get("pct_chg") or 0)
            return pct < 9.5, f"{pct:.2f}%"
        if key in ("above_ma20", "ma20_up"):
            v = bool(r.get(key))
            return v, ("是" if v else "否")
        base = {"vr_cap": "vol_ratio", "ret20_cap": "ret20",
                "bias20_cap": "bias20"}.get(key, key)
        spec = next((s for s in COND_SPEC if s["key"] == key), None)
        v = r.get(base)
        try:
            v = float(v)
        except Exception:
            return True, "缺数据（跳过）"
        _div = (spec or {}).get("div")
        if _div:
            v = v / _div
        if v != v:
            return True, "缺数据（跳过）"
        if isinstance(val, (tuple, list)):
            lo, hi = val[0], val[1]
            return (lo <= v <= hi), f"{v:.2f}（要求 {lo}~{hi}）"
        if key in ("amount_yi", "vol_ratio", "smooth", "upvol"):
            return v >= val, f"{v:.2f}（要求 ≥ {val}）"
        if key == "dd20":
            return v >= val, f"{v:.2f}（要求 ≥ {val}）"
        return v <= val, f"{v:.2f}（要求 ≤ {val}）"

    def st_run(self):
        raw = self.st_input_var.get().strip()
        if not raw:
            messagebox.showinfo("提示", "先填股票代码或名称")
            return
        code, name = self._st_resolve(raw)
        if not code:
            self.st_info.configure(text=f"没找到「{raw}」")
            messagebox.showinfo("没找到", f"本地名称表里没有「{raw}」。\n"
                                        "可以直接输 6 位代码（如 601288）。")
            return
        if getattr(self, "_st_running_code", None) == code:
            return                      # 同一只正在跑，别叠第二个线程
        try:
            days = max(30, int(str(self.st_days_var.get()).strip() or "180"))
        except Exception:
            days = 180
        rep = self._st_local(code, name)
        rep["days"] = days
        rep["notices"] = None
        rep["notice_err"] = None
        rep["basic"] = None
        rep["basic_err"] = None
        rep["tech"] = None
        rep["tech_err"] = None
        rep["noticeagent"] = None
        rep["noticeagent_err"] = None
        # 当前界面筛选条件（v114：全部 AND 硬门槛）
        try:
            conds = self.gather_conditions()
            gate = gate_conds(conds)
            rep["mode"], rep["conds"], rep["gate"] = "AND", conds, gate
            rep["err_cond"] = None
        except Exception as e:
            rep["conds"], rep["gate"], rep["err_cond"] = None, None, str(e)
        self._st_loaded_key = None
        self._st_rep = rep
        self._st_render()
        self.st_info.configure(text=f"{code} {rep.get('name') or ''}｜公告体检 / 公告解析 / 基本面 / 技术面分析中…")
        self._st_running_code = code
        self._st_running = {"notice": True, "basic": True, "tech": True,
                            "noticeagent": False}
        self._st_refresh_btn()
        self._st_refresh_report_list()
        threading.Thread(target=self._st_worker, args=(code, days), daemon=True).start()
        # 基本面等公告解析完成后链式启动（见 _st_apply_noticeagent），避免抢体检文件
        threading.Thread(target=self._st_tech_worker,
                          args=(code, rep.get("name", "")),
                          daemon=True).start()

    def _st_refresh_btn(self):
        """三块回调各自清标志；全部结束后再把开始按钮放开，避免中途重复叠线程。"""
        if any(self._st_running.values()):
            self.st_btn.configure(state="disabled", text="分析中…")
        else:
            self._st_running_code = None
            self.st_btn.configure(state="normal", text="开始分析")
        self._st_bar_refresh()

    # ---------- 个股分析专属状态栏 ----------
    @staticmethod
    def _bar_tokens(n):
        if n is None:
            return "—"
        try:
            n = int(n)
        except Exception:
            return "—"
        return f"{n / 1000:.1f}k" if n >= 1000 else str(n)

    @staticmethod
    def _bar_facts(chars):
        if not chars:
            return "—"
        try:
            chars = int(chars)
        except Exception:
            return "—"
        return f"{chars / 1000:.1f}k字" if chars >= 1000 else f"{chars}字"

    def _st_bar_agent(self, label, running, block, err):
        """三块 agent 状态栏文案：(文案, 颜色)。"""
        gray, yellow = "#777777", "#a0701a"
        green, blue, red = "#1e7b3c", "#33506e", "#c0392b"
        if running:
            return f"● {label} 分析中…", yellow
        meta = (block or {}).get("agent_meta") or {}
        mode = meta.get("mode") or (
            "llm" if (block or {}).get("agent_mode") == "llm" else "local-rule")
        usage = meta.get("usage") or {}
        elapsed = meta.get("elapsed_s")
        facts = meta.get("facts_chars")
        reason = meta.get("reason")
        if mode == "llm":
            u = (f"入{self._bar_tokens(usage.get('prompt'))}/"
                 f"出{self._bar_tokens(usage.get('completion'))}/"
                 f"合{self._bar_tokens(usage.get('total'))}")
            t = f"{elapsed}s" if elapsed else "—"
            return f"● {label} 完成｜大模型｜{t}｜{u}｜事实{self._bar_facts(facts)}", green
        if mode in ("disabled", "error"):
            why = reason or err or "回退本地规则"
            return f"● {label} 未用模型｜{str(why)[:40]}", red
        return f"● {label} 完成｜本地规则", blue

    def _st_bar_notice(self, running, rep):
        """公告体检（本地规则，不走模型）状态栏文案。"""
        gray, yellow, blue, red = "#777777", "#a0701a", "#33506e", "#c0392b"
        if running:
            return "● 公告体检 体检中…", yellow
        notices = rep.get("notices")
        err = rep.get("notice_err")
        if notices is None:
            if err:
                return f"● 公告体检 失败｜{str(err)[:30]}", red
            return "● 公告体检 等待", gray
        hits = len(notices.get("hits") or [])
        pos = notices.get("pos_count", 0)
        return f"● 公告体检 完成｜命中{hits}｜利好{pos}", blue

    def _st_bar_summary_text(self, rep):
        """右侧汇总：几块走了大模型、合计 token、总耗时。"""
        total, elapsed, n = 0, 0.0, 0
        for key in ("noticeagent", "basic", "tech"):
            meta = (rep.get(key) or {}).get("agent_meta") or {}
            if meta.get("mode") != "llm":
                continue
            usage = meta.get("usage") or {}
            if usage.get("total") is not None:
                try:
                    total += int(usage["total"])
                except Exception:
                    pass
            if meta.get("elapsed_s") is not None:
                try:
                    elapsed += float(meta["elapsed_s"])
                except Exception:
                    pass
            n += 1
        if n == 0:
            return ""
        return f"大模型 {n} 块｜合计 {self._bar_tokens(total)} tokens｜耗时 {elapsed:.1f}s"

    def _st_bar_refresh(self):
        rep = getattr(self, "_st_rep", None)
        if not rep:
            return
        run = self._st_running
        txt, col = self._st_bar_notice(run.get("notice"), rep)
        self.st_bar_notice.configure(text=txt, foreground=col)
        txt, col = self._st_bar_agent("公告解析", run.get("noticeagent"),
                                      rep.get("noticeagent"),
                                      rep.get("noticeagent_err"))
        self.st_bar_nag.configure(text=txt, foreground=col)
        txt, col = self._st_bar_agent("基本面", run.get("basic"),
                                      rep.get("basic"), rep.get("basic_err"))
        self.st_bar_basic.configure(text=txt, foreground=col)
        txt, col = self._st_bar_agent("技术面", run.get("tech"),
                                      rep.get("tech"), rep.get("tech_err"))
        self.st_bar_tech.configure(text=txt, foreground=col)
        self.st_bar_summary.configure(text=self._st_bar_summary_text(rep))

    def _st_llm_client(self):
        if not hasattr(self, "_llm"):
            if os.path.join(BASE_DIR, "tools") not in sys.path:
                sys.path.append(os.path.join(BASE_DIR, "tools"))
            import llm_client_v2 as llm
            self._llm = llm
        return self._llm

    def _st_llm_sync_state(self):
        choice = self.st_llm_var.get()
        if choice.startswith("自定义"):
            self.st_llm_state.configure(text="自定义接口：填 base_url 与模型名",
                                         foreground="#a0701a")
        elif choice.startswith("本地"):
            self.st_llm_state.configure(text="当前：本地规则分析", foreground="#777777")

    def _st_llm_load_into(self):
        llm = self._st_llm_client()
        cfg = llm.load_config()
        if cfg.get("mode") == "local" or not cfg.get("model"):
            self.st_llm_var.set(self.st_llm_options[0])
        elif cfg.get("model") == "deepseek-chat":
            self.st_llm_var.set(self.st_llm_options[1])
        elif cfg.get("model") == "deepseek-reasoner":
            self.st_llm_var.set(self.st_llm_options[2])
        else:
            self.st_llm_var.set(self.st_llm_options[3])
        self.st_llm_base_var.set(cfg.get("base_url", ""))
        self.st_llm_model_var.set(cfg.get("model", ""))
        self.st_llm_key_var.set(cfg.get("api_key", ""))
        self._st_llm_refresh_state(cfg)

    def _st_llm_refresh_state(self, cfg=None):
        llm = self._st_llm_client()
        cfg = cfg or llm.load_config()
        if llm.is_enabled():
            self.st_llm_state.configure(
                text=f"已启用：{cfg.get('model')}", foreground="#1e7b3c")
        else:
            self.st_llm_state.configure(text="未配置模型 Key，三块分析走本地规则",
                                       foreground="#777777")

    def _st_llm_save(self):
        llm = self._st_llm_client()
        choice = self.st_llm_var.get()
        cfg = llm.load_config()
        key = self.st_llm_key_var.get().strip()
        if choice.startswith("本地"):
            cfg.update({"mode": "local", "model": "",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        elif "V3" in choice:
            cfg.update({"mode": "preset", "model": "deepseek-chat",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        elif "R1" in choice:
            cfg.update({"mode": "preset", "model": "deepseek-reasoner",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        else:
            cfg.update({"mode": "custom",
                        "base_url": self.st_llm_base_var.get().strip(),
                        "model": self.st_llm_model_var.get().strip(),
                        "api_key": key})
        llm.save_config(cfg)
        self._st_llm_refresh_state(cfg)
        self.log_line("大模型配置已保存（cache/llm_config.json，不进版本库）")

    def _st_llm_test(self):
        self._st_llm_save()
        self.st_llm_state.configure(text="测试中…", foreground="#a0701a")
        threading.Thread(target=self._st_llm_test_worker, daemon=True).start()

    def _st_llm_test_worker(self):
        llm = self._st_llm_client()
        ok, msg = llm.test_connection()
        self.queue.put(("st_llm_test_done", (ok, msg)))

    def _st_apply_llm_test(self, ok, msg):
        if ok:
            self.st_llm_state.configure(text=msg, foreground="#1e7b3c")
        else:
            self.st_llm_state.configure(text=msg, foreground="#c0392b")

    def _st_worker(self, code, days):
        # 每只票一个中间文件：连点不同行时两个线程不会互相删结果
        out = os.path.join(BASE_DIR, "cache", f"stock_scan_{code}.json")
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if os.path.exists(out):
                os.remove(out)
        except Exception:
            pass
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "notice_scan_v3.py"),
               "--codes", code, "--days", str(days), "--out", out]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        tail = ""
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail = line[-160:]
            rc = p.wait()
            err = None if rc == 0 else f"退出码 {rc}：{tail}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        data = None
        try:
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        self.queue.put(("st_scan_done", (data, err, code)))

    def _st_apply(self, data, err, code=None):
        self._st_running["notice"] = False
        rep = getattr(self, "_st_rep", None)
        if not rep:
            self._st_refresh_btn()
            return
        if code and rep.get("code") != code:
            self._st_refresh_btn()
            return                  # 期间又点了别的票，旧结果丢掉，别串到新报告上
        if not data:
            rep["notice_err"] = err or "没拿到结果"
        else:
            rep["notices"] = data[0] if isinstance(data, list) else data
        # 公告体检结果回来后再启动公告/研报解析 agent（吃这份体检 JSON，避免并发抢文件）
        notice_out = os.path.join(BASE_DIR, "cache", f"stock_scan_{code}.json")
        self._st_running["noticeagent"] = True
        threading.Thread(target=self._st_noticeagent_worker,
                         args=(code, notice_out, rep.get("name", ""),
                               rep.get("days", 180)),
                         daemon=True).start()
        self._st_render()
        self._st_refresh_btn()
        if not any(self._st_running.values()):
            self._st_after_all_done(rep)

    def _st_basic_worker(self, code, notice_path, noticeagent_path, name):
        """基本面 agent 子进程：财务摘要 + 行业同行分位 + 公告研判事实 + 七段归纳。"""
        out = os.path.join(BASE_DIR, "cache", f"stock_basic_{code}.json")
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if os.path.exists(out):
                os.remove(out)
        except Exception:
            pass
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "basic_agent_v7.py"),
               "--code", code, "--notice", notice_path,
               "--noticeagent", noticeagent_path, "--name", name, "--out", out]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        tail = ""
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail = line[-160:]
            rc = p.wait()
            err = None if rc == 0 else f"退出码 {rc}：{tail}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        data = None
        try:
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        self.queue.put(("st_basic_done", (data, err, code)))

    def _st_apply_basic(self, data, err, code=None):
        self._st_running["basic"] = False
        rep = getattr(self, "_st_rep", None)
        if not rep:
            self._st_refresh_btn()
            return
        if code and rep.get("code") != code:
            self._st_refresh_btn()
            return                  # 期间又点了别的票，旧结果丢掉
        if not data:
            rep["basic_err"] = err or "没拿到基本面结果"
        else:
            rep["basic"] = data
            if data.get("error"):
                rep["basic_err"] = data["error"]
        self._st_render()
        self._st_refresh_btn()
        if not any(self._st_running.values()):
            self._st_after_all_done(rep)

    def _st_tech_worker(self, code, name):
        """技术面 agent 子进程：本地日K/资金/快照 + 六段复盘 + 五项自检。"""
        out = os.path.join(BASE_DIR, "cache", f"stock_tech_{code}.json")
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if os.path.exists(out):
                os.remove(out)
        except Exception:
            pass
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "tech_agent_v5.py"),
               "--code", code, "--name", name, "--out", out]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        tail = ""
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail = line[-160:]
            rc = p.wait()
            err = None if rc == 0 else f"退出码 {rc}：{tail}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        data = None
        try:
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        self.queue.put(("st_tech_done", (data, err, code)))

    def _st_apply_tech(self, data, err, code=None):
        self._st_running["tech"] = False
        rep = getattr(self, "_st_rep", None)
        if not rep:
            self._st_refresh_btn()
            return
        if code and rep.get("code") != code:
            self._st_refresh_btn()
            return
        if not data:
            rep["tech_err"] = err or "没拿到技术面结果"
        else:
            rep["tech"] = data
            if data.get("error"):
                rep["tech_err"] = data["error"]
        self._st_render()
        self._st_refresh_btn()
        if not any(self._st_running.values()):
            self._st_after_all_done(rep)

    def _st_noticeagent_worker(self, code, notice_path, name, days):
        """公告/研报解析 agent 子进程：抓限定条数公告正文 + 六段本地规则归纳。"""
        out = os.path.join(BASE_DIR, "cache", f"stock_noticeagent_{code}.json")
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if os.path.exists(out):
                os.remove(out)
        except Exception:
            pass
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "notice_agent_v9.py"),
               "--code", code, "--notice", notice_path, "--name", name,
               "--days", str(days), "--out", out,
               "--body-limit", "20", "--body-chars", "1500"]
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        tail = ""
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    tail = line[-160:]
            rc = p.wait()
            err = None if rc == 0 else f"退出码 {rc}：{tail}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        data = None
        try:
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        self.queue.put(("st_noticeagent_done", (data, err, code)))

    def _st_apply_noticeagent(self, data, err, code=None):
        self._st_running["noticeagent"] = False
        rep = getattr(self, "_st_rep", None)
        if not rep:
            self._st_refresh_btn()
            return
        if code and rep.get("code") != code:
            self._st_refresh_btn()
            return                  # 期间又点了别的票，旧结果丢掉
        if not data:
            rep["noticeagent_err"] = err or "没拿到公告解析结果"
        else:
            rep["noticeagent"] = data
            if data.get("error"):
                rep["noticeagent_err"] = data["error"]
        # 公告解析完成后再链式启动基本面（吃公告研判 JSON，避免并发抢文件）
        if not rep.get("_basic_started"):
            rep["_basic_started"] = True
            notice_out = os.path.join(BASE_DIR, "cache", f"stock_scan_{code}.json")
            nag_out = os.path.join(BASE_DIR, "cache", f"stock_noticeagent_{code}.json")
            threading.Thread(target=self._st_basic_worker,
                             args=(code, notice_out, nag_out,
                                   rep.get("name", "")),
                             daemon=True).start()
        self._st_render()
        self._st_refresh_btn()
        if not any(self._st_running.values()):
            self._st_after_all_done(rep)

    def _st_open_url(self, url):
        if not url:
            messagebox.showinfo("提示", "这条公告没有原文链接")
            return
        try:
            import webbrowser
            webbrowser.open(url)
            self.log_line("已打开公告原文：" + url)
        except Exception as e:
            messagebox.showerror("打不开", f"{type(e).__name__}: {e}\n{url}")

    def _st_add_link(self, txt, url, tag=None, prefix=""):
        """往报告里插一段可点链接（url 为空就按普通文字插）"""
        t = self.st_text
        if prefix:
            t.insert("end", prefix, tag or ())
        if not url:
            t.insert("end", txt, tag or ())
            return
        tagid = f"lnk{self._lnk_n}"
        self._lnk_n += 1
        t.insert("end", txt, (tagid,))
        t.tag_configure(tagid, foreground="#1a5fb4", underline=True)
        t.tag_bind(tagid, "<Button-1>", lambda e, u=url: self._st_open_url(u))
        t.tag_bind(tagid, "<Enter>",
                   lambda e: t.configure(cursor="hand2"))
        t.tag_bind(tagid, "<Leave>",
                   lambda e: t.configure(cursor="xterm"))

    def _st_render(self):
        rep = getattr(self, "_st_rep", None)
        t = self.st_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        self._lnk_n = 0

        def w(txt, tag=None):
            t.insert("end", txt, tag or ())

        code = rep["code"]
        nm = rep.get("name") or "（名称未知）"
        w(f"{code}  {nm}\n", "h1")
        row = rep.get("row")
        source = rep.get("source", "pool")
        if row is None:
            w("本地打分池与截面缓存里都没有这只票：可能停牌、退市、代码有误，\n"
              "或先跑「一键更新全部」补齐本地行情后再分析。\n", "bad")
        else:
            if source == "section":
                w(f"■ 行情与指标（{rep.get('pool_date', '')} 本地截面；该票未进入当日打分池，无模型名次）\n", "h1")
            else:
                w(f"■ 行情与指标（{rep.get('pool_date', '')} 打分池，按模型分排序的第 "
                  f"{rep.get('rank')}/{rep.get('total')} 名）\n", "h1")

            def kv(label, key, fmt="{:.2f}"):
                v = row.get(key)
                try:
                    s = fmt.format(float(v))
                except Exception:
                    s = "—"
                w(f"  {label:<12}{s}\n")

            kv("收盘价", "close"); kv("当日涨跌%", "pct_chg")
            kv("成交额(亿)", "amount_yi"); kv("换手率%", "turnover")
            kv("当日振幅%", "amplitude"); kv("20日涨幅%", "ret20")
            kv("量比", "vol_ratio"); kv("趋势顺滑度", "smooth")
            kv("20日最大回撤%", "dd20"); kv("连续放量天数", "upvol", "{:.0f}")
            kv("偏离20日线%", "bias20")
            w(f"  {'站上20日线':<12}{'是' if row.get('above_ma20') else '否'}"
              f"　{'20日线向上':<10}{'是' if row.get('ma20_up') else '否'}\n")

            w("\n■ 模型评分\n", "h1")
            try:
                sc, pctv = float(row.get("lgb_score")), float(row.get("lgb_pct"))
                w(f"  模型分 {sc:.3f}｜全市场分位 {pctv:.1f}%\n",
                  "ok" if pctv >= 90 else (None if pctv >= 60 else "gray"))
            except Exception:
                if source == "section":
                    w("  未进入当日打分池，无模型分/名次；公告、基本面、技术面仍可正常分析。\n", "gray")
                else:
                    w("  这只票没有 lgb 分（旧池文件没打分列）\n", "gray")
            model = os.path.join(OUT_DIR, "model", "rank_model.txt")
            if os.path.exists(model):
                w(f"  当前模型：rank_model.txt（{datetime.datetime.fromtimestamp(os.path.getmtime(model)):%Y-%m-%d %H:%M} 训练）\n", "gray")
            hist = rep.get("history") or []
            if hist:
                s = "｜".join(f"{h['date'][4:]} 第{h['rank']}/{h['total']}" for h in hist)
                w(f"  最近 {len(hist)} 个打分池的名次：{s}\n")
                if len(hist) > 1:
                    best = min(h["rank"] for h in hist)
                    w(f"  其中最好名次 第 {best} 名\n")

        # ---- 筛选条件 ----
        if rep.get("conds") is None:
            w("\n■ 筛选条件（读不出当前条件：" + str(rep.get("err_cond")) + "）\n", "h1")
        elif row is not None:
            w(f"\n■ 筛选条件（当前界面设置，模式 {rep.get('mode')}）\n", "h1")
            labels = {s["key"]: s["label"] for s in COND_SPEC}
            gate = rep["gate"]
            n_ok = n_all = 0
            for spec in COND_SPEC:
                k = spec["key"]
                if k not in gate:
                    continue
                n_all += 1
                ok, txt = self._st_cond_one(row, k, gate[k])
                n_ok += 1 if ok else 0
                w(f"  {'✓' if ok else '✗'} {labels[k]:<18}{txt}\n",
                  "ok" if ok else "bad")
            w(f"  → 门槛 {n_ok}/{n_all} 条满足", "ok" if n_ok == n_all else "warn")
            w("（全部满足＝按当前条件可入选）\n" if n_ok == n_all else "（有未满足项，按当前条件选不出来）\n")

        # ---- 公告/财报 ----
        w("\n■ 公告 / 财报体检（东财，近 " + str(rep.get("days", 180)) + " 天）\n", "h1")
        rec = rep.get("notices")
        if rec is None:
            if rep.get("notice_err"):
                w("  取数失败：" + str(rep["notice_err"]) + "\n", "bad")
            else:
                w("  扫描中…\n", "gray")
        else:
            hits = rec.get("hits") or []
            ex = set()
            for i, (_n, ws, _k) in enumerate(CHECK_GROUPS):
                if (self.t_excl_vars.get(i) or tk.BooleanVar()).get():
                    ex.update(ws)
            dropped, kept = [], []
            for h in hits:
                ws = h.get("words") or [h.get("why", "")]
                (dropped if any(w in ex for w in ws) else kept).append(h)
            if dropped:
                w(f"  结论：未通过（命中被剔除的类别）\n", "bad")
            elif kept:
                w("  结论：通过（有提示项，但都不在剔除清单里）\n", "warn")
            else:
                w("  结论：干净（公告与财报都没命中负面关键词）\n", "ok")
            if dropped:
                w("  剔除类别：" + "、".join(sorted({h.get("why", "") for h in dropped}))[:60] + "\n", "bad")
            if kept:
                w("  保留类别：" + "、".join(sorted({h.get("why", "") for h in kept}))[:60] + "\n", "warn")
            w(f"  公告 {rec.get('notices', 0)} 条，命中 {len(hits)} 条"
              "（点蓝色标题看原文）\n")
            for h in hits[:8]:
                mark = "剔除" if h in dropped else "保留"
                w(f"   [{h.get('date','')}] ({mark}) ",
                  "bad" if mark == "剔除" else "gray")
                self._st_add_link(h.get("text", ""), h.get("url", ""))
                w("\n", "gray")
            if len(hits) > 8:
                w(f"   其余 {len(hits) - 8} 条见公告解析段与文末附录链接\n", "gray")
            fin = rec.get("fin") or {}
            if fin:
                parts = [f"{k}={v}" for k, v in fin.items() if k != "error"]
                if parts:
                    w("  财报：" + "，".join(parts) + "\n", "gray")
                elif fin.get("error"):
                    w("  财报取数失败：" + str(fin["error"]) + "\n", "gray")

            # ---- 利好公告（按类型分组，只做关键词归类，不代表强弱判断） ----
            pos = rec.get("pos")
            w("\n■ 利好公告（按类型，近 " + str(rep.get("days", 180)) + " 天）\n", "h1")
            if pos is None:
                w("  （这份结果还是旧版扫描的，没有利好分类；重新点「开始分析」即可）\n",
                  "gray")
            elif not pos:
                w("  近期公告里没有命中利好关键词的条目\n", "gray")
            else:
                groups = {}
                for p in pos:
                    gs = p.get("group") or ["其它经营向好"]
                    if isinstance(gs, str):
                        gs = [gs]
                    for g in gs:
                        groups.setdefault(g, []).append(p)
                order = [g for g in POS_ORDER if g in groups]
                order += [g for g in groups if g not in order]
                w(f"  共 {len(pos)} 条利好类公告，分 {len(order)} 类\n", "ok")
                for g in order:
                    all_items = groups[g]
                    items = [p for p in all_items
                             if not PROC_DOC_RE.search(p.get("text", ""))]
                    hidden = len(all_items) - len(items)
                    w(f"  ▸ {g}（{len(all_items)} 条）\n", "ok")
                    for p in items[:3]:
                        w(f"     [{p.get('date','')}] ")
                        self._st_add_link(p.get("text", ""), p.get("url", ""))
                        w("\n")
                    if len(items) > 3:
                        w(f"     其余 {len(items) - 3} 条从略，见文末附录链接\n", "gray")
                    if hidden > 0:
                        w(f"     （已折叠 {hidden} 条流程文书，见文末附录）\n", "gray")

        # ---- 公告/研报解析 agent（在体检标题之上二次归纳；有模型配置走大模型，否则本地规则） ----
        nag = rep.get("noticeagent")
        _mode = "大模型" if (nag or {}).get("agent_mode") == "llm" else "本地规则"
        w(f"\n■ 公告 / 研报解析（公告解析 agent · {_mode}）\n", "h1")
        if nag is None:
            if rep.get("noticeagent_err"):
                w("  取数失败：" + str(rep["noticeagent_err"]) + "\n", "bad")
            else:
                w("  公告解析中…（抓取公告正文并归纳，需稍候）\n", "gray")
        else:
            for s in (nag.get("sections") or []):
                w(s.get("title", "") + "\n", "h2")
                w(s.get("body", "") + "\n")
            qa = nag.get("qa") or {}
            if qa.get("issues"):
                w("  自检提示：" + "；".join(qa["issues"]) + "（已出谨慎修订版）\n", "warn")
            if rep.get("noticeagent_err"):
                w("  备注：" + str(rep["noticeagent_err"]) + "\n", "gray")

        # ---- 技术面 agent（有模型配置走大模型，否则本地规则） ----
        tech = rep.get("tech")
        _mode = "大模型" if (tech or {}).get("agent_mode") == "llm" else "本地规则"
        w(f"\n■ 技术面分析（技术面 agent · {_mode}）\n", "h1")
        if tech is None:
            if rep.get("tech_err"):
                w("  取数失败：" + str(rep["tech_err"]) + "\n", "bad")
            else:
                w("  技术面归纳中…（本地日 K + 资金 + 快照，需稍候）\n", "gray")
        else:
            for s in (tech.get("sections") or []):
                w(s.get("title", "") + "\n", "h2")
                w(s.get("body", "") + "\n")
            qa = tech.get("qa") or {}
            if qa.get("issues"):
                w("  自检提示：" + "；".join(qa["issues"]) + "（已出谨慎修订版）\n", "warn")
            if rep.get("tech_err"):
                w("  备注：" + str(rep["tech_err"]) + "\n", "gray")

        # ---- 基本面 agent（有模型配置走大模型，否则本地规则） ----
        basic = rep.get("basic")
        _mode = "大模型" if (basic or {}).get("agent_mode") == "llm" else "本地规则"
        w(f"\n■ 基本面分析（公司基本面 agent · {_mode}）\n", "h1")
        if basic is None:
            if rep.get("basic_err"):
                w("  取数失败：" + str(rep["basic_err"]) + "\n", "bad")
            else:
                w("  基本面归纳中…（财务摘要 + 同行估值；首次查同行较慢，"
                  "同行业估值有本地快照后会明显加快，无需重复点开始）\n", "gray")
        else:
            secs = basic.get("sections") or []
            if basic.get("industry"):
                w(f"  行业：{basic['industry']}\n", "gray")
            for s in secs:
                w(s.get("title", "") + "\n", "h2")
                w(s.get("body", "") + "\n")
            if rep.get("basic_err"):
                w("  备注：" + str(rep["basic_err"]) + "\n", "gray")

        w("\n提示：模型分只代表当日截面相对强弱；体检与利好分类都是关键词规则，"
          "点蓝色标题可打开东财公告原文，重要标的以原文为准。\n", "gray")
        t.configure(state="disabled")
        t.see("1.0")                     # 每次重画都回到开头，代码/名称那行不会被滚掉
        t.after_idle(lambda: t.see("1.0"))

    # ---------- 个股分析报告存档（txt + json 快照，右栏列表回看 / 删除） ----------
    # v134：兼容旧 `代码_时间戳` 与新 `代码_名称_时间戳`；名称段可选
    _ST_REPORT_RE = re.compile(
        r"^([a-z]{2})?(\d{6})_(?:(.+)_)?(\d{8}(?:_\d{4})?(?:_\d{6})?)\.(txt|json)$")

    @staticmethod
    def _st_report_dir():
        return os.path.join(OUT_DIR, "个股分析")

    @staticmethod
    def _st_six(code):
        d = "".join(ch for ch in str(code or "") if ch.isdigit())
        return d[-6:].rjust(6, "0") if d else ""

    @classmethod
    def _st_clean_json(cls, obj):
        """递归清洗成可 JSON 化对象：tuple→list，NaN→None，其余兜底 str。"""
        import math
        if isinstance(obj, dict):
            return {str(k): cls._st_clean_json(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [cls._st_clean_json(v) for v in obj]
        if isinstance(obj, float):
            return None if math.isnan(obj) else obj
        if isinstance(obj, (str, int, bool)) or obj is None:
            return obj
        return str(obj)

    def _st_scan_reports(self, code6=None):
        """扫描存档目录，按 6 位代码归组 txt/json，时间倒序返回条目列表。"""
        d = self._st_report_dir()
        entries = {}
        if not os.path.isdir(d):
            return []
        for fn in os.listdir(d):
            m = self._ST_REPORT_RE.match(fn)
            if not m:
                continue
            c6, name_file, stamp, ext = m.group(2), m.group(3), m.group(4), m.group(5)
            if code6 and c6 != code6:
                continue
            key = f"{c6}|{stamp}"
            e = entries.setdefault(key, {"code6": c6, "stamp": stamp,
                                        "name": (name_file or "").strip(),
                                        "txt": None, "json": None})
            if ext == "txt":
                e["txt"] = os.path.join(d, fn)
            else:
                e["json"] = os.path.join(d, fn)
                # 旧档文件名无名称段时，从 json 快照回读股票名称
                if not e["name"]:
                    try:
                        with open(os.path.join(d, fn), encoding="utf-8") as f:
                            snap = json.load(f)
                        e["name"] = str(snap.get("name") or "").strip()
                    except Exception:
                        pass
        out = list(entries.values())
        out.sort(key=lambda x: x["stamp"], reverse=True)
        return out

    @staticmethod
    def _st_report_label(stamp):
        try:
            if len(stamp) == 15:      # YYYYMMDD_HHMMSS
                dt = datetime.datetime.strptime(stamp, "%Y%m%d_%H%M%S")
            else:                     # 旧档 YYYYMMDD_HHMM
                dt = datetime.datetime.strptime(stamp, "%Y%m%d_%H%M")
            return dt.strftime("%m-%d %H:%M")
        except Exception:
            return stamp

    def _st_refresh_report_list(self):
        tree = getattr(self, "st_reports_tree", None)
        if tree is None:
            return
        # v136：历史报告列表展示全部存档（跨股票、跨时间），不随输入框收窄；
        # 载入某一份后，其它股票/其它时间的报告条目仍保留可见。
        self._st_report_entries = self._st_scan_reports(None)
        tree.delete(*tree.get_children())
        for e in self._st_report_entries:
            tag = "" if e["json"] else "（纯文本）"
            nm = str(e.get("name") or "").strip()
            label = self._st_report_label(e["stamp"])
            head = f"{nm} {e['code6']}" if nm else e["code6"]
            tree.insert("", "end", iid=f"{e['code6']}|{e['stamp']}",
                        text=f"{head} {label}{tag}")
        if self._st_loaded_key and tree.exists(self._st_loaded_key):
            tree.selection_set(self._st_loaded_key)

    def _st_entry_by_key(self, key):
        for e in self._st_report_entries:
            if f"{e['code6']}|{e['stamp']}" == key:
                return e
        return None

    def _st_save_report(self, rep, auto=False, base_override=None, stamp_override=None):
        """写一份存档：txt（可读 + 链接清单）+ json（结构化快照）。
        v137：base_override/stamp_override 非空时原地覆写对应旧档（覆盖），否则另起时间戳新档。"""
        if not rep:
            return None
        code = rep.get("code") or self._st_six(self.st_input_var.get())
        if not code:
            return None
        d = self._st_report_dir()
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            self.log_line(f"存档目录建不了：{type(e).__name__}: {e}")
            return None
        now = datetime.datetime.now()
        stamp = stamp_override or now.strftime("%Y%m%d_%H%M%S")
        # v134：文件名按股票名称保存（代码_名称_时间戳），多次报告带时间戳都保留
        name_clean = re.sub(r'[\\/:*?"<>|\s]+', "", str(rep.get("name", "") or ""))[:16]
        if base_override:
            base = base_override
        else:
            base = f"{code}_{name_clean}_{stamp}" if name_clean else f"{code}_{stamp}"
        content = self.st_text.get("1.0", "end").strip()
        rec = rep.get("notices") or {}
        links = []
        for h in (rec.get("hits") or []):
            if h.get("url"):
                links.append(f"[{h.get('date', '')}] {h.get('text', '')}  {h['url']}")
        for p in (rec.get("pos") or []):
            if p.get("url"):
                links.append(f"[{p.get('date', '')}] {p.get('text', '')}  {p['url']}")
        if links:
            content += "\n\n附：公告原文链接\n" + "\n".join(links[:80])
        txt_path = os.path.join(d, base + ".txt")
        json_path = os.path.join(d, base + ".json")
        try:
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(content + "\n")
            snapshot = {"saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "code": code, "name": rep.get("name", ""),
                        "rep": self._st_clean_json(rep)}
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=1, default=str)
        except Exception as e:
            self.log_line(f"报告存档失败：{type(e).__name__}: {e}")
            return None
        self._st_loaded_key = f"{self._st_six(code)}|{stamp}"
        self._st_refresh_report_list()
        if hasattr(self, "watch_table"):
            self._refresh_watch_tab()
        if auto:
            self.log_line(f"报告已自动存档：{os.path.basename(txt_path)}")
        return txt_path

    def _st_show_plain_text(self, content):
        t = self.st_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        self._lnk_n = 0
        if content:
            t.insert("end", content)
        t.configure(state="disabled")
        t.see("1.0")

    def _st_load_report_entry(self, e):
        if not e:
            return
        rep = None
        if e["json"] and os.path.exists(e["json"]):
            try:
                with open(e["json"], "r", encoding="utf-8") as f:
                    rep = (json.load(f) or {}).get("rep")
            except Exception:
                rep = None
        stamp_label = self._st_report_label(e["stamp"])
        head_name = str(e.get("name") or "").strip()
        head_text = f"{head_name} {stamp_label}" if head_name else stamp_label
        if rep is not None:
            for k, v in {"pools": [], "pool_date": "", "rank": None,
                         "total": None, "history": [], "row": None,
                         "name": "", "days": 180, "conds": None, "gate": {},
                         "mode": "", "err_cond": None}.items():
                rep.setdefault(k, v)
            # JSON 把区间元组存成了列表，载入时归一回元组，兼容按 tuple 判断的路径
            for ck in ("conds", "gate"):
                cv = rep.get(ck)
                if isinstance(cv, dict):
                    rep[ck] = {
                        k: (tuple(v) if isinstance(v, list) and len(v) == 2
                            and not isinstance(v[0], str) else v)
                        for k, v in cv.items()}
            self._st_rep = rep
            self._st_running = {"notice": False, "basic": False, "tech": False,
                                "noticeagent": False}
            self._st_loaded_key = f"{e['code6']}|{e['stamp']}"
            self._st_render()
            self._st_bar_refresh()
            self.st_input_var.set(rep.get("code", e["code6"]))
            self.st_info.configure(text=f"回看存档 {head_text}（只读，未重跑）",
                                   foreground="#666")
        else:
            content = ""
            if e["txt"] and os.path.exists(e["txt"]):
                try:
                    with open(e["txt"], "r", encoding="utf-8") as f:
                        content = f.read().strip()
                except Exception:
                    content = ""
            self._st_rep = None
            self._st_loaded_key = f"{e['code6']}|{e['stamp']}"
            self._st_show_plain_text(content)
            self.st_info.configure(
                text=f"回看纯文本存档 {head_text}（无结构化快照，链接不可点）",
                foreground="#666")
        self._st_refresh_report_list()

    def _st_on_report_double(self):
        sel = self.st_reports_tree.selection()
        if not sel:
            return
        self._st_load_report_entry(self._st_entry_by_key(sel[0]))

    def _st_on_report_delete(self):
        sel = self.st_reports_tree.selection()
        if not sel:
            return
        e = self._st_entry_by_key(sel[0])
        if not e:
            return
        if not messagebox.askyesno("删除存档", "确定删除这份报告存档吗？\n（txt 与 json 一并删除）"):
            return
        for p in (e["txt"], e["json"]):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except Exception as ex:
                self.log_line(f"删除失败 {os.path.basename(p)}：{ex}")
        if self._st_loaded_key == f"{e['code6']}|{e['stamp']}":
            self._st_loaded_key = None
            self._st_rep = None
            self._st_show_plain_text("")
            self.st_info.configure(text="存档已删除", foreground="#666")
        self._st_refresh_report_list()

    def _st_try_load_latest(self, raw):
        """进页 / 跳转进来：有该票最新存档就载入回看，没有就提示生成第一份。"""
        raw = str(raw or "").strip()
        code, _ = self._st_resolve(raw) if raw else (None, None)
        code6 = self._st_six(code or raw)
        entries = self._st_scan_reports(code6 or None)
        self._st_report_entries = entries
        if entries:
            self._st_load_report_entry(entries[0])
        else:
            self._st_loaded_key = None
            self._st_rep = None
            self._st_show_plain_text("")
            self.st_info.configure(text="暂无报告，点「开始分析」生成第一份",
                                    foreground="#666")
        self._st_refresh_report_list()

    def _st_after_all_done(self, rep):
        """四块全部跑完；若来自裁决补齐触发，自动覆盖最新旧档落盘并回刷裁决。"""
        self.st_info.configure(text="分析完成")
        if not getattr(self, "_st_auto_save", False) or not rep:
            return
        self._st_auto_save = False
        try:
            code6 = self._st_six(rep.get("code") or self.st_input_var.get())
            old = self._st_scan_reports(code6) if code6 else []
            base_override = stamp_override = None
            if old:
                latest = old[0]
                src = latest["txt"] or latest["json"]
                if src:
                    base_override = os.path.splitext(os.path.basename(src))[0]
                    stamp_override = latest["stamp"]
            path = self._st_save_report(rep, auto=True,
                                         base_override=base_override,
                                         stamp_override=stamp_override)
            if path:
                self.log_line("补齐结论已覆盖存档：" + os.path.basename(path))
            if hasattr(self, "_vd_refresh_list"):
                self._vd_refresh_list()
                if getattr(self, "_vd_current", None):
                    self._vd_show(self._vd_current, rep.get("name", ""))
        except Exception as e:
            self.log_line(f"补齐存档失败：{type(e).__name__}: {e}")

    def st_save(self):
        rep = getattr(self, "_st_rep", None)
        if not rep:
            messagebox.showinfo("提示", "先分析一只股票")
            return
        if not self.st_text.get("1.0", "end").strip():
            return
        code6 = self._st_six(rep.get("code") or self.st_input_var.get())
        old = self._st_scan_reports(code6) if code6 else []
        base_override, stamp_override = None, None
        if old:
            # v137：已有该票旧档时询问——是=覆盖最新一份；否=另存新档保留旧档；取消=不存
            ans = messagebox.askyesnocancel(
                "保存报告",
                f"该股票已有 {len(old)} 份历史报告。\n\n"
                "是：覆盖最新一份旧报告；\n"
                "否：另存为新报告（旧档全部保留）；\n"
                "取消：不保存。")
            if ans is None:
                return
            if ans:
                latest = old[0]
                src = latest["txt"] or latest["json"]
                if src:
                    base_override = os.path.splitext(os.path.basename(src))[0]
                    stamp_override = latest["stamp"]
        path = self._st_save_report(rep, auto=False,
                                     base_override=base_override,
                                     stamp_override=stamp_override)
        if not path:
            messagebox.showerror("保存失败", "报告存档失败，详见日志")
            return
        self.log_line(f"AI 个股分析已保存：{path}")
        messagebox.showinfo("已保存", path)

    # ================= 第八页签：每日复盘（v80 · A股复盘 agent） =================
    _RV_REPORT_RE = re.compile(
        r"^(\d{8}(?:_\d{4})?(?:_\d{6})?)\.(txt|json)$")

    @staticmethod
    def _rv_report_dir():
        return os.path.join(OUT_DIR, "每日复盘")

    def _build_review_tab(self, parent):
        top = ttk.Frame(parent)
        top.pack(side="top", fill="x", padx=8, pady=(8, 4))
        ttk.Label(top, text="AI 每日复盘（A股复盘 agent：只判强弱 / 赚钱效应 / 板块方向 / 风险，不荐股）",
                  font=("Microsoft YaHei", 10, "bold"),
                  foreground="#2f5c8f").pack(side="left")
        self.rv_btn = ttk.Button(top, text="生成复盘", command=self.rv_run)
        self.rv_btn.pack(side="left", padx=(10, 4))
        ttk.Button(top, text="保存报告", style="Small.TButton",
                   command=self.rv_save).pack(side="left")
        ttk.Button(top, text="★ 强势行业观察名单", style="Small.TButton",
                   command=self._rv_to_watchlist).pack(side="left", padx=(4, 0))
        self.rv_info = ttk.Label(top, text="自动汇总个股活跃度 + 行情接口指数 / 板块；取不到的项在报告末尾列出",
                                 foreground="#666")
        self.rv_info.pack(side="left", padx=(8, 0))

        # ---- 大模型配置行（与个股分析页共享同一份 llm_config.json） ----
        llm_bar = ttk.Frame(parent)
        llm_bar.pack(side="top", fill="x", padx=8, pady=(0, 4))
        ttk.Label(llm_bar, text="分析模型").pack(side="left")
        self.rv_llm_var = tk.StringVar()
        self.rv_llm_options = ["本地规则（不走模型）",
                               "DeepSeek-V3（deepseek-chat）",
                               "DeepSeek-R1（deepseek-reasoner）",
                               "自定义 OpenAI 兼容接口"]
        cb = ttk.Combobox(llm_bar, textvariable=self.rv_llm_var,
                          values=self.rv_llm_options, width=22, state="readonly")
        cb.pack(side="left", padx=(4, 6))
        cb.bind("<<ComboboxSelected>>", lambda ev: self._rv_llm_sync_state())
        ttk.Label(llm_bar, text="接口").pack(side="left")
        self.rv_llm_base_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.rv_llm_base_var, width=24).pack(
            side="left", padx=(3, 4))
        ttk.Label(llm_bar, text="模型").pack(side="left")
        self.rv_llm_model_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.rv_llm_model_var, width=16).pack(
            side="left", padx=(3, 4))
        ttk.Label(llm_bar, text="Key").pack(side="left")
        self.rv_llm_key_var = tk.StringVar()
        ttk.Entry(llm_bar, textvariable=self.rv_llm_key_var, width=20,
                  show="*").pack(side="left", padx=(3, 4))
        ttk.Button(llm_bar, text="保存配置", style="Small.TButton",
                   command=self._rv_llm_save).pack(side="left", padx=(4, 2))
        ttk.Button(llm_bar, text="测试连接", style="Small.TButton",
                   command=self._rv_llm_test).pack(side="left", padx=(2, 6))
        self.rv_llm_state = ttk.Label(llm_bar, text="", foreground="#666")
        self.rv_llm_state.pack(side="left")

        # 本页专属状态栏
        rv_bar = ttk.Frame(parent)
        rv_bar.pack(side="bottom", fill="x", padx=8, pady=(0, 6))
        self.rv_bar_agent = ttk.Label(rv_bar, text="● 复盘 agent —",
                                      foreground="#777777")
        self.rv_bar_agent.pack(side="left", padx=(0, 14))
        self.rv_bar_summary = ttk.Label(rv_bar, text="", foreground="#33506e")
        self.rv_bar_summary.pack(side="right")

        wrap = ttk.Frame(parent)
        wrap.pack(side="top", fill="both", expand=True, padx=8, pady=(0, 8))
        left = ttk.Frame(wrap)
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="复盘报告", font=("Microsoft YaHei", 9, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w", pady=(0, 3))
        self.rv_text = tk.Text(left, wrap="word", font=("Microsoft YaHei", 12),
                               bg="#ffffff", fg="#26313d", relief="solid",
                               borderwidth=1, padx=12, pady=10, highlightthickness=0)
        rvs = ttk.Scrollbar(left, orient="vertical", command=self.rv_text.yview)
        self.rv_text.configure(yscrollcommand=rvs.set)
        self.rv_text.pack(side="left", fill="both", expand=True)
        rvs.pack(side="right", fill="y")

        right = ttk.Frame(wrap, width=176)
        right.pack(side="right", fill="y", padx=(8, 0))
        right.pack_propagate(False)
        ttk.Label(right, text="历史复盘", font=("Microsoft YaHei", 9, "bold"),
                  foreground="#2f5c8f").pack(side="top", anchor="w")
        # 按钮先固定在底部，列表再占剩余高度，避免被可伸缩列表挤出可视区
        ttk.Button(right, text="删除所选", style="Small.TButton",
                   command=self._rv_on_delete).pack(side="bottom", fill="x", pady=(6, 0))
        self.rv_tree = ttk.Treeview(right, columns=("time",), show="tree",
                                    selectmode="browse", height=14)
        self.rv_tree.heading("#0", text="存档时间")
        self.rv_tree.column("#0", width=170, stretch=True)
        self.rv_tree.pack(side="top", fill="both", expand=True)
        self.rv_tree.bind("<Double-1>", lambda e: self._rv_on_double())

        self.rv_text.tag_configure("h1", font=("Microsoft YaHei", 13, "bold"),
                                   foreground="#1c3a5e", spacing1=10, spacing3=4)
        self.rv_text.tag_configure("h2", font=("Microsoft YaHei", 12, "bold"),
                                   foreground="#33506e", spacing1=8, spacing3=2)
        self.rv_text.tag_configure("gray", foreground="#777777", spacing1=2)
        self.rv_text.tag_configure("warn", foreground="#a0701a")
        self.rv_text.configure(state="disabled")

        self._rv_rep = None
        self._rv_running = False
        self._rv_proc = None
        self._rv_entries = []
        self._rv_loaded_key = None
        self._rv_llm_load_into()
        self._rv_refresh_list()

    # ---- 复盘页大模型配置（与个股分析页共享 cache/llm_config.json） ----
    def _rv_llm_client(self):
        return self._st_llm_client()

    def _rv_llm_sync_state(self):
        choice = self.rv_llm_var.get()
        if choice.startswith("自定义"):
            self.rv_llm_state.configure(text="自定义接口：填 base_url 与模型名",
                                         foreground="#a0701a")
        elif choice.startswith("本地"):
            self.rv_llm_state.configure(text="当前：本地规则分析", foreground="#777777")

    def _rv_llm_load_into(self):
        llm = self._rv_llm_client()
        cfg = llm.load_config()
        if cfg.get("mode") == "local" or not cfg.get("model"):
            self.rv_llm_var.set(self.rv_llm_options[0])
        elif cfg.get("model") == "deepseek-chat":
            self.rv_llm_var.set(self.rv_llm_options[1])
        elif cfg.get("model") == "deepseek-reasoner":
            self.rv_llm_var.set(self.rv_llm_options[2])
        else:
            self.rv_llm_var.set(self.rv_llm_options[3])
        self.rv_llm_base_var.set(cfg.get("base_url", ""))
        self.rv_llm_model_var.set(cfg.get("model", ""))
        self.rv_llm_key_var.set(cfg.get("api_key", ""))
        self._rv_llm_refresh_state(cfg)

    def _rv_llm_refresh_state(self, cfg=None):
        llm = self._rv_llm_client()
        cfg = cfg or llm.load_config()
        if llm.is_enabled():
            self.rv_llm_state.configure(
                text=f"已启用：{cfg.get('model')}", foreground="#1e7b3c")
        else:
            self.rv_llm_state.configure(text="未配置模型 Key，复盘走本地规则",
                                        foreground="#777777")

    def _rv_llm_save(self):
        llm = self._rv_llm_client()
        choice = self.rv_llm_var.get()
        cfg = llm.load_config()
        key = self.rv_llm_key_var.get().strip()
        if choice.startswith("本地"):
            cfg.update({"mode": "local", "model": "",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        elif "V3" in choice:
            cfg.update({"mode": "preset", "model": "deepseek-chat",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        elif "R1" in choice:
            cfg.update({"mode": "preset", "model": "deepseek-reasoner",
                        "base_url": "https://api.deepseek.com", "api_key": key})
        else:
            cfg.update({"mode": "custom",
                        "base_url": self.rv_llm_base_var.get().strip(),
                        "model": self.rv_llm_model_var.get().strip(),
                        "api_key": key})
        llm.save_config(cfg)
        self._rv_llm_refresh_state(cfg)
        self.log_line("大模型配置已保存（cache/llm_config.json，不进版本库）")

    def _rv_llm_test(self):
        self._rv_llm_save()
        self.rv_llm_state.configure(text="测试中…", foreground="#a0701a")
        threading.Thread(target=self._rv_llm_test_worker, daemon=True).start()

    def _rv_llm_test_worker(self):
        llm = self._rv_llm_client()
        ok, msg = llm.test_connection()
        self.queue.put(("rv_llm_test_done", (ok, msg)))

    def _rv_apply_llm_test(self, ok, msg):
        if ok:
            self.rv_llm_state.configure(text=msg, foreground="#1e7b3c")
        else:
            self.rv_llm_state.configure(text=msg, foreground="#c0392b")

    def rv_run(self):
        if self._rv_running:
            return
        self._rv_rep = {"date": "", "notes": "", "sections": [],
                        "agent_mode": None, "agent_meta": {},
                        "facts": {}, "error": None}
        self._rv_loaded_key = None
        self._rv_render()
        self._rv_running = True
        self._rv_refresh_btn()
        self.rv_info.configure(text="复盘生成中…", foreground="#a0701a")
        threading.Thread(target=self._rv_worker, daemon=True).start()

    def _rv_worker(self):
        out = os.path.join(BASE_DIR, "cache", "review.json")
        snapshot_file = os.path.join(BASE_DIR, "cache", "market_snapshot.json")
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 if os.name == "nt" else 0
        data, err = None, None
        try:
            # 1) 先拉市场快照（指数 / 板块）；失败不阻断，复盘 agent 侧按未取到降级
            self.queue.put(("rv_status", ("拉取指数 / 板块快照…", "#a0701a")))
            snap_cmd = [sys.executable,
                        os.path.join(BASE_DIR, "tools", "market_snapshot_v2.py"),
                        "--out", snapshot_file]
            try:
                subprocess.run(snap_cmd, env=env, creationflags=flags,
                               capture_output=True, timeout=60)
            except Exception:
                pass

            try:
                os.makedirs(os.path.dirname(out), exist_ok=True)
                if os.path.exists(out):
                    os.remove(out)
            except Exception:
                pass

            # 2) 复盘 agent；加 180s 总超时兜底，模型/网络挂起也能复位按钮
            self.queue.put(("rv_status", ("复盘 agent 分析…", "#a0701a")))
            cmd = [sys.executable,
                   os.path.join(BASE_DIR, "tools", "review_agent_v6.py"),
                   "--snapshot", snapshot_file, "--out", out]
            tail = ""
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=flags)
            self._rv_proc = p
            done_flag = threading.Event()

            def _drain():
                nonlocal tail
                for raw in iter(p.stdout.readline, b""):
                    line = raw.decode("utf-8", "replace").strip()
                    if line:
                        tail = line[-160:]
                done_flag.set()

            th = threading.Thread(target=_drain, daemon=True)
            th.start()
            th.join(timeout=180)
            if th.is_alive():
                try:
                    p.terminate()
                    p.wait(timeout=10)
                except Exception:
                    pass
                err = "复盘超时（180s）：模型或网络无响应，可稍后重试"
            else:
                rc = p.wait()
                err = None if rc == 0 else f"退出码 {rc}：{tail}"
            self._rv_proc = None
            try:
                with open(out, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = None
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        finally:
            self.queue.put(("rv_done", (data, err)))

    def _rv_apply(self, data, err):
        self._rv_running = False
        if not data:
            rep = self._rv_rep or {}
            rep["error"] = err or "没拿到复盘结果"
            self._rv_rep = rep
            self._rv_render()
            self._rv_refresh_btn()
            self.rv_info.configure(text="复盘失败：" + str(rep["error"])[:40],
                                   foreground="#c0392b")
            return
        if data.get("error"):
            self._rv_rep["error"] = data["error"]
        else:
            self._rv_rep["error"] = None
        self._rv_rep["date"] = data.get("date", "")
        self._rv_rep["notes"] = data.get("notes", "")
        self._rv_rep["facts"] = data.get("facts", {})
        self._rv_rep["sections"] = data.get("sections", [])
        self._rv_rep["agent_mode"] = data.get("agent_mode")
        self._rv_rep["agent_meta"] = data.get("agent_meta", {})
        self._rv_loaded_key = None          # 新跑结果，不再标记为旧存档回看
        self._rv_render()
        self._rv_refresh_btn()
        _f = self._rv_rep.get("facts") or {}
        _asof = self._rv_rep.get("date") or _f.get("date") or ""
        _src = _f.get("data_source") or ""
        _tip = "复盘完成"
        if _asof:
            _tip += f"｜行情截至 {_asof}"
        if _src:
            _tip += f"｜{_src}"
        self.rv_info.configure(text=_tip[:80], foreground="#1e7b3c")

    def _rv_apply_status(self, msg, color="#a0701a"):
        if self._rv_running:
            self.rv_info.configure(text=msg, foreground=color)

    def _rv_render(self):
        rep = self._rv_rep
        t = self.rv_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        if not rep:
            t.configure(state="disabled")
            return
        date = rep.get("date") or ""
        t.insert("end", f"AI 每日复盘　{date or '（日期未取到）'}\n", "h1")
        facts = rep.get("facts") or {}
        if facts:
            fsum = (f"样本 {facts.get('total', 0)} 只｜上涨 {facts.get('up', 0)}｜"
                    f"下跌 {facts.get('down', 0)}｜涨停近似 {facts.get('limit_up', 0)}｜"
                    f"跌停近似 {facts.get('limit_down', 0)}｜"
                    f"均涨幅 {facts.get('avg_pct') if facts.get('avg_pct') is not None else '—'}%")
            t.insert("end", "　" + fsum + "\n", "gray")
        notes = rep.get("notes") or ""
        if notes:
            t.insert("end", "\n补充材料：" + notes.replace("\n", "；").strip() + "\n", "gray")
        sections = rep.get("sections") or []
        if rep.get("error"):
            t.insert("end", "\n生成失败：" + str(rep["error"]) + "\n", "warn")
        for s in sections:
            t.insert("end", "\n" + s.get("title", "") + "\n", "h2")
            for ln in (s.get("body", "") or "").splitlines():
                t.insert("end", ln + "\n")
        missing = facts.get("missing") or []
        if missing:
            t.insert("end", "\n■ 本次未取到 / 需补充的数据\n", "h2")
            for m in missing:
                t.insert("end", "· " + m + "\n", "gray")
        if not sections and not rep.get("error"):
            t.insert("end", "\n（暂无报告，点「生成复盘」）\n", "gray")
        t.configure(state="disabled")
        self._rv_bar_refresh()

    def _rv_to_watchlist(self):
        """v181：复盘强势行业（快照东财榜 + 本地聚合 top）→ 截面匹配个股，加入自选观察名单。
        行业口径以截面 industry 字段为准；快照行业名与本地口径不一致时可能匹配落空，不硬凑。"""
        rep = self._rv_rep or {}
        facts = rep.get("facts") or {}
        ind_names = []
        for it in (facts.get("industry") or {}).get("top") or []:
            nm = str(it.get("name") or "").strip()
            if nm:
                ind_names.append(nm)
        loc = facts.get("local") or {}
        for it in loc.get("industry_top") or []:
            nm = str(it.get("name") or "").strip()
            if nm:
                ind_names.append(nm)
        ind_names = list(dict.fromkeys(ind_names))
        if not ind_names:
            messagebox.showinfo("提示", "复盘报告里还没有强势行业榜，先生成复盘")
            return
        rows = getattr(self, "_section_rows", None) or []
        if not rows:
            messagebox.showinfo("提示", "本地截面数据尚未就绪，无法按行业匹配个股")
            return

        def _hit(ind):
            ind = str(ind or "")
            if not ind:
                return False
            return any(nm and (nm in ind or ind in nm) for nm in ind_names)

        items, matched_ind = [], set()
        for r in rows:
            ind = str(r.get("industry") or "")
            if _hit(ind):
                c6 = self._plain_code(r.get("code") or r.get("sym"))
                if c6:
                    items.append({"code": c6, "name": r.get("name", ""),
                                   "price": r.get("close", ""), "industry": ind})
                    matched_ind.add(ind)
        if not items:
            self.log_line("复盘反推：未匹配到个股｜强势行业：" + "、".join(ind_names))
            messagebox.showinfo("提示", f"强势行业 {len(ind_names)} 个，截面里未匹配到个股（行业口径不一致）")
            return
        added, dup = self._watchlist_add(items)
        self._refresh_watch_export_state()
        self.log_line(f"复盘反推：强势行业 {len(ind_names)} 个 → 命中 {len(items)} 只，"
                      f"新增自选 {len(added)} 只（重复 {len(dup)}）｜行业：" + "、".join(sorted(matched_ind)))
        messagebox.showinfo("观察名单", f"已按 {len(ind_names)} 个强势行业匹配到 {len(items)} 只，\n"
                                       f"新增自选 {len(added)} 只（重复 {len(dup)}）。\n可到「自选」页或「综合裁决」查看。")

    def _rv_refresh_btn(self):
        if self._rv_running:
            self.rv_btn.configure(state="disabled", text="复盘中…")
        else:
            self.rv_btn.configure(state="normal", text="生成复盘")
        self._rv_bar_refresh()

    def _rv_bar_refresh(self):
        if self._rv_running:
            self.rv_bar_agent.configure(text="● 复盘 agent 分析中…",
                                        foreground="#a0701a")
            return
        rep = self._rv_rep
        if not rep:
            self.rv_bar_agent.configure(text="● 复盘 agent —",
                                        foreground="#777777")
            return
        meta = rep.get("agent_meta") or {}
        mode = meta.get("mode") or (
            "llm" if rep.get("agent_mode") == "llm" else "local-rule")
        usage = meta.get("usage") or {}
        elapsed = meta.get("elapsed_s")
        facts_c = meta.get("facts_chars")
        reason = meta.get("reason")
        if mode == "llm":
            u = (f"入{self._bar_tokens(usage.get('prompt'))}/"
                 f"出{self._bar_tokens(usage.get('completion'))}/"
                 f"合{self._bar_tokens(usage.get('total'))}")
            t = f"{elapsed}s" if elapsed else "—"
            self.rv_bar_agent.configure(
                text=f"● 复盘 agent 完成｜大模型｜{t}｜{u}｜"
                     f"事实{self._bar_facts(facts_c)}",
                foreground="#1e7b3c")
        elif mode in ("disabled", "error"):
            why = reason or rep.get("error") or "回退本地规则"
            self.rv_bar_agent.configure(
                text=f"● 复盘 agent 未用模型｜{str(why)[:40]}",
                foreground="#c0392b")
        else:
            self.rv_bar_agent.configure(
                text="● 复盘 agent 完成｜本地规则", foreground="#33506e")

    # ---- 复盘存档（手动保存 + 历史列表，口径同个股分析页） ----
    def _rv_scan_reports(self):
        d = self._rv_report_dir()
        entries = {}
        if not os.path.isdir(d):
            return []
        for fn in os.listdir(d):
            m = self._RV_REPORT_RE.match(fn)
            if not m:
                continue
            stamp, ext = m.group(1), m.group(2)
            e = entries.setdefault(stamp, {"stamp": stamp, "txt": None, "json": None})
            if ext == "txt":
                e["txt"] = os.path.join(d, fn)
            else:
                e["json"] = os.path.join(d, fn)
        out = list(entries.values())
        out.sort(key=lambda x: x["stamp"], reverse=True)
        return out

    def _rv_refresh_list(self):
        tree = getattr(self, "rv_tree", None)
        if tree is None:
            return
        self._rv_entries = self._rv_scan_reports()
        tree.delete(*tree.get_children())
        for e in self._rv_entries:
            tag = "" if e["json"] else "（纯文本）"
            tree.insert("", "end", iid=e["stamp"],
                        text=f"{self._st_report_label(e['stamp'])}{tag}")
        if self._rv_loaded_key and tree.exists(self._rv_loaded_key):
            tree.selection_set(self._rv_loaded_key)

    def _rv_entry_by_key(self, key):
        for e in self._rv_entries:
            if e["stamp"] == key:
                return e
        return None

    def rv_save(self):
        rep = getattr(self, "_rv_rep", None)
        if not rep or not rep.get("sections"):
            messagebox.showinfo("提示", "先生成一份复盘再保存")
            return
        if not self.rv_text.get("1.0", "end").strip():
            return
        d = self._rv_report_dir()
        try:
            os.makedirs(d, exist_ok=True)
        except Exception as e:
            self.log_line(f"存档目录建不了：{type(e).__name__}: {e}")
            return
        now = datetime.datetime.now()
        stamp = now.strftime("%Y%m%d_%H%M%S")
        content = self.rv_text.get("1.0", "end").strip()
        txt_path = os.path.join(d, stamp + ".txt")
        json_path = os.path.join(d, stamp + ".json")
        try:
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(content + "\n")
            snapshot = {"saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "date": rep.get("date", ""), "notes": rep.get("notes", ""),
                        "rep": self._st_clean_json(rep)}
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=1, default=str)
        except Exception as e:
            self.log_line(f"复盘存档失败：{type(e).__name__}: {e}")
            messagebox.showerror("保存失败", "报告存档失败，详见日志")
            return
        self._rv_loaded_key = stamp
        self._rv_refresh_list()
        self.log_line(f"AI 每日复盘已保存：{txt_path}")
        messagebox.showinfo("已保存", txt_path)

    def _rv_show_plain(self, content):
        t = self.rv_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        if content:
            t.insert("end", content)
        t.configure(state="disabled")
        t.see("1.0")

    def _rv_load_entry(self, e):
        if not e:
            return
        rep = None
        if e["json"] and os.path.exists(e["json"]):
            try:
                with open(e["json"], "r", encoding="utf-8") as f:
                    rep = (json.load(f) or {}).get("rep")
            except Exception:
                rep = None
        label = self._st_report_label(e["stamp"])
        if rep is not None:
            for k, v in {"sections": [], "facts": {}, "agent_meta": {},
                         "notes": "", "date": "", "error": None}.items():
                rep.setdefault(k, v)
            self._rv_rep = rep
            self._rv_running = False
            self._rv_loaded_key = e["stamp"]
            self._rv_render()
            self.rv_info.configure(text=f"回看存档 {label}（只读，未重跑）",
                                   foreground="#666")
        else:
            content = ""
            if e["txt"] and os.path.exists(e["txt"]):
                try:
                    with open(e["txt"], "r", encoding="utf-8") as f:
                        content = f.read().strip()
                except Exception:
                    content = ""
            self._rv_rep = None
            self._rv_loaded_key = e["stamp"]
            self._rv_show_plain(content)
            self.rv_info.configure(
                text=f"回看纯文本存档 {label}（无结构化快照）", foreground="#666")
        self._rv_refresh_list()

    def _rv_on_double(self):
        sel = self.rv_tree.selection()
        if not sel:
            return
        self._rv_load_entry(self._rv_entry_by_key(sel[0]))

    def _rv_on_delete(self):
        sel = self.rv_tree.selection()
        if not sel:
            messagebox.showinfo("删除存档", "先在右侧「历史复盘」列表选一份要删除的存档")
            return
        e = self._rv_entry_by_key(sel[0])
        if not e:
            return
        if not messagebox.askyesno("删除存档", "确定删除这份复盘存档吗？\n（txt 与 json 一并删除）"):
            return
        for p in (e["txt"], e["json"]):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except Exception as ex:
                self.log_line(f"删除失败 {os.path.basename(p)}：{ex}")
        if self._rv_loaded_key == e["stamp"]:
            self._rv_loaded_key = None
            self._rv_rep = None
            self._rv_show_plain("")
            self.rv_info.configure(text="存档已删除", foreground="#666")
        self._rv_refresh_list()

    def _rv_try_load_latest(self):
        if self._rv_running:                 # 运行中切页回来不被旧存档覆盖
            return
        entries = self._rv_scan_reports()
        self._rv_entries = entries
        if entries:
            self._rv_load_entry(entries[0])
        else:
            self._rv_loaded_key = None
            if getattr(self, "_rv_rep", None) is None:
                self._rv_show_plain("")
                self.rv_info.configure(text="暂无复盘，点「生成复盘」出第一份",
                                       foreground="#666")
        self._rv_refresh_list()

    # ---------- 页签七：日 K 线（本地 5 年数据，不联网取行情） ----------
    # ================= 第七页签：日 K 线（v51 · 深色看盘风格） =================
    KL_BG = "#0e1014"
    KL_PANEL = "#12161d"
    KL_GRID = "#1e2531"
    KL_TEXT = "#cfd8e3"
    KL_DIM = "#8a94a6"
    KL_UP = "#ff3b46"      # 涨（红）
    KL_DN = "#2ad4d4"      # 跌（青）
    KL_IN = "#3b82f6"      # 主力净流入（蓝）
    KL_OUT = "#f59e0b"     # 主力净流出（橙）
    MA_COLORS = (("ma5", "#e8eef7"), ("ma10", "#ffd75e"), ("ma20", "#c77dff"),
                 ("ma30", "#7ee787"), ("ma60", "#58a6ff"))

    def _build_kline_tab(self, parent):
        top = ttk.Frame(parent)
        top.pack(side="top", fill="x", padx=8, pady=(6, 2))
        # v205：外部头部导航/翻页/风险排查/加入自选按钮全部移除（翻页走 PageUp/PageDown，
        # 周期切换挪进画布内顶部）；下列变量/隐藏标签保留，仅供内部逻辑与旧引用守卫，不再显示。
        self.kl_input_var = tk.StringVar()
        self._kl_nav_mode_var = tk.StringVar(value="a")
        self.kl_period_var = tk.StringVar(value="day")
        self.kl_color_var = tk.BooleanVar(value=False)
        self.kl_name_lbl = ttk.Label(parent, text="")   # 隐藏，不 pack
        self.kl_info = ttk.Label(parent, text="")
        self._kl_tip = ""

        # v205：r_info 票名行、r2 缩放按钮/周期单选/配色勾选/操作提示行均已移除；
        # 周期平铺标签条改在画布内顶部（见 lf 构建段）。

        # v97：分时日期切换行（仅周期=分时 时显示）
        self.r3_min = ttk.Frame(top)
        ttk.Label(self.r3_min, text="分时日期").pack(side="left")
        ttk.Button(self.r3_min, text="‹", width=3, style="Small.TButton",
                   command=lambda: self._kl_min_step(-1)).pack(side="left", padx=(4, 2))
        self.kl_min_day_var = tk.StringVar(value="")
        self.kl_min_day_box = ttk.Combobox(
            self.r3_min, textvariable=self.kl_min_day_var, width=12, state="readonly")
        self.kl_min_day_box.pack(side="left", padx=(2, 2))
        self.kl_min_day_box.bind("<<ComboboxSelected>>", lambda ev: self._kl_min_day_change())
        ttk.Button(self.r3_min, text="›", width=3, style="Small.TButton",
                   command=lambda: self._kl_min_step(1)).pack(side="left", padx=(2, 4))
        self.kl_min_hint = ttk.Label(self.r3_min, text="", foreground="#7a8794")
        self.kl_min_hint.pack(side="left", padx=(8, 0))
        self.r3_min.pack_forget()

        # v159：左右栏改 PanedWindow，中间分隔条可拖拽调宽（深色 sash）
        try:
            _style = ttk.Style()
            _style.configure("KL.Horizontal.TPanedwindow",
                             background="#1c222a", sashwidth=6, sashrelief="flat")
        except Exception:
            pass
        body = ttk.PanedWindow(parent, orient="horizontal",
                                style="KL.Horizontal.TPanedwindow")
        body.pack(side="top", fill="both", expand=True, padx=8, pady=(0, 8))
        # v155：K线图占左侧主区，信息面板固定宽移到右侧；顶部「今日结论」条移除。
        lf = ttk.Frame(body)
        body.add(lf, weight=1)
        # v205：画布内顶部周期平铺标签（分时/日线/周线/月线），选中高亮蓝底白字
        self._kl_periodbar = tk.Frame(lf, bg=self.KL_BG)
        self._kl_periodbar.pack(side="top", fill="x")
        self._kl_period_btns = {}
        for _k, _lb in (("day", "日线"), ("week", "周线"), ("month", "月线"),
                        ("minute", "分时")):
            _b = tk.Button(self._kl_periodbar, text=_lb, bd=0, bg=self.KL_PANEL,
                           fg=self.KL_DIM, font=("Microsoft YaHei", 11), padx=12, pady=3,
                           cursor="hand2", command=lambda k=_k: self._kl_pick_period(k))
            _b.pack(side="left", padx=(4, 0), pady=2)
            self._kl_period_btns[_k] = _b
        # v211：右上角「恢复」一键回到默认视图（默认根数、末根定位、清十字锚点）
        tk.Button(self._kl_periodbar, text="恢复", bd=0, bg=self.KL_PANEL,
                  fg=self.KL_DIM, font=("Microsoft YaHei", 11), padx=12, pady=3,
                  cursor="hand2", command=self._kl_reset_view).pack(side="right", padx=(0, 4), pady=2)
        # v202：底部副图指标切换按钮条（点亮=加入副图位，再点=移除；最多两栏）
        self._kl_subbar = tk.Frame(lf, bg=self.KL_PANEL, height=28)
        self._kl_subbar.pack(side="bottom", fill="x")
        self._kl_sub_btns = {}
        for _key, (_nm, _desc, _ps, _ls) in self._kl_sub_meta().items():
            _b = tk.Button(self._kl_subbar, text=_nm, bd=0, bg=self.KL_PANEL,
                           fg=self.KL_DIM, font=("Microsoft YaHei", 11), padx=10, pady=3,
                           cursor="hand2", command=lambda k=_key: self._kl_toggle_sub(k))
            _b.pack(side="left", padx=(4, 0), pady=2)
            self._kl_sub_btns[_key] = _b
        self.kl_canvas = tk.Canvas(lf, bg=self.KL_BG, highlightthickness=0)
        self.kl_canvas.pack(fill="both", expand=True)
        self._kl_refresh_subbar()
        self._kl_refresh_periodbar()

        rf = ttk.Frame(body, width=360)
        body.add(rf, weight=0)
        rf.pack_propagate(False)
        self.kl_verdict = None   # 结论条移除，保留属性供旧引用 try 守卫

        # v204：右栏顶部标题栏——左 代码/名称，右 加自选/删自选切换
        topbar = tk.Frame(rf, bg=self.KL_BG)
        topbar.pack(side="top", fill="x", padx=2, pady=(2, 0))
        self._kl_top_name = tk.Label(topbar, text="", bg=self.KL_BG,
                                      fg=self.KL_TEXT, anchor="w",
                                      font=("Microsoft YaHei", 13, "bold"))
        self._kl_top_name.pack(side="left")
        self._kl_watch_btn = tk.Button(topbar, text="加自选", bd=0, bg=self.KL_PANEL,
                                       fg=self.KL_DIM, font=("Microsoft YaHei", 10),
                                       padx=8, pady=2, cursor="hand2",
                                       command=self._kl_toggle_watch)
        self._kl_watch_btn.pack(side="right")
        self._kl_quote_unit = "手"   # 五档量单位：手 / 金额（万元）

        # v171：移除「持仓比例」「筹码分布」两标签（本地估算口径不准、无参考意义），仅留 详细 / 财务
        self._kl_panel_tab = "detail"
        tabbar = tk.Frame(rf, bg=self.KL_PANEL)
        tabbar.pack(side="bottom", fill="x", pady=(4, 0))
        self._kl_tab_btn = {}
        for _key, _label in (("detail", "详细"), ("fin", "财务")):
            _b = tk.Button(tabbar, text=_label, bd=0, bg=self.KL_PANEL,
                           fg=self.KL_DIM, font=("Microsoft YaHei", 11),
                           padx=8, pady=3, cursor="hand2",
                           command=lambda k=_key: self._kl_switch_panel(k))
            _b.pack(side="left", padx=(4, 0))
            self._kl_tab_btn[_key] = _b
        # v204：五档量单位切换（手 ⇄ 金额），仅详细页生效
        self._kl_unit_btn = tk.Button(tabbar, text="单位:手", bd=0, bg=self.KL_PANEL,
                                      fg=self.KL_DIM, font=("Microsoft YaHei", 10),
                                      padx=6, pady=3, cursor="hand2",
                                      command=self._kl_toggle_unit)
        self._kl_unit_btn.pack(side="right", padx=(0, 4))

        panelf = tk.Frame(rf, bg="#050608")
        panelf.pack(side="top", fill="both", expand=True, pady=(0, 4))
        # v171：两面板叠放，按标签切换（详细=kl_sig / 财务=kl_fin）
        self.kl_sig = tk.Text(panelf, wrap="word", relief="flat", borderwidth=0,
                              bg="#050608", fg=self.KL_TEXT, height=13,
                              font=("Microsoft YaHei", 12), padx=6, pady=6,
                              state="disabled", highlightthickness=0,
                              insertbackground=self.KL_TEXT)
        self.kl_sig_sb = ttk.Scrollbar(panelf, orient="vertical")
        self.kl_sig.configure(yscrollcommand=self.kl_sig_sb.set)
        self.kl_sig_sb.configure(command=self.kl_sig.yview)
        self.kl_fin = tk.Text(panelf, wrap="word", relief="flat", borderwidth=0,
                              bg="#050608", fg=self.KL_TEXT, padx=6, pady=6,
                              state="disabled", highlightthickness=0,
                              insertbackground=self.KL_TEXT)
        self.kl_fin_sb = ttk.Scrollbar(panelf, orient="vertical")
        self.kl_fin.configure(yscrollcommand=self.kl_fin_sb.set)
        self.kl_fin_sb.configure(command=self.kl_fin.yview)
        tags = (
            ("h1", self.KL_TEXT, ("Microsoft YaHei", 14, "bold"), None),
            ("dim", self.KL_DIM, ("Microsoft YaHei", 12), None),
            ("num", "#e8eef7", ("Consolas", 13, "bold"), None),
            ("big", "#ffffff", ("Consolas", 18, "bold"), None),
            ("val2", "#e8eef7", ("Consolas", 12), None),
            ("volc", "#35e0d8", ("Consolas", 12), None),
            ("askc", "#00d084", ("Consolas", 12), None),
            ("card_red", "#ff8b92", ("Microsoft YaHei", 12, "bold"), "#2b1216"),
            ("card_yellow", "#ffd75e", ("Microsoft YaHei", 12, "bold"), "#2b2412"),
            ("card_green", "#4ade80", ("Microsoft YaHei", 12, "bold"), "#0f2a1c"),
            ("card_star", "#c77dff", ("Microsoft YaHei", 12, "bold"), "#241a33"),
            ("card_gray", "#9aa4b2", ("Microsoft YaHei", 12), "#1a1f29"),
            ("val", "#8a94a6", ("Microsoft YaHei", 12), None),
            ("fund_in", "#60a5fa", ("Microsoft YaHei", 12, "bold"), None),
            ("fund_out", "#fbbf24", ("Microsoft YaHei", 12, "bold"), None),
            ("ma_up", "#ff3b46", ("Consolas", 12, "bold"), None),
            ("ma_dn", "#22c55e", ("Consolas", 12, "bold"), None),
        )
        for name, fg, font, bg in tags:
            kw = {"foreground": fg, "font": font}
            if bg:
                kw["background"] = bg
            self.kl_sig.tag_configure(name, **kw)
            self.kl_fin.tag_configure(name, **kw)
        self.kl_sig.tag_configure("pad", spacing1=3, spacing3=3)
        self.kl_fin.tag_configure("pad", spacing1=3, spacing3=3)
        self.kl_sig.tag_configure("rule", foreground="#4a5462",
                                  font=("Consolas", 10), spacing1=2, spacing3=2)
        self.kl_sig.tag_configure("askrow", background="#0a0c11")
        self.kl_sig.tag_configure("bidrow", background="#080a0e")
        self.kl_sig.tag_configure("askpx", foreground="#ff4d4f",
                                  font=("Consolas", 12, "bold"))
        self.kl_sig.tag_configure("bidpx", foreground="#00d084",
                                  font=("Consolas", 12, "bold"))
        # v149：左栏形态条目可点（下划线提示），单击弹释义
        self.kl_sig.tag_configure("patlink", underline=True)
        self.kl_sig.bind("<Button-1>", self._kl_sig_click)

        self.root.after(200, self._fit_window)

        self._kl_df = None
        self._kl_code = ""
        self._kl_c6 = ""
        # v125：翻页范围模式 a=本地K线库全量A股 / watch=自选清单；默认 A 股
        self._kl_nav_mode = "a"
        self._kl_nav_override = []      # v134：批量送入的翻页清单，非空时优先遍历
        self._kl_a_cache = None
        self._kl_n = 250
        self._kl_end = None
        self._kl_fund = None
        self._kl_idx = None
        self._kl_fund_err = ""
        self._kl_fund_src = ""
        # v141：盘中东财当日资金（仅内存，不回写 out\fund_flow 历史库）；独立快照落 out\fund_rt
        self._kl_fund_rt = None
        self._kl_fund_rt_err = ""
        self._kl_layout = None
        self._kl_lock = None
        self._kl_anchor_idx = None   # v211：锚点整票索引（稳健记忆，不依赖像素反推）
        self._kl_anchor_px = None    # v214：锚点固定屏幕 x 像素，缩放全程钉死，数据不足一侧留白
        self._kl_cross_x = None
        self._kl_cross_y = None
        self._ctrl_down = False   # v222：Ctrl 键按下状态（按键事件维护，不依赖滚轮事件 state）
        self._kl_snap = False     # v224：横线是否吸附实体上沿；False=自由态跟随鼠标Y，True=缩放/方向键后吸附
        self._kl_dbg_wheel = True  # v225：滚轮 Ctrl 判定诊断日志（定位后可关）
        self._kl_period = "day"
        self._kl_rt_note = ""
        self._kl_rt_job = None
        self._kl_rt_on = True   # v96：取消手动勾选，打开个股自动判断实时/历史
        self._kl_kline_busy = False
        self._kl_kline_c6 = ""
        self._kl_gen = 0            # v137：切票代次，旧代后台回调直接丢弃
        self._kl_save_job = None
        # v97：分时（1 分钟）状态
        self._kl_min_rows = None
        self._kl_min_days = []
        self._kl_min_day = ""
        # v202：副图指标（两个常驻位，按钮点亮加入 / 熄灭移除；可选 成交量/MACD/KDJ/资金）
        self._kl_subactive = ["volume", "macd"]
        self._kl_subcfg = self._kl_default_subcfg()
        self._kl_gear_hit = {}     # 画布齿轮命中区：item_id → 副图 key
        self._kl_refresh_subbar()
        self._kl_min_err = ""
        self._kl_min_busy = False
        self._kl_save_min = 300_000   # 盘中每 5 分钟把当天 bar 写回本地 csv
        c = self.kl_canvas
        c.bind("<Configure>", self._kl_on_resize)
        c.bind("<MouseWheel>", self.kl_wheel)
        c.bind("<ButtonPress-1>", self.kl_press)
        c.bind("<B1-Motion>", self.kl_drag)
        c.bind("<ButtonRelease-1>", self._kl_on_release)
        c.bind("<Motion>", self.kl_hover)
        c.bind("<Leave>", self._kl_on_leave)
        c.bind("<Button-3>", self._kl_on_right)
        # v123：PageUp 上一只 / PageDown 下一只；仅日K页响应
        self.root.bind("<Prior>", self._kl_nav_key)
        self.root.bind("<Next>", self._kl_nav_key)
        # v220：Up/Down 缩放，Left/Right 移动十字光标（守卫内判断日K页/焦点/弹层）
        self.root.bind("<Up>", self._kl_arrow_key)
        self.root.bind("<Down>", self._kl_arrow_key)
        self.root.bind("<Left>", self._kl_arrow_key)
        self.root.bind("<Right>", self._kl_arrow_key)
        # v222：全局跟踪 Ctrl 按下/松开（Windows 滚轮事件 state 可能丢修饰，以此状态字典为准）
        self.root.bind_all("<Control_L>", lambda e: setattr(self, "_ctrl_down", True))
        self.root.bind_all("<Control_R>", lambda e: setattr(self, "_ctrl_down", True))
        self.root.bind_all("<KeyRelease-Control_L>", lambda e: setattr(self, "_ctrl_down", False))
        self.root.bind_all("<KeyRelease-Control_R>", lambda e: setattr(self, "_ctrl_down", False))

    def _kl_nav_key(self, event):
        """v123：PageUp/PageDown 翻页回调；非日K页或有弹窗时不劫持。"""
        try:
            if str(self.nb.select()) != str(self.tab_kline):
                return
            if event.keysym == "Prior":
                self._kl_watch_nav(-1)
            elif event.keysym == "Next":
                self._kl_watch_nav(1)
        except Exception as e:
            self.log_line(f"翻页快捷键失败：{type(e).__name__}: {e}")
        return "break"

    def _kl_resolve(self, raw):
        """名称或代码 → 6 位代码"""
        s = str(raw or "").strip()
        if not s:
            return ""
        if any(ch.isdigit() for ch in s) and re.search(r"\d{5,6}", s):
            return self._plain_code(s)
        try:
            mp = self._st_load_names()
            for k, v in mp.items():
                if s == v or s in v:
                    return k[-6:]
        except Exception:
            pass
        return ""

    def _st_goto_kline(self):
        rep = getattr(self, "_st_rep", None) or {}
        raw = self.st_input_var.get().strip() or str(rep.get("code") or "")
        if not raw:
            messagebox.showinfo("提示", "先输入代码或分析一只股票")
            return
        self.goto_kline(raw)

    def goto_kline(self, raw, nav_mode=None):
        """从任意列表/页签切到「日 K 线」并画图。
        nav_mode: 入口来源翻页模式 "a"（A股/结果清单）/ "watch"（自选）；
        传入则同步内部模式与单选钮高亮，不传则保留当前模式。"""
        c6 = self._kl_resolve(raw)
        if not c6:
            self.log_line(f"K 线：找不到「{raw}」")
            return
        try:
            # v135：单票进入释放上次批量清单，翻页回到当前 A股/自选模式清单，不再困在旧批量票里
            self._kl_nav_override = []
            if nav_mode in ("a", "watch"):
                self._kl_nav_mode = nav_mode
                self._kl_nav_mode_var.set(nav_mode)
            self.kl_input_var.set(c6)
            self.nb.select(self.tab_kline)
            self.kl_run()
            self._kl_refresh_nav_label()
        except Exception as e:
            self.log_line(f"跳转 K 线失败：{type(e).__name__}: {e}")

    def goto_kline_many(self, codes):
        """v134：把多选票送入日K作为翻页清单，从第一只画起，PageUp/PageDown 手动翻，不轮播。"""
        clean, seen = [], set()
        for c in codes or []:
            c6 = self._plain_code(c)
            if c6 and c6 not in seen:
                seen.add(c6)
                clean.append(c6)
        if not clean:
            return
        try:
            self._kl_nav_override = clean
            self.kl_input_var.set(clean[0])
            self.nb.select(self.tab_kline)
            self.kl_run()
            self._kl_refresh_nav_label()
            self.log_line(f"日K清单：{len(clean)} 只，用 PageUp/PageDown 手动翻页")
        except Exception as e:
            self.log_line(f"批量打开 K 线失败：{type(e).__name__}: {e}")

    # ---------- v126：全局键盘精灵（数字代码 + 拼音首字母简拼联想） ----------
    @staticmethod
    def _abbr_of(name):
        """名称 → 拼音首字母简拼（整词消歧多音字，保留 ASCII 字母/数字），如 平安银行→payh。"""
        s = str(name or "")
        if not HAS_PYPINYIN:
            return "".join(ch.lower() for ch in s if ch.isascii() and ch.isalnum())
        py = _py_pinyin(s, style=_py_style.FIRST_LETTER)
        out = []
        for ch, seg in zip(s, py):
            if ch.isascii() and (ch.isalpha() or ch.isdigit()):
                out.append(ch.lower())
            elif '\u4e00' <= ch <= '\u9fff':
                if seg and seg[0] and seg[0][0]:
                    out.append(seg[0][0].lower())
        return "".join(out)

    def _stock_lookup_index(self):
        """构建并缓存候选索引：code6 / name / abbr（基础表为主，_names 补充，K线库兜底）。"""
        if self._lookup_idx is not None:
            return self._lookup_idx
        mp = {}
        try:
            p = os.path.join(OUT_DIR, "stock_basic.csv")
            if os.path.exists(p):
                df = pd.read_csv(p, dtype={"code": str, "name": str})
                for c, n in zip(df["code"], df["name"]):
                    c6 = self._plain_code(c)
                    if c6 and isinstance(n, str) and n and n.lower() not in ("nan", "none"):
                        mp.setdefault(c6, n)
        except Exception:
            pass
        try:
            p = os.path.join(OUT_DIR, "_names.csv")
            if os.path.exists(p):
                df = pd.read_csv(p, dtype={"code": str, "name": str})
                for c, n in zip(df["code"], df["name"]):
                    c6 = self._plain_code(c)
                    if c6 and isinstance(n, str) and n and n.lower() not in ("nan", "none"):
                        mp.setdefault(c6, n)
        except Exception:
            pass
        for c6 in self._kl_a_codes():
            mp.setdefault(c6, "")
        self._lookup_idx = [
            {"code": c6, "name": name, "abbr": self._abbr_of(name)}
            for c6, name in mp.items()
        ]
        return self._lookup_idx

    def _lookup_filter(self, q, limit=20):
        """数字段匹配代码前缀，字母段匹配简拼前缀（混合时 AND）；代码前缀命中优先。"""
        q = str(q or "").strip().lower()
        if not q:
            return []
        digits = "".join(ch for ch in q if ch.isdigit())
        letters = "".join(ch for ch in q if ch.isalpha())
        hits = []
        for it in self._stock_lookup_index():
            ok = True
            if digits:
                ok = it["code"].startswith(digits)
            if ok and letters:
                ok = it["abbr"].startswith(letters)
            if ok:
                hits.append(it)
        hits.sort(key=lambda x: (not x["code"].startswith(digits) if digits else False, x["code"]))
        return hits[:limit]

    def _global_key(self, event):
        """全局按键守卫：浮层已开交其自身处理；焦点在录入控件时不劫持；仅 ASCII 字母/数字唤起。"""
        try:
            if self._lookup_win is not None and self._lookup_win.winfo_exists():
                return
            f = self.root.focus_get()
            if f is not None:
                cls = f.winfo_class()
                if cls in ("Entry", "TEntry", "Combobox", "TCombobox", "Text",
                           "Spinbox", "TSpinbox"):
                    return
            ch = event.char
            if not ch or len(ch) != 1 or not ch.isascii():
                return
            if not ch.isalnum():
                return
            self._lookup_open(ch.lower())
        except Exception as e:
            self.log_line(f"键盘精灵唤起失败：{type(e).__name__}: {e}")

    def _lookup_open(self, initial=""):
        """弹出键盘精灵小窗：顶部搜索框 + 候选列表，上下键选择、回车打开、Esc 关闭。"""
        self._lookup_close()
        win = tk.Toplevel(self.root)
        win.title("键盘精灵")
        win.resizable(False, False)
        win.transient(self.root)
        x = self.root.winfo_rootx() + 40
        y = self.root.winfo_rooty() + 80
        win.geometry("360x320+%d+%d" % (x, y))
        self._lookup_win = win
        bar = ttk.Frame(win)
        bar.pack(side="top", fill="x", padx=6, pady=6)
        ttk.Label(bar, text="搜索").pack(side="left")
        self._lookup_var = tk.StringVar(value=str(initial or ""))
        ent = ttk.Entry(bar, textvariable=self._lookup_var)
        ent.pack(side="left", fill="x", expand=True, padx=(6, 0))
        ent.bind("<KeyRelease>", self._lookup_refresh)
        ent.bind("<Return>", lambda e: self._lookup_open_selected())
        ent.bind("<Up>", self._lookup_prev)
        ent.bind("<Down>", self._lookup_next)
        ent.bind("<Escape>", lambda e: self._lookup_close())
        body = ttk.Frame(win)
        body.pack(side="top", fill="both", expand=True, padx=6, pady=(0, 6))
        lb = tk.Listbox(body, height=12, activestyle="dotbox",
                        font=("Microsoft YaHei", 10))
        sb = ttk.Scrollbar(body, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        lb.pack(side="left", fill="both", expand=True)
        self._lookup_list = lb
        lb.bind("<Return>", lambda e: self._lookup_open_selected())
        lb.bind("<Double-1>", lambda e: self._lookup_open_selected())
        lb.bind("<Escape>", lambda e: self._lookup_close())
        win.protocol("WM_DELETE_WINDOW", self._lookup_close)
        win.focus_set()
        ent.focus_set()
        self._lookup_refresh()

    def _lookup_refresh(self, event=None):
        if self._lookup_win is None or self._lookup_list is None:
            return
        self._lookup_hits = self._lookup_filter(self._lookup_var.get())
        lb = self._lookup_list
        lb.delete(0, "end")
        for it in self._lookup_hits:
            lb.insert("end", "%s　%s" % (it["code"], it["name"] or "—"))
        if self._lookup_hits:
            lb.selection_clear(0, "end")
            lb.selection_set(0)
            lb.activate(0)

    def _lookup_move(self, d):
        lb = self._lookup_list
        if lb is None or not self._lookup_hits:
            return
        cur = lb.curselection()
        i = (cur[0] if cur else 0) + d
        i %= len(self._lookup_hits)
        lb.selection_clear(0, "end")
        lb.selection_set(i)
        lb.activate(i)

    def _lookup_prev(self, event):
        self._lookup_move(-1)

    def _lookup_next(self, event):
        self._lookup_move(1)

    def _lookup_open_selected(self):
        lb = self._lookup_list
        if lb is None or not self._lookup_hits:
            return
        sel = lb.curselection()
        i = sel[0] if sel else 0
        code = self._lookup_hits[i]["code"]
        self._lookup_close()
        self.goto_kline(code)

    def _lookup_close(self):
        if self._lookup_win is not None:
            try:
                self._lookup_win.destroy()
            except Exception:
                pass
        self._lookup_win = None
        self._lookup_list = None
        self._lookup_hits = []

    def _kl_a_codes(self):
        """v125：本地 K 线库全量 A 股 6 位代码（去 `_` 元数据文件），结果缓存。"""
        if getattr(self, "_kl_a_cache", None) is not None:
            return self._kl_a_cache
        codes = []
        try:
            for f in glob.glob(os.path.join(KLINE_DIR, "*.csv")):
                b = os.path.basename(f)
                if b.startswith("_"):
                    continue
                c6 = self._plain_code(b[:-4])
                if c6:
                    codes.append(c6)
        except Exception:
            pass
        self._kl_a_cache = sorted(set(codes))
        return self._kl_a_cache

    def _kl_nav_codes(self):
        """v125：按当前翻页模式返回代码列表——watch 自选清单 / a 本地库全量 A 股。
        v134：批量送入的 override 清单非空时优先遍历。"""
        if self._kl_nav_override:
            return list(self._kl_nav_override)
        if self._kl_nav_mode == "watch":
            return [r["代码"] for r in self._watchlist_read()]
        return self._kl_a_codes()

    def _kl_nav_pos(self):
        """当前模式清单位置：自选/A股/清单 第 idx/共 N 只。"""
        codes = self._kl_nav_codes()
        label = "清单" if self._kl_nav_override else (
            "自选" if self._kl_nav_mode == "watch" else "A股")
        if not codes:
            return f"{label} 0/0"
        cur = self._plain_code(getattr(self, "_kl_c6", "") or self.kl_input_var.get())
        idx = codes.index(cur) + 1 if cur in codes else 0
        return f"{label} {idx}/{len(codes)}"

    def _kl_set_tip(self, tip):
        """下行提示：缓存后缀并刷新「模式位置｜提示」整行。"""
        self._kl_tip = tip
        self._kl_refresh_nav_label()

    def _kl_refresh_nav_label(self):
        try:
            pos = self._kl_nav_pos()
            tip = getattr(self, "_kl_tip", "")
            self.kl_info.configure(text=f"{pos}｜{tip}" if tip else pos)
        except Exception:
            pass

    def _kl_set_nav_mode(self, mode):
        """v126：切换翻页范围后立即在新清单定位当前票（在则保留，不在回首只）并自动画图。"""
        self._kl_nav_override = []      # v134：手动切回 A股/自选，释放批量清单
        self._kl_nav_mode = mode
        self._kl_nav_mode_var.set(mode)
        try:
            codes = self._kl_nav_codes()
            if not codes:
                tip = "自选清单为空，先加入自选" if mode == "watch" else "本地无可用 K 线"
                self._kl_set_tip(tip)
                return
            cur = self._plain_code(getattr(self, "_kl_c6", "") or self.kl_input_var.get())
            nxt = codes[codes.index(cur)] if cur in codes else codes[0]
            self.kl_input_var.set(nxt)
            self.kl_run()
            self._kl_refresh_nav_label()
        except Exception as e:
            self.log_line(f"切换翻页范围失败：{type(e).__name__}: {e}")

    def _kl_reset_nav_default(self):
        """v137：离开日K页再回来回到默认 A 股——释放批量清单、模式归 A 股并同步单选钮。"""
        self._kl_nav_override = []
        self._kl_nav_mode = "a"
        try:
            self._kl_nav_mode_var.set("a")
        except Exception:
            pass

    def _kl_auto_load_watch(self):
        """v125：进入日K页时若还没选票，按当前模式（默认 A 股）载入清单第一只；已载入则不覆盖。"""
        try:
            if getattr(self, "_kl_df", None) is not None:
                # v201：回到日K但行情五档为空（翻页遗留/首趟失败），补取一次快照
                if not getattr(self, "_kl_quote", None):
                    c6 = getattr(self, "_kl_c6", "")
                    if c6:
                        gen = getattr(self, "_kl_gen", 0)
                        threading.Thread(target=self._kl_quote_worker,
                                         args=(c6, gen), daemon=True).start()
                return
            if self.kl_input_var.get().strip():
                return
            codes = self._kl_nav_codes()
            if not codes:
                return
            self.kl_input_var.set(codes[0])
            self.kl_run()
        except Exception as e:
            self.log_line(f"日K默认载入失败：{type(e).__name__}: {e}")

    def _kl_watch_nav(self, delta):
        """v125：按当前清单（自选 / 全量 A 股）上一只 / 下一只翻页（-1 上，+1 下），越界回绕。
        加固：异常写日志不静默，切票后强制重绘。"""
        try:
            codes = self._kl_nav_codes()
            if not codes:
                tip = "自选清单为空，先加入自选" if self._kl_nav_mode == "watch" else "本地无可用 K 线"
                self._kl_set_tip(tip)
                return
            cur = self._plain_code(getattr(self, "_kl_c6", "") or self.kl_input_var.get())
            if cur in codes:
                idx = codes.index(cur)
                nxt = (idx + delta) % len(codes)
            else:
                # 当前票不在清单里：向后翻从第一只开始，向前翻从最后一只开始
                nxt = 0 if delta > 0 else len(codes) - 1
            self.kl_input_var.set(codes[nxt])
            self.kl_run()
            if self._kl_df is not None:
                self.kl_draw()
            self._kl_refresh_nav_label()
        except Exception as e:
            self.log_line(f"翻页失败：{type(e).__name__}: {e}")

    def _kl_on_right(self, event):
        """v125：日K画布右键菜单——加入自选（已在清单则置灰提示）。"""
        menu = tk.Menu(self.root, tearoff=0)
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            menu.add_command(label="先画出一只股票", state="disabled")
        elif any(r["代码"] == c6 for r in self._watchlist_read()):
            menu.add_command(label="已在自选清单", state="disabled")
        else:
            menu.add_command(label="⭐ 加入自选", command=self._kl_add_watchlist)
        if c6:
            menu.add_command(label="⚠ 风险排查", command=self._kl_goto_risk)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass

    def kl_zoom(self, n):
        self._kl_n = n or 10 ** 6
        if self._kl_df is not None:
            self._kl_end = len(self._kl_df) - 1
        self.kl_draw()

    def kl_run(self):
        raw = self.kl_input_var.get().strip()
        if not raw:
            return
        c6 = self._kl_resolve(raw)
        if not c6:
            self._kl_set_tip(f"找不到「{raw}」")
            return
        try:
            import kline_ind_v1 as ki
        except Exception as e:
            messagebox.showerror("K 线", f"加载指标模块失败：{e}")
            return
        # 切票：停掉上一只的定时存盘；v137 递增代次，使上一票还没回包的后台线程回调作废
        self._cancel_save_timer()
        self._kl_gen = getattr(self, "_kl_gen", 0) + 1
        gen = self._kl_gen
        df, sym, err = ki.load(c6)
        if df is None:
            self._kl_df = None
            self._kl_code = sym
            self._kl_c6 = c6
            self.kl_draw()
            self._kl_paint_signals([])
            if "本地没有" in err:
                # 缺票：后台全量补近 5 年，补完回调重载画图
                self._kl_set_tip(f"{sym} 本地无 K 线，后台补下载近 5 年…")
                self._start_kline_worker(c6, "full", gen)
            else:
                self._kl_set_tip(err)
            return
        d = ki.indicators(df)
        self._kl_df, self._kl_code = d, sym
        self._kl_c6 = c6
        # v97：切票清空旧分钟缓存与选中日
        self._kl_min_rows, self._kl_min_days, self._kl_min_day = None, [], ""
        self._kl_min_err, self._kl_min_busy = "", False
        self._kl_n = self._kl_n or 250
        self._kl_end = len(d) - 1
        self._kl_fund, self._kl_idx, self._kl_fund_err = None, None, ""
        self._kl_fund_src = ""
        self._kl_fund_rt, self._kl_fund_rt_err = None, ""
        self._kl_quote = None
        # v201：行情五档后台回包状态；pending=待回包，retried=兜底重试已来过一次
        self._kl_quote_pending = True
        self._kl_quote_retried = False
        self._kl_lock = None
        self._kl_anchor_idx = None
        self._kl_anchor_px = None
        self._kl_snap = False
        # v142：切票先读当日盘中快照兜底，避免首屏当天柱先空一下再被接口填回
        try:
            import fund_rt_em_v2 as fr2
            _snap = fr2.load_latest_snapshot(c6)
            if _snap and str(_snap.get("date")) == datetime.datetime.now().strftime("%Y-%m-%d"):
                self._kl_fund_rt = _snap
        except Exception:
            pass
        name = self._name_of(c6)
        # 先用本地资金库（秒开），再后台补增量
        try:
            import fund_flow_store_v3 as fs
            self._kl_fund = fs.load(c6)
            if self._kl_fund is not None:
                self._kl_fund_src = self._kl_src_name(self._kl_fund)
        except Exception:
            pass
        self.kl_name_lbl.configure(text=f"{name} {sym}".strip())
        self._kl_set_tip(f"本地 {len(d)} 根，截至 {d['date'].iloc[-1]}｜资金加载中…")
        self.kl_draw()
        self._kl_paint_signals([])
        threading.Thread(target=self._kl_aux_worker, args=(c6, gen), daemon=True).start()
        # 后台增量补这只票到最新；盘中起 5 分钟定时存盘
        self._start_kline_worker(c6, "incr", gen)
        self._start_save_timer()
        # v96：打开个股自动判断实时/历史，不再依赖手动勾选
        self._kl_rt_tick()
        # v97：当前停在分时周期时，一并后台取分钟数据
        if getattr(self, "_kl_period", "day") == "minute":
            self._start_minute_worker()

    @staticmethod
    def _kl_src_name(df):
        try:
            src = str(df["src"].iloc[-1] or "").lower()
        except Exception:
            src = ""
        return {"sina": "新浪", "em": "东财"}.get(src, "本地库")

    # ---- 单票 K 线自动补下载 / 增量（v86）----
    def _start_kline_worker(self, c6, mode, gen):
        if self._kl_kline_busy and self._kl_kline_c6 == c6:
            return
        self._kl_kline_busy = True
        self._kl_kline_c6 = c6
        threading.Thread(target=self._kl_kline_worker, args=(c6, mode, gen),
                         daemon=True).start()

    def _kl_kline_worker(self, c6, mode, gen):
        prog = os.path.dirname(os.path.abspath(__file__))
        cmd = [sys.executable, os.path.join(BASE_DIR, "tools", "kline_single_v1.py"),
               "--code", c6, "--mode", mode, "--years", "5", "--days", "60"]
        res = {"ok": False, "sym": "", "mode": mode, "rows": 0,
               "end": "", "src": "", "err": ""}
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            p = subprocess.run(cmd, cwd=prog, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env=env,
                               creationflags=flags, timeout=180)
            tail = ""
            for raw in p.stdout.decode("utf-8", "replace").splitlines():
                if raw.strip():
                    tail = raw.strip()
            try:
                obj = json.loads(tail)
                for k in res:
                    if k in obj:
                        res[k] = obj[k]
            except Exception:
                res["err"] = f"退出码 {p.returncode}：{tail[-120:]}"
        except Exception as e:
            res["err"] = f"{type(e).__name__}: {e}"
        self.queue.put(("kl_kline", (gen, c6, res)))

    def _kl_apply_kline(self, gen, c6, res):
        if gen != getattr(self, "_kl_gen", 0):
            return
        if c6 == self._kl_kline_c6:
            self._kl_kline_busy = False
        if c6 != getattr(self, "_kl_c6", ""):
            return
        if not res.get("ok"):
            self.log_line(f"K线补 {c6} 失败：{str(res.get('err', ''))[:60]}")
            return
        mode = res.get("mode", "")
        rows, end, src = res.get("rows", 0), res.get("end", ""), res.get("src", "")
        # 缺票全量补完：重载本地数据画图；增量补完只提示，不冲掉内存盘中实时态
        if self._kl_df is None:
            try:
                import kline_ind_v1 as ki
                df, sym, err = ki.load(c6)
                if df is not None:
                    self._kl_df, self._kl_code = ki.indicators(df), sym
                    self._kl_end = len(self._kl_df) - 1
                    self.kl_draw()
                    self._kl_paint_signals(self._kl_sig_items())
                    self._start_save_timer()
            except Exception as e:
                self.log_line(f"补票后重载失败：{type(e).__name__}: {e}")
        tag = "补下载" if mode == "full" else "增量"
        self.log_line(f"K线{tag}完成 {c6}：库内 {rows} 根，截至 {end}（{src}）")
        self._kl_update_info()

    # ---- 盘中定时存盘：每 5 分钟把当天 bar 写回本地 csv（无手动按钮）----
    def _cancel_save_timer(self):
        if self._kl_save_job:
            try:
                self.root.after_cancel(self._kl_save_job)
            except Exception:
                pass
            self._kl_save_job = None

    def _start_save_timer(self):
        self._cancel_save_timer()
        self._kl_save_job = self.root.after(self._kl_save_min, self._kl_save_tick)

    def _kl_save_tick(self):
        self._kl_save_job = None
        # v140：不再以"连续竞价时段"为存盘闸门——午休也把上午拼出的当天 bar 落盘，
        # 切票/重载/重开程序后当天快照不丢；是否写当天行由 _kl_save_today 的日期守卫把关
        if self._kl_df is not None and len(self._kl_df):
            self._kl_save_today()
        self._start_save_timer()

    def _kl_save_today(self):
        try:
            import kline_ind_v1 as ki
            sym = self._kl_code
            if not sym:
                return
            path = os.path.join(ki.KLINE_DIR, sym + ".csv")
            d = self._kl_df
            last = d.iloc[-1]
            today = str(last["date"])
            # v140 守卫：只回写"当天"那根盘中临时行；历史票（末行非今天）不写，避免覆盖旧日线
            today_str = datetime.datetime.now().strftime("%Y-%m-%d")
            if today != today_str:
                return
            cols = ["code", "date", "open", "high", "low", "close",
                    "volume", "amount", "turnover", "pct_chg", "src"]
            row = {c: sym if c == "code" else last.get(c, "") for c in cols}
            # v106 兜底：落盘涨幅对齐内存 pct；盘中临时行换手率留空，不沿用昨收日旧值
            pcg = row["pct_chg"]
            if "pct" in last.index and (pcg == "" or pd.isna(pcg)):
                row["pct_chg"] = last["pct"]
            row["turnover"] = float("nan")
            if os.path.exists(path):
                old = pd.read_csv(path, dtype={"code": str})
                old = old[old["date"].astype(str) != today]
                comb = pd.concat([old, pd.DataFrame([row])], ignore_index=True)
            else:
                comb = pd.DataFrame([row])
            comb = comb.drop_duplicates(subset=["date"], keep="last")
            comb = comb.sort_values("date").reset_index(drop=True)[cols]
            comb.to_csv(path, index=False, encoding="utf-8-sig")
        except Exception as e:
            self.log_line(f"K线存盘失败：{type(e).__name__}: {e}")

    # ---- v97：1 分钟分时（后台取数，支持翻最近可得交易日）----
    def _start_minute_worker(self):
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            return
        if self._kl_min_busy:
            return
        self._kl_min_busy = True
        gen = getattr(self, "_kl_gen", 0)
        threading.Thread(target=self._kl_minute_worker, args=(c6, gen),
                         daemon=True).start()

    def _kl_minute_worker(self, c6, gen):
        rows, err = [], ""
        try:
            import timeshare_minute_v1 as tm
            rows, err = tm.fetch_minute(c6)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        self.queue.put(("kl_minute", (gen, c6, rows, err)))

    def _kl_apply_minute(self, gen, c6, rows, err):
        self._kl_min_busy = False
        if gen != getattr(self, "_kl_gen", 0):
            return
        if c6 != getattr(self, "_kl_c6", ""):
            return
        self._kl_min_rows, self._kl_min_err = rows, err
        try:
            import timeshare_minute_v1 as tm
            self._kl_min_days = tm.trade_days(rows)
        except Exception:
            self._kl_min_days = []
        if self._kl_min_day not in self._kl_min_days:
            self._kl_min_day = self._kl_min_days[-1] if self._kl_min_days else ""
        try:
            self.kl_min_day_box["values"] = self._kl_min_days
            self.kl_min_day_var.set(self._kl_min_day)
            if not self._kl_min_days:
                self.kl_min_hint.configure(text=f"无分钟数据：{err[:40]}" if err else "无分钟数据")
            elif len(self._kl_min_days) <= 1:
                self.kl_min_hint.configure(text="仅当日分时，历史分钟约保留 9 个交易日")
            else:
                self.kl_min_hint.configure(
                    text=f"共 {len(self._kl_min_days)} 个可得交易日（分钟源历史有限）")
        except Exception:
            pass
        self.kl_draw()

    def _kl_min_day_change(self):
        v = self.kl_min_day_var.get().strip()
        if v in self._kl_min_days:
            self._kl_min_day = v
            self.kl_draw()

    def _kl_min_step(self, delta):
        days = self._kl_min_days
        if not days:
            return
        try:
            i = days.index(self._kl_min_day)
        except ValueError:
            i = len(days) - 1
        i = max(0, min(len(days) - 1, i + delta))
        self._kl_min_day = days[i]
        self.kl_min_day_var.set(self._kl_min_day)
        self.kl_draw()

    # ---- v98：固定自选清单（追加去重，不覆盖原有行；选股页/日K页/自选页共用同一份）----
    WATCH_COLS = ["代码", "名称", "现价", "行业", "加入时间"]

    def _watchlist_path(self):
        return os.path.join(WATCH_DIR, "自选股.csv")

    def _watchlist_read(self):
        """读固定自选清单 → list[dict]（代码归一 6 位）；文件缺失/损坏返回 []。"""
        path = self._watchlist_path()
        if not os.path.exists(path):
            return []
        try:
            old = pd.read_csv(path, dtype={"代码": str})
        except Exception:
            return []
        out = []
        for _, r in old.iterrows():
            row = {c: ("" if pd.isna(r.get(c)) else str(r.get(c))) for c in self.WATCH_COLS}
            row["代码"] = self._plain_code(row.get("代码", ""))
            if row["代码"]:
                out.append(row)
        return out

    def _watchlist_add(self, items):
        """批量追加进清单，按 6 位代码去重、不覆盖原有行。
        items: [{code,name,price,industry}]；返回 (added, dup) 代码列表。"""
        existing = self._watchlist_read()
        codes = {r["代码"] for r in existing}
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        added, dup = [], []
        for it in items:
            c6 = self._plain_code(it.get("code", ""))
            if not c6:
                continue
            if c6 in codes:
                dup.append(c6)
                continue
            codes.add(c6)
            existing.append({
                "代码": c6,
                "名称": str(it.get("name", "") or "").strip(),
                "现价": str(it.get("price", "") or "").strip(),
                "行业": str(it.get("industry", "") or "").strip(),
                "加入时间": now,
            })
            added.append(c6)
        os.makedirs(WATCH_DIR, exist_ok=True)
        pd.DataFrame(existing, columns=self.WATCH_COLS).to_csv(
            self._watchlist_path(), index=False, encoding="utf-8-sig")
        return added, dup

    def _watchlist_remove(self, code):
        """从清单删除一只；返回删除前是否存在该票。"""
        c6 = self._plain_code(code)
        before = self._watchlist_read()
        existed = any(r["代码"] == c6 for r in before)
        existing = [r for r in before if r["代码"] != c6]
        pd.DataFrame(existing, columns=self.WATCH_COLS).to_csv(
            self._watchlist_path(), index=False, encoding="utf-8-sig")
        return existed

    def _kl_basic_industry(self, c6):
        try:
            p = os.path.join(OUT_DIR, "stock_basic.csv")
            if not os.path.exists(p):
                return ""
            df = pd.read_csv(p, dtype={"code": str})
            for _, r in df.iterrows():
                if str(r.get("code", ""))[-6:] == c6:
                    return str(r.get("industry", "") or "").strip()
        except Exception:
            pass
        return ""

    def _kl_goto_risk(self):
        """v133：把当前日K个股送入风险排查页（只载入名单，不自动跑）。"""
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            messagebox.showinfo("提示", "先在日K页画出一只股票")
            return
        name = self._name_of(c6) or getattr(self, "_kl_code", "") or ""
        self.goto_risk(c6, name)

    def _kl_add_watchlist(self):
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            messagebox.showinfo("提示", "先在日K页画出一只股票")
            return
        name = self._name_of(c6) or self._kl_code or ""
        price = ""
        q = getattr(self, "_kl_quote", None) or {}
        try:
            if q.get("price"):
                price = f"{float(q['price']):.2f}"
            elif self._kl_df is not None and len(self._kl_df):
                price = f"{float(self._kl_df.iloc[-1]['close']):.2f}"
        except Exception:
            price = ""
        industry = self._kl_basic_industry(c6)
        added, dup = self._watchlist_add(
            [{"code": c6, "name": name, "price": price, "industry": industry}])
        if added:
            self.log_line(f"已加入自选：{c6} {name}（清单共 {len(self._watchlist_read())} 只）")
            messagebox.showinfo("加入自选", f"{c6} {name} 已追加到自选清单。\n{self._watchlist_path()}")
        else:
            self.log_line(f"自选：{c6} {name} 已存在，跳过")
            messagebox.showinfo("已在自选", f"{c6} {name} 已在自选清单中，未重复添加。")
        self._refresh_watch_tab()

    def _kl_in_watch(self, c6):
        try:
            return any(r.get("代码", "") == c6 for r in self._watchlist_read())
        except Exception:
            return False

    def _kl_refresh_topbar(self):
        """刷新右栏顶部代码/名称与自选按钮状态。"""
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            try:
                self._kl_top_name.configure(text="")
                self._kl_watch_btn.configure(text="加自选", state="disabled")
            except Exception:
                pass
            return
        name = self._name_of(c6) or ""
        # v221：标题代码/名称后附最新交易日日期
        date_str = ""
        try:
            raw = self._kl_df
            if raw is not None and len(raw):
                date_str = str(raw["date"].iloc[-1])[:10]
        except Exception:
            date_str = ""
        title = f"{c6}  {name}" + (f"  {date_str}" if date_str else "")
        try:
            self._kl_top_name.configure(text=title)
            if self._kl_in_watch(c6):
                self._kl_watch_btn.configure(text="删自选", state="normal", fg="#ff8b92")
            else:
                self._kl_watch_btn.configure(text="加自选", state="normal", fg=self.KL_DIM)
        except Exception:
            pass

    def _kl_toggle_watch(self):
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            return
        if self._kl_in_watch(c6):
            self._watchlist_remove(c6)
            self.log_line(f"已移出自选：{c6}")
        else:
            name = self._name_of(c6) or self._kl_code or ""
            price = ""
            q = getattr(self, "_kl_quote", None) or {}
            try:
                if q.get("price"):
                    price = f"{float(q['price']):.2f}"
                elif self._kl_df is not None and len(self._kl_df):
                    price = f"{float(self._kl_df.iloc[-1]['close']):.2f}"
            except Exception:
                price = ""
            self._watchlist_add([{"code": c6, "name": name, "price": price,
                                  "industry": self._kl_basic_industry(c6)}])
            self.log_line(f"已加入自选：{c6} {name}")
        self._refresh_watch_tab()
        self._kl_refresh_topbar()
        self._kl_paint_signals(self._kl_sig_items())

    def _kl_toggle_unit(self):
        self._kl_quote_unit = "金额" if self._kl_quote_unit == "手" else "手"
        try:
            self._kl_unit_btn.configure(text=f"单位:{self._kl_quote_unit}")
        except Exception:
            pass
        self._kl_paint_signals(self._kl_sig_items())

    def _kl_quote_worker(self, c6, gen):
        """v201：轻量行情补取——只拉实时报价（含五档快照），资金/指标沿用内存现值。"""
        quote = None
        try:
            import realtime_quote_v3 as rq
            quote, _ = rq.get(c6)
        except Exception:
            quote = None
        self.queue.put(("kl_aux", (gen, c6, None, None, "", quote)))

    def _kl_aux_worker(self, c6, gen):
        fund, ferr, idx, quote = None, "", None, None
        try:
            import fund_flow_store_v3 as fs
            fund, ferr = fs.ensure(c6)
        except Exception as e:
            ferr = f"{type(e).__name__}: {e}"
        try:
            import kline_ind_v1 as ki
            idx = ki.index_state()
        except Exception:
            idx = None
        try:
            import realtime_quote_v3 as rq
            quote, _ = rq.get(c6)
        except Exception:
            quote = None
        self.queue.put(("kl_aux", (gen, c6, fund, idx, ferr, quote)))

    def _kl_apply_aux(self, gen, c6, fund, idx, ferr, quote=None):
        if c6 != getattr(self, "_kl_c6", "") or self._kl_df is None:
            return
        # v201：同一只票的迟到回包不再被翻页代次误丢；异票已由上面 c6 判定拦掉
        if fund is not None:
            self._kl_fund, self._kl_fund_src = fund, self._kl_src_name(fund)
        if idx is not None:
            self._kl_idx = idx
        self._kl_fund_err = ferr or ""
        if quote:
            self._kl_quote = quote
            self._kl_quote_pending = False
            self._kl_quote_retried = False
        elif not getattr(self, "_kl_quote_retried", False):
            # v201：行情一趟没取到，延时兜底补一次；只重试一次，避免快速翻页死循环
            self._kl_quote_retried = True
            gen2 = self._kl_gen
            self.root.after(1500, lambda: threading.Thread(
                target=self._kl_quote_worker, args=(c6, gen2), daemon=True).start())
        else:
            self._kl_quote_pending = False
        self._kl_update_info()
        self.kl_draw()
        self._kl_paint_signals(self._kl_sig_items())

    def _kl_update_info(self):
        d = self._kl_df
        if d is None or not len(d):
            return
        if self._kl_fund is not None:
            note = f"资金 {len(self._kl_fund)} 条（{self._kl_fund_src or '本地库'}口径）"
        else:
            note = "主力资金未取到" + (f"（{self._kl_fund_err[:40]}）" if self._kl_fund_err else "")
        rt = getattr(self, "_kl_rt_note", "")
        txt = f"{len(d)} 根，截至 {d['date'].iloc[-1]}｜{note}"
        if rt:
            txt += f"｜{rt}"
        try:
            self._kl_set_tip(txt)
        except Exception:
            pass

    # ── v202：副图指标元数据 / 默认配置 / 现算 ──────────────────────────────
    def _kl_sub_meta(self):
        """副图指标定义。返回 key → (中文名, 说明, 参数schema, 线schema)。
        参数schema: {param_key: (显示名, 默认值, 最小值, 最大值)}
        线schema:   {line_key: 线名称}"""
        return {
            "volume": ("成交量",
                "若收盘价高过开盘价，成交量画红色空心实体；否则青色实心。MAVOL1/2/3 为成交量的 5/10/20 日均量线。",
                {"ma1": ("移动平均周期", 5, 1, 250),
                 "ma2": ("移动平均周期", 10, 1, 250),
                 "ma3": ("移动平均周期", 20, 1, 250)},
                {"ma1": "MAVOL1", "ma2": "MAVOL2", "ma3": "MAVOL3"}),
            "macd": ("MACD",
                "MACD 指数平滑异同移动平均线。DIFF 向上突破 DEA 为买入参考；向下跌破为卖出参考；DEA 与价格背离可能出现反转信号。",
                {"fast": ("短周期", 12, 2, 120),
                 "slow": ("长周期", 26, 2, 260),
                 "sig": ("移动平均周期", 9, 2, 120)},
                {"dif": "DIFF", "dea": "DEA"}),
            "kdj": ("KDJ",
                "KDJ(9,3,3) 随机指标。K 上穿 D 为短期多头；高位 K、D 双双回落或 J 过高提示过热；震荡市易反复，需配合趋势。",
                {"n": ("计算周期", 9, 2, 90),
                 "m1": ("K 平滑", 3, 1, 30),
                 "m2": ("D 平滑", 3, 1, 30)},
                {"k": "K", "d": "D", "j": "J"}),
            "fund": ("主力资金",
                "主力资金净额（亿口径）：蓝=净流入，橙=净流出；末根盘中为东财当日累计。",
                {}, {}),
        }

    def _kl_default_subcfg(self):
        meta = self._kl_sub_meta()
        line_def = {
            "macd":   {"dif": ("#ffffff", 1), "dea": ("#ffd75e", 1)},
            "kdj":    {"k": ("#ffd75e", 1), "d": ("#ffffff", 1), "j": ("#c77dff", 1)},
            "volume": {"ma1": ("#ffd75e", 1), "ma2": ("#ffffff", 1), "ma3": ("#58a6ff", 1)},
        }
        cfg = {}
        for key, (_name, _desc, pschema, lschema) in meta.items():
            params = {pk: dflt for pk, (_lab, dflt, _lo, _hi) in pschema.items()}
            lines = {}
            for lk in lschema:
                col, w = line_def.get(key, {}).get(lk, ("#e8eef7", 1))
                lines[lk] = {"show": True, "color": col, "width": w}
            cfg[key] = {"params": params, "lines": lines}
        return cfg

    def _kl_compute_sub(self, seg):
        """在当前可见 seg 上现算副图指标序列（MACD/KDJ/量均线）；资金走既有库。"""
        d = seg.copy()
        close = pd.to_numeric(d["close"], errors="coerce")
        high = pd.to_numeric(d["high"], errors="coerce")
        low = pd.to_numeric(d["low"], errors="coerce")
        vol = pd.to_numeric(d["volume"], errors="coerce")
        # MACD(fast, slow, sig)
        m = self._kl_subcfg["macd"]["params"]
        ef = close.ewm(span=int(m["fast"]), adjust=False).mean()
        es = close.ewm(span=int(m["slow"]), adjust=False).mean()
        dif = ef - es
        dea = dif.ewm(span=int(m["sig"]), adjust=False).mean()
        d["dif"] = dif
        d["dea"] = dea
        d["macd_hist"] = (dif - dea) * 2
        # KDJ(n, m1, m2)
        kp = self._kl_subcfg["kdj"]["params"]
        n = max(2, int(kp["n"]))
        low_n = low.rolling(n).min()
        high_n = high.rolling(n).max()
        rng = (high_n - low_n).replace(0, pd.NA)
        rsv = (close - low_n) / rng * 100
        com1 = max(1, int(kp["m1"]) - 1)
        com2 = max(1, int(kp["m2"]) - 1)
        kk = rsv.ewm(com=com1, adjust=False).mean()
        dd = kk.ewm(com=com2, adjust=False).mean()
        d["k"] = kk
        d["d"] = dd
        d["j"] = 3 * kk - 2 * dd
        # 成交量均线
        vp = self._kl_subcfg["volume"]["params"]
        d["vol_ma1"] = vol.rolling(int(vp["ma1"])).mean()
        d["vol_ma2"] = vol.rolling(int(vp["ma2"])).mean()
        d["vol_ma3"] = vol.rolling(int(vp["ma3"])).mean()
        return d

    def _kl_fund_series(self, seg, per):
        """主力资金按当前可见 seg 对齐成序列（与既有绘制同口径），供柱体与标题共用。"""
        fund = self._kl_fund
        frt = getattr(self, "_kl_fund_rt", None)
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        frt_main = None
        if frt and str(frt.get("date")) == today_str:
            try:
                frt_main = float(frt.get("main_net"))
            except Exception:
                frt_main = None
        fvals = None
        if fund is not None and len(fund):
            if per != "day" and "pkey" in seg.columns:
                f2 = fund.copy()
                f2["_k"] = self._kl_pkey(f2["date"], per).values
                fmap = f2.groupby("_k")["main_net"].sum().to_dict()
                fvals = [fmap.get(str(k)) for k in seg["pkey"].tolist()]
            else:
                fmap = dict(zip(fund["date"].tolist(), fund["main_net"].tolist()))
                fvals = [fmap.get(x) for x in seg["date"].tolist()]
        rt_idx = None
        if per == "day" and frt_main is not None and len(seg):
            last_date = str(seg["date"].iloc[-1])
            if last_date == today_str:
                if fvals is None:
                    fvals = [None] * len(seg)
                if fvals[-1] is None:
                    fvals[-1] = frt_main
                    rt_idx = len(fvals) - 1
        return fvals, rt_idx

    def _kl_toggle_sub(self, key):
        """副图位 toggle：点亮加入（先选排第一栏），再点熄灭移除；最多两栏。"""
        if key in self._kl_subactive:
            self._kl_subactive = [k for k in self._kl_subactive if k != key]
        else:
            self._kl_subactive.append(key)
            if len(self._kl_subactive) > 2:
                del self._kl_subactive[1]   # 保留首位，新选替换第二栏
        self._kl_refresh_subbar()
        self.kl_draw()

    def _kl_refresh_subbar(self):
        active = getattr(self, "_kl_subactive", [])
        for key, btn in self._kl_sub_btns.items():
            if key in active:
                btn.configure(bg="#2b3648", fg="#cfd8e3", activebackground="#35415a")
            else:
                btn.configure(bg=self.KL_PANEL, fg=self.KL_DIM, activebackground=self.KL_PANEL)

    def _kl_fund_stat(self):
        f = self._kl_fund
        frt = getattr(self, "_kl_fund_rt", None)
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        st = {"today": None, "pct": None, "s5": None, "s20": None,
              "date": "", "today_src": "none"}
        try:
            if f is not None and len(f):
                st["s5"] = float(f["main_net"].tail(5).sum())
                st["s20"] = float(f["main_net"].tail(20).sum())
                last_date = str(f["date"].iloc[-1])
                st["date"] = last_date
                # 库末行就是今天（收盘已入库）：用正式日级行，不被盘中临时值覆盖
                if last_date == today_str:
                    st["today"] = float(f["main_net"].iloc[-1])
                    st["pct"] = float(f["main_pct"].iloc[-1]) if "main_pct" in f else None
                    st["today_src"] = "库"
            # 库末行不是今天：优先用盘中东财当日累计；取不到则今日留空，
            # 不再把上一交易日的库值冒充“今日”
            if st["today"] is None and frt and str(frt.get("date")) == today_str:
                st["today"] = float(frt.get("main_net"))
                st["pct"] = None
                st["today_src"] = "东财盘中"
                st["date"] = str(frt.get("date"))
            if f is None and not frt:
                return None
        except Exception:
            return None
        return st

    # ── 右栏标签面板切换（详细 / 财务）──
    def _kl_switch_panel(self, key):
        self._kl_panel_tab = key
        for k, btn in self._kl_tab_btn.items():
            if k == key:
                btn.configure(bg="#2b3a67", fg="#ffffff")
            else:
                btn.configure(bg=self.KL_PANEL, fg=self.KL_DIM)
        self._kl_refresh_panel()

    def _kl_panel_widgets(self):
        return {"detail": (self.kl_sig, self.kl_sig_sb),
                "fin": (self.kl_fin, self.kl_fin_sb)}

    def _kl_refresh_panel(self):
        try:
            widgets = self._kl_panel_widgets()
            for _k, (w, sb) in widgets.items():
                try:
                    w.pack_forget()
                    if sb is not None:
                        sb.pack_forget()
                except Exception:
                    pass
            cur = widgets.get(self._kl_panel_tab)
            if cur is None:
                return
            w, sb = cur
            if sb is not None:
                sb.pack(side="right", fill="y")
            w.pack(side="left", fill="both", expand=True)
            if self._kl_panel_tab == "fin":
                self._kl_draw_fin()
            # detail（kl_sig）由 _kl_paint_signals 填充，此处不重绘
        except Exception as e:
            self.log_line(f"图区刷新失败：{type(e).__name__}: {e}")

    # ── v155：财务标签面板 ──
    def _load_fin_map(self):
        """懒加载 out/finance/latest.csv，code6→行 dict。"""
        if getattr(self, "_fin_map", None) is not None:
            return self._fin_map
        self._fin_map = {}
        try:
            p = os.path.join(OUT_DIR, "finance", "latest.csv")
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8-sig", newline="") as fp:
                    for row in csv.DictReader(fp):
                        c6 = str(row.get("code") or "").strip().zfill(6)[-6:]
                        if c6:
                            self._fin_map[c6] = row
        except Exception:
            pass
        return self._fin_map

    def _load_basic_map(self):
        """懒加载 out/stock_basic.csv，code6→行 dict（流通股本等）。"""
        if getattr(self, "_basic_map", None) is not None:
            return self._basic_map
        self._basic_map = {}
        try:
            p = os.path.join(OUT_DIR, "stock_basic.csv")
            if os.path.exists(p):
                df = pd.read_csv(p, dtype={"code": str})
                for _, row in df.iterrows():
                    c6 = self._plain_code(row.get("code"))
                    if c6:
                        self._basic_map[c6] = row.to_dict()
        except Exception:
            pass
        return self._basic_map

    def _f10_facts(self, code6):
        """逐只懒加载东财财务摘要(f10)，内存缓存；失败/限流返回空 dict，字段降级 —。"""
        if not hasattr(self, "_f10_cache"):
            self._f10_cache = {}
        if code6 in self._f10_cache:
            return self._f10_cache[code6]
        facts = {}
        try:
            import akshare as ak
            df = ak.stock_financial_abstract(symbol=code6)
            if df is not None and len(df):
                cols = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c))]
                cols.sort(reverse=True)
                if cols:
                    latest = cols[0]

                    def _metric(name):
                        m = df[df["指标"].astype(str) == name]
                        if len(m) == 0:
                            return None
                        v = m.iloc[0].get(latest)
                        try:
                            x = float(v)
                            return None if x != x else x
                        except Exception:
                            return None

                    facts = {
                        "retained_ps": _metric("每股未分配利润"),
                        "reserve_ps": _metric("每股资本公积金"),
                        "net_profit_deducted": _metric("扣非净利润"),
                        "equity": _metric("股东权益合计(净资产)"),
                        "ocf_total": _metric("经营现金流量净额"),
                        "op_margin": _metric("营业利润率"),
                        "debt_ratio": _metric("资产负债率"),
                    }
        except Exception:
            facts = {}
        self._f10_cache[code6] = facts
        return facts

    def _gdhs_facts(self, code6):
        """v157：东财股东户数明细（datacenter 端点，不走限流 push2），内存缓存。
        返回 {holders 户, avg_shares 股, total_share 股, total_mv 元, date}；失败空 dict。"""
        if not hasattr(self, "_gdhs_cache"):
            self._gdhs_cache = {}
        if code6 in self._gdhs_cache:
            return self._gdhs_cache[code6]
        out = {}
        try:
            import akshare as ak
            g = ak.stock_zh_a_gdhs_detail_em(symbol=code6)
            if g is not None and len(g):
                row = g.iloc[-1]  # 表按时间升序，末行最新披露期

                def _g(name):
                    try:
                        v = row.get(name)
                        x = float(v)
                        return None if x != x else x
                    except Exception:
                        return None

                out = {
                    "holders": _g("股东户数-本次"),
                    "avg_shares": _g("户均持股数量"),
                    "total_share": _g("总股本"),
                    "total_mv": _g("总市值"),
                    "date": str(row.get("股东户数统计截止日") or ""),
                }
        except Exception:
            out = {}
        self._gdhs_cache[code6] = out
        return out

    @staticmethod
    def _fin_cell_num(row, key):
        v = (row or {}).get(key)
        try:
            x = float(v)
            return None if x != x else x
        except Exception:
            return None

    @staticmethod
    def _disp_w(s):
        """显示宽度：中文/全角记 2，其余记 1（等宽字体右对齐用）。"""
        w = 0
        for ch in str(s):
            w += 2 if ord(ch) > 0x2E7F else 1
        return w

    def _kl_draw_fin(self):
        w = self.kl_fin
        w.configure(state="normal")
        w.delete("1.0", "end")
        c6 = getattr(self, "_kl_c6", "")
        name = self._name_of(c6)
        fin = self._load_fin_map().get(c6, {})
        spot = self._load_spot_map().get(c6, {})
        basic = self._load_basic_map().get(c6, {})

        f10 = self._f10_facts(c6)
        gdhs = self._gdhs_facts(c6)
        # 喂给综合评分的字段副本：合并 F10 现抓项、映射每股现金流键，口径与风险排查页一致
        fscore = dict(fin or {})
        if fscore.get("ocf_ps") is None and fscore.get("ocf_per_share") is not None:
            fscore["ocf_ps"] = fscore["ocf_per_share"]
        if f10.get("net_profit_deducted") is not None:
            fscore["net_profit_deducted"] = f10["net_profit_deducted"]
        if f10.get("debt_ratio") is not None:
            fscore["debt_ratio"] = f10["debt_ratio"]
        if f10.get("ocf_total") is not None:
            fscore["ocf"] = f10["ocf_total"]
        if f10.get("equity") is not None:
            fscore["equity"] = f10["equity"]
        assess = self._fin_assess(fscore, c6)
        pe = self._fin_cell_num(spot, "pe_ttm")
        pb = self._fin_cell_num(spot, "pb")
        tmv = self._fin_cell_num(spot, "total_mv")
        cmv = self._fin_cell_num(spot, "circ_mv")
        float_sh = self._fin_cell_num(basic, "float_share")
        netp = self._fin_cell_num(fin, "net_profit")
        eps = self._fin_cell_num(fin, "eps")
        bps = self._fin_cell_num(fin, "bps")
        rev = self._fin_cell_num(fin, "revenue")
        rev_y = self._fin_cell_num(fin, "revenue_yoy")
        prof_y = self._fin_cell_num(fin, "profit_yoy")

        # 现价 / 昨收 / 涨跌（实时回包优先，回退末根收盘与倒数第二根）
        _q = getattr(self, "_kl_quote", None) or {}
        price = prev = None
        try:
            if _q.get("price"):
                price = float(_q["price"])
            elif self._kl_df is not None and len(self._kl_df):
                price = float(self._kl_df.iloc[-1]["close"])
            if self._kl_df is not None and len(self._kl_df) >= 2:
                prev = float(self._kl_df.iloc[-2]["close"])
        except Exception:
            price = prev = None
        chg = (price - prev) if (price and prev) else None
        chg_pct = (chg / prev * 100) if (chg is not None and prev) else None

        reserve_ps = f10.get("reserve_ps")
        retained_ps = f10.get("retained_ps")
        ocf_total = f10.get("ocf_total")
        op_margin = f10.get("op_margin")
        equity = f10.get("equity")
        debt_ratio = f10.get("debt_ratio")

        # 股本：股东户数端点总股本优先；回退 归母净利/EPS 估算
        sh_gdhs = gdhs.get("total_share")
        sh_calc = (netp / eps) if (netp is not None and eps) else None
        total_share = sh_gdhs if sh_gdhs else sh_calc
        sh_est = sh_gdhs is None and sh_calc is not None
        # 市值：快照 → 股本×现价（当前时点）→ 股东户数披露期市值（历史兜底）
        tmv_gdhs = gdhs.get("total_mv")
        tmv_calc = (total_share * price) if (total_share and price) else None
        tmv_final = tmv if tmv is not None else (tmv_calc if tmv_calc is not None else tmv_gdhs)
        tmv_est = tmv is None and tmv_final is not None
        cmv_calc = (float_sh * price) if (float_sh and price) else None
        cmv_final = cmv if cmv is not None else cmv_calc
        cmv_est = cmv is None and cmv_calc is not None
        # 市盈率(动)：快照 PE_TTM；回退 现价/EPS 估算；静 PE 需上年 EPS，本地无源
        pe_final = pe if pe is not None else (price / eps if (price and eps) else None)
        pe_est = pe is None and pe_final is not None
        pb_calc = (price / bps) if (price and bps) else None
        pb_final = pb if pb is not None else pb_calc
        # 总资产/负债：净资产反推（权益/(1-负债率)），近似口径
        if equity is not None and debt_ratio is not None and debt_ratio < 100:
            ta = equity / (1 - debt_ratio / 100)
            tl = ta - equity
        else:
            ta = tl = None
        op_profit = (rev * op_margin / 100) if (rev is not None and op_margin is not None) else None

        holders = gdhs.get("holders")
        avg_shares = gdhs.get("avg_shares")
        if avg_shares is None and holders and float_sh:
            avg_shares = float_sh / holders

        def _yi(v):
            return f"{v / 1e8:.2f}亿" if v is not None else "—"

        def _sh(v):
            return f"{v / 1e8:.2f}亿股" if v is not None else "—"

        # 标签页所需着色 tag（kl_fin 未注册的在此补配）
        for _tn, _fg in (("fin_blue", "#35e0d8"), ("fin_green", "#4ade80"),
                         ("fin_yellow", "#ffd75e"), ("fin_val", "#e8eef7"),
                         ("fin_red", "#ff4d4f"), ("fin_down", "#00d084")):
            try:
                w.tag_configure(_tn, foreground=_fg, font=("Consolas", 11))
            except Exception:
                pass
        w.tag_configure("fin_group", foreground=self.KL_DIM,
                        font=("Microsoft YaHei", 10, "bold"), spacing1=4, spacing3=2)
        w.tag_configure("fin_rule", foreground="#7a2a2e", font=("Consolas", 9),
                        spacing1=1, spacing3=1)

        # ---- 顶部行情头 ----
        w.insert("end", f"{name or ''} {c6}\n", "h1")
        if price is not None:
            _up = (chg is None or chg >= 0)
            _ctag = "fin_red" if _up else "fin_down"
            w.insert("end", f"{price:.2f}", "num")
            if chg is not None:
                w.insert("end", f"  {chg:+.2f}", _ctag)
            if chg_pct is not None:
                w.insert("end", f"  {chg_pct:+.2f}%", _ctag)
        w.insert("end", "\n")

        LABEL_W, VAL_W = 14, 15

        def _row(label, val, tag="fin_val", est=False):
            lab = str(label)
            pad_l = " " * max(0, LABEL_W - self._disp_w(lab))
            val_s = str(val) + ("*" if est and val != "—" else "")
            pad_v = " " * max(0, VAL_W - self._disp_w(val_s))
            w.insert("end", lab, "dim")
            w.insert("end", pad_l, "dim")
            w.insert("end", pad_v, tag)
            w.insert("end", val_s + "\n", tag)

        def _group(title):
            w.insert("end", title, "fin_group")
            w.insert("end", "\n")
            w.insert("end", "─" * 22, "fin_rule")
            w.insert("end", "\n")

        self._kl_draw_fin_assess(w, assess)

        _group("市值与股本")
        _row("总市值", _yi(tmv_final), "fin_blue", tmv_est)
        _row("流通市值", _yi(cmv_final), "fin_blue", cmv_est)
        _row("总股本", _sh(total_share), "fin_blue", sh_est)
        _row("流通A/B股", _sh(float_sh))
        _row("实际流通", "—")
        _row("股东总数", f"{holders / 1e4:.2f}万户" if holders else "—")
        _row("人均持股数", f"{avg_shares:,.0f}股" if avg_shares else "—")

        _group("盈利与估值")
        _row("净利润", _yi(netp), "fin_blue")
        _row("每股盈利", f"{eps:.2f}" if eps is not None else "—")
        _row("市盈率(静)", "—")
        _row("市盈率(动)", f"{pe_final:.2f}" if pe_final is not None else "—", "fin_val", pe_est)
        _row("市净率", f"{pb_final:.2f}" if pb_final is not None else "—")
        _row("每股净资产", f"{bps:.2f}" if bps is not None else "—")

        _group("每股与现金流")
        _row("每股公积金", f"{reserve_ps:.2f}" if reserve_ps is not None else "—", "fin_yellow")
        _row("每股未分配利润", f"{retained_ps:.2f}" if retained_ps is not None else "—", "fin_yellow")
        _row("现金流净额", _yi(ocf_total), "fin_blue")
        _row("主营业务利润", f"{op_profit / 1e8:.2f}亿" if op_profit is not None else "—",
             "fin_blue", True)

        _group("成长与资产")
        _row("主营增长率", f"{rev_y:+.2f}%" if rev_y is not None else "—", "fin_green")
        _row("净利润增长率", f"{prof_y:+.2f}%" if prof_y is not None else "—", "fin_green")
        _row("资产总计", _yi(ta), "fin_blue", ta is not None)
        _row("负债合计", _yi(tl), "fin_blue", tl is not None)

        w.insert("end", "\n注：* 为估算/反推口径（股本、市值、PE、主营利润、资产负债）；"
                         "总资产=净资产/(1-负债率)近似，主营利润=营收×营业利润率近似；"
                         "实际流通、表决权差异本地无源；标 — 为未覆盖。仅作参考，不构成投资建议",
                 "dim")
        w.configure(state="disabled")

    def _kl_draw_fin_assess(self, w, assess):
        """日K财务页：综合财务评级块（复用风险排查页 _fin_assess 同一口径）。"""
        grade_tag = {"good": "grade_good", "warn": "grade_warn",
                     "bad": "grade_bad", "none": "grade_none"}
        for _tn, _fg in (("grade_good", "#4ade80"), ("grade_warn", "#ffd75e"),
                         ("grade_bad", "#ff4d4f"), ("grade_none", "#8a93a0")):
            try:
                w.tag_configure(_tn, foreground=_fg,
                                font=("Microsoft YaHei", 11, "bold"))
            except Exception:
                pass
        w.insert("end", "综合财务评级", "fin_group")
        w.insert("end", "\n")
        w.insert("end", "─" * 22, "fin_rule")
        w.insert("end", "\n")
        grade = assess.get("grade")
        score = assess.get("score")
        n_scored = assess.get("n_scored", 0)
        if score is None:
            w.insert("end", f"  评级：{grade}（仅取得 {n_scored} 项，数据不足）\n", "grade_none")
        else:
            gtag = {"优": "grade_good", "良": "grade_warn", "差": "grade_bad"}.get(grade, "grade_none")
            w.insert("end", "  评级：", "dim")
            w.insert("end", f"{grade}", gtag)
            w.insert("end", f"  加权 {score:.1f} 分（计入 {n_scored} 项）\n", "fin_val")
        if assess.get("note"):
            w.insert("end", "  " + assess["note"] + "\n", "grade_bad")
        items_by = {}
        for it in assess.get("items", []):
            items_by.setdefault(it["group"], []).append(it)
        for g in ["盈利", "成长", "偿债", "现金流", "营运", "估值"]:
            its = [it for it in items_by.get(g, []) if it["score"] is not None]
            if not its:   # 无源 / 规模项不计分的组，不打空标题
                continue
            ga = assess.get("group_scores", {}).get(g)
            head = f"  【{g}】" + (f" 组均 {ga:.0f}" if ga is not None else "")
            w.insert("end", head + "\n", "dim")
            for it in its:
                glabel = FIN_GRADE_LABEL.get(it["grade"], "—")
                it_tag = grade_tag.get(it["grade"], "grade_none")
                w.insert("end", f"    {it['label']} {it['value']} ", "fin_val")
                w.insert("end", f"[{glabel}]", it_tag)
                w.insert("end", f" {it['band']}\n", "grade_none")

    def _kl_sig_items(self):
        try:
            import kline_ind_v1 as ki
            idx_ok = None if not self._kl_idx else self._kl_idx.get("above")
            items, stats = ki._signals(self._kl_df, idx_ok, self._kl_fund)
        except Exception as e:
            return [{"level": "gray", "text": f"信号计算失败：{type(e).__name__}: {e}",
                     "why": "", "value": ""}]
        # 经典 K 线形态（v56）：卖侧并入黄/红档，买侧只作参考
        try:
            pats = self._kl_patterns()
            if pats:
                d = self._kl_df
                last_k = len(d) - 1
                recent = [p for p in pats if p["k"] >= last_k - 60]
                sell = [p for p in recent if p["side"] == "sell"][-2:]
                buy = [p for p in recent if p["side"] == "buy"][-2:]
                for p in sell + buy:
                    age = last_k - p["k"]                  # 0 = 当日，1 = 前一根
                    pos_s = f"{p['pos']}，" if p["pos"] else ""
                    age_s = "当日" if age == 0 else f"{age} 根前"
                    if p["side"] == "sell":
                        strong = p["name"] in ("三只乌鸦", "黄昏之星", "放量破20日线")
                        if age <= 1:                        # 当日 / 前一根：才算“正在发生的信号”
                            lv = "red" if strong else "yellow"
                            tail = ""
                        else:                               # 更早的形态只作参考，不再判红/黄（v58 修）
                            lv = "gray"
                            tail = "（早前形态，仅参考）"
                        items.append({
                            "level": lv,
                            "text": f"形态·{p['name']}（{pos_s}{age_s}）{p['date'][5:]}{tail}",
                            "why": "K线形态", "value": p["brief"]})
                    else:
                        items.append({
                            "level": "gray",
                            "text": f"形态·{p['name']}（{pos_s}{age_s}）{p['date'][5:]}（仅参考）",
                            "why": "K线形态", "value": p["brief"]})
        except Exception as e:
            items.append({"level": "gray",
                          "text": f"形态识别失败：{type(e).__name__}: {e}",
                          "why": "", "value": ""})
        return items

    def _kl_patterns(self):
        """按当前日线算一次形态（周/月不识别），结果缓存"""
        d = self._kl_df
        if d is None or not len(d):
            return []
        key = (id(d), len(d))
        if getattr(self, "_kl_pat_key", None) == key:
            return self._kl_pat_cache
        try:
            import kline_pattern_v2 as kp
            pats = kp.detect(d, lookback=200)
        except Exception:
            pats = []
        self._kl_pat_key, self._kl_pat_cache = key, pats
        return pats

    def _kl_paint_signals(self, items):
        w = self.kl_sig
        w.configure(state="normal")
        w.delete("1.0", "end")
        d = self._kl_df
        if d is None:
            w.insert("end", "先画一张 K 线\n", "dim")
            w.configure(state="disabled")
            if self.kl_verdict is not None:
                try:
                    self.kl_verdict.configure(text="今日结论（日线） 等待数据", fg=self.KL_DIM)
                except Exception:
                    pass
            self._kl_refresh_panel()
            return
        c6 = getattr(self, "_kl_c6", "")
        name = self._name_of(c6)
        r = d.iloc[-1]
        lv_rank = {"red": 0, "star": 1, "yellow": 2, "green": 3, "gray": 4}
        items = sorted(items or [], key=lambda x: lv_rank.get(x.get("level"), 5))
        levels = [it.get("level") for it in items]
        if "red" in levels:
            verdict, vcolor = "别买", "#ff8b92"
        elif "yellow" in levels:
            verdict, vcolor = "观望", "#ffd75e"
        elif "star" in levels:
            verdict, vcolor = "强信号", "#c77dff"
        elif "green" in levels:
            verdict, vcolor = "可买", "#4ade80"
        else:
            verdict, vcolor = "无信号", self.KL_DIM
        if self.kl_verdict is not None:
            try:
                self.kl_verdict.configure(text=f"今日结论（日线） {verdict}", fg=vcolor)
            except Exception:
                pass
        # v204：代码/名称移到右栏顶部标题栏，Text 内不再重复
        self._kl_refresh_topbar()

        # ── 行情卡（同花顺盘口配色）──
        q = getattr(self, "_kl_quote", None) or {}
        try:
            price = float(q.get("price") or r["close"])
            prev = float(q.get("prev_close") or 0)
            chg = price - prev if prev else float(r["pct"]) * float(r["close"]) / 100.0
            pct = (chg / prev * 100) if prev else float(r["pct"])
        except Exception:
            price, prev, chg, pct = float(r["close"]), 0, 0, 0
        upcol, dncol = "#ff3b46", "#22c55e"
        pcolor = upcol if chg >= 0 else dncol
        w.insert("end", f"{price:.2f}", ("big", pcolor))
        w.insert("end", f"  {chg:+.2f}  {pct:+.2f}%", ("num", pcolor))
        w.insert("end", f"  {q.get('time') or r['date']}\n", "dim")

        # ── 市场/行业属性行（v205：右栏不再列 MA5/10/20/30/60，均线只在主图顶部标题显示）──
        basic0 = self._load_basic_map().get(c6, {})
        _mkt = "沪市" if c6[:1] == "6" else ("京市" if c6[:1] in ("4", "8", "9") else "深市")
        _ind = basic0.get("industry") or ""
        _attr = " · ".join([x for x in (_mkt, _ind) if x])
        if _attr:
            w.insert("end", f"{_attr}\n", "dim")
        # ── 行情概要数据准备（仿同花顺「细」，两列；无源字段标 —），行渲染到五档之下 ──
        spot = self._load_spot_map().get(c6, {})
        basic = self._load_basic_map().get(c6, {})
        summary = []
        try:
            op = q.get("open") or r["open"]
            hi = q.get("high") or r["high"]
            lo = q.get("low") or r["low"]
            op, hi, lo = float(op), float(hi), float(lo)
            amp = (hi - lo) / prev * 100 if prev else 0.0
            amt = float(q.get("amount") or r["amount"])
            turn = r.get("turnover")
            try:
                turn = float(turn)
            except Exception:
                turn = 0.0
            if turn != turn:
                turn = 0.0
            vnum = float(q.get("volume") or r["volume"]) / 1e4
            vr = float(r["vol_ratio"]) if r["vol_ratio"] == r["vol_ratio"] else 0.0
            tmv_spot = self._fin_cell_num(spot, "total_mv")
            cmv_spot = self._fin_cell_num(spot, "circ_mv")
            pe_spot = self._fin_cell_num(spot, "pe_ttm")
            fsh = self._fin_cell_num(basic, "float_share")
            # v160：复用财务面板同一套本地三表 + 现价估算兜底，快照为空时不再全显 —
            fin = self._load_fin_map().get(c6, {})
            eps = self._fin_cell_num(fin, "eps")
            netp = self._fin_cell_num(fin, "net_profit")
            gdhs = self._gdhs_facts(c6)
            # 总股本：股东户数端点优先，回退 净利润/EPS 反推（估算标 *）
            sh_gdhs = gdhs.get("total_share")
            sh_calc = (netp / eps) if (netp is not None and eps) else None
            total_share = sh_gdhs if sh_gdhs else sh_calc
            sh_est = sh_gdhs is None and sh_calc is not None
            # 总市值：快照 → 股本×现价 → 披露期市值兜底
            tmv_gdhs = gdhs.get("total_mv")
            tmv_calc = (total_share * price) if (total_share and price) else None
            tmv = tmv_spot if tmv_spot is not None else (tmv_calc if tmv_calc is not None else tmv_gdhs)
            tmv_est = tmv_spot is None and tmv is not None
            # 流通市值：快照 → 流通股×现价
            cmv_calc = (fsh * price) if (fsh and price) else None
            cmv = cmv_spot if cmv_spot is not None else cmv_calc
            cmv_est = cmv_spot is None and cmv_calc is not None
            # 市盈(动)：快照 PE_TTM → 现价/EPS 估算；TTM 仍只认快照，不拿估算冒充
            pe = pe_spot if pe_spot is not None else (price / eps if (price and eps) else None)
            pe_est = pe_spot is None and pe is not None
            lim = 20 if c6[:3] in ("688", "300", "301") else (30 if c6[:1] in ("8", "4") else 10)
            lu = prev * (1 + lim / 100) if prev else None
            ld = prev * (1 - lim / 100) if prev else None

            def _s(v, fmt="{:.2f}"):
                return fmt.format(v) if v is not None else "—"

            def _est(v, est, fmt):
                if v is None:
                    return "—"
                return fmt(v) + ("*" if est else "")

            def _yi(v, est=False, d=0):
                return _est(v, est, lambda x: f"{x/1e8:.{d}f}亿")

            def _sh(v, est=False):
                return _est(v, est, lambda x: f"{x/1e8:.2f}亿股")

            def _row2(l1, v1, l2, v2, c1="val2", c2="val2"):
                summary.append((l1, v1, l2, v2, c1, c2))

            _row2("最新", f"{price:.2f}", "开盘", f"{op:.2f}")
            _row2("涨跌", f"{chg:+.2f}", "最高", f"{hi:.2f}", c1=pcolor)
            _row2("涨幅", f"{pct:+.2f}%", "最低", f"{lo:.2f}", c1=pcolor)
            _row2("振幅", f"{amp:.2f}%", "量比", f"{vr:.2f}")
            _row2("总手", f"{vnum:,.0f}万", "换手", f"{turn:.2f}%")
            _row2("金额", f"{amt/1e8:.2f}亿", "市盈(动)", _est(pe, pe_est, lambda x: f"{x:.2f}"))
            _row2("涨停", _s(lu, "{:.2f}"), "跌停", _s(ld, "{:.2f}"), c1=upcol, c2=dncol)
            _row2("外盘", "—", "内盘", "—")
            _row2("总市值", _yi(tmv, tmv_est), "流通值", _yi(cmv, cmv_est))
            _row2("总股本", _sh(total_share, sh_est), "流通股", _sh(fsh, False))
            _row2("市盈(静)", "—", "市盈(TTM)", _s(pe_spot, "{:.2f}"))
            _row2("盘后量", "—", "盘后额", "—")
        except Exception:
            pass

        # ── 五档盘口（上侧）──
        asks, bids = q.get("asks") or [], q.get("bids") or []
        unit = getattr(self, "_kl_quote_unit", "手")
        def _vol_fmt(p, v):
            if unit == "金额":
                return f"{p * v / 1e4:>10,.1f}万"
            return f"{v / 100:>10,.0f}"   # 新浪量为股，1 手 = 100 股
        if asks and any(a[0] for a in asks):
            w.insert("end", f"买卖五档（{unit}）\n", "dim")
            try:
                bv = sum((b[1] or 0) for b in bids if b)
                av = sum((a[1] or 0) for a in asks if a)
                if bv + av > 0:
                    wb = (bv - av) / (bv + av) * 100
                    w.insert("end", "委比 ", "dim")
                    w.insert("end", f"{wb:+.2f}%", "val2")
                    w.insert("end", "   委差 ", "dim")
                    if unit == "金额":
                        w.insert("end", f"{(bv - av) * price / 1e4:,.1f}万\n", "val2")
                    else:
                        w.insert("end", f"{(bv - av) / 100:,.0f}手\n", "val2")
            except Exception:
                pass
            for i in range(4, -1, -1):
                p, v = asks[i]
                if not p:
                    continue
                w.insert("end", f"卖{i+1} ", ("dim", "askrow"))
                w.insert("end", f"{p:>7.2f}", ("askpx", "askrow"))
                w.insert("end", _vol_fmt(p, v) + "\n", ("volc", "askrow"))
            w.insert("end", "─" * 34 + "\n", "rule")
            for i in range(5):
                p, v = bids[i]
                if not p:
                    continue
                w.insert("end", f"买{i+1} ", ("dim", "bidrow"))
                w.insert("end", f"{p:>7.2f}", ("bidpx", "bidrow"))
                w.insert("end", _vol_fmt(p, v) + "\n", ("volc", "bidrow"))
            w.insert("end", "─" * 34 + "\n", "rule")
        else:
            if getattr(self, "_kl_quote_pending", False):
                w.insert("end", "五档：行情加载中…\n", "dim")
            else:
                w.insert("end", "五档：非交易时段无盘口数据\n", "dim")

        # ── 行情概要（下侧）──
        for l1, v1, l2, v2, c1, c2 in summary:
            w.insert("end", f"{l1}", "dim")
            w.insert("end", f"{v1}", c1)
            w.insert("end", "   ")
            w.insert("end", f"{l2}", "dim")
            w.insert("end", f"{v2}\n", c2)

        # ── 主力资金汇总（今日 / 5日 / 20日，亿口径；蓝进橙出）──
        fm = self._kl_fund_stat()
        if fm:
            def _yi2(v):
                return f"{v / 1e8:+.2f}亿" if v is not None else "—"
            w.insert("end", "─" * 34 + "\n", "rule")
            if fm.get("today") is None:
                w.insert("end", "今日  未取到数据\n", "dim")
            else:
                tcol = "fund_in" if fm["today"] >= 0 else "fund_out"
                pct = f"（净占比 {fm['pct']:+.1f}%）" if fm.get("pct") is not None else ""
                tlabel = "今日(盘中·东财)" if fm.get("today_src") != "库" else "今日"
                w.insert("end", f"{tlabel} ", "dim")
                w.insert("end", f"{_yi2(fm['today'])}{pct}\n", tcol)
            c5 = "fund_in" if (fm.get("s5") or 0) >= 0 else "fund_out"
            c20 = "fund_in" if (fm.get("s20") or 0) >= 0 else "fund_out"
            w.insert("end", "5日 ", "dim")
            w.insert("end", _yi2(fm.get("s5")) + "   ", c5)
            w.insert("end", "20日 ", "dim")
            w.insert("end", _yi2(fm.get("s20")) + "\n", c20)

        # 右栏按标签切换 详细 / 财务；K线图上的形态标注与单击释义不受影响。
        self._kl_refresh_panel()
        w.configure(state="disabled")
        w.mark_set("insert", "1.0")
        w.yview_moveto(0.0)
        try:
            self.root.after(30, lambda: w.yview_moveto(0.0))
        except Exception:
            pass
        try:
            w.see("1.0")
        except Exception:
            pass

    # ---- 画图 ----
    def _kl_colors(self):
        # 默认红涨青跌；勾上「绿涨红跌」互换
        if self.kl_color_var.get():
            return self.KL_DN, self.KL_UP
        return self.KL_UP, self.KL_DN

    def _kl_on_resize(self, event=None):
        self.kl_draw()

    # ---- 周期（日/周/月）----
    @staticmethod
    def _kl_pkey(dates, per):
        ts = pd.to_datetime(pd.Series(list(dates)))
        if per == "week":
            return ts.dt.to_period("W-SUN").astype(str)
        if per == "month":
            return ts.dt.to_period("M").astype(str)
        return ts.dt.strftime("%Y-%m-%d")

    def _kl_agg(self, d, per):
        """日线聚合成周线 / 月线：开=首开，高=max，低=min，收=末收，量/额=求和"""
        x = d.copy()
        x["_k"] = self._kl_pkey(x["date"], per).values
        g = x.groupby("_k", sort=True)
        out = pd.DataFrame({
            "date": g["date"].last(),
            "open": g["open"].first(),
            "high": g["high"].max(),
            "low": g["low"].min(),
            "close": g["close"].last(),
            "volume": g["volume"].sum(),
            "amount": g["amount"].sum(),
            "turnover": g["turnover"].sum(),
        })
        out["pct"] = (out["close"] / out["close"].shift(1) - 1) * 100
        for wnd in (5, 10, 20, 30, 50, 60):
            out[f"ma{wnd}"] = out["close"].rolling(wnd).mean()
        out["vol_ma20"] = out["volume"].rolling(20).mean()
        out["vol_ratio"] = out["volume"] / out["vol_ma20"]
        out["pkey"] = out.index.astype(str)
        out["date"] = out["date"].astype(str).str[:10]
        return out.reset_index(drop=True)

    def _kl_pick_period(self, k):
        if self.kl_period_var.get() == k:
            return
        self.kl_period_var.set(k)
        self._kl_period_change()

    def _kl_refresh_periodbar(self):
        cur = self.kl_period_var.get()
        for _k, _b in getattr(self, "_kl_period_btns", {}).items():
            if _k == cur:
                _b.configure(bg="#2b6cb0", fg="#ffffff")
            else:
                _b.configure(bg=self.KL_PANEL, fg=self.KL_DIM)

    def _kl_period_change(self):
        self._kl_period = self.kl_period_var.get() or "day"
        self._kl_end = None
        self._kl_lock = None
        self._kl_anchor_idx = None
        self._kl_anchor_px = None
        self._kl_cross_x = self._kl_cross_y = None
        self._kl_snap = False
        if self._kl_period == "minute":
            self.r3_min.pack(side="top", fill="x", pady=(2, 0))
            self._start_minute_worker()
        else:
            self.r3_min.pack_forget()
        self._kl_refresh_periodbar()
        self.kl_draw()
        try:
            self._kl_paint_signals(self._kl_sig_items())
        except Exception:
            pass

    def _kl_draw_timeshare(self, c, W, H):
        """v97：当日/历史交易日 1 分钟分时（同花顺样式：白线价、黄线均价、昨收虚线、分钟量柱）。"""
        try:
            import timeshare_minute_v1 as tm
        except Exception as e:
            c.create_text(24, 20, anchor="nw", fill=self.KL_DIM,
                          font=("Microsoft YaHei", 10), text=f"分时模块加载失败：{e}")
            self._kl_layout = {"per": "minute"}
            return
        rows = self._kl_min_rows
        day = self._kl_min_day
        up_c, dn_c = self._kl_colors()
        bg, grid, text, dim = self.KL_BG, self.KL_GRID, self.KL_TEXT, self.KL_DIM
        c6, name = self._kl_c6, self._name_of(self._kl_c6)
        if not rows:
            msg = self._kl_min_err or "正在取分时数据…"
            c.create_text(24, 20, anchor="nw", fill=dim,
                          font=("Microsoft YaHei", 10), text=f"分时：{msg}")
            self._kl_layout = {"per": "minute"}
            return
        day_rows = tm.filter_day(rows, day) if day else []
        if not day_rows:
            c.create_text(24, 20, anchor="nw", fill=dim,
                          font=("Microsoft YaHei", 10), text=f"{day} 无分钟数据")
            self._kl_layout = {"per": "minute"}
            return
        avg = tm.avg_series(day_rows)
        prev = tm.prev_close(rows, day)
        closes = [r["close"] for r in day_rows if r["close"] is not None]
        avgs = [a for a in avg if a is not None]
        # v138：当日开盘价（9:25 集合竞价撮合价）——日K末行 open 优先，兜底首根 open/close
        open_px = None
        try:
            if self._kl_df is not None and len(self._kl_df):
                _ov = self._kl_df.iloc[-1].get("open")
                open_px = float(_ov) if _ov is not None else None
        except Exception:
            open_px = None
        if open_px is None:
            _f = day_rows[0]
            open_px = _f.get("open") or _f.get("close")
        vals = closes + avgs + ([prev] if prev else []) + ([open_px] if open_px else [])
        pmin, pmax = min(vals), max(vals)
        pad = (pmax - pmin) * 0.08 or pmax * 0.01 or 1
        pmin -= pad
        pmax += pad

        axis_w, L = 62, 10
        R = W - axis_w
        pw = max(60, R - L)
        top = 26
        h_main = int((H - 52) * 0.64)
        main_b = top + h_main
        vol_t = main_b + 18
        vol_b = H - 14
        n = len(day_rows)

        # v138：真实交易时段横轴——最左预留集合竞价区，连续竞价上午/下午各占一半，午休留白
        auction_w = pw * 0.10
        ax0 = L + auction_w
        ax1 = R
        ax_mid = (ax0 + ax1) / 2

        def _tmin(rs):
            s = str(rs.get("day", ""))[11:16]
            try:
                return int(s[:2]) * 60 + int(s[3:5])
            except Exception:
                return None

        def x_of(rs):
            t = _tmin(rs)
            if t is None:
                return ax0
            if t < 780:  # 上午 09:30–11:30
                frac = max(0.0, min(1.0, (t - 570) / 120.0))
                return ax0 + (ax_mid - ax0) * frac
            frac = max(0.0, min(1.0, (t - 780) / 120.0))  # 下午 13:00–15:00
            return ax_mid + (ax1 - ax_mid) * frac

        def py(v):
            return main_b - (float(v) - pmin) / (pmax - pmin) * (main_b - top)

        # 集合竞价区底色 + 标注
        c.create_rectangle(L, top, ax0, vol_b, fill="#161d29", outline="")
        c.create_text((L + ax0) / 2, (top + main_b) / 2, anchor="center",
                      fill=dim, font=("Microsoft YaHei", 8), text="集合竞价")
        # 竞价区 / 午休 分隔线
        c.create_line(ax0, top, ax0, vol_b, fill=grid)
        c.create_line(ax_mid, top, ax_mid, vol_b, fill=grid)
        # 横向网格（连续竞价区）
        for ratio in (0.25, 0.5, 0.75):
            yv = main_b - (main_b - top) * ratio
            c.create_line(ax0, yv, ax1, yv, fill=grid)
        # 昨收水平虚线
        if prev:
            c.create_line(ax0, py(prev), ax1, py(prev), fill=dim, dash=(4, 4))
            c.create_text(R + 5, py(prev), anchor="w", fill=dim,
                          font=("Consolas", 8), text=f"{prev:.2f}")
        # 均价黄线
        pts = []
        for k, a in enumerate(avg):
            if a is not None:
                pts.extend([x_of(day_rows[k]), py(a)])
        if len(pts) >= 4:
            c.create_line(*pts, fill="#ffd75e", width=1)
        # 竞价起点（9:25 开盘价）圆点
        xa = L + auction_w * 0.7
        if open_px is not None:
            c.create_oval(xa - 3, py(open_px) - 3, xa + 3, py(open_px) + 3,
                           fill="#ff9f43", outline="#ff9f43")
        # 价格白线：从竞价开盘点连到首根连续竞价
        pts = []
        if open_px is not None:
            pts.extend([xa, py(open_px)])
        for r in day_rows:
            if r["close"] is not None:
                pts.extend([x_of(r), py(r["close"])])
        if len(pts) >= 2:
            c.create_line(*pts, fill="#e8eef7", width=1.4)
        # 分钟量柱
        vmax = max([(r["volume"] or 0) for r in day_rows] or [1.0]) or 1.0
        bw = max(1, (ax1 - ax0) / 240.0 * 0.7)
        for r in day_rows:
            v = r["volume"] or 0
            y = vol_b - v / vmax * (vol_b - vol_t)
            rising = (r["close"] or 0) >= (r["open"] or 0)
            col = up_c if rising else dn_c
            c.create_rectangle(x_of(r) - bw / 2, y, x_of(r) + bw / 2, vol_b,
                                fill=col, outline=col)
        # 右轴价格刻度
        for ratio in (1.0, 0.66, 0.33, 0.0):
            pv = pmax - (pmax - pmin) * ratio
            c.create_text(R + 5, main_b - (main_b - top) * ratio, anchor="w",
                          fill=dim, font=("Consolas", 8), text=f"{pv:.2f}")
        # 底部贯通时间轴线 + 时段刻度
        c.create_line(L, vol_b + 10, R, vol_b + 10, fill=grid)
        marks = [("09:15", L), ("09:25", xa), ("09:30", ax0),
                 ("10:30", ax0 + (ax_mid - ax0) * 0.5), ("11:30", ax_mid),
                 ("13:00", ax_mid), ("14:00", ax_mid + (ax1 - ax_mid) * 0.5),
                 ("15:00", ax1)]
        for hm, xm in marks:
            c.create_text(xm, vol_b + 14, anchor="center", fill=dim,
                           font=("Consolas", 8), text=hm)
        # 标题 / 现价涨跌均价
        last = day_rows[-1]
        price = last["close"]
        chg = (price - prev) if prev else None
        pct = (chg / prev * 100) if prev and chg is not None else None
        a_last = avg[-1] if avg else None
        pcolor = up_c if (chg is None or chg >= 0) else dn_c
        c.create_text(L, 6, anchor="nw", fill=text,
                      font=("Microsoft YaHei", 12, "bold"),
                      text=f"{name} {c6}  {day}  分时".strip())
        info = f"{price:.2f}"
        if chg is not None:
            info += f"  {chg:+.2f}  {pct:+.2f}%"
        if a_last is not None:
            info += f"  均价 {a_last:.2f}"
        c.create_text(R, 6, anchor="ne", fill=pcolor,
                       font=("Consolas", 12, "bold"), text=info)
        c.create_text(L, vol_t - 6, anchor="w", fill=dim,
                      font=("Microsoft YaHei", 10), text="成交量")
        self._kl_layout = {"per": "minute", "L": L, "R": R, "top": top,
                           "main_b": main_b, "vol_t": vol_t, "vol_b": vol_b, "n": n}

    def kl_draw(self):
        c = self.kl_canvas
        c.delete("all")
        d = self._kl_df
        if d is None or len(d) == 0:
            c.create_text(24, 20, anchor="nw", fill=self.KL_DIM,
                          font=("Microsoft YaHei", 10),
                          text="从列表、右键菜单或键盘精灵选一只股票（数据来自本地 out\\kline）")
            return
        per = getattr(self, "_kl_period", "day")
        if per == "minute":
            W = max(320, c.winfo_width())
            H = max(220, c.winfo_height())
            self._kl_draw_timeshare(c, W, H)
            return
        if per in ("week", "month"):
            d = self._kl_agg(d, per)
            if len(d) == 0:
                return
        else:
            d = d.copy()
        # v215：MA30/MA60 先在整票历史上算好，再只取可见段；避免放大到窗口不足 30/60 根时整段 NaN 消失
        for wnd in (30, 60):
            _col = f"ma{wnd}"
            if _col not in d.columns:
                d[_col] = d["close"].rolling(wnd).mean()
        W = max(320, c.winfo_width())
        H = max(220, c.winfo_height())
        n_view = max(10, min(self._kl_n or 250, len(d)))
        axis_w, L = 62, 10
        R = W - axis_w
        pw = max(60, R - L)
        step0 = pw / n_view
        # v214：窗口起点（整票索引，可越界）。有锚点时按锚点固定像素反推，数据不足一侧留白、不挤偏锚点；
        # 无锚点时按末根/指定 end 整体定位。
        _aidx = self._kl_anchor_idx
        _apx = self._kl_anchor_px
        if _aidx is not None and 0 <= _aidx < len(d) and _apx is not None:
            # v219：反推补回 px 公式里的 +0.5 半根偏移，否则窗口整体左移半根、末根被挤出右缘
            start_f = _aidx + 0.5 - (_apx - L) / step0
        else:
            end = len(d) - 1 if self._kl_end is None else self._kl_end
            end = max(n_view - 1, min(end, len(d) - 1))
            start_f = end - n_view + 1
        lo = max(0, int(math.floor(start_f)))
        # v219：右界用 ceil 而非 floor，避免末根（最新一根）在边界被丢掉
        hi = min(len(d) - 1, int(math.ceil(start_f + n_view - 1)))
        if hi < lo:
            lo = hi = max(0, min(len(d) - 1, int(round(start_f))))
        start, end = lo, hi
        seg = d.iloc[start:end + 1].reset_index(drop=True)
        up_c, dn_c = self._kl_colors()
        bg, grid, text, dim = self.KL_BG, self.KL_GRID, self.KL_TEXT, self.KL_DIM
        top = 26
        # v202：副图位（最多两栏）；主图与副图按高度动态分配
        meta = self._kl_sub_meta()
        subs = []
        for k in self._kl_subactive:
            if k in meta and k not in subs:
                subs.append(k)
        subs = subs[:2]
        n_sub = len(subs)
        avail = H - 52
        h_main = int(avail * (0.60 if n_sub else 0.92))
        main_b = top + h_main
        sub_gap = 18
        sub_h = int((avail - (main_b - top) - sub_gap * max(0, n_sub - 1)) / max(1, n_sub)) if n_sub else 0
        panels = []
        self._kl_gear_hit = {}   # v203：整轮只清一次，各栏齿轮累加登记，避免第一栏被第二栏覆盖
        _yy = main_b + 14
        for _key in subs:
            panels.append((_key, _yy, _yy + sub_h))
            _yy = _yy + sub_h + sub_gap

        # v215：MA30/MA60 已在整票 d 上补算，seg 仅继承切片，不在截断窗口上 rolling
        # v202：现算副图指标序列（MACD/KDJ/量均线）
        seg = self._kl_compute_sub(seg)
        # v203：资金序列对齐到可见 seg，柱体与标题跟随共用
        _fund_vals, _fund_rt = self._kl_fund_series(seg, per)
        seg["_fund"] = _fund_vals
        seg["_fund_rt"] = _fund_rt

        vals = []
        for col in ("low", "high", "ma5", "ma10", "ma20", "ma30", "ma60"):
            vals.extend([float(v) for v in seg[col].tolist() if v == v])
        if not vals:
            return
        pmin, pmax = min(vals), max(vals)
        pad = (pmax - pmin) * 0.05 or pmax * 0.01 or 1
        pmin -= pad
        pmax += pad
        step = pw / n_view
        bw = max(1.0, step * 0.68)

        def px(k):
            gi = start + k
            return L + (gi - start_f + 0.5) * step

        def py(v):
            return main_b - (v - pmin) / (pmax - pmin) * (main_b - top)

        # 面板底色分块
        c.create_rectangle(L, top, R, (panels[-1][2] if panels else main_b), fill=bg, outline="")
        for i in range(5):
            v = pmin + (pmax - pmin) * i / 4
            y = py(v)
            c.create_line(L, y, R, y, fill=grid, dash=(4, 4))
            c.create_text(R + 5, y, anchor="w", text=f"{v:.2f}", fill=self.KL_UP,
                          font=("Consolas", 12, "bold"))
        for _key, _pt, _pb in panels:
            c.create_line(L, _pt - 8, R, _pt - 8, fill=grid)

        # 顶部标题行：名称/周期/日期区间静态绘制；MA 数值+箭头由 _kl_render_titles 按光标日刷新
        pname = {"day": "日线", "week": "周线", "month": "月线"}.get(per, "日线")
        _nm = self._name_of(getattr(self, "_kl_c6", "") or "") or ""
        _head = f"{_nm} {self._kl_code}".strip()
        title = f"{_head}  {pname}  {seg['date'].iloc[0]} ~ {seg['date'].iloc[-1]}"
        c.create_text(L, 6, anchor="nw", fill=text,
                      font=("Microsoft YaHei", 11, "bold"), text=title)
        ma_x = L + max(200, len(title) * 11)

        # 均线：按有效日分段连线，缺失日断开不跨空，缩放连续不跳变
        for col, color in self.MA_COLORS:
            xs, ys = [], []

            def _flush():
                if len(xs) >= 2:
                    flat = [q for pair in zip(xs, ys) for q in pair]
                    c.create_line(*flat, fill=color, width=1)
            for k, v in enumerate(seg[col].tolist()):
                if v == v:
                    xs.append(px(k))
                    ys.append(py(float(v)))
                else:
                    _flush()
                    xs, ys = [], []
            _flush()

        # K 线：涨=空心红框，跌=实心青
        for k in range(len(seg)):
            r = seg.iloc[k]
            x = px(k)
            o, h, l, cl = (float(r["open"]), float(r["high"]),
                           float(r["low"]), float(r["close"]))
            rising = cl >= o
            col = up_c if rising else dn_c
            c.create_line(x, py(h), x, py(l), fill=col, width=1)
            y1, y2 = py(max(o, cl)), py(min(o, cl))
            if y2 - y1 < 1:
                y2 = y1 + 1
            if rising:
                c.create_rectangle(x - bw / 2, y1, x + bw / 2, y2,
                                   outline=col, fill=bg, width=1)
            else:
                c.create_rectangle(x - bw / 2, y1, x + bw / 2, y2,
                                   outline=col, fill=col, width=1)

        # v202：动态副图（成交量/MACD/KDJ/资金），按 panels 顺序绘制
        for _key, _pt, _pb in panels:
            self._kl_draw_subpanel(c, _key, seg, L, R, _pt, _pb, px, bw,
                                    up_c, dn_c, bg, grid, dim, text, per)

        # 简单 B/S 标记：上穿 20 日线（红三角向上）、放量下跌（青三角向下）
        for k in (range(max(1, len(seg) - 60), len(seg)) if per == "day" else ()):
            r, pr = seg.iloc[k], seg.iloc[k - 1]
            try:
                if (float(r["close"]) > float(r["ma20"]) and
                        float(pr["close"]) <= float(pr["ma20"]) and
                        float(r["vol_ratio"]) > 1.2):
                    xx = px(k)
                    c.create_polygon(xx, py(float(r["low"])) + 12,
                                     xx - 4, py(float(r["low"])) + 19,
                                     xx + 4, py(float(r["low"])) + 19,
                                     fill=self.KL_UP, outline="")
                elif (float(r["vol_ratio"]) > 2.0 and float(r["pct"]) < -3):
                    xx = px(k)
                    c.create_polygon(xx, py(float(r["high"])) - 12,
                                     xx - 4, py(float(r["high"])) - 19,
                                     xx + 4, py(float(r["high"])) - 19,
                                     fill=self.KL_DN, outline="")
            except Exception:
                continue

        # v56 经典 K 线形态标注（三只乌鸦 / 黄昏之星 / 吞没 / 锤子 等，仅日线）
        self._kl_pat_draw(c, seg, start, px, py, top, main_b, per)

        self._kl_layout = {"start": start, "end": end, "start_f": start_f, "n_view": n_view,
                           "L": L, "R": R, "step": step,
                           "top": top, "main_b": main_b, "ma_x": ma_x,
                           "first_close": float(d.iloc[0]["close"]) if len(d) else None,
                           "sub_panels": [(k, t, b) for k, t, b in panels],
                           "vol_t": panels[0][1] if panels else main_b,
                           "vol_b": panels[0][2] if panels else main_b,
                           "fund_t": panels[1][1] if len(panels) > 1 else main_b,
                           "fund_b": panels[1][2] if len(panels) > 1 else main_b,
                           "seg": seg,
                           "pmin": pmin, "pmax": pmax, "W": W, "H": H, "per": per,
                           "py": py, "px": px}
        # v203：标题（MA/副图指标）按末根先绘，光标移动时由 _kl_cross 刷新
        self._kl_render_titles(None)
        if self._kl_lock:
            self._kl_cross(*self._kl_lock)
        elif self._kl_cross_x is not None:
            self._kl_cross(self._kl_cross_x, self._kl_cross_y)

    def _kl_seg_line(self, c, xs, ys, color, width=1, dash=None):
        """副图折线：缺失值处断线分段，避免跨空连线。"""
        xc, yc = [], []

        def _flush():
            if len(xc) >= 2:
                flat = [q for p in zip(xc, yc) for q in p]
                c.create_line(*flat, fill=color, width=width, dash=dash)
        for x, v in zip(xs, ys):
            if v is not None and v == v:
                xc.append(x)
                yc.append(v)
            else:
                _flush()
                xc, yc = [], []
        _flush()

    def _kl_render_titles(self, k=None):
        """v203：按光标所在日重绘主图 MA 行与各副图标题（数值/箭头跟随）；k=None 取末根。"""
        c = self.kl_canvas
        lay = getattr(self, "_kl_layout", None)
        if not lay:
            return
        seg = lay.get("seg")
        if seg is None or not len(seg):
            return
        c.delete("ktitle")
        n = len(seg)
        if k is None:
            k = n - 1
        k = max(0, min(int(k), n - 1))
        r = seg.iloc[k]
        up_c, dn_c = self._kl_colors()
        text, dim = self.KL_TEXT, self.KL_DIM
        L = lay["L"]
        # 主图 MA 数值 + ↑/↓（现价相对当日均线）
        try:
            price_k = float(r["close"])
        except Exception:
            price_k = None
        x = lay.get("ma_x", L + 200)
        for col, color in self.MA_COLORS:
            v = r.get(col)
            try:
                if v == v:
                    fv = float(v)
                    c.create_text(x, 6, anchor="nw", fill=color,
                                  font=("Consolas", 10),
                                  text=f"{col.upper()} {fv:.2f}", tags="ktitle")
                    if price_k is not None:
                        up = price_k >= fv
                        c.create_text(x + 74, 6, anchor="nw",
                                      fill=up_c if up else dn_c,
                                      font=("Consolas", 10, "bold"),
                                      text="↑" if up else "↓", tags="ktitle")
                    x += 86
            except Exception:
                pass
        # 各副图标题
        for key, pt, _pb in lay.get("sub_panels", []):
            self._kl_sub_title(c, key, seg, k, L, pt, up_c, dn_c,
                               text, dim, lay.get("per", "day"))

    def _kl_sub_title(self, c, key, seg, k, L, pt, up_c, dn_c, text, dim, per):
        """单个副图标题：按光标日取指标值，分段上色（名称/参数/数值/箭头）。"""
        n = len(seg)

        def _cur(colk):
            try:
                v = seg[colk].iloc[k]
                return float(v) if v == v else None
            except Exception:
                return None

        def _prev(colk):
            if k <= 0:
                return None
            try:
                v = seg[colk].iloc[k - 1]
                return float(v) if v == v else None
            except Exception:
                return None

        def arrow(cur, prev):
            if cur is None or prev is None:
                return "", dim
            if cur != cur or prev != prev:
                return "", dim
            return ("↑" if cur >= prev else "↓"), (up_c if cur >= prev else dn_c)

        cfg = self._kl_subcfg.get(key, {})
        mp = cfg.get("params", {})
        lines = cfg.get("lines", {})
        segs = []

        def add(t, col=text, bold=False):
            if t:
                segs.append((t, col, bold))

        if key == "volume":
            vol, vol_p = _cur("volume"), _prev("volume")
            vma1, vma1_p = _cur("vol_ma1"), _prev("vol_ma1")
            vma2, vma2_p = _cur("vol_ma2"), _prev("vol_ma2")
            add("成交量", text, True)
            if vol is not None:
                a, ac = arrow(vol, vol_p)
                add(f" 总量:{vol/1e4:,.0f}万", text)
                if a:
                    add(a, ac, True)
            if vma1 is not None:
                add(f"  MA5:{vma1/1e4:,.0f}万", lines.get("ma1", {}).get("color", "#ffd75e"))
            if vma2 is not None:
                a2, ac2 = arrow(vma2, vma2_p)
                add(f"  MA10:{vma2/1e4:,.0f}万", lines.get("ma2", {}).get("color", "#e8eef7"))
                if a2:
                    add(a2, ac2, True)
        elif key == "macd":
            hist, hist_p = _cur("macd_hist"), _prev("macd_hist")
            dif, dif_p = _cur("dif"), _prev("dif")
            dea, dea_p = _cur("dea"), _prev("dea")
            f = int(mp.get("fast", 12)); s = int(mp.get("slow", 26)); g = int(mp.get("sig", 9))
            add("MACD", text, True)
            add(f"({f},{s},{g})", dim)
            if hist is not None:
                a, ac = arrow(hist, hist_p)
                add(f" MACD:{hist:.3f}", up_c if hist >= 0 else dn_c)
                if a:
                    add(a, ac, True)
            if dif is not None:
                a, ac = arrow(dif, dif_p)
                add(f" DIFF:{dif:.3f}", lines.get("dif", {}).get("color", "#ffffff"))
                if a:
                    add(a, ac, True)
            if dea is not None:
                a, ac = arrow(dea, dea_p)
                add(f" DEA:{dea:.3f}", lines.get("dea", {}).get("color", "#ffd75e"))
                if a:
                    add(a, ac, True)
        elif key == "kdj":
            kv, dv, jv = _cur("k"), _cur("d"), _cur("j")
            nn = int(mp.get("n", 9)); m1 = int(mp.get("m1", 3)); m2 = int(mp.get("m2", 3))
            add("KDJ", text, True)
            add(f"({nn},{m1},{m2})", dim)
            if kv is not None:
                add(f" K:{kv:.1f}", lines.get("k", {}).get("color", "#ffd75e"))
            if dv is not None:
                add(f" D:{dv:.1f}", lines.get("d", {}).get("color", "#ffffff"))
            if jv is not None:
                add(f" J:{jv:.1f}", lines.get("j", {}).get("color", "#c77dff"))
        elif key == "fund":
            fvals = seg["_fund"].tolist() if "_fund" in seg.columns else None
            fv = fvals[k] if fvals else None
            add("主力资金", text, True)
            if fv is not None:
                add(f" {fv/1e8:+.2f}亿", self.KL_IN if fv >= 0 else self.KL_OUT, True)
            fm = self._kl_fund_stat()
            if fm:
                t5 = f"{fm['s5']/1e8:+.2f}" if fm.get("s5") is not None else "—"
                t20 = f"{fm['s20']/1e8:+.2f}" if fm.get("s20") is not None else "—"
                add(f"  5日 {t5}  20日 {t20}", dim)
            else:
                add(" 未取到", dim)
        else:
            return
        # 逐段落字，bbox 推算下一段 x（避免中英文混排宽度估算偏差）
        xx = L + 22
        for t, col, bold in segs:
            fnt = ("Consolas", 10, "bold") if bold else ("Microsoft YaHei", 10)
            it = c.create_text(xx, pt + 3, anchor="w", fill=col, font=fnt,
                               text=t, tags="ktitle")
            try:
                bb = c.bbox(it)
                if bb:
                    xx = bb[2] + 6
            except Exception:
                xx += len(t) * 8

    def _kl_draw_subpanel(self, c, key, seg, L, R, pt, pb, px, bw,
                          up_c, dn_c, bg, grid, dim, text, per):
        meta = self._kl_sub_meta()
        name, desc, pschema, lschema = meta[key]
        cfg = self._kl_subcfg.get(key, {})
        lines = cfg.get("lines", {})
        inner_t = pt + 15
        inner_b = pb - 5
        # 齿轮（命中登记到 _kl_gear_hit；字典在 kl_draw 开头统一清空，此处累加）
        gear = c.create_text(L + 7, pt + 3, anchor="w", text="⚙",
                             fill=dim, font=("Microsoft YaHei", 10))
        self._kl_gear_hit[gear] = key

        def ymap(vals, lo=None, hi=None):
            nums = [float(v) for v in vals if v == v]
            if lo is None:
                lo = min(nums) if nums else 0
            if hi is None:
                hi = max(nums) if nums else 1
            if hi == lo:
                lo -= 1
                hi += 1
            pad = (hi - lo) * 0.06
            lo -= pad
            hi += pad

            def _y(v):
                return inner_b - (float(v) - lo) / (hi - lo) * (inner_b - inner_t)
            return _y, lo, hi

        if key == "volume":
            vmax = float(seg["volume"].max()) or 1.0
            ys = [inner_b - float(v) / vmax * (inner_b - inner_t)
                  for v in seg["volume"].tolist()]
            for k in range(len(seg)):
                r = seg.iloc[k]
                x = px(k)
                rising = float(r["close"]) >= float(r["open"])
                col = up_c if rising else dn_c
                vr = r["vol_ratio"]
                big = (vr == vr) and float(vr) > 1.5
                if big:
                    c.create_rectangle(x - bw / 2, ys[k], x + bw / 2, inner_b,
                                       fill=col if not rising else bg,
                                       outline=col, width=2)
                else:
                    c.create_rectangle(x - bw / 2, ys[k], x + bw / 2, inner_b,
                                       fill=(bg if rising else col), outline=col, width=1)
            for lk, lcol in (("ma1", "vol_ma1"), ("ma2", "vol_ma2"), ("ma3", "vol_ma3")):
                lc = lines.get(lk, {})
                if not lc.get("show", True):
                    continue
                xs = [px(k) for k in range(len(seg))]
                yv = [inner_b - (float(v) / vmax * (inner_b - inner_t)) if v == v else None
                      for v in seg[lcol].tolist()]
                self._kl_seg_line(c, xs, yv, lc.get("color", "#e8eef7"),
                                  width=lc.get("width", 1))
            for ratio in (1.0, 0.5, 0.0):
                yv = inner_b - ratio * (inner_b - inner_t)
                c.create_text(R + 5, yv, anchor="w", fill=dim, font=("Consolas", 12),
                              text=f"{vmax * ratio / 1e4:,.0f}万")
                if ratio == 0.5:
                    c.create_line(L, yv, R, yv, fill="#252d3a", dash=(4, 4))

        elif key == "macd":
            dif = seg["dif"].tolist()
            dea = seg["dea"].tolist()
            hist = seg["macd_hist"].tolist()
            yy, lo, hi = ymap(dif + dea + hist)
            zero = yy(0)
            c.create_line(L, zero, R, zero, fill="#3a4250")
            for k in range(len(seg)):
                h = hist[k]
                if h != h:
                    continue
                x = px(k)
                col = up_c if h >= 0 else dn_c
                y1, y2 = min(zero, yy(h)), max(zero, yy(h))
                c.create_rectangle(x - bw / 2, y1, x + bw / 2, y2,
                                   fill=col, outline=col)
            for lk, colk in (("dif", "dif"), ("dea", "dea")):
                lc = lines.get(lk, {})
                if not lc.get("show", True):
                    continue
                xs = [px(k) for k in range(len(seg))]
                yv = [yy(v) if v == v else None for v in seg[colk].tolist()]
                self._kl_seg_line(c, xs, yv, lc.get("color", "#e8eef7"),
                                  width=lc.get("width", 1))
            for ref in (hi, 0.0, lo):
                c.create_text(R + 5, yy(ref), anchor="w", fill=dim,
                              font=("Consolas", 12), text=f"{ref:.2f}")

        elif key == "kdj":
            kk = seg["k"].tolist()
            dd = seg["d"].tolist()
            jj = seg["j"].tolist()
            yy, lo, hi = ymap(kk + dd + jj, lo=0, hi=100)
            for ref in (20, 50, 80):
                if lo < ref < hi:
                    c.create_line(L, yy(ref), R, yy(ref), fill="#252d3a", dash=(4, 4))
            for lk, colk in (("k", "k"), ("d", "d"), ("j", "j")):
                lc = lines.get(lk, {})
                if not lc.get("show", True):
                    continue
                xs = [px(k) for k in range(len(seg))]
                yv = [yy(v) if v == v else None for v in seg[colk].tolist()]
                self._kl_seg_line(c, xs, yv, lc.get("color", "#e8eef7"),
                                  width=lc.get("width", 1))
            for ref in (100, 50, 0):
                c.create_text(R + 5, yy(ref), anchor="w", fill=dim,
                              font=("Consolas", 12), text=f"{ref:.0f}")

        elif key == "fund":
            fvals = seg["_fund"].tolist() if "_fund" in seg.columns else None
            rt_idx = seg["_fund_rt"].iloc[0] if "_fund_rt" in seg.columns else None
            zero = (inner_t + inner_b) / 2
            c.create_line(L, zero, R, zero, fill="#3a4250")
            if fvals is not None and any(v is not None for v in fvals):
                mx = max([abs(v) for v in fvals if v is not None] or [1.0])
                half = (inner_b - inner_t) / 2
                for k, v in enumerate(fvals):
                    if v is None:
                        continue
                    x = px(k)
                    hgt = abs(float(v)) / mx * half
                    col = self.KL_IN if float(v) > 0 else self.KL_OUT
                    edge = "#9aa4b2" if k == rt_idx else col
                    top_y, bot_y = min(zero, zero - hgt), max(zero, zero - hgt)
                    c.create_rectangle(x - bw / 2, top_y, x + bw / 2, bot_y,
                                       fill=col, outline=edge)
                c.create_text(R + 5, inner_t, anchor="w", fill=self.KL_IN,
                              font=("Consolas", 12), text=f"+{mx/1e8:.2f}亿")
                c.create_text(R + 5, zero, anchor="w", fill=dim,
                              font=("Consolas", 12), text="0")
                c.create_text(R + 5, inner_b - 12, anchor="w", fill=self.KL_OUT,
                              font=("Consolas", 12), text=f"-{mx/1e8:.2f}亿")

    def _kl_gear_hit_at(self, x, y):
        hit = getattr(self, "_kl_gear_hit", None)
        if not hit:
            return False
        c = self.kl_canvas
        try:
            ids = c.find_overlapping(x - 8, y - 10, x + 14, y + 10)
        except Exception:
            ids = ()
        for iid in ids:
            key = hit.get(iid)
            if key:
                self._kl_open_sub_config(key)
                return True
        return False

    def _kl_open_sub_config(self, key):
        """v202：副图指标参数/线型/颜色设置弹窗（仿同花顺指标设置）。"""
        from tkinter import colorchooser
        meta = self._kl_sub_meta()
        if key not in meta:
            return
        name, desc, pschema, lschema = meta[key]
        cfg = self._kl_subcfg[key]
        dlg = tk.Toplevel(self.root)
        dlg.title(f"指标设置（{name}）")
        dlg.configure(bg=self.KL_BG)
        dlg.geometry("580x440")
        dlg.transient(self.root)
        try:
            dlg.grab_set()
        except Exception:
            pass
        dk, fg, dim = "#12161d", self.KL_TEXT, self.KL_DIM

        tk.Label(dlg, text=f"指标设置（日线） · {name}", bg=self.KL_BG, fg=fg,
                 font=("Microsoft YaHei", 13, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
        desc_txt = tk.Text(dlg, height=5, wrap="word", bg=dk, fg=fg, relief="flat",
                           font=("Microsoft YaHei", 10), padx=8, pady=6)
        desc_txt.insert("1.0", desc)
        desc_txt.configure(state="disabled")
        desc_txt.pack(fill="x", padx=12)

        body = tk.Frame(dlg, bg=self.KL_BG)
        body.pack(fill="both", expand=True, padx=12, pady=8)

        # 参数区
        pframe = tk.LabelFrame(body, text="参数名称 / 参数值", bg=self.KL_BG, fg=dim,
                               font=("Microsoft YaHei", 10), padx=10, pady=8)
        pframe.pack(side="left", fill="both", expand=True, padx=(0, 8))
        pvars = {}
        for pk, (lab, dflt, lo, hi) in pschema.items():
            row = tk.Frame(pframe, bg=self.KL_BG)
            row.pack(fill="x", pady=4)
            tk.Label(row, text=lab, bg=self.KL_BG, fg=fg, width=12, anchor="w").pack(side="left")
            var = tk.StringVar(value=str(cfg["params"].get(pk, dflt)))
            tk.Spinbox(row, from_=lo, to=hi, textvariable=var, width=7, bg=dk, fg=fg,
                       buttonbackground=dk, relief="flat", justify="center").pack(side="right")
            pvars[pk] = (var, lo, hi)

        # 线区：显隐 / 线宽 / 颜色
        lframe = tk.LabelFrame(body, text="指标线 / 线宽 / 颜色", bg=self.KL_BG, fg=dim,
                               font=("Microsoft YaHei", 10), padx=10, pady=8)
        lframe.pack(side="left", fill="both", expand=True)
        lvars, color_buf = {}, {}
        for lk, lab in lschema.items():
            lc = cfg["lines"].get(lk, {"show": True, "color": "#e8eef7", "width": 1})
            row = tk.Frame(lframe, bg=self.KL_BG)
            row.pack(fill="x", pady=4)
            show_v = tk.BooleanVar(value=bool(lc.get("show", True)))
            tk.Checkbutton(row, variable=show_v, bg=self.KL_BG, fg=fg, selectcolor=dk,
                           activebackground=self.KL_BG).pack(side="left")
            tk.Label(row, text=lab, bg=self.KL_BG, fg=fg, width=6, anchor="w").pack(side="left")
            w_v = tk.StringVar(value=str(lc.get("width", 1)))
            tk.Spinbox(row, from_=1, to=6, textvariable=w_v, width=4, bg=dk, fg=fg,
                       buttonbackground=dk, relief="flat", justify="center").pack(side="left", padx=6)
            color_buf[lk] = lc.get("color", "#e8eef7")
            swatch = tk.Button(row, bg=color_buf[lk], width=4, relief="flat", bd=1)

            def _pick(lk=lk, sw=swatch):
                ch = colorchooser.askcolor(color=color_buf[lk], parent=dlg)
                if ch and ch[1]:
                    color_buf[lk] = ch[1]
                    sw.configure(bg=ch[1])
            swatch.configure(command=_pick)
            swatch.pack(side="left", padx=6)
            lvars[lk] = (show_v, w_v)

        def apply_changes():
            for pk, (var, lo, hi) in pvars.items():
                try:
                    val = int(float(var.get()))
                    cfg["params"][pk] = max(lo, min(hi, val))
                except Exception:
                    pass
            for lk, (show_v, w_v) in lvars.items():
                cfg["lines"].setdefault(lk, {"show": True, "color": "#e8eef7", "width": 1})
                cfg["lines"][lk]["show"] = bool(show_v.get())
                try:
                    cfg["lines"][lk]["width"] = max(1, int(float(w_v.get())))
                except Exception:
                    pass
                cfg["lines"][lk]["color"] = color_buf[lk]
            self.kl_draw()

        def restore_default():
            dflt = self._kl_default_subcfg()[key]
            cfg["params"] = dict(dflt["params"])
            cfg["lines"] = {k: dict(v) for k, v in dflt["lines"].items()}
            dlg.destroy()
            self._kl_open_sub_config(key)

        btns = tk.Frame(dlg, bg=self.KL_BG)
        btns.pack(fill="x", padx=12, pady=(0, 10))
        tk.Button(btns, text="恢复默认", bg=dk, fg=dim, relief="flat", padx=10,
                  command=restore_default).pack(side="left")
        tk.Button(btns, text="应用全部周期", bg=dk, fg=dim, relief="flat", padx=10,
                  command=apply_changes).pack(side="right", padx=(8, 0))
        tk.Button(btns, text="应用当前周期", bg="#2b6cb0", fg="#ffffff", relief="flat",
                  padx=14, command=lambda: (apply_changes(), dlg.destroy())).pack(side="right")

    def _kl_pat_draw(self, c, seg, start, px, py, top, main_b, per):
        """v150：画形态符号 + 中文名（卖=青绿、买=橙红；只标最近 60 根）。
        label=True 主形态：三角 + 9号中文标签 + 彩色边框 + 引线；label=False 弱形态：
        mark 字符 + 8号中文标签 + 暗灰边框，同样上图写名、仅样式弱化。
        同根多条：主形态写标签，其余各画小符号并左右错位，不再整根跳过。图形 item 登记到
        self._kl_pat_hit 供单击弹释义。"""
        if per != "day":
            return
        pats = self._kl_patterns()
        if not pats:
            return
        nseg = len(seg)
        vis = [p for p in pats if start <= p["k"] < start + nseg
               and p["k"] >= start + nseg - 60]
        if not vis:
            return
        byk = {}
        for p in vis:
            byk.setdefault(p["k"], []).append(p)
        sell_c, buy_c = "#00d084", "#ff7a45"
        used_x = []
        self._kl_pat_hit = {}

        def _reg(item_id, p):
            try:
                self._kl_pat_hit[item_id] = p
            except Exception:
                pass

        for k in sorted(byk, reverse=True):        # 新信号优先占位
            plist = sorted(byk[k], key=lambda x: -x["prio"])
            kk = k - start
            r = seg.iloc[kk]
            x = px(kk)
            for idx, p in enumerate(plist):
                col = sell_c if p["side"] == "sell" else buy_c
                weak = not p["label"]
                dx = 0 if idx == 0 else (6 if idx % 2 else -6)   # 同根多条错位防叠
                xx = x + dx
                if p["side"] == "sell":
                    tip = max(top + 8, py(float(r["high"])) - 6)
                else:
                    tip = min(main_b - 8, py(float(r["low"])) + 6)
                # 符号：主形态画三角，弱形态画 mark 字符
                if p["label"]:
                    if p["side"] == "sell":
                        sym_item = c.create_polygon(xx, tip - 7, xx - 3.5, tip, xx + 3.5, tip,
                                                    fill=col, outline="")
                    else:
                        sym_item = c.create_polygon(xx, tip + 7, xx - 3.5, tip, xx + 3.5, tip,
                                                    fill=col, outline="")
                else:
                    sym = p.get("mark") or ("◇" if p["side"] == "sell" else "◆")
                    sym_item = c.create_text(xx, tip, text=sym, anchor="center",
                                              fill=col, font=("Microsoft YaHei", 8, "bold"), tags="pat")
                _reg(sym_item, p)
                if any(abs(xx - ux) < 58 for ux in used_x):   # 文字防重叠
                    continue
                ty = tip - 10 if p["side"] == "sell" else tip + 10
                if p["side"] == "sell" and ty < top + 26:
                    ty = top + 26          # 贴顶时下压，底框保证可读
                used_x.append(xx)
                fsz = 8 if weak else 9
                idt = c.create_text(xx, ty, text=p["name"],
                                     anchor="s" if p["side"] == "sell" else "n",
                                     fill=col, font=("Microsoft YaHei", fsz), tags="pat")
                _reg(idt, p)
                try:
                    x1, y1, x2, y2 = c.bbox(idt)
                    outline = "#3a4350" if weak else col
                    bg = c.create_rectangle(x1 - 3, y1 - 1, x2 + 3, y2 + 1,
                                            fill="#12161c", outline=outline, width=1, tags="pat")
                    c.tag_lower(bg, idt)
                    _reg(bg, p)
                except Exception:
                    pass
                c.create_line(xx, ty + (-3 if p["side"] == "sell" else 3), xx, tip,
                              fill="#4a5568", tags="pat")

    def _kl_bar_at(self, x):
        lay = self._kl_layout
        if not lay or len(lay["seg"]) == 0:
            return None
        # v219：与 snap 一致按最近根取并 clamp 到首尾，右缘/左缘点击不再判越界丢十字
        k = round((x - lay["L"]) / lay["step"] - 0.5)
        return max(0, min(len(lay["seg"]) - 1, k))

    def _kl_bar_snap(self, x):
        """v212：把鼠标 x 吸附到最近一根 K 线（含柱间空隙），返回视图内最近的 k；无布局返回 None。"""
        lay = self._kl_layout
        if not lay or len(lay["seg"]) == 0:
            return None
        k = round((x - lay["L"]) / lay["step"] - 0.5)
        return max(0, min(len(lay["seg"]) - 1, k))

    def _kl_cross(self, x, y=None, snap=None):
        snap = getattr(self, "_kl_snap", False) if snap is None else snap
        c = self.kl_canvas
        c.delete("cross")
        lay = self._kl_layout
        if lay is None:
            return
        if lay.get("per") == "minute":
            return
        if x is None:
            self._kl_cross_x = self._kl_cross_y = None
            self._kl_render_titles(None)
            return
        self._kl_cross_x, self._kl_cross_y = x, y
        k = self._kl_bar_at(x)
        if k is None:
            self._kl_render_titles(None)
            return
        seg = lay["seg"]
        r = seg.iloc[k]
        self._kl_render_titles(k)
        gi = lay["start"] + k
        cx = lay["px"](k)
        o_k = float(r["open"]); cl_k = float(r["close"])
        body_top = max(o_k, cl_k)   # v214：实体（蜡烛矩形）上沿
        # 竖线穿过主图与各动态副图栏
        span = [(lay["top"], lay["main_b"])]
        for _k, _pt, _pb in lay.get("sub_panels", []):
            span.append((_pt, _pb))
        for y1, y2 in span:
            c.create_line(cx, y1, cx, y2, fill="#5c6675", dash=(2, 2), tags="cross")
        # v224：右轴只保留横线对应的一个价格块（删掉独立收盘价黄块，避免两个数值叠显）。
        # v225：cross_price 记录横线当前指示价，与悬浮框"数值"项同步。
        pmin, pmax = lay["pmin"], lay["pmax"]
        cross_price = cl_k
        if snap:
            # 吸附态：横线钉选中根实体上沿，绿色上沿价格块
            y_body = lay["py"](body_top)
            cross_price = body_top
            if lay["top"] <= y_body <= lay["main_b"]:
                c.create_line(lay["L"], y_body, lay["R"], y_body, fill="#5c6675", dash=(2, 2),
                              tags="cross")
                c.create_rectangle(lay["R"], y_body - 7, lay["W"] - 2, y_body + 7,
                                   fill="#2a3242", outline="#5c6675", tags="cross")
                c.create_text(lay["R"] + 4, y_body, anchor="w", text=f"{body_top:.2f}",
                              fill="#7ee787", font=("Consolas", 8), tags="cross")
        else:
            # 自由态：横线跟随鼠标 Y，右轴反算该 Y 对应价格，浅色单块
            hy = y if (y is not None and lay["top"] <= y <= lay["main_b"]) else (lay["top"] + lay["main_b"]) // 2
            price_y = pmin + (lay["main_b"] - hy) / (lay["main_b"] - lay["top"]) * (pmax - pmin)
            cross_price = price_y
            c.create_line(lay["L"], hy, lay["R"], hy, fill="#5c6675", dash=(2, 2), tags="cross")
            c.create_rectangle(lay["R"], hy - 7, lay["W"] - 2, hy + 7,
                               fill="#2a3242", outline="#5c6675", tags="cross")
            c.create_text(lay["R"] + 4, hy, anchor="w", text=f"{price_y:.2f}",
                          fill=self.KL_TEXT, font=("Consolas", 8), tags="cross")
        self._kl_cross_price = cross_price   # v225：横线指示价，与悬浮框"数值"项同步
        # 日期标签贴底（v216：附星期几）
        def _weekday(s):
            try:
                dt = datetime.datetime.strptime(str(s)[:10], "%Y-%m-%d")
                return "星期" + "一二三四五六日"[dt.weekday()]
            except Exception:
                return ""
        _date_s = str(r["date"])[:10]
        _date_fmt = _date_s.replace("-", "/")
        _wd = _weekday(_date_s)
        mid_l = (lay["L"] + lay["R"]) / 2
        anchor = "center"
        tx = cx
        if cx > lay["R"] - 60:
            tx, anchor = lay["R"] - 4, "e"
        elif cx < lay["L"] + 60:
            tx, anchor = lay["L"] + 4, "w"
        c.create_text(tx, lay["H"] - 2, anchor="s", text=f"{_date_fmt} {_wd}",
                      fill="#ffd75e", font=("Consolas", 9), tags="cross")
        # ── v216：悬浮信息框（仿同花顺两列多行；盘后量/额本地无源已去掉；形态标签保留）──
        qrt = getattr(self, "_kl_quote", None) or {}
        rt_note = getattr(self, "_kl_rt_note", "") or ""
        is_rt = (k == len(seg) - 1) and ("盘中" in rt_note) and \
            qrt and str(qrt.get("date")) == str(r["date"])
        up_c, dn_c = self._kl_colors()
        text, dim = self.KL_TEXT, self.KL_DIM
        rows = []
        try:
            o_k = float(r["open"]); hi_k = float(r["high"])
            lo_k = float(r["low"]); cl_k = float(r["close"])
            pct_k = float(r["pct"]) if r["pct"] == r["pct"] else 0.0
            # 昨收：可见段上一根收盘，兜底实时报价 prev_close
            if k > 0:
                prev_k = float(seg.iloc[k - 1]["close"])
            else:
                prev_k = float(qrt.get("prev_close") or cl_k)
            amp_k = (hi_k - lo_k) / prev_k * 100 if prev_k else 0.0
            vol_hand = float(r["volume"]) / 100.0            # 股 → 手
            amt_wan = float(r["amount"]) / 1e4               # 元 → 万元
            turn_k = r.get("turnover")
            try:
                turn_k = float(turn_k) * 100 if turn_k == turn_k else 0.0
            except Exception:
                turn_k = 0.0
            first_close = lay.get("first_close")
            chg_first = (cl_k / first_close - 1) * 100 if first_close else None
            pcol = up_c if pct_k >= 0 else dn_c
            yel = "#ffd75e"
            rows.append(("数值", f"{cross_price:.2f}", yel))
            rows.append(("开盘", f"{o_k:.2f}", text))
            rows.append(("收盘", f"{cl_k:.2f}", text))
            rows.append(("最高", f"{hi_k:.2f}", text))
            rows.append(("最低", f"{lo_k:.2f}", text))
            rows.append(("涨幅", f"{pct_k:+.2f}%", pcol))
            rows.append(("振幅", f"{amp_k:.2f}%", text))
            rows.append(("成交量", f"{vol_hand:,.2f}", yel))
            rows.append(("成交额", f"{amt_wan:,.2f}万", text))
            rows.append(("换手率", f"{turn_k:.2f}%", yel))
            rows.append(("K线状态", "--", dim))
            if chg_first is not None:
                ccol = up_c if chg_first >= 0 else dn_c
                rows.append(("至今涨幅", f"{chg_first:+.2f}%", ccol))
        except Exception:
            rows = [("数值", str(r["close"]), text)]
        # v56：悬停显示该根的 K 线形态；v149 附首条形态简述
        ptxt, pbrief = "", ""
        try:
            if lay.get("per", "day") == "day":
                hitp = [p for p in self._kl_patterns() if p["k"] == lay["start"] + k]
                if hitp:
                    names = [f"{p['name']}{'↓' if p['side'] == 'sell' else '↑'}"
                             for p in hitp]
                    ptxt = "、".join(names[:2])
                    pbrief = str(hitp[0].get("brief", ""))[:16]
        except Exception:
            ptxt, pbrief = "", ""
        # v218：框宽/行高/字号对齐样板；半透深衬底压住下方 K 线/均线，保证文字不叠糊；高度自适应（不加滚动条）
        WBOX = 210
        ROW = 20
        HEAD = 30
        extra = (1 if ptxt else 0) + (1 if pbrief else 0)
        hbox = HEAD + len(rows) * ROW + extra * ROW - 6
        # v222：信息框直接贴画布对侧边缘，与光标分居两侧，绝不压视线——光标在左半→框贴最右，
        # 光标在右半→框贴最左；不再从光标旁留小间距，避免框紧贴十字挡住 K 线。
        _L, _R = lay["L"], lay["R"]
        _midx = (_L + _R) / 2
        if x is not None and x < _midx:
            mx = _R - WBOX          # 光标在左，视线在左，框贴最右边缘
        else:
            mx = _L                 # 光标在右（或无坐标），框贴最左边缘
        mx = max(_L, min(_R - WBOX, mx))
        my = (y + 16 if y else lay["top"] + 8)
        my = max(lay["top"] + 4, min(my, lay["main_b"] - hbox - 4))
        # v221：衬底再压暗一档贴近背景（#10131a），比 v220 更通透，但仍留底色压住 K 线保证可读
        c.create_rectangle(mx, my, mx + WBOX, my + hbox, fill="#10131a",
                           outline="#3a4350", width=1, tags="cross")
        # 日期/星期首行（标题）
        c.create_text(mx + 10, my + 7, anchor="nw",
                      text=f"{_date_fmt} {_wd}", fill="#ffd75e",
                      font=("Microsoft YaHei", 11, "bold"), tags="cross")
        ry = my + HEAD
        for lab, val, vcol in rows:
            c.create_text(mx + 10, ry, anchor="nw", text=lab, fill=dim,
                          font=("Microsoft YaHei", 10), tags="cross")
            c.create_text(mx + 104, ry, anchor="nw", text=val, fill=vcol,
                          font=("Consolas", 10, "bold"), tags="cross")
            ry += ROW
        if ptxt:
            c.create_text(mx + 10, ry, anchor="nw", text="形态：" + ptxt, fill="#7ee787",
                          font=("Microsoft YaHei", 9), tags="cross")
            ry += ROW
        if pbrief:
            c.create_text(mx + 10, ry, anchor="nw", text=pbrief, fill="#8a94a6",
                          font=("Microsoft YaHei", 9), tags="cross")

    def kl_hover(self, event):
        if self._kl_period == "minute":
            return
        # v210：十字只由单击左键产生/消除；未锁定时移动鼠标不自动出十字，锁定态下才跟随挪动换锚点
        if self._kl_lock is not None:
            self._kl_snap = False   # v224：移动鼠标走自由态，横线跟随鼠标 Y
            lay = self._kl_layout
            k = self._kl_bar_snap(event.x)
            if lay is not None and k is not None:
                cx = lay["L"] + (k + 0.5) * lay["step"]
                self._kl_cross(cx, event.y)
                self._kl_lock = (cx, event.y)
                self._kl_anchor_idx = lay["start"] + k
                self._kl_anchor_px = cx
            else:
                self._kl_cross(event.x, event.y)
                self._kl_lock = (event.x, event.y)

    def _kl_on_leave(self, event):
        # v209：未锁定时离开画布才清十字；锁定态保留十字不被清除
        if self._kl_lock is None:
            self._kl_cross(None)

    def kl_press(self, event):
        self._kl_drag_x = event.x
        self._kl_press_at = (event.x, event.y)
        self._kl_moved = False

    def kl_drag(self, event):
        lay = self._kl_layout
        d = self._kl_df
        if not lay or d is None or self._kl_period == "minute" or not hasattr(self, "_kl_drag_x"):
            return
        dx = event.x - self._kl_drag_x
        if abs(dx) > 4:
            self._kl_moved = True
            self._kl_lock = None
            self._kl_anchor_idx = None
            self._kl_anchor_px = None
            self._kl_cross_x = self._kl_cross_y = None
        bars = int(dx / max(1e-6, lay["step"]))
        if not bars:
            return
        cur = len(d) - 1 if self._kl_end is None else self._kl_end
        new_end = max(min(len(d) - 1, cur - bars), max(10, (self._kl_n or 250)) - 1)
        if new_end != self._kl_end:
            self._kl_end = new_end
            self._kl_drag_x = event.x
            self.kl_draw()

    def _kl_pat_hit_at(self, x, y):
        """v149：单击命中形态标签/小符号则弹释义，返回 True；否则 False。"""
        hit = getattr(self, "_kl_pat_hit", None)
        if not hit:
            return False
        c = self.kl_canvas
        try:
            ids = c.find_overlapping(x - 6, y - 8, x + 6, y + 8)
        except Exception:
            ids = ()
        for iid in ids:
            p = hit.get(iid)
            if p:
                self._show_pattern_help(p["name"])
                return True
        try:
            near = c.find_closest(x, y)
            if near and hit.get(near[0]):
                self._show_pattern_help(hit[near[0]]["name"])
                return True
        except Exception:
            pass
        return False

    def _kl_on_release(self, event=None):
        moved = getattr(self, "_kl_moved", False)
        self._kl_drag_x = None
        if moved or event is None:
            return
        # v202：单击齿轮 → 打开指标参数设置，不改动十字锁定
        if self._kl_gear_hit_at(event.x, event.y):
            return
        # v149：单击命中形态图形 → 弹释义，不改动十字锁定
        if self._kl_pat_hit_at(event.x, event.y):
            return
        # 单击锁定/解锁十字（v211：锁定时记下锚点整票索引，缩放全程以此为准；
        # v212：解锁一并清残留十字坐标，避免重绘后十字复现；锁定吸附最近根而非要求精确命中柱心）
        if self._kl_lock:
            self._kl_lock = None
            self._kl_anchor_idx = None
            self._kl_anchor_px = None
            self._kl_cross_x = self._kl_cross_y = None
            self._kl_snap = False
        else:
            lay = self._kl_layout
            k = self._kl_bar_snap(event.x)
            if lay is not None and k is not None:
                cx = lay["L"] + (k + 0.5) * lay["step"]
                self._kl_anchor_idx = lay["start"] + k
                self._kl_anchor_px = cx
                self._kl_lock = (cx, event.y)
                self._kl_cross_x, self._kl_cross_y = cx, event.y
                self._kl_snap = False   # v224：单击建立十字为自由态，横线不吸附上沿
            else:
                self._kl_lock = None
                self._kl_anchor_idx = None
                self._kl_anchor_px = None
                self._kl_cross_x = self._kl_cross_y = None
        self.kl_draw()

    def _kl_key_guard(self):
        """日K页快捷键守卫：无键盘精灵弹层、焦点不在录入控件、有K线数据、非分时。"""
        try:
            if getattr(self, "_lookup_win", None) is not None and self._lookup_win.winfo_exists():
                return False
            if self._kl_df is None or self._kl_period == "minute":
                return False
            if str(self.nb.select()) != str(self.tab_kline):
                return False
            f = self.root.focus_get()
            if f is not None:
                cls = f.winfo_class()
                if cls in ("Entry", "TEntry", "Combobox", "TCombobox", "Text",
                           "Spinbox", "TSpinbox"):
                    return False
            return True
        except Exception:
            return False

    def _kl_cur_table(self):
        raw = self._kl_df
        if self._kl_period in ("week", "month"):
            return self._kl_agg(raw, self._kl_period)
        return raw

    def _kl_page(self, direction):
        """v220：Ctrl+滚轮翻页，窗口平移一屏；direction +1 向更新(右)，-1 向历史(左)。"""
        cur_d = self._kl_cur_table()
        cur_len = len(cur_d)
        n_view = max(10, min(self._kl_n or 250, cur_len))
        cur_end = cur_len - 1 if self._kl_end is None else self._kl_end
        new_end = max(n_view - 1, min(cur_len - 1, cur_end + direction * n_view))
        self._kl_end = new_end
        self._kl_lock = None
        self._kl_anchor_idx = None
        self._kl_anchor_px = None
        self._kl_cross_x = self._kl_cross_y = None
        self._kl_snap = False
        self.kl_draw()

    def _kl_zoom_key(self, zoom_in):
        """上下键缩放：zoom_in=True 放大(根数减少)，False 缩小；复用滚轮锚点缩放逻辑。"""
        ev = lambda: None
        ev.delta = 120 if zoom_in else -120
        ev.state = 0
        self.kl_wheel(ev)

    def _kl_move_cursor(self, step):
        """左右键移动锁定十字光标一根；未锁定时先在当前视图末根建立锁定。"""
        lay = self._kl_layout
        cur_d = self._kl_cur_table()
        cur_len = len(cur_d)
        if self._kl_anchor_idx is None:
            aidx = lay["start"] + (len(lay["seg"]) - 1) if lay is not None else cur_len - 1
        else:
            aidx = self._kl_anchor_idx
        aidx = max(0, min(cur_len - 1, aidx + step))
        # 锚点移出当前可见窗口时，平移窗口跟上
        if lay is not None and not (lay["start"] <= aidx <= lay["end"]):
            self._kl_end = aidx
            self.kl_draw()
            lay = self._kl_layout
        if lay is not None:
            kk = max(0, min(len(lay["seg"]) - 1, aidx - lay["start"]))
            apx = lay["L"] + (kk + 0.5) * lay["step"]
            cy = (lay["main_b"] + lay["top"]) // 2
        else:
            apx, cy = None, None
        self._kl_anchor_idx = aidx
        self._kl_anchor_px = apx
        self._kl_lock = (apx, cy)
        self._kl_cross_x, self._kl_cross_y = apx, cy
        self._kl_snap = True   # v224：方向键移动后横线吸附实体上沿
        self.kl_draw()

    def _kl_arrow_key(self, event):
        """v220：Up/Down 缩放，Left/Right 移动十字光标；守卫通过才劫持。"""
        if not self._kl_key_guard():
            return
        sym = event.keysym
        if sym == "Up":
            self._kl_zoom_key(True)
        elif sym == "Down":
            self._kl_zoom_key(False)
        elif sym == "Left":
            self._kl_move_cursor(-1)
        elif sym == "Right":
            self._kl_move_cursor(1)
        else:
            return
        return "break"

    def _ctrl_sources(self, event=None):
        """返回 (是否按住, [字典, state掩码, 物理态] 三路结果)，便于诊断 Ctrl+滚轮翻页。"""
        d_dict = bool(getattr(self, "_ctrl_down", False))
        d_state = False
        try:
            d_state = bool(getattr(event, "state", 0) & 4)
        except Exception:
            d_state = False
        d_async = False
        try:
            import ctypes
            if not hasattr(self, "_gaks") or self._gaks is None:
                _g = ctypes.windll.user32.GetAsyncKeyState
                _g.restype = ctypes.c_short
                _g.argtypes = [ctypes.c_int]
                self._gaks = _g
            d_async = bool(self._gaks(0x11) & 0x8000)  # VK_CONTROL 物理按下
        except Exception:
            d_async = False
        return (d_dict or d_state or d_async), (d_dict, d_state, d_async)

    def _ctrl_held(self, event=None):
        return self._ctrl_sources(event)[0]

    def kl_wheel(self, event):
        raw = self._kl_df
        if raw is None or self._kl_period == "minute":
            return
        # v221：Ctrl+滚轮 = 左右翻页（平移一屏）；普通滚轮仍按锚点缩放
        held, src = self._ctrl_sources(event)
        if getattr(self, "_kl_dbg_wheel", False):
            self._wheel_dbg_n = getattr(self, "_wheel_dbg_n", 0) + 1
            if self._wheel_dbg_n <= 6:
                try:
                    self.log_line(f"[滚轮诊断] state={getattr(event, 'state', None)} "
                                  f"delta={getattr(event, 'delta', None)} 字典={src[0]} "
                                  f"state位={src[1]} 物理={src[2]} 判定翻个股={held}")
                except Exception:
                    pass
        if held:
            # v225：Ctrl+滚轮 = 上一只/下一只个股（等同 PageUp/PageDown），不再平移 K 线时间轴
            self._kl_watch_nav(1 if event.delta < 0 else -1)
            return
        # v215：周/月线同样按锁定锚点缩放；锚点索引对当前周期表（日=原表，周/月=聚合表）校验
        per = self._kl_period
        cur_d = self._kl_agg(raw, per) if per in ("week", "month") else raw
        cur_len = len(cur_d)
        # v210：连续比例缩放（每格根数 ×0.9 放大 / ×1.1 缩小），避免固定大步长造成的阶跃跳变、忽大忽小
        cur_n = self._kl_n or 250
        if event.delta > 0:
            n0 = max(10, min(cur_len, round(cur_n * 0.9)))
        else:
            n0 = min(cur_len, round(cur_n * 1.1))
        # v211：锚点取记忆的整票索引；索引越界/无锚点才整体末根缩放。
        # v214：锚点屏幕像素钉死（_kl_anchor_px），窗口起点由 kl_draw 按该像素反推；
        # 某侧数据不够就留白，不强行铺满、不把锚点挤偏，缩放全程十字竖线不离开鼠标位置。
        anchor = None
        idx = self._kl_anchor_idx
        if idx is not None and 0 <= idx < cur_len:
            anchor = idx
        apx = self._kl_anchor_px
        old_y = self._kl_lock[1] if self._kl_lock else None
        if anchor is None:
            self._kl_n = n0
            self._kl_end = cur_len - 1
            self._kl_lock = None
            self._kl_anchor_idx = None
            self._kl_anchor_px = None
            self._kl_cross_x = self._kl_cross_y = None
            self._kl_snap = False
        else:
            self._kl_n = n0
            self._kl_snap = True   # v224：滚轮缩放后横线吸附到实体上沿
            # 窗口位置不在此 clamp 反推；kl_draw 依据 anchor_px 反推 start_f，越界侧留白
        self.kl_draw()
        if anchor is not None and apx is not None:
            lay2 = getattr(self, "_kl_layout", None)
            cy = old_y
            if lay2 and cy is None:
                cy = (lay2.get("main_b", 120) + lay2.get("top", 26)) // 2
            self._kl_lock = (apx, cy)
            self._kl_anchor_px = apx
            self._kl_cross_x, self._kl_cross_y = apx, cy
        else:
            self._kl_lock = None
            self._kl_anchor_idx = None
            self._kl_anchor_px = None

    def _kl_reset_view(self):
        """v211：恢复默认视图——回到默认根数、末根定位，并清除锁定十字与锚点。"""
        self._kl_n = 250
        self._kl_end = None
        self._kl_lock = None
        self._kl_anchor_idx = None
        self._kl_anchor_px = None
        self._kl_cross_x = self._kl_cross_y = None
        self._kl_snap = False
        self.kl_draw()

    # ---- 实时行情（v96：打开个股自动判断，无手动开关；非盘中停止轮询） ----
    def _kl_reschedule_rt(self, ms):
        """统一排下一次实时轮询：先 cancel 旧 job，再按间隔 after。"""
        try:
            if self._kl_rt_job:
                self.root.after_cancel(self._kl_rt_job)
        except Exception:
            pass
        self._kl_rt_job = self.root.after(ms, self._kl_rt_tick)

    def _kl_rt_tick(self):
        try:
            if self._kl_rt_job:
                self.root.after_cancel(self._kl_rt_job)
        except Exception:
            pass
        self._kl_rt_job = None
        if self._kl_df is None:
            return
        c6 = getattr(self, "_kl_c6", "")
        if not c6:
            return
        gen = getattr(self, "_kl_gen", 0)
        threading.Thread(target=self._kl_rt_worker, args=(c6, gen), daemon=True).start()
        # 兜底 5 秒：若回包丢失不至于永久停摆；正常回包后由 _kl_apply_rt 重排
        self._kl_rt_job = self.root.after(5000, self._kl_rt_tick)

    def _kl_rt_worker(self, c6, gen):
        q, err, frt = None, "", None
        try:
            import realtime_quote_v3 as rq
            if not rq.market_open():
                self.queue.put(("kl_rt", (gen, c6, None, "closed", None)))
                return
            q, err = rq.get(c6)
            # v141：盘中顺带取东财当日累计主力资金（仅内存 + 独立快照，不回写历史库）
            if q:
                try:
                    import fund_rt_em_v2 as fr
                    frt, _ = fr.get_rt_fund(c6)
                except Exception:
                    frt = None
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        self.queue.put(("kl_rt", (gen, c6, q, err, frt)))

    def _kl_apply_rt(self, gen, c6, q, err, frt=None):
        if gen != getattr(self, "_kl_gen", 0):
            return
        if c6 != getattr(self, "_kl_c6", "") or self._kl_df is None:
            return
        if not q:
            if err == "closed":
                # v142：只有真正非盘中(closed)才清盘中临时资金，当天柱回退历史库口径；
                # 报价瞬时失败保留上一笔盘中资金，不随单轮断连清空，避免当天柱来回闪烁
                self._kl_fund_rt = None
                # v140：进入午休/非盘中时把上午拼出的当天 bar 立刻落盘一次，锁住上午快照，
                # 避免切票/重载/重开后当天 bar 丢失（历史票在 _kl_save_today 日期守卫内自动跳过）
                self._kl_save_today()
                # v128：非盘中不永久停轮询——30 秒后重判一次 market_open，
                # 进入盘中自动恢复 5 秒实时拼接（盘前/午休载入的票到点自动刷新）
                self._kl_rt_note = "历史数据（非交易时段，收盘价为准）"
                self._kl_reschedule_rt(self.KL_RT_REOPEN_INTERVAL)
            else:
                self._kl_rt_note = f"实时失败：{err[:30]}"
                self._kl_reschedule_rt(5000)
            self._kl_update_info()
            return
        try:
            import kline_ind_v1 as ki
            d = self._kl_df
            last = d.iloc[-1]
            for _c in ("pct_chg", "turnover"):
                if _c not in d.columns:
                    d[_c] = float("nan")
            if q["date"] == last["date"]:
                i = len(d) - 1
                d.at[i, "close"] = q["price"]
                d.at[i, "high"] = max(float(last["high"]), q["high"])
                d.at[i, "low"] = min(float(last["low"]), q["low"]) if q["low"] else last["low"]
                d.at[i, "volume"] = q["volume"]
                d.at[i, "amount"] = q["amount"]
                # v106：盘中临时行不沿用昨收日旧换手率；涨幅同步写落盘列 pct_chg（与内存 pct 对齐）
                d.at[i, "turnover"] = float("nan")
                if q["prev_close"]:
                    _pct = (q["price"] / q["prev_close"] - 1) * 100
                    d.at[i, "pct"] = _pct
                    d.at[i, "pct_chg"] = _pct
            elif q["date"] > last["date"]:
                row = last.copy()
                row["date"] = q["date"]
                # 字段保护：接口 open/high/low 返 0 时不用瞬时价顶替开盘，
                # 开盘缺省回昨收，高低按开盘价与现价包络，避免虚拟价污染当日 bar
                oc = q["open"] if q["open"] else (q["prev_close"] or q["price"])
                hi = q["high"] if q["high"] else max(oc, q["price"])
                lo = q["low"] if q["low"] else min(oc, q["price"])
                row["open"] = oc
                row["high"] = hi
                row["low"] = lo
                row["close"] = q["price"]
                row["volume"] = q["volume"]
                row["amount"] = q["amount"]
                _pct = (q["price"] / q["prev_close"] - 1) * 100 if q["prev_close"] else 0
                row["pct"] = _pct
                row["pct_chg"] = _pct
                # v106：新一日临时行换手率留空，不 copy 昨收日旧值；收盘正式行回库后由源端覆盖
                row["turnover"] = float("nan")
                d = pd.concat([d, pd.DataFrame([row])], ignore_index=True)
            self._kl_df = ki.indicators(d)
            if self._kl_end is not None and self._kl_end >= len(self._kl_df) - 2:
                self._kl_end = len(self._kl_df) - 1
            self._kl_quote = q
            self._kl_quote_pending = False
            self._kl_quote_retried = False
            self._kl_rt_note = f"盘中 {q['time']}  {q['price']:.2f}"
            # v141：盘中东财当日资金仅内存保留 + 独立快照，不回写 out\fund_flow 历史库
            _today = datetime.datetime.now().strftime("%Y-%m-%d")
            if frt and str(frt.get("date")) == _today:
                self._kl_fund_rt = frt
                try:
                    import fund_rt_em_v2 as fr
                    fr.save_snapshot(c6, frt)
                except Exception:
                    pass
            elif frt is None:
                # v142：本轮接口没返回（断连/空序列），保留上一轮内存值，不抹掉，
                # 当天柱与今日值停在上一笔，避免每轮成败来回闪烁；下一轮成功再覆盖
                pass
            else:
                # frt 日期不是今天（跨日/脏数据）：清掉旧的当日临时值
                self._kl_fund_rt = None
        except Exception as e:
            self._kl_rt_note = f"实时更新失败：{type(e).__name__}"
        self._kl_update_info()
        self.kl_draw()
        self._kl_paint_signals(self._kl_sig_items())
        self._kl_reschedule_rt(5000)

    def _build_status(self):
        # 底部状态栏已取消（进度条和「保存本次结果」按钮都不再显示）。
        # 进度条 / 状态文字对象仍然建出来但不 pack，其它地方照常 set，不影响运行。
        self.progress = ttk.Progressbar(self.root, mode="determinate", maximum=100)
        self.status_var = tk.StringVar(value="就绪")
        self.btn_save = None

    @staticmethod
    def _work_area():
        """返回屏幕工作区 (x, y, w, h)，拿不到则返回 None"""
        try:
            import ctypes
            from ctypes import wintypes
            r = wintypes.RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)
            if ok and r.right - r.left > 400 and r.bottom - r.top > 300:
                return r.left, r.top, r.right - r.left, r.bottom - r.top
        except Exception:
            pass
        return None

    def _fit_window(self):
        """窗口真正布局完后再校正：超出工作区就压缩条件面板并夹回屏幕内（含标题栏 45px）"""
        try:
            self.root.update_idletasks()
            wa = self._work_area()
            if wa is None:
                return
            wx, wy, ww, wh = wa
            avail = wh - 56
            # v59：条件面板已搬进独立窗口，主窗口不再需要压缩条件区
            w = min(self.root.winfo_reqwidth(), ww - 30)
            h = min(self.root.winfo_reqheight(), avail)
            self.root.geometry("%dx%d+%d+%d" % (w, h, wx,
                                                wy + max(0, (wh - h) // 2 - 8)))
        except Exception:
            pass

    # ---------- 通用 ----------
    def set_export_state(self, flag):
        """保存自选按钮随当前结果启用/禁用；导出清单按钮另按清单是否非空切换。"""
        b = getattr(self, "btn_export_top", None)
        if b is not None:
            try:
                b.configure(state=flag)
            except Exception:
                pass
        bv = getattr(self, "btn_verdict_top", None)
        if bv is not None:
            try:
                bv.configure(state=flag)
            except Exception:
                pass
        self._refresh_watch_export_state()

    def _refresh_watch_export_state(self):
        flag = "normal" if self._watchlist_read() else "disabled"
        for name in ("btn_ths_top", "btn_watch_export"):
            b = getattr(self, name, None)
            if b is not None:
                try:
                    b.configure(state=flag)
                except Exception:
                    pass

    def _set_all(self, flag):
        for enable, _, _ in self.cond_vars.values():
            enable.set(flag)
        if not flag:
            # v119：全部关闭时回撤兜底一并清零，不再按回撤剔除任何票
            self.ddcap_var.set("0")
            dsc = self._cond_scales.get("dd20", {}).get("ddcap")
            dsc_lbl = self._cond_scales.get("dd20", {}).get("ddcap_lbl")
            if dsc is not None:
                try:
                    dsc.set(0)
                except Exception:
                    pass
            if dsc_lbl is not None:
                try:
                    dsc_lbl.configure(text="0")
                except Exception:
                    pass
        self._refresh_cond_availability()
        self._on_cond_change()

    def _apply_defaults(self):
        """恢复默认（推荐）：按 COND_SPEC 的 default —— 勾选、上下限滑块、把手、
           显示标签一并回默认；日K 5 条保持关闭（含着大盘/资金这类一勾就容易 0 只的条件）"""
        defaults = {}
        for spec in COND_SPEC:
            defaults[spec["key"]] = {
                "on": bool(spec.get("default", True)),
                "lo": "" if spec.get("lo") is None else str(spec["lo"]),
                "hi": "" if spec.get("hi") is None else str(spec["hi"]),
            }
        self._apply_conds(defaults)
        # 回撤兜底回默认 -12.0，同步把手与显示标签
        self.ddcap_var.set("-12.0")
        dsc = self._cond_scales.get("dd20", {}).get("ddcap")
        dsc_lbl = self._cond_scales.get("dd20", {}).get("ddcap_lbl")
        try:
            if dsc is not None:
                dsc.set(-12.0)
            if dsc_lbl is not None:
                dsc_lbl.configure(text="-12.0")
        except (TypeError, ValueError):
            pass
        self._cond_source = "default"
        self._cond_profile_name = ""
        self._on_mode_change()
        self._on_cond_change()
        self.log_line(f"已恢复默认条件：共 {self._cond_on_count()} 条（日K 5 条默认关闭）")

    def _cond_on_count(self):
        n = sum(1 for en, _, _ in self.cond_vars.values() if en.get())
        kj = sum(1 for k in KJ_KEYS + ("idx_above",)
                 if k in self.cond_vars and self.cond_vars[k][0].get())
        return n, kj

    # ---------- 条件持久化（v61） ----------
    def _collect_conds(self):
        """当前每条条件快照：{key: {"on": bool, "lo": str, "hi": str}}"""
        out = {}
        for k, (en, lo_var, hi_var) in self.cond_vars.items():
            out[k] = {"on": bool(en.get()),
                      "lo": lo_var.get().strip(),
                      "hi": hi_var.get().strip()}
        return out

    def _collect_groups(self):
        """v178：OR 组归属 {key: 组名}；独立（空/「独立」）不留键。"""
        out = {}
        for k, v in self.cond_group_vars.items():
            g = _grp_norm(v.get())
            if g:
                out[k] = g
        return out

    def _apply_groups_weights(self, groups=None, weights=None):
        # v186：五组权重已移除；本函数只还原 OR 组归属，weights 参数忽略（旧档/模板兼容）。
        for k, v in self.cond_group_vars.items():
            g = _grp_norm((groups or {}).get(k, ""))
            v.set(g if g else GROUP_INDEP)

    def _apply_conds(self, conds):
        """按 {key: {on, lo, hi}} 还原条件控件；未知 key 忽略，缺字段回退默认阈值。"""
        if not isinstance(conds, dict):
            return
        self._nl_extra = {}   # v187：载入方案/模板时清掉上一轮 AI 扩展直筛
        self._nl_seq = {}     # v194：同步清掉上一轮序列派生条件
        self._all_market = False
        for spec in COND_SPEC:
            k = spec["key"]
            if k not in self.cond_vars:
                continue
            en, lo_var, hi_var = self.cond_vars[k]
            c = conds.get(k) or {}
            en.set(bool(c.get("on", spec.get("default", True))))
            lo_var.set("" if spec.get("lo") is None else str(spec["lo"]))
            hi_var.set("" if spec.get("hi") is None else str(spec["hi"]))
            if c.get("lo") not in (None, ""):
                lo_var.set(str(c["lo"]))
            if c.get("hi") not in (None, ""):
                hi_var.set(str(c["hi"]))
            scales = self._cond_scales.get(k, {})
            if "range" in scales:
                scales["range"].set_lo(lo_var.get())
                scales["range"].set_hi(hi_var.get())
            if "lo" in scales:
                try:
                    scales["lo"].set(float(lo_var.get()))
                    if "lo_lbl" in scales:
                        scales["lo_lbl"].configure(text=lo_var.get())
                except (TypeError, ValueError):
                    pass
            if "hi" in scales:
                try:
                    scales["hi"].set(float(hi_var.get()))
                except (TypeError, ValueError):
                    pass

    def _cond_state(self):
        return {
            "mode": self.mode_var.get(),
            "topn": self.topn_var.get(),
            "ddcap": self.ddcap_var.get(),
            "conds": self._collect_conds(),
            "groups": self._collect_groups(),
        }

    def _save_cond_state(self):
        # v124 起停用：不再自动落盘匿名记忆；方法体留档，仅历史兼容引用。
        try:
            with open(COND_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self._cond_state(), f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _apply_cond_state(self, st):
        """按保存的条件快照恢复（模式/回撤 + 各条 on/lo/hi）。
        兼容 v109 及更早旧档：只有 on 列表、没有 conds 时按列表恢复勾选，阈值用默认。"""
        if not isinstance(st, dict):
            return False
        self._restoring = True
        try:
            # v114：旧档里的 mode 字段忽略（两段式已取消）；ddcap 兜底阈值照常恢复
            if st.get("ddcap") not in (None, ""):
                self.ddcap_var.set(str(st["ddcap"]))
                # v120：兜底滑块把手与显示标签一并同步，避免只改后台数值
                dsc = self._cond_scales.get("dd20", {}).get("ddcap")
                dsc_lbl = self._cond_scales.get("dd20", {}).get("ddcap_lbl")
                try:
                    if dsc is not None:
                        dsc.set(float(st["ddcap"]))
                    if dsc_lbl is not None:
                        dsc_lbl.configure(text=str(st["ddcap"]))
                except (TypeError, ValueError):
                    pass
            conds = st.get("conds")
            if isinstance(conds, dict) and conds:
                self._apply_conds(conds)
            else:
                on = set(st.get("on") or [])   # 旧档：on 为 key 列表
                for spec in COND_SPEC:
                    k = spec["key"]
                    if k in self.cond_vars:
                        self.cond_vars[k][0].set(k in on)
            self._apply_groups_weights(st.get("groups"))
            # v195：还原方案里存的 AI 扩展直筛 / 序列派生条件（旧档无此字段按空兜底）
            self._nl_extra = dict(st.get("nl_extra") or {})
            self._nl_seq = dict(st.get("nl_seq") or {})
            # v236：还原 AI 输入框原话；旧档无该字段按空串兼容
            nl_text = str(st.get("nl_text") or "").strip()
            try:
                self.nl_var.set(nl_text)
            except Exception:
                pass
            # v236：按原话重判全市场意图（无界面勾选、无 extra/seq 且为全市场词时恢复标志）
            _n_on, _kj = self._cond_on_count()
            self._all_market = bool(nl_text) and _n_on <= 0 and not self._nl_extra \
                and not self._nl_seq and self._is_all_market_text(nl_text)
            self._on_mode_change()
            self._update_cond_summary()
            self._refresh_nl_state_label()
            self._refresh_cond_availability()
            self._restoring = False
            return True
        except Exception:
            self._restoring = False
            return False

    def _restore_cond_state(self):
        # v124 起停用：启动不再恢复匿名记忆；方法体留档，不再被界面调用。
        if not os.path.exists(COND_STATE_FILE):
            return
        try:
            with open(COND_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            return
        if self._apply_cond_state(st):
            self._cond_source = "memory"
            self._cond_profile_name = ""
            n, kj = self._cond_on_count()
            try:
                self.log_line(f"已恢复上次的选股条件：回撤兜底≤{self.ddcap_var.get()}%、"
                              f"已勾 {n} 条（其中日K {kj} 条）")
            except Exception:
                self._restore_note = f"已恢复上次的选股条件（{n} 条）"

    # ---------- v110 命名条件组合方案 ----------
    def _load_profiles(self):
        if not os.path.exists(COND_PROFILE_FILE):
            return []
        try:
            with open(COND_PROFILE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            profs = data.get("profiles") if isinstance(data, dict) else data
            return profs if isinstance(profs, list) else []
        except Exception:
            return []

    def _save_profiles(self, profiles):
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(COND_PROFILE_FILE, "w", encoding="utf-8") as f:
                json.dump({"profiles": profiles}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _profile_snapshot(self, name):
        return {
            "name": name,
            "saved_at": time.strftime("%Y-%m-%d %H:%M"),
            "mode": self.mode_var.get(),
            "ddcap": self.ddcap_var.get(),
            "conds": self._collect_conds(),
            "groups": self._collect_groups(),
            "nl_extra": dict(getattr(self, "_nl_extra", {}) or {}),
            "nl_seq": dict(getattr(self, "_nl_seq", {}) or {}),
            "nl_text": self.nl_var.get().strip(),   # v236：AI 输入框原话一并存档
        }

    def _profile_summary(self, p):
        """v235：把方案快照的 {on,lo,hi} 条件翻成中文摘要，供载入列表展示。"""
        parts = []
        conds = p.get("conds") or {}
        for spec in COND_SPEC:
            c = conds.get(spec["key"])
            if not isinstance(c, dict) or not c.get("on"):
                continue
            lo = str(c.get("lo", "")).strip()
            hi = str(c.get("hi", "")).strip()
            label = spec["label"]
            if lo and hi:
                parts.append(f"{label} {lo}~{hi}")
            elif hi:
                parts.append(f"{label} ≤{hi}")
            elif lo:
                parts.append(f"{label} ≥{lo}")
            else:
                parts.append(label)
        for _k, c in (p.get("nl_extra") or {}).items():
            if isinstance(c, dict) and c.get("on", True):
                parts.append(c.get("label", _k))
        for _k, c in (p.get("nl_seq") or {}).items():
            if isinstance(c, dict) and c.get("on", True):
                parts.append(c.get("label", _k))
        nl_text = str(p.get("nl_text") or "").strip()
        if nl_text:
            parts.append("原话：" + (nl_text if len(nl_text) <= 24 else nl_text[:24] + "…"))
        return "；".join(parts) if parts else "无"

    def _save_profile_auto(self):
        """v235：保存策略免命名交互，直接按时间日期命名存盘；同秒自动加序号防重。"""
        profiles = self._load_profiles()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        name = stamp
        seq = 2
        while any(x.get("name") == name for x in profiles):
            name = f"{stamp} #{seq}"
            seq += 1
        snap = self._profile_snapshot(name)
        profiles.append(snap)
        self._save_profiles(profiles)
        self._cond_source = "profile"
        self._cond_profile_name = name
        n_on = sum(1 for c in snap["conds"].values() if c.get("on"))
        self.log_line(f"已保存策略：{name}（{n_on} 条启用）")
        self._schedule_pick_rescan()

    def _save_profile_dialog(self):
        """弹命名框保存当前条件为一个组合方案；重名提示覆盖。"""
        profiles = self._load_profiles()
        last = profiles[-1]["name"] if profiles else ""
        dlg = tk.Toplevel(self.root)
        dlg.title("保存策略")
        dlg.geometry("320x130")
        dlg.transient(self.root)
        dlg.grab_set()
        ttk.Label(dlg, text="方案名称：").pack(anchor="w", padx=12, pady=(14, 4))
        name_var = tk.StringVar(value=last)
        ent = ttk.Entry(dlg, textvariable=name_var, width=28)
        ent.pack(padx=12, fill="x")
        ent.focus_set()
        ent.select_range(0, "end")

        def do_save():
            name = name_var.get().strip()
            if not name:
                messagebox.showinfo("提示", "请输入方案名称", parent=dlg)
                return
            idx = next((i for i, p in enumerate(profiles) if p.get("name") == name), -1)
            if idx >= 0:
                if not messagebox.askyesno("覆盖", f"方案「{name}」已存在，是否覆盖？", parent=dlg):
                    return
            snap = self._profile_snapshot(name)
            if idx >= 0:
                profiles[idx] = snap
            else:
                profiles.append(snap)
            self._save_profiles(profiles)
            self._cond_source = "profile"
            self._cond_profile_name = name
            dlg.destroy()
            n_on = sum(1 for c in snap["conds"].values() if c["on"])
            self.log_line(f"已保存策略：{name}（{n_on} 条启用）")
            self._schedule_pick_rescan()   # v119：保存后按当前条件重筛，界面只数与条件对应

        btns = ttk.Frame(dlg)
        btns.pack(pady=12, fill="x", padx=12)
        ttk.Button(btns, text="保存", command=do_save).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right")

    def _open_profile_manager(self):
        """「我的策略」：方案列表 + 载入 / 删除。"""
        profiles = self._load_profiles()
        dlg = tk.Toplevel(self.root)
        dlg.title("我的策略")
        dlg.geometry("420x360")
        dlg.transient(self.root)

        ttk.Label(dlg, text="已保存的策略（双击或选中后点载入）",
                  style="Pick.TLabel").pack(anchor="w", padx=12, pady=(10, 6))
        lb = tk.Listbox(dlg, height=12, bg="#1a1d21", fg="#e6e9ed",
                        selectbackground="#2b3a67", font=("Microsoft YaHei", 10))
        lb.pack(padx=12, fill="both", expand=True)

        def refresh():
            lb.delete(0, "end")
            for p in profiles:
                stamp = p.get("name") or p.get("saved_at", "")
                lb.insert("end", f"{stamp}　｜　{self._profile_summary(p)}")
        refresh()
        lb.bind("<Double-1>", lambda _e: do_load())

        def selected_name():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("提示", "请先选中一个方案", parent=dlg)
                return None
            return profiles[sel[0]].get("name")

        def do_load():
            name = selected_name()
            if not name:
                return
            p = next((x for x in profiles if x.get("name") == name), None)
            if not p:
                return
            st = {"mode": p.get("mode"), "ddcap": p.get("ddcap"), "conds": p.get("conds"),
                  "groups": p.get("groups"), "nl_extra": p.get("nl_extra"),
                  "nl_seq": p.get("nl_seq"), "nl_text": p.get("nl_text")}
            if self._apply_cond_state(st):
                self._cond_source = "profile"
                self._cond_profile_name = name
                self._schedule_pick_rescan()
                self.log_line(f"已载入策略：{name}")
                dlg.destroy()

        def do_delete():
            name = selected_name()
            if not name:
                return
            if not messagebox.askyesno("删除", f"确定删除方案「{name}」？", parent=dlg):
                return
            profiles[:] = [x for x in profiles if x.get("name") != name]
            self._save_profiles(profiles)
            refresh()
            self.log_line(f"已删除策略：{name}")

        bar = ttk.Frame(dlg)
        bar.pack(pady=10, fill="x", padx=12)
        ttk.Button(bar, text="载入", command=do_load).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="删除", command=do_delete).pack(side="left", padx=0)
        ttk.Button(bar, text="关闭", command=dlg.destroy).pack(side="right")

    def _show_cond_help(self, spec, anchor):
        """v115：点条件旁问号弹出可停留小窗，显示该条件中文解释。"""
        old = getattr(self, "_help_win", None)
        if old is not None and old.winfo_exists():
            try:
                old.destroy()
            except Exception:
                pass
        txt = spec.get("hint") or "（暂无说明）"
        win = tk.Toplevel(self.root)
        self._help_win = win
        win.title(spec["label"])
        win.configure(bg="#1a1d21")
        win.transient(self.root)
        ttk.Label(win, text=spec["label"], style="Pick.TLabel",
                  font=("Microsoft YaHei", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
        ttk.Label(win, text=txt, wraplength=280, justify="left", foreground="#e6e9ed",
                  background="#1a1d21", font=("Microsoft YaHei", 9)).pack(anchor="w", padx=12, fill="x")
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=10)
        try:
            x = anchor.winfo_rootx() + 8
            y = anchor.winfo_rooty() + 26
            win.geometry(f"+{x}+{y}")
        except Exception:
            pass
        win.bind("<Escape>", lambda e: win.destroy())

    def _show_pattern_help(self, name, anchor=None):
        """v149：点击图上形态标签/小符号或左栏形态条目，弹出该形态释义小窗。"""
        old = getattr(self, "_pat_help_win", None)
        if old is not None and old.winfo_exists():
            try:
                old.destroy()
            except Exception:
                pass
        txt = PATTERN_HELP.get(name, "（暂无该形态说明）")
        win = tk.Toplevel(self.root)
        self._pat_help_win = win
        win.title(name)
        win.configure(bg="#1a1d21")
        win.transient(self.root)
        ttk.Label(win, text=name, style="Pick.TLabel",
                  font=("Microsoft YaHei", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 4))
        ttk.Label(win, text=txt, wraplength=300, justify="left", foreground="#e6e9ed",
                  background="#1a1d21", font=("Microsoft YaHei", 9)).pack(anchor="w", padx=12, fill="x")
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=10)
        try:
            if anchor is not None:
                x = anchor.winfo_rootx() + 8
                y = anchor.winfo_rooty() + 26
            else:
                x = self.root.winfo_rootx() + 120
                y = self.root.winfo_rooty() + 120
            win.geometry(f"+{x}+{y}")
        except Exception:
            pass
        win.bind("<Escape>", lambda e: win.destroy())

    def _kl_sig_click(self, event):
        """v149：左栏形态条目单击 → 取该条 pat::名称 tag，弹释义小窗。"""
        w = self.kl_sig
        try:
            idx = w.index(f"@{event.x},{event.y}")
            for t in w.tag_names(idx):
                if t.startswith("pat::") and t[5:]:
                    self._show_pattern_help(t[5:], anchor=w)
                    return
        except Exception:
            pass

    def _src_reason(self, src):
        """v182：取某条件源取不到的标准化原因；无记录返回空串。"""
        kind = COND_SOURCE_META_KIND.get(src)
        if kind:
            _, reason = hub.describe(kind)
            if reason:
                return reason
        if src == "finance":
            # 回退读批量财务库 latest.json 的 note（finance_store 旧 meta）
            try:
                p = os.path.join(OUT_DIR, "finance", "latest.json")
                if os.path.exists(p):
                    with open(p, "r", encoding="utf-8") as f:
                        return (json.load(f) or {}).get("note") or ""
            except Exception:
                pass
        return ""

    def _refresh_cond_availability(self):
        """v116：按截面字段覆盖率判定整组数据源是否就绪；未就绪的条件置灰停用。"""
        rows = self._section_rows or []
        disabled = {}
        if rows:
            by_src = {}
            for s in COND_SPEC:
                src = COND_SOURCE_GROUP.get(s.get("cat", ""))
                if src:
                    by_src.setdefault(src, set()).add(s.get("field", s["key"]))
            n = len(rows)
            for src, flds in by_src.items():
                ready = any(sum(1 for r in rows if _known(r, f)) / n >= _COND_MIN_KNOWN
                            for f in flds)
                if not ready:
                    # v162：旧 schema 缓存缺估值字段时，估值组不永久置灰（缺值放过不误剔），
                    # 后台 v6 重算回包后按真实覆盖率刷新
                    if src == "spot" and getattr(self, "_section_stale", False):
                        continue
                    disabled[src] = COND_SOURCE_NAME.get(src, src)
        self._cond_disabled_src = disabled
        for s in COND_SPEC:
            src = COND_SOURCE_GROUP.get(s.get("cat", ""))
            self._set_cond_row_state(s["key"], src not in disabled)
        lbl = getattr(self, "cond_warn_lbl", None)
        if lbl is not None:
            stale_note = "截面旧缓存重算中，估值条件暂按缺值放过" if (
                getattr(self, "_section_stale", False) and rows) else ""
            if disabled:
                parts = []
                for src, label in disabled.items():
                    reason = self._src_reason(src)
                    parts.append(f"{label}（{reason}）" if reason else label)
                lbl.configure(text="⚠ 缺%s：对应条件已停用（灰显不可勾）%s"
                              % ("、".join(parts),
                                 ("；" + stale_note) if stale_note else ""),
                              foreground="#e0a23c")
            elif stale_note:
                lbl.configure(text="⏳ " + stale_note, foreground="#e0a23c")
            else:
                lbl.configure(text="", foreground="#e6e9ed")

    def _set_cond_row_state(self, key, enabled):
        ws = self.cond_widgets.get(key)
        if not ws:
            return
        cb, lab, q = ws[0], ws[1], ws[2]
        if enabled:
            try:
                cb.configure(state="normal")
            except Exception:
                pass
            lab.configure(foreground="#e6e9ed")
            q.configure(fg="#4a86c8", cursor="hand2")
            for w in ws[3:]:
                self._set_widget_enabled(w, True)
        else:
            try:
                cb.configure(state="disabled")
            except Exception:
                pass
            if key in self.cond_vars:
                self.cond_vars[key][0].set(False)
            lab.configure(foreground="#5b636c")
            q.configure(fg="#5b636c", cursor="arrow")
            for w in ws[3:]:
                self._set_widget_enabled(w, False)

    def _set_widget_enabled(self, w, enabled):
        try:
            if hasattr(w, "set_enabled"):
                w.set_enabled(enabled)
            elif isinstance(w, tk.Scale):
                w.configure(state="normal" if enabled else "disabled")
            elif isinstance(w, (ttk.Label, tk.Label)):
                w.configure(foreground="#e6e9ed" if enabled else "#5b636c")
        except Exception:
            pass

    def _is_all_market_text(self, text):
        """v233：识别「所有A股 / 全部股票 / 全市场」等无门槛全市场表述；这类要列出全部截面，区别于纯空白。"""
        t = (text or "").lower().strip()
        if not t:
            return False
        if "全市场" in t or "全部a股" in t or "所有a股" in t:
            return True
        if re.search(r"(所有|全部|整个|所有的|任意|随便).{0,6}(a股|股票|个股|票|市场)", t):
            return True
        return False

    def _on_cond_change(self):
        """用户改了任何条件：刷摘要 + 防抖自动重筛（v87）；v124 起不再自动落盘匿名记忆。"""
        self._all_market = False   # v233：手动勾选后，上一轮「全市场」意图失效
        # v238：程序化恢复（载入策略/套模板/默认/AI套用）期间不切来源；
        # 载入策略后用户再手动改动，脱离旧策略名，标记为当前自定义条件。
        if not getattr(self, "_restoring", False) and self._cond_source == "profile":
            self._cond_source = "custom"
            self._cond_profile_name = ""
        self._update_cond_summary()
        self._schedule_pick_rescan()

    def _cond_source_text(self):
        """当前条件来源可读文案：内置默认 / 策略模板 / 我的条件组合（匿名记忆档已停用）。"""
        src = getattr(self, "_cond_source", "default")
        name = getattr(self, "_cond_profile_name", "") or ""
        if src == "template":
            return f"常用条件模板「{name}」" if name else "常用条件模板（未命名）"
        if src == "profile":
            return f"我的策略「{name}」" if name else "我的策略（未命名）"
        if src == "custom":
            return "当前自定义条件"
        return "内置默认条件"

    def _update_cond_summary(self):
        lbl = getattr(self, "cond_sum_lbl", None)
        if lbl is None:
            pass
        else:
            try:
                n, kj = self._cond_on_count()
                txt = (f"全部 AND 门槛\n"
                       f"回撤兜底≤{self.ddcap_var.get()}% · 已勾 {n} 条（其中日K {kj} 条）")
                lbl.configure(text=txt)
            except Exception:
                pass
        src_lbl = getattr(self, "cond_source_lbl", None)
        if src_lbl is not None:
            try:
                src_lbl.configure(text="来源：" + self._cond_source_text())
            except Exception:
                pass
        self._refresh_result_cond()

    def _cond_active_labels(self):
        """v122：当前勾上条件的展示文案（标签 + 区间/阈值），供结果标题摘要用。"""
        out = []
        for spec in COND_SPEC:
            k = spec["key"]
            if k not in self.cond_vars:
                continue
            en, lo_var, hi_var = self.cond_vars[k]
            try:
                if not en.get():
                    continue
            except Exception:
                continue
            label = spec["label"]
            typ = spec.get("type")
            lo = (lo_var.get() or "").strip()
            hi = (hi_var.get() or "").strip()
            if typ == "bool":
                out.append(label)
            elif typ == "min":
                out.append(f"{label} ≥{lo}" if lo else label)
            elif typ == "max":
                out.append(f"{label} ≤{lo}" if lo else label)
            else:  # range
                if lo and hi:
                    out.append(f"{label} {lo}~{hi}")
                elif lo:
                    out.append(f"{label} ≥{lo}")
                elif hi:
                    out.append(f"{label} ≤{hi}")
                else:
                    out.append(label)
        # v237：AI 扩展直筛 / 序列派生条件无界面控件，一并计入结果栏条件摘要
        for k, c in (self._nl_extra or {}).items():
            if isinstance(c, dict) and c.get("on", True):
                out.append(c.get("label", k))
        for k, c in (self._nl_seq or {}).items():
            if isinstance(c, dict) and c.get("on", True):
                out.append(c.get("label", k))
        return out

    def _refresh_result_cond(self):
        """v122：结果区左上角第二行刷新当前条件摘要。"""
        lbl = getattr(self, "result_cond_lbl", None)
        if lbl is None:
            return
        try:
            labels = self._cond_active_labels()
            src = "来源：" + self._cond_source_text()
            if not labels:
                txt = src + "｜未勾门槛：显示全量截面"
            else:
                txt = src + "｜条件（全部 AND）：" + "、".join(labels)
            lbl.configure(text=txt)
        except Exception:
            pass

    def _refresh_nl_state_label(self):
        """v237：按当前界面门槛 / 扩展直筛 / 序列现算 / 全市场意图，重建 AI 输入框下方提示栏。

        供载入策略、切换条件后统一刷新；与翻译套用后的文案口径保持一致。"""
        lbl = getattr(self, "nl_state_lbl", None)
        if lbl is None:
            return
        try:
            if getattr(self, "_all_market", False):
                lbl.configure(text="全市场：未设筛选门槛，列出当前全部A股")
                return
            n, _kj = self._cond_on_count()
            extra = self._nl_extra or {}
            seq = self._nl_seq or {}
            e_lbl = [c.get("label", k) for k, c in extra.items()
                     if isinstance(c, dict) and c.get("on", True)]
            s_lbl = [c.get("label", k) for k, c in seq.items()
                     if isinstance(c, dict) and c.get("on", True)]
            picked = self._cond_active_labels()
            if n <= 0 and not e_lbl and not s_lbl:
                lbl.configure(text="策略模板见下方一键套用；口语需求可直接用输入法语音输入（如搜狗语音）；仅条件筛选，不构成买卖建议")
                return
            head = f"界面门槛 {n} 条" if n else "界面门槛 0 条"
            if e_lbl:
                head += f"｜扩展直筛 {len(e_lbl)} 条"
            if s_lbl:
                head += f"｜序列现算 {len(s_lbl)} 条"
            lbl.configure(text=head + "\n条件：" + ("、".join(picked) if picked else "无"))
        except Exception:
            pass

    def _build_cond_dialog(self, parent):
        """v88：「筛选方式 + 选股条件 + 预设按钮」整套内联到选股页左栏，不再弹独立窗口"""
        host = ttk.Frame(parent, padding=4, style="Pick.TFrame")
        host.pack(fill="both", expand=True)

        # v114：取消「两段式 / 全条件AND」模式下拉——所有勾上的条件一律 AND 硬门槛。
        # topn_var 恒 0，仅兼容旧快照链路；ddcap_var 保留回撤全局兜底阈值，控件并入 dd20 条件行。
        self.topn_var = tk.StringVar(value="0")
        self.topn_spin = None
        self.ddcap_var = tk.StringVar(value="-12.0")
        self.ddcap_spin = None
        self.mode_var = tk.StringVar(value="AND")
        self.mode_cb = None
        self.mode_state_lbl = None

        # v123：当前条件来源（内置默认 / 上次记忆 / 命名组合 + 方案名）
        self.cond_source_lbl = tk.Label(host, text="", bg="#1a1d21", fg="#4a86c8",
                                        font=COND_FONT_BOLD, anchor="w", wraplength=240,
                                        justify="left")
        self.cond_source_lbl.pack(side="top", fill="x", pady=(0, 4))

        # 阶段3：AI 一句话选股——自然语言翻译为结构化条件，门槛判定仍走本地规则
        nl_row = ttk.Frame(host, style="Pick.TFrame")
        nl_row.pack(side="top", fill="x", pady=(0, 4))
        ttk.Label(nl_row, text="✨ AI 选股", style="Pick.TLabel",
                  font=COND_FONT_BOLD).pack(side="left")
        self.nl_var = tk.StringVar()
        self.nl_entry = ttk.Entry(nl_row, textvariable=self.nl_var, font=COND_FONT,
                                  style="Pick.TEntry")
        self.nl_entry.pack(side="left", fill="x", expand=True, padx=(6, 4))
        # v230：✕ 叠在输入框内部右缘（不再放外侧），点击清空整行；v231 缩小字号/内边距避免撑框
        self.nl_clear_btn = tk.Label(nl_row, text="✕", bg="#0f1215", fg="#9aa4af",
                                     cursor="hand2", font=("Microsoft YaHei", 9),
                                     padx=2, pady=0)
        self.nl_clear_btn.place(in_=self.nl_entry, relx=1.0, x=-2, rely=0.5, anchor="e")
        self.nl_clear_btn.bind("<Button-1>", lambda e: self._clear_nl_entry())
        self.nl_btn = ttk.Button(nl_row, text="翻译并筛选", style="Pick.Primary.Small.TButton",
                                 command=self._on_nl_pick)
        self.nl_btn.pack(side="left")
        # v199：历史不再用独立弹窗按钮；v229 起仅鼠标点一下输入框才展开历史浮层（聚焦不自动弹），进页面默认收起
        self._nl_hist_popup = None
        self.nl_entry.bind("<Button-1>", self._on_nl_entry_click)
        self.root.bind_all("<Button-1>", self._nl_hist_global_click, add="+")
        self._nl_running = False
        self.nl_state_lbl = tk.Label(host, text="策略模板见下方一键套用；口语需求可直接用输入法语音输入（如搜狗语音）；仅条件筛选，不构成买卖建议", bg="#1a1d21", fg="#9aa4af",
                                     font=("Microsoft YaHei", 8), anchor="w",
                                     wraplength=240, justify="left")
        self.nl_state_lbl.pack(side="top", fill="x", pady=(2, 4))

        # v185：底部区块（模板/恢复默认/组合方案/缺源提示）先钉到左栏底部，
        # 中间条件框 expand 吃剩余高度，避免底部按钮被条件框挤出可视区。
        bottom_host = ttk.Frame(host, style="Pick.TFrame")
        bottom_host.pack(side="bottom", fill="x")

        cond_box = ttk.LabelFrame(host, text="选股条件（勾上即 AND 门槛）", padding=8,
                                  style="Pick.TLabelframe")
        cond_box.pack(side="top", fill="both", expand=True)
        top_wrap = ttk.Frame(cond_box, style="Pick.TFrame")
        top_wrap.pack(side="top", fill="both", expand=True)
        canvas = tk.Canvas(top_wrap, highlightthickness=0, bg="#1a1d21")
        self._cond_canvas = canvas
        sb = ttk.Scrollbar(top_wrap, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Pick.TFrame")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>", lambda ev: canvas.yview_scroll(int(-ev.delta / 120), "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        self.cond_widgets = {}
        self._cond_scales = {}
        _last_cat = None
        for spec in COND_SPEC:
            _g = spec.get("cat", "")
            if _g and _g != _last_cat:
                sepH = tk.Frame(inner, bg="#1a1d21")
                sepH.pack(fill="x", pady=(8, 0))
                tk.Frame(sepH, bg="#333942", height=1).pack(fill="x", pady=(0, 3))
                tk.Label(sepH, text=_g, bg="#1a1d21", fg="#e6e9ed",
                         font=COND_FONT_BOLD, anchor="w").pack(fill="x")
            _last_cat = _g or _last_cat
            box = tk.Frame(inner, bg="#1a1d21")
            box.pack(fill="x", pady=2)
            row = tk.Frame(box, bg="#1a1d21")
            row.pack(fill="x")
            # v230：打开页面默认所有条件都不勾选（全空）；模板/策略/AI 套用再显式写入
            enable = tk.BooleanVar(value=False)
            cb = tk.Checkbutton(row, variable=enable, text="", width=2,
                                bg="#1a1d21", activebackground="#1a1d21", fg="#e6e9ed",
                                selectcolor="#4a86c8", highlightthickness=0,
                                command=self._on_cond_change)
            cb.pack(side="left", padx=(4, 6))
            lab = ttk.Label(row, text=spec["label"], width=24, anchor="w",
                            style="Pick.TLabel", font=COND_FONT)
            lab.pack(side="left")
            q = tk.Label(row, text="?", fg="#4a86c8", bg="#1a1d21", cursor="hand2",
                         font=COND_FONT_BOLD, width=2)
            q.pack(side="left", padx=(2, 4))
            q.bind("<Button-1>", lambda e, s=spec, w=q: self._show_cond_help(s, w))
            ws = [cb, lab, q]

            lo_var = tk.StringVar(value="" if spec.get("lo") is None else str(spec["lo"]))
            hi_var = tk.StringVar(value="" if spec.get("hi") is None else str(spec["hi"]))

            slo = spec.get("scale_lo")
            if slo is None:
                slo = spec.get("lo") if spec.get("lo") is not None else 0
            shi = spec.get("scale_hi")
            if shi is None:
                shi = spec.get("hi") if spec.get("hi") is not None else 100
            digits = spec.get("digits", 2)

            def _mk_scale(parent, var, _slo, _shi, _dig, on_change):
                val_lbl = ttk.Label(parent, text=var.get(), width=6, anchor="e",
                                    style="Pick.TLabel", font=COND_FONT)

                def _on(v):
                    try:
                        x = round(float(v), _dig)
                    except (TypeError, ValueError):
                        x = v
                    var.set(str(x))
                    val_lbl.configure(text=str(x))
                    if on_change:
                        on_change()

                sc = tk.Scale(parent, from_=_slo, to=_shi, orient="horizontal", length=96,
                             command=_on, bg="#1a1d21", troughcolor="#2b3138", fg="#e6e9ed",
                             highlightthickness=0, sliderlength=12, width=8, showvalue=False)
                try:
                    sc.set(float(var.get()))
                except (TypeError, ValueError):
                    pass
                sc.pack(side="left", padx=2)
                val_lbl.pack(side="left", padx=(0, 8))
                return sc, val_lbl

            if spec["type"] == "bool":
                wlbl = ttk.Label(row, text="（开/关）", foreground="#9aa4af",
                                 style="Pick.TLabel", font=COND_FONT)
                wlbl.pack(side="left")
                ws.append(wlbl)
                self._cond_scales[spec["key"]] = {}
            else:
                sub = tk.Frame(box, bg="#1a1d21")
                sub.pack(fill="x", padx=(26, 0))
                if spec["type"] == "range":
                    rng = RangeSlider(sub, lo_var, hi_var, slo, shi, digits,
                                      on_change=self._on_cond_change, width=176)
                    rng.pack(fill="x")
                    ws.append(rng)
                    self._cond_scales[spec["key"]] = {"range": rng}
                else:
                    s1, l1 = _mk_scale(sub, lo_var, slo, shi, digits, self._on_cond_change)
                    ws += [s1, l1]
                    ulbl = ttk.Label(sub, text=(" 以上" if spec["type"] == "min" else " 以内"),
                              foreground="#9aa4af", style="Pick.TLabel", font=COND_FONT)
                    ulbl.pack(side="left")
                    ws.append(ulbl)
                    self._cond_scales[spec["key"]] = {"lo": s1, "lo_lbl": l1}
                    if spec["key"] == "dd20":
                        # v114：回撤全局兜底并入本条条件行（不随本条勾选关闭）
                        dlbl = ttk.Label(sub, text="兜底≤", foreground="#9aa4af",
                                  style="Pick.TLabel", font=COND_FONT)
                        dlbl.pack(side="left", padx=(10, 0))
                        ws.append(dlbl)
                        dsc, dlbl2 = _mk_scale(sub, self.ddcap_var, -30, 0, 0,
                                              self._on_cond_change)
                        ws += [dsc, dlbl2]
                        self._cond_scales["dd20"]["ddcap"] = dsc
                        self._cond_scales["dd20"]["ddcap_lbl"] = dlbl2
            # v198：OR 组下拉已取消，所有勾上的条件一律 AND 硬门槛；
            # 组变量保留空挂（恒「独立」）仅为旧方案/模板快照读出兼容，界面不再显示分组开关。
            grp_var = tk.StringVar(value=GROUP_INDEP)
            self.cond_group_vars[spec["key"]] = grp_var
            self.cond_vars[spec["key"]] = (enable, lo_var, hi_var)
            self.cond_widgets[spec["key"]] = ws
        inner.update_idletasks()
        canvas.configure(scrollregion=canvas.bbox("all"))

        # v178：内置常用条件模板；v230：标签/下拉/套用/全部关闭同一行均匀排布；
        # v231：整行挪进「选股条件」大框内部底部，与条件列表同框，视觉成一体；删除恢复默认按钮。
        tpl = ttk.Frame(cond_box, style="Pick.TFrame")
        tpl.pack(side="bottom", fill="x", pady=(4, 0))
        self.tpl_var = tk.StringVar(value="未选择")
        tpl_names = ["未选择"] + [t["name"] for t in ss.BUILTIN_TEMPLATES]
        ttk.Label(tpl, text="常用条件模板", style="Pick.TLabel", font=COND_FONT).pack(side="left")
        _menu_style = ttk.Style()
        _menu_style.configure("Pick.TMenubutton", font=COND_FONT)
        self.tpl_menu = ttk.OptionMenu(tpl, self.tpl_var, "未选择", *tpl_names,
                                        style="Pick.TMenubutton")
        self.tpl_menu.pack(side="left", padx=4, fill="x", expand=True)
        try:
            self.tpl_menu["menu"].configure(font=COND_FONT)
        except Exception:
            pass
        ttk.Button(tpl, text="全部关闭", style="Pick.Small.TButton",
                   command=lambda: self._set_all(False)).pack(side="right")
        ttk.Button(tpl, text="套用", style="Pick.Small.TButton",
                   command=self._apply_template).pack(side="right", padx=(0, 4))

        # v110：策略方案存档；v230：更名「保存策略 / 我的策略」
        b2 = ttk.Frame(bottom_host, style="Pick.TFrame")
        b2.pack(side="top", fill="x", pady=(0, 0))
        ttk.Button(b2, text="💾 保存策略", style="Pick.Primary.Small.TButton",
                   command=self._save_profile_auto).pack(side="left", fill="x",
                                                            expand=True, padx=(0, 4))
        ttk.Button(b2, text="📂 我的策略", style="Pick.Primary.Small.TButton",
                   command=self._open_profile_manager).pack(side="left", fill="x",
                                                            expand=True)
        # v116：缺数据源停用提示（截面回来后由 _refresh_cond_availability 填文案）
        self.cond_warn_lbl = tk.Label(bottom_host, text="", bg="#1a1d21", fg="#e0a23c",
                                      font=COND_FONT, anchor="w", wraplength=240,
                                      justify="left")
        self.cond_warn_lbl.pack(side="top", fill="x", pady=(4, 0))
        self._on_mode_change()
        self._refresh_cond_availability()

    def _confirm_all_on(self):
        if not messagebox.askyesno(
                "全部启用",
                "会把日K 5 条（含“大盘50日线上”“5日主力净流入>0”）一起打开，\n"
                "这几条同时成立时通常一只都选不出来。\n\n确定要全部启用吗？"):
            return
        self._set_all(True)
        self._on_mode_change()
        self._update_cond_summary()
        self.log_line(f"已全部启用：共 {self._cond_on_count()[0]} 条（日K 条件也开了，可能 0 只）")

    def _open_cond_win(self):
        # v88：条件已内联左栏，独立窗口不再使用；保留空壳防旧调用残留
        pass

    def _close_cond_win(self):
        # v88：同上，无独立窗口可关
        self._update_cond_summary()

    def _apply_template(self):
        """v178：套用内置策略模板——先全关，再写模板条件/OR 组/五组权重。"""
        name = self.tpl_var.get().strip()
        tpl = ss.get_template(name)
        if not tpl:
            messagebox.showinfo("提示", "请先在下拉选择一个常用条件模板", parent=self.root)
            return
        for en, _, _ in self.cond_vars.values():
            en.set(False)
        for k, c in (tpl.get("conds") or {}).items():
            if k not in self.cond_vars:
                continue
            en, lo_var, hi_var = self.cond_vars[k]
            en.set(bool(c.get("on")))
            if c.get("lo") not in (None, ""):
                lo_var.set(str(c["lo"]))
            if c.get("hi") not in (None, ""):
                hi_var.set(str(c["hi"]))
            scales = self._cond_scales.get(k, {})
            if "range" in scales:
                scales["range"].set_lo(lo_var.get())
                scales["range"].set_hi(hi_var.get())
            elif "lo" in scales:
                try:
                    scales["lo"].set(float(lo_var.get()))
                except (TypeError, ValueError):
                    pass
        self._apply_groups_weights(tpl.get("groups"))
        self._cond_source = "template"
        self._cond_profile_name = name
        self._on_cond_change()
        self.log_line(f"套用常用条件模板「{name}」：{tpl.get('desc', '')}")

    def _apply_kj_preset(self, kind):
        """套用「日 K 线」页买点条件：只增补、不清空（基础条件保持用户当前勾选）
            green 可买  = 站上MA20 + 线向上 + 回踩缩量 + CMF>0
            star  强信号 = 站上MA20 + 线向上 + CMF>0 + 突破20日新高放量 + 大盘50日线上 + 5日资金>0
            两条路径互斥：套可买时关掉「突破20日新高放量」，套强信号时关掉「回踩缩量」"""
        if kind == "star":
            keys = ["above_ma20", "ma20_up", "kj_cmf", "kj_break", "idx_above", "kj_fund5"]
            off = ["kj_pullback"]
            name = "强信号（突破路径）"
        else:
            keys = ["above_ma20", "ma20_up", "kj_pullback", "kj_cmf"]
            off = ["kj_break"]
            name = "可买（回踩路径）"
        for k in keys:
            if k in self.cond_vars:
                self.cond_vars[k][0].set(True)
        for k in off:
            if k in self.cond_vars:
                self.cond_vars[k][0].set(False)
        # v62：套用预设后也要刷摘要并立即落盘，否则退出重开日K勾选会丢
        self._on_cond_change()
        n = self._cond_on_count()
        self.log_line(f"已套用日K「{name}」条件（原有勾选保留，套用后共 {n[0]} 条已勾）：" +
                      "、".join(s["label"] for s in COND_SPEC if s["key"] in keys) +
                      ("；已关掉互斥的：" + "、".join(s["label"] for s in COND_SPEC if s["key"] in off)
                       if off else ""))

    def log_line(self, msg):
        line = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}"
        hist = getattr(self, "_log_history", None)
        if hist is None:
            hist = self._log_history = []
        hist.append(line)
        if len(hist) > 200:
            hist.pop(0)
        try:
            self.log.configure(state="normal")
            self.log.insert("end", line + "\n")
            # 文本框内同样只留最近 200 行，超出删最旧一行
            if int(self.log.index("end-1c").split(".")[0]) > 200:
                self.log.delete("1.0", "2.0")
            self.log.see("end")
            self.log.configure(state="disabled")
        except Exception:
            pass

    def gather_conditions(self):
        out = {}
        disabled_src = getattr(self, "_cond_disabled_src", {})
        for spec in COND_SPEC:
            key = spec["key"]
            enable, lo_var, hi_var = self.cond_vars[key]
            if not enable.get():
                continue
            # v116：整组数据源缺失已停用的条件，即使意外勾上也不进门槛
            if COND_SOURCE_GROUP.get(spec.get("cat", "")) in disabled_src:
                continue
            if spec["type"] == "bool":
                out[key] = True
                continue
            lo_s = lo_var.get().strip()
            hi_s = hi_var.get().strip()
            try:
                lo = float(lo_s) if lo_s else None
                hi = float(hi_s) if hi_s else None
            except ValueError:
                raise ValueError(f"条件「{spec['label']}」阈值不是数字")
            if spec["type"] in ("min", "max"):
                if lo is None:
                    continue
                out[key] = lo
            else:
                # v195：range 支持单边——只给下限或只给上限都保留，另一侧 None 不夹默认区间
                if lo is None and hi is None:
                    continue
                if hi is not None and lo is not None and hi < lo:
                    lo, hi = hi, lo   # 滑块高低交叉时自动交换，避免整批条件失效
                out[key] = (lo, hi)
        if not out:
            raise ValueError("至少要启用一个条件")
        return out

    def _cond_text(self, conds):
        parts = []
        for spec in COND_SPEC:
            k = spec["key"]
            if k not in conds:
                continue
            v = conds[k]
            if v is True:
                parts.append(spec["label"])
            elif isinstance(v, tuple):
                parts.append(f"{spec['label']} {v[0]}~{v[1]}")
            elif spec["type"] == "max":
                parts.append(f"{spec['label']} ≤{v}")
            else:
                parts.append(f"{spec['label']} ≥{v}")
        return "；".join(parts) if parts else "无"

    @staticmethod
    def _fmt_cell(r, key):
        v = r.get(key)
        if key == "fund5":
            # 5 日主力净流入（元）→ 亿元；没算出来就显示 —
            if v is None or (isinstance(v, float) and v != v):
                return "—"
            try:
                return f"{float(v) / 1e8:.2f}"
            except Exception:
                return "—"
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "是" if v else "否"
        if isinstance(v, float):
            if v != v:
                return "—"
            return f"{v:.2f}"
        return v

    # ---------- 自检 ----------
    def _effective_source(self, source):
        """所选源依赖缺失/不可用时，按 默认新浪 → 腾讯 → 东财 → baostock 回退到可用源。"""
        def avail(s):
            return (s == "baostock" and HAS_BS) or (s.startswith("akshare") and HAS_AK)
        if avail(source):
            return source
        for s in (DEFAULT_SOURCE, "akshare-腾讯", "akshare-东财", "baostock"):
            if avail(s):
                return s
        return source

    def self_test(self):
        raw = self.source_var.get()
        source = self._effective_source(raw)
        if source != raw:
            self.source_var.set(source)
        date_s = self.date_var.get().strip()
        if not (date_s == "" or date_s.lower() == "auto") and len(date_s) != 8:
            messagebox.showerror("日期错误",
                                 "交易日填 YYYYMMDD，或留空 / 填 auto 自动识别")
            return
        self.log_line(f"自检开始：数据源={source}，日期={date_s or 'auto'}")

        def worker():
            try:
                if source == "本地数据":
                    p = self.local_var.get().strip()
                    if not p or not os.path.exists(p):
                        self.queue.put(("log", "本地数据文件未选择或不存在"))
                        return
                    df = pd.read_csv(p, dtype={"code": str})
                    self.queue.put(("log", f"本地文件 {os.path.basename(p)}：{len(df)} 行，"
                                           f"列：{', '.join(df.columns)}"))
                    return

                if source == "baostock":
                    ok, msg = login_baostock()
                    self.queue.put(("log", f"baostock 登录：{msg}"))
                    if not ok:
                        return
                    self._bs_logged = True
                uni = get_universe(source)
                self.queue.put(("log", f"股票池：{len(uni)} 只，首只 {uni.iloc[0]['ts_code']} {uni.iloc[0]['name']}"))
                if uni.empty:
                    self.queue.put(("log", "股票池为空，数据源可能被限流"))
                    return

                code = uni.iloc[0]["ts_code"]

                if not date_s or date_s.lower() == "auto":
                    guess = self._guess_date_network(source, code)
                    if not guess:
                        self.queue.put(("log", "自动识别交易日失败：没有返回任何行情"))
                        return
                    self.queue.put(("date", guess))
                    self.queue.put(("log", f"自动识别交易日：{guess}"))
                    date_s_local = guess
                else:
                    date_s_local = date_s

                d = _fmt_date(date_s_local)
                start = (pd.to_datetime(d) - pd.Timedelta(days=130)).strftime("%Y-%m-%d")
                df = fetch_hist(source, code, start, d)
                self.queue.put(("log", f"{code} 返回 {0 if df is None else len(df)} 行"))
                m = metrics_from_hist(df, date_s_local)
                self.queue.put(("log", f"指标：{m}" if m else "指标计算失败（当日无数据/停牌/历史不足）"))
            except Exception as e:
                self.queue.put(("log", f"自检异常：{e}"))

        threading.Thread(target=worker, daemon=True).start()

    # ---------- 阶段3：AI 一句话选股（自然语言→结构化条件，门槛仍走本地）----------

    def _on_nl_pick(self):
        text = self.nl_var.get().strip()
        if not text:
            messagebox.showinfo("提示", "先输入一句话选股需求，例如：找中盘、低位放量、业绩同比增长、主力近期净流入的票")
            return
        if self._nl_running:
            messagebox.showinfo("提示", "AI 翻译进行中，请稍候")
            return
        self._nl_running = True
        self.nl_state_lbl.configure(text="翻译中…")
        threading.Thread(target=self._nl_worker, args=(text,), daemon=True).start()

    def _nl_worker(self, text):
        try:
            res = nl.translate(text, COND_SPEC)
        except Exception as e:
            res = {"conditions": {}, "extra": {}, "seq": {}, "source": "none",
                   "note": f"翻译异常：{type(e).__name__}: {e}",
                   "unrecognized": [], "dropped": []}
        res["_text"] = text
        self.queue.put(("nl_result", res))

    def _apply_nl_result(self, res):
        self._nl_running = False
        if res.get("_text"):
            self.nl_var.set(str(res["_text"]))
        conds = res.get("conditions") or {}
        extra = res.get("extra") or {}
        seq = res.get("seq") or {}
        source = res.get("source", "none")
        note = res.get("note")
        unrec = res.get("unrecognized") or []
        dropped = res.get("dropped") or []
        meta = res.get("meta") or {}
        specmap = {s["key"]: s for s in COND_SPEC}

        if source == "none" or (not conds and not extra and not seq):
            self._nl_extra = {}
            self._nl_seq = {}
            # v233：空条件里再区分「全市场无门槛意图」与「没识别出条件」
            self._all_market = self._is_all_market_text(res.get("_text", ""))
            if self._all_market:
                tip = "全市场：未设筛选门槛，列出当前全部A股"
                self.nl_state_lbl.configure(text=tip)
                self.log_line("【AI 选股】" + (note or "按全市场列出，未附加筛选条件"))
                self._filter_section()
                return
            reason = meta.get("reason")
            if source == "local":
                tip = "● 本地规则（未走模型）"
                if reason:
                    tip += f"：{str(reason)[:80]}"
                tip += "\n未识别到可映射条件，未改动现有筛选"
            else:
                tip = "未识别到可映射条件，未改动现有筛选"
                if reason:
                    tip += f"\n未走模型：{str(reason)[:80]}"
            self.nl_state_lbl.configure(text=tip)
            self.log_line("【AI 选股】" + (note or "未理解该条件，请换更具体的表述"))
            return

        # v239：叠加保留——不清空用户手动已勾的界面条件；翻译条件并入一起 AND。
        # 启用态/已填数值用户优先，仅在用户未启用、空侧回填翻译结果；AI 上一轮 extra/seq 仍由本轮替换。
        self._all_market = False
        # v238：AI 重新解析出的是一组新条件，来源脱离旧策略/模板，标记为当前自定义
        self._cond_source = "custom"
        self._cond_profile_name = ""
        self._nl_extra = dict(extra or {})
        self._nl_seq = dict(seq or {})
        applied, est_labels = [], []
        for k, c in conds.items():
            if k not in self.cond_vars:
                continue
            en, lo_v, hi_v = self.cond_vars[k]
            user_on = bool(en.get())
            user_lo = str(lo_v.get()).strip()
            user_hi = str(hi_v.get()).strip()
            # 启用：用户已勾保持已勾；未勾才按翻译结果启用
            en.set(user_on or bool(c.get("on", True)))
            # 数值：用户已有值保留，仅空侧回填翻译值
            if not user_lo:
                lo_v.set("" if c.get("lo") is None else str(c["lo"]))
            if not user_hi:
                hi_v.set("" if c.get("hi") is None else str(c["hi"]))
            # v195：滑块指针与数值标签一并同步（Scale 不跟 StringVar 自动联动），单边只挪有值一侧
            scales = self._cond_scales.get(k, {})
            if "range" in scales:
                scales["range"].set_range(lo_v.get(), hi_v.get())
            elif "lo" in scales:
                try:
                    scales["lo"].set(float(lo_v.get()))
                    if "lo_lbl" in scales:
                        scales["lo_lbl"].configure(text=lo_v.get())
                except (TypeError, ValueError):
                    pass
            if k in self.cond_group_vars:
                self.cond_group_vars[k].set(GROUP_INDEP)
            lbl = specmap.get(k, {}).get("label", k)
            applied.append(lbl)
            if c.get("estimated"):
                est_labels.append(lbl)

        applied_extra, extra_est = [], []
        for k, c in self._nl_extra.items():
            if not isinstance(c, dict):
                continue
            lbl = c.get("label", k)
            applied_extra.append(lbl)
            if c.get("estimated"):
                extra_est.append(lbl)
        applied_seq, seq_est = [], []
        for k, c in self._nl_seq.items():
            if not isinstance(c, dict):
                continue
            lbl = c.get("label", k)
            applied_seq.append(lbl)
            if c.get("estimated"):
                seq_est.append(lbl)
        self._on_cond_change()
        est_all = est_labels + extra_est + seq_est
        # ---- 界面上屏：来源 / 模型 / 耗时 / token / 回退原因 / 套用 / 推定 / 未识别 ----
        lines = []
        if source == "llm":
            mn = meta.get("model") or "大模型"
            el = meta.get("elapsed")
            usage = meta.get("usage") or {}
            tok = usage.get("total")
            head = f"● 大模型（{mn}）"
            if el is not None:
                head += f"｜{el:.1f}s"
            if tok:
                head += f"｜{tok} tokens"
            lines.append(head)
        else:
            reason = meta.get("reason")
            head = "● 本地规则（未走模型）"
            if reason:
                head += f"：{str(reason)[:80]}"
            lines.append(head)
        picked = applied + applied_extra + applied_seq
        lines.append("套用 " + str(len(applied)) + " 条" +
                     (f"、扩展直筛 {len(applied_extra)} 条" if applied_extra else "") +
                     (f"、序列现算 {len(applied_seq)} 条" if applied_seq else "") +
                     ("：" + "、".join(picked) if picked else "：无"))
        if est_all:
            lines.append("推定值（可在滑块调整）：" + "、".join(est_all))
        if unrec:
            lines.append("暂无数据：" + "、".join(str(x) for x in unrec))
        self.nl_state_lbl.configure(text="\n".join(lines))

        tag = "大模型" if source == "llm" else "本地规则"
        msg = f"AI（{tag}）已套用 {len(applied)} 条"
        if applied_extra:
            msg += f"、扩展直筛 {len(applied_extra)} 条"
        if applied_seq:
            msg += f"、序列现算 {len(applied_seq)} 条"
        msg += "：" + "、".join(picked)
        self.log_line("【AI 选股】" + msg)
        if note:
            self.log_line("  条件说明：" + note)
        if applied_extra:
            self.log_line("  扩展指标（本地截面直筛，缺数据的票自动放过）：" + "、".join(applied_extra))
        if applied_seq:
            self.log_line("  序列派生（本地日线现算，缺票/根数不足自动放过）：" + "、".join(applied_seq))
        if est_all:
            self.log_line("  其中推定默认值（按通用经验补的数值，可在左侧滑块/输入框调整）：" + "、".join(est_all))
        if unrec:
            self.log_line("  以下维度本地暂无数据，未纳入筛选：" + "、".join(str(x) for x in unrec))
        if dropped:
            self.log_line("  已忽略不在本地字段的项：" + "、".join(str(x) for x in dropped))
        # v195：把本次口语条件连同翻译结果落一份 AI 选股历史，可回看/一键复现
        self._save_nl_history(res)

    def _on_nl_entry_click(self, _e=None):
        """点输入框：弹出历史浮层后把焦点还回输入框，保证插入条(光标)可见可输入。"""
        self._show_nl_history_popup()
        self.nl_entry.focus_set()
        try:
            self.nl_entry.icursor("end")
        except Exception:
            pass

    def _clear_nl_entry(self):
        """v229：点 ✕ 清空 AI 输入框整行内容；v233 同时复位全市场意图标志。"""
        self.nl_var.set("")
        self._all_market = False

    def _save_nl_history(self, res):
        """v195：保存一条 AI 选股历史（原话 + 翻译三桶条件 + 来源/meta）。只存条件，不存命中名单。"""
        try:
            conds = res.get("conditions") or {}
            extra = res.get("extra") or {}
            seq = res.get("seq") or {}
            if not (conds or extra or seq):
                return
            text = (res.get("_text") or self.nl_var.get().strip())
            if not text:
                return
            os.makedirs(NL_HIST_DIR, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            payload = {
                "saved_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "text": text,
                "source": res.get("source", "local"),
                "meta": res.get("meta") or {},
                "conditions": conds,
                "extra": extra,
                "seq": seq,
                "unrecognized": res.get("unrecognized") or [],
                "note": res.get("note"),
            }
            _atomic_write_json(os.path.join(NL_HIST_DIR, f"{stamp}.json"), payload)
        except Exception as e:
            self.log_line(f"【AI 选股历史】保存失败：{e}")

    def _load_nl_history_files(self):
        """读取 AI 选股历史，按时间倒序返回 [(path, payload)]。"""
        out = []
        if not os.path.isdir(NL_HIST_DIR):
            return out
        for fn in os.listdir(NL_HIST_DIR):
            if not fn.lower().endswith(".json"):
                continue
            p = os.path.join(NL_HIST_DIR, fn)
            try:
                with open(p, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                if isinstance(obj, dict) and obj.get("text") is not None:
                    out.append((p, obj))
            except Exception:
                continue
        out.sort(key=lambda x: x[1].get("saved_at", ""), reverse=True)
        return out

    def _show_nl_history_popup(self):
        """v200：点入 AI 输入框，下方弹出历史浮层；最新在上；条目显示原话全文，点选仅回填。
        v240：浮层下段新增「热门组合」分区（内置 + 热搜 + 板块），点选同口径追加回填。"""
        self._nl_hist_files = self._load_nl_history_files()
        self._ensure_hot_picks()
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists():
            pop = tk.Toplevel(self.root)
            pop.overrideredirect(True)
            pop._tb = None
            pop._tb_hot = None
            pop._rows = []
            pop._hot_rows = []
            self._nl_hist_popup = pop
            tk.Label(pop, text="历史输入", bg="#1a1d21", fg="#e6e9ed",
                     anchor="w", font=("Microsoft YaHei", 11, "bold"),
                     padx=8, pady=6).pack(side="top", fill="x")
            tb = tk.Text(pop, bg="#1a1d21", fg="#e6e9ed", wrap="word",
                         relief="flat", font=("Microsoft YaHei", 9),
                         height=8, width=62, cursor="hand2",
                         selectbackground="#2b3a67", spacing1=2, spacing3=2,
                         padx=6, pady=4)
            tb.pack(fill="both", expand=True, padx=2, pady=2)
            tb.bind("<ButtonRelease-1>", self._nl_hist_popup_pick)
            tk.Label(pop, text="热门组合", bg="#1a1d21", fg="#e8c46a",
                     anchor="w", font=("Microsoft YaHei", 11, "bold"),
                     padx=8, pady=4).pack(side="top", fill="x")
            tb_hot = tk.Text(pop, bg="#1a1d21", fg="#e6e9ed", wrap="word",
                             relief="flat", font=("Microsoft YaHei", 9),
                             height=8, width=62, cursor="hand2",
                             selectbackground="#2b3a67", spacing1=2, spacing3=2,
                             padx=6, pady=4)
            tb_hot.pack(fill="both", expand=True, padx=2, pady=2)
            tb_hot.bind("<ButtonRelease-1>", self._hot_popup_pick)
            pop.bind("<Escape>", lambda e: self._hide_nl_history_popup())
            pop._tb = tb
            pop._tb_hot = tb_hot
        # 定位到输入框正下方
        try:
            x = self.nl_entry.winfo_rootx()
            y = self.nl_entry.winfo_rooty() + self.nl_entry.winfo_height()
            pop.geometry(f"+{x}+{y}")
        except Exception:
            pass
        self._nl_hist_refresh()
        self._hot_refresh()
        pop.deiconify()
        pop.lift()

    def _nl_hist_refresh(self):
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists():
            return
        tb = pop._tb
        tb.configure(state="normal")
        tb.delete("1.0", "end")
        pop._rows = []
        n = len(self._nl_hist_files)
        if n == 0:
            tb.insert("end", "暂无历史输入")
            tb.configure(state="disabled")
            tb.configure(height=3)
            return
        for idx, (_p, o) in enumerate(self._nl_hist_files):
            txt = str(o.get("text", "")).replace("\n", " ").strip()
            tag = f"hist{idx}"
            tb.insert("end", txt + "  ", tag)
            btn = tk.Button(tb, text="🗑", relief="flat", bd=0, bg="#1a1d21",
                            fg="#9aa4af", activeforeground="#e06c6c", cursor="hand2",
                            font=("Microsoft YaHei", 9),
                            command=lambda fi=idx: self._delete_nl_history(fi))
            tb.window_create("end", window=btn)
            tb.insert("end", "\n")
            pop._rows.append((tag, idx))
        tb.configure(state="disabled")
        # 高度随条数收缩：最少 3 行，最多 8 行（每条目一行；v240 下段另有热门组合）
        tb.configure(height=min(max(n + 1, 3), 8))

    def _ensure_hot_picks(self):
        """v240：载入本地缓存/内置热门话术；缓存非当日新鲜且未在刷新时，后台静默拉一次。"""
        if self._hot_picks:
            return
        picks, fresh = hot.get_picks(online=True)
        self._hot_picks = picks
        self._hot_fresh = fresh
        if not fresh and not self._hot_refreshing:
            self._hot_refreshing = True
            threading.Thread(target=self._hot_worker, daemon=True).start()

    def _hot_worker(self):
        """后台线程：联网合并热搜/板块话术并写当日缓存，结果经 queue 回主线程。"""
        try:
            picks, src = hot.refresh(online=True)
        except Exception as e:
            picks, src = [], f"error:{type(e).__name__}:{str(e)[:60]}"
        self.queue.put(("hot_picks", (picks, src)))

    def _hot_refresh(self):
        """渲染浮层下段「热门组合」；按分类小标题分行，点选 tag=hot{idx}。"""
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists():
            return
        tb = getattr(pop, "_tb_hot", None)
        if tb is None:
            return
        tb.configure(state="normal")
        tb.delete("1.0", "end")
        pop._hot_rows = []
        picks = self._hot_picks
        if not picks:
            tb.insert("end", "暂无热门组合")
            tb.configure(state="disabled")
            tb.configure(height=3)
            return
        for idx, p in enumerate(picks):
            tag = f"hot{idx}"
            cat = str(p.get("cat", "")).strip()
            txt = str(p.get("text", "")).strip()
            head = f"【{cat}】" if cat else ""
            tb.insert("end", head + txt + "\n", tag)
            pop._hot_rows.append((tag, idx))
        tb.configure(state="disabled")
        tb.configure(height=min(max(len(picks), 3), 10))

    def _hot_popup_pick(self, _e=None):
        """点选热门组合：与历史同口径追加到输入框末尾，不覆盖原文，光标置尾。"""
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists() or _e is None:
            return
        tb = getattr(pop, "_tb_hot", None)
        if tb is None:
            return
        hi = None
        try:
            for t in tb.tag_names("@%d,%d" % (_e.x, _e.y)):
                if str(t).startswith("hot"):
                    hi = int(str(t)[3:])
                    break
        except Exception:
            hi = None
        if hi is None:
            try:
                lineno = int(tb.index("@%d,%d" % (_e.x, _e.y)).split(".")[0])
                for (_tag, idx) in pop._hot_rows:
                    if idx == lineno - 1:
                        hi = idx
                        break
            except Exception:
                return
        if hi is None or not (0 <= hi < len(self._hot_picks)):
            return
        new = str(self._hot_picks[hi].get("text", "")).strip()
        if not new:
            return
        old = self.nl_var.get().strip()
        if old and new:
            self.nl_var.set(old + "，" + new)
        elif new:
            self.nl_var.set(new)
        self._hide_nl_history_popup()
        self.nl_entry.focus_set()
        try:
            self.nl_entry.icursor("end")
        except Exception:
            pass
        self.log_line("【AI 选股】已追加热门组合：" + new[:40])

    def _delete_nl_history(self, fi):
        """v229：点 🗑 直接删除一条 AI 选股历史存档（不弹确认），随后刷新浮层。"""
        files = getattr(self, "_nl_hist_files", [])
        if 0 <= fi < len(files):
            _p, _o = files[fi]
            try:
                if os.path.exists(_p):
                    os.remove(_p)
            except Exception as e:
                self.log_line(f"【AI 选股历史】删除失败：{e}")
                return
            files.pop(fi)
        self._nl_hist_refresh()

    def _nl_hist_popup_pick(self, _e=None):
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists():
            return
        tb = pop._tb
        if _e is None:
            return
        fi = None
        # v234：优先按条目 tag 解析序号，行号仅兜底，杜绝相邻条目错位（选 A 填 B）
        try:
            for t in tb.tag_names("@%d,%d" % (_e.x, _e.y)):
                if str(t).startswith("hist"):
                    fi = int(str(t)[4:])
                    break
        except Exception:
            fi = None
        if fi is None:
            try:
                lineno = int(tb.index("@%d,%d" % (_e.x, _e.y)).split(".")[0])
                for (_tag, idx) in pop._rows:
                    if idx == lineno - 1:
                        fi = idx
                        break
            except Exception:
                return
        if fi is None or not (0 <= fi < len(self._nl_hist_files)):
            return
        _p, o = self._nl_hist_files[fi]
        # v233：历史原话追加到输入框已有内容之后，不覆盖原文
        old = self.nl_var.get().strip()
        new = str(o.get("text", "")).strip()
        if old and new:
            self.nl_var.set(old + "，" + new)
        elif new:
            self.nl_var.set(new)
        self._hide_nl_history_popup()
        self.nl_entry.focus_set()
        try:
            self.nl_entry.icursor("end")   # v234：光标置到末尾，方便继续追加
        except Exception:
            pass
        self.log_line("【AI 选股】已追加历史原话：" + new[:40])
        return

    def _nl_hist_global_click(self, e):
        """浮层存活时，点击浮层以外区域（含输入框以外）收起；点输入框本身保持弹出由 FocusIn 处理。"""
        pop = self._nl_hist_popup
        if pop is None or not pop.winfo_exists():
            return
        if e.widget is self.nl_entry:
            return
        try:
            inside = pop.winfo_containing(e.x_root, e.y_root)
            if inside is not None:
                w = inside
                while w is not None:
                    if w is pop:
                        return
                    w = w.master
        except Exception:
            return
        self._hide_nl_history_popup()

    def _hide_nl_history_popup(self):
        pop = self._nl_hist_popup
        if pop is not None and pop.winfo_exists():
            pop.withdraw()

    # ---------- v179：策略级回测（2b）----------
    BT_PREFIX = "model_top20"

    def _start_backtest(self):
        if self._backtest_running:
            messagebox.showinfo("提示", "策略回测正在运行中，请稍候")
            return
        if self.running:
            messagebox.showinfo("提示", "当前有选股/下载任务在跑，结束后再跑回测")
            return
        self._backtest_running = True
        self._bt_report_path = None
        self.queue.put(("bt_status", "回测中…（全量样本打分，约数分钟）"))
        threading.Thread(target=self._backtest_worker, daemon=True).start()

    def _backtest_worker(self):
        prog = os.path.dirname(os.path.abspath(__file__))
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            env[k] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cmd = [sys.executable, os.path.join("tools", "strategy_backtest_v1.py"),
               "--prefix", self.BT_PREFIX]
        try:
            self.queue.put(("log", "【策略回测】开始：Top20 / 10 日轮动，扣往返成本"))
            p = subprocess.Popen(cmd, cwd=prog, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, bufsize=1,
                                  creationflags=flags, env=env)
            self._backtest_proc = p
            for raw in p.stdout:
                line = _decode_line(raw).rstrip()
                if line:
                    self.queue.put(("log", "  [回测] " + line[-300:]))
            rc = p.wait()
            self._backtest_proc = None
            rep = os.path.join(BASE_DIR, "out", "backtest", "strategy",
                               f"{self.BT_PREFIX}_report.html")
            if rc == 0 and os.path.exists(rep):
                self._bt_report_path = rep
                self.queue.put(("bt_status", "回测完成，可回看报告"))
                self.queue.put(("log", "【策略回测】完成，报告：" + rep))
            else:
                self.queue.put(("bt_status", f"回测退出码 {rc}，见日志"))
                self.queue.put(("log", f"【策略回测】退出码 {rc}"))
        except Exception as e:
            self.queue.put(("bt_status", "回测失败"))
            self.queue.put(("log", f"【策略回测】异常：{type(e).__name__}: {e}"))
        finally:
            self._backtest_running = False

    def _open_backtest_report(self):
        strat_dir = os.path.join(BASE_DIR, "out", "backtest", "strategy")
        path = getattr(self, "_bt_report_path", None)
        if not path or not os.path.exists(path):
            htmls = [os.path.join(strat_dir, f) for f in os.listdir(strat_dir)
                     if f.endswith("_report.html")] if os.path.isdir(strat_dir) else []
            if htmls:
                path = max(htmls, key=os.path.getmtime)
        if not path or not os.path.exists(path):
            messagebox.showinfo("提示", "还没有回测报告，请先点「跑策略回测」")
            return
        try:
            os.startfile(path)
        except Exception as e:
            messagebox.showerror("打开失败", f"无法打开报告：{e}")

    # ---------- 本地数据文件路径 ----------
    def data_path(self, date_s):
        return os.path.join(OUT_DIR, f"data_{date_s}.csv")

    def resolve_local_file(self, date_s):
        """返回 (文件路径, 交易日)。auto/留空时取本地最新一份 data_*.csv"""
        if not date_s or date_s.lower() == "auto":
            files = [f for f in os.listdir(OUT_DIR)
                     if f.startswith("data_") and f.endswith(".csv")]
            if not files:
                return None, "auto"
            latest = max(files)
            d = latest[len("data_"):-len(".csv")]
            return os.path.join(OUT_DIR, latest), d
        return self.data_path(date_s), date_s

    def start_scan(self):
        """开始选股：优先在本地数据上筛选"""
        if self.running:
            return
        try:
            self._do_start_scan()
        except Exception as e:
            self.log_line(f"启动失败：{e}")
            messagebox.showerror("启动失败", str(e))
            self._finish_run()

    def _do_start_scan(self):
        date_s = self.date_var.get().strip()
        sel = self._selected_local_file()

        if sel:
            # v63：只认所选池文件自身的日期（池内 date 列最大值 / 文件名），
            # 不用界面上的今天去套；池是哪一天就按哪一天算日K字段
            d0 = self._pool_trade_date(sel)
            path, d = sel, (d0 or date_s)
            if d0:
                if date_s and date_s.lower() != "auto" and d0 != date_s:
                    self.log_line(f"所选池文件 {os.path.basename(sel)} 为 {d0}，"
                                  f"以池文件日期为准（忽略界面填的 {date_s}）")
                self.date_var.set(d0)
                date_s = d0
        else:
            path, d = self.resolve_local_file(date_s)

        # 本地没有数据：提示先下载
        if path is None or not os.path.exists(path):
            ask = messagebox.askyesno(
                "本地没有数据",
                f"本地还没有 {'该交易日' if d == 'auto' else d} 的行情数据。\n\n"
                "选股需要先下载数据到本地，是否现在开始下载？\n"
                "（下载完成后，再点「开始选股」即可在本地数据上筛选）",
            )
            if ask:
                self.start_download()
            return

        # v232：未输入条件不启动扫描（界面勾选 / AI 扩展 / 序列派生皆空），提示先选条件；
        # v233：全市场无门槛意图放行，允许列出全部截面。
        _n, _kj = self._cond_on_count()
        _has_nl = bool(getattr(self, "_nl_extra", {})) or bool(getattr(self, "_nl_seq", {}))
        if _n <= 0 and not _has_nl and not getattr(self, "_all_market", False):
            messagebox.showinfo("提示", "请先勾选或输入选股条件，再开始选股。")
            return

        conds = self.gather_conditions()
        # v61：记下本次实际生效的条件快照，存历史方案时一并写入，便于一键复现
        self._scan_cond_snap = self._cond_state()
        self._scan_ncond = len(conds)

        limit_s = self.limit_var.get().strip()
        if limit_s in ("", "全部", "0"):
            limit = 0
        else:
            try:
                limit = int(float(limit_s))
            except ValueError:
                limit = 0

        try:
            start_at = max(1, int(float(self.start_var.get())))
        except ValueError:
            start_at = 1

        scope = SCOPE_MAP.get(self.scope_var.get(), None)

        self.running = True
        self.stop_flag.clear()
        self.btn_run.configure(state="disabled")
        self.btn_download.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_stop_snap.configure(state="normal")
        if self.btn_save is not None:
            self.btn_save.configure(state="disabled")
        self.set_export_state("disabled")
        self.tree.delete(*self.tree.get_children())
        self.results = []
        self.progress["value"] = 0
        self.status_var.set("准备中…")
        if d != date_s:
            self.date_var.set(d)
        mode = "AND"
        try:
            topn = max(0, int(float(self.topn_var.get().strip() or 0)))
        except ValueError:
            topn = 0
        try:
            dd_cap = float(self.ddcap_var.get().strip() or 0)
        except ValueError:
            dd_cap = -12.0
        if dd_cap:
            self.log_line(f"回撤兜底 ≤{dd_cap}%")
        self.log_line(
            f"本地选股｜文件 {os.path.basename(path)}｜范围 {scope or '全部'}"
            f"｜数量 {limit or '全部'}｜从第 {start_at} 只｜条件：{self._cond_text(conds)}"
        )

        def _local_worker():
            try:
                self._scan_local(path, conds, limit, start_at, scope, d, mode, topn, dd_cap)
            except Exception:
                # v66：未捕获异常也要回发 error，由轮询走 _finish_run，避免开始按钮卡死禁用
                self.queue.put(("error", "本地选股线程异常：\n" + traceback.format_exc()))

        threading.Thread(target=_local_worker, daemon=True).start()

    def start_download(self):
        """下载当天全市场数据到 out/data_交易日.csv"""
        if self.running:
            return
        try:
            self._do_download()
        except Exception as e:
            self.log_line(f"启动下载失败：{e}")
            messagebox.showerror("启动失败", str(e))
            self._finish_run()

    def _do_download(self):
        raw = self.source_var.get()
        source = self._effective_source(raw)
        if source != raw:
            self.source_var.set(source)
            self.log_line(f"所选数据源 {raw} 不可用，已回退默认 {source}")
        if source == "baostock" and not HAS_BS:
            messagebox.showerror("缺少依赖", "未安装 baostock")
            return
        if source.startswith("akshare") and not HAS_AK:
            messagebox.showerror("缺少依赖", "未安装 akshare")
            return

        date_s = self.date_var.get().strip()
        if not (date_s == "" or date_s.lower() == "auto") and len(date_s) != 8:
            messagebox.showerror("日期错误", "交易日填 YYYYMMDD，或留空 / 填 auto 自动识别")
            return

        try:
            limit = 0 if self.limit_var.get().strip() in ("", "全部", "0") \
                else int(float(self.limit_var.get()))
        except ValueError:
            limit = 0
        try:
            start_at = max(1, int(float(self.start_var.get())))
        except ValueError:
            start_at = 1
        scope = SCOPE_MAP.get(self.scope_var.get(), None)

        overwrite = False
        if date_s and date_s.lower() != "auto":
            target = self.data_path(date_s)
            if os.path.exists(target):
                n = self._rows_of(target)
                ans = messagebox.askyesnocancel(
                    "本地已有该日数据",
                    f"{os.path.basename(target)} 已有 {n} 条记录。\n\n"
                    "【是】覆盖：清空后整体重新下载\n"
                    "【否】增量：保留已有，只补缺失的股票\n"
                    "【取消】不下载",
                )
                if ans is None:
                    return
                overwrite = bool(ans)
                self.log_line("下载方式：" + ("覆盖（清空重下）" if overwrite else "增量（只补缺失）"))
                if overwrite and limit > 0:
                    self.log_line(f"提醒：数量填了 {limit}，覆盖后文件里只会保留 {limit} 只；"
                                  "要下全市场请把数量改成「全部」")
        else:
            self.log_line("交易日为 auto，按增量方式处理（同一天重复下载只补缺失）")

        self.running = True
        self.stop_flag.clear()
        self._stall_limit = 45          # 快照下载是逐只请求，40 多秒无进度基本就是卡了
        self.btn_run.configure(state="disabled")
        self.btn_download.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_stop_snap.configure(state="normal")
        self.status_var.set("准备下载…")
        self.progress["value"] = 0
        self.log_line(
            f"开始下载｜数据源 {source}｜范围 {scope or '全部'}"
            f"｜数量 {limit or '全部'}｜从第 {start_at} 只"
        )

        threading.Thread(
            target=self._download_worker,
            args=(source, date_s, limit, start_at, scope, overwrite),
            daemon=True,
        ).start()

    def stop_scan(self):
        if self.running:
            self.stop_flag.set()
            p = getattr(self, "_upd_proc", None)
            if p is not None:
                try:
                    p.terminate()
                    self.log_line("已终止数据更新子进程")
                    return
                except Exception:
                    pass
            self.log_line("已请求停止，当前这一次请求返回后立即结束（最长约 15 秒）")

    # ---------- 数据更新（拉K线 / 打分，走子进程） ----------
    def _set_update_buttons(self, state):
        for n in ("btn_pipe_all", "btn_pipe_kline", "btn_pipe_score", "btn_pipe_full",
                  "btn_pipe_fund", "btn_train", "btn_model_refresh"):
            b = getattr(self, n, None)
            if b is not None:
                try:
                    b.configure(state=state)
                except Exception:
                    pass
        for n in ("cyc_cb", "cyc_mode_cb", "model_cb"):
            b = getattr(self, n, None)
            if b is not None:
                try:
                    b.configure(state="readonly" if state == "normal" else "disabled")
                except Exception:
                    pass

    # ---------- 模型选择 ----------
    def _list_models(self):
        """out\\model 下的 rank_model*.txt，按修改时间从新到旧"""
        out = []
        try:
            for f in os.listdir(MODEL_DIR):
                if f.startswith("rank_model") and f.endswith(".txt"):
                    p = os.path.join(MODEL_DIR, f)
                    out.append((os.path.getmtime(p), f))
        except Exception:
            pass
        out.sort(reverse=True)
        return [f for _, f in out]

    def _model_label(self, fname):
        """下拉里的显示文本：文件名｜特征数｜训练时间"""
        p = os.path.join(MODEL_DIR, fname)
        stem = fname[:-4]
        suffix = stem[len("rank_model"):] if stem.startswith("rank_model") else ""
        meta_p = os.path.join(MODEL_DIR, f"train_meta{suffix}.json")
        txt = fname
        try:
            with open(meta_p, encoding="utf-8") as f:
                m = json.load(f)
            n = len(m.get("features") or [])
            txt = f"{fname}｜{n} 特征｜{m.get('trained_at', '未知')}"
        except Exception:
            txt = f"{fname}｜{datetime.datetime.fromtimestamp(os.path.getmtime(p)):%Y-%m-%d %H:%M}"
        return txt

    def _refresh_model_list(self, keep=""):
        files = self._list_models()
        self._model_files = files
        self.model_cb.configure(values=[self._model_label(f) for f in files])
        if keep and keep in files:
            self.model_cb.current(files.index(keep))
        elif files:
            self.model_cb.current(0)          # 默认最新
        else:
            self.model_var.set("")
        if getattr(self, "train_state_lbl", None) is not None:
            self._refresh_train_state()

    def _selected_model(self):
        try:
            i = self.model_cb.current()
            if 0 <= i < len(self._model_files):
                return os.path.join(MODEL_DIR, self._model_files[i])
        except Exception:
            pass
        return os.path.join(MODEL_DIR, "rank_model.txt")

    def _on_model_pick(self):
        self.log_line("当前模型切换为：%s" % os.path.basename(self._selected_model()))

    # ---------- 周期训练 ----------
    def _train_cfg_path(self):
        return os.path.join(HIST_DIR, "train_schedule.json")

    def _load_train_cfg(self):
        try:
            with open(self._train_cfg_path(), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"interval_days": 7, "mode": "remind"}

    def _save_train_cfg(self):
        days = {"关闭": 0, "每 7 天": 7, "每 14 天": 14, "每 30 天": 30}.get(
            self.cyc_var.get(), 7)
        cfg = {"interval_days": days,
               "mode": "auto" if self.cyc_mode_var.get() == "自动训练" else "remind"}
        try:
            os.makedirs(HIST_DIR, exist_ok=True)
            with open(self._train_cfg_path(), "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log_line(f"周期设置保存失败：{e}")
        self._refresh_train_state(cfg)

    def _on_cyc_change(self):
        self._save_train_cfg()

    def _trained_at(self):
        """生产模型的训练时间：优先 train_meta.json 的 trained_at"""
        try:
            with open(os.path.join(MODEL_DIR, "train_meta.json"), encoding="utf-8") as f:
                s = json.load(f).get("trained_at")
            return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        try:
            return datetime.datetime.fromtimestamp(
                os.path.getmtime(os.path.join(MODEL_DIR, "rank_model.txt")))
        except Exception:
            return None

    def _refresh_train_state(self, cfg=None):
        if getattr(self, "train_state_lbl", None) is None:
            return
        cfg = cfg or self._load_train_cfg()
        days = int(cfg.get("interval_days", 7) or 0)
        mode = "自动训练" if cfg.get("mode") == "auto" else "仅提醒"
        trained = self._trained_at()
        if trained is None:
            self.train_state_lbl.configure(text="模型状态：找不到 rank_model.txt")
            return
        age = (datetime.datetime.now() - trained).days
        txt = f"模型训练于 {trained:%Y-%m-%d}（{age} 天前）"
        if days <= 0:
            txt += "｜周期训练已关闭"
        else:
            left = days - age
            txt += ("｜周期 %d 天、%s → " % (days, mode)
                    + ("已到期，建议现在训练" if left <= 0 else f"还有 {left} 天"))
        self.train_state_lbl.configure(text=txt)

    def _start_train_timer(self):
        self._refresh_train_state()
        self.root.after(20 * 60 * 1000, self._train_tick)

    def _train_tick(self):
        try:
            self._check_train_schedule()
        except Exception:
            pass
        self.root.after(20 * 60 * 1000, self._train_tick)

    def _check_train_schedule(self, at_startup=False):
        cfg = self._load_train_cfg()
        self._refresh_train_state(cfg)
        days = int(cfg.get("interval_days", 7) or 0)
        if days <= 0 or self.running:
            return
        trained = self._trained_at()
        if trained is None:
            return
        age = (datetime.datetime.now() - trained).days
        if age < days:
            return
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        if getattr(self, "_train_notified", "") == today:
            return
        self._train_notified = today
        if cfg.get("mode") == "auto":
            self.log_line("周期训练到期（模型已 %d 天），自动开始训练" % age)
            self.start_pipeline("train")
        else:
            if at_startup:
                self.log_line("提醒：模型已 %d 天未训练，可点「训练模型」或把周期改为「自动训练」" % age)
            else:
                messagebox.showinfo("周期训练提醒",
                                    f"模型已 {age} 天未训练（周期 {days} 天）。\n"
                                    "点「训练模型」即可重训；想以后自动跑，把周期右边的模式改成「自动训练」。")

    def start_pipeline(self, only=None):
        """only=None 全流程；'kline' 只拉K线；'score' 只打分；
        'train' 重建面板+造样本+训练；'full' 全量补 5 年K线（已最新的会跳过）；
        'fund' 全市场补主力资金库（v58）"""
        if self.running:
            messagebox.showinfo("正在进行", "已有任务在跑，请等它结束，或先点「停止」")
            return
        pyexe = sys.executable
        prog = os.path.dirname(os.path.abspath(__file__))
        want_kline = only in (None, "kline")
        want_train = only == "train"
        want_score = only in (None, "score")
        want_full = only == "full"
        want_fund = only == "fund"
        steps = []
        if want_kline:
            steps.append(("拉K线（增量补到最新）",
                          [pyexe, os.path.join("tools", "update_kline_v5.py"),
                           "--workers", "6", "--days", "90"]))
            # v95：增量K线顺带刷新静态基础资料表（名称/行业/上市日期/流通股本兜底）
            steps.append(("刷新静态基础资料表",
                          [pyexe, os.path.join("tools", "stock_basic_v1.py")]))
        if want_full:
            steps.append(("全量补K线（5 年，本地已最新的会跳过）",
                          [pyexe, os.path.join("tools", "download_all_5y_v3.py"), "--years", "5",
                           "--adjust", "qfq"]))
        if want_fund:
            steps.append(("补全量主力资金（新浪为主、东财兜底）",
                          [pyexe, os.path.join("tools", "fund_flow_backfill_v3.py"),
                           "--workers", "4", "--stale-days", "0"]))
        if want_train:
            steps.append(("重建面板 → 造样本 → 训练模型",
                          [pyexe, os.path.join("scripts", "train_model_v1.py")]))
        if want_score:
            steps.append(("模型打分 + 生成池文件",
                          [pyexe, os.path.join("scripts", "lgb_predict_v2.py"), "--no-st", "--write-pool",
                           "--model", self._selected_model()]))
            # v95：打分后落当日估值/市值快照（PE动/PB/市值/量比/振幅）；限流失败不阻断
            steps.append(("当日估值/市值快照",
                          [pyexe, os.path.join("tools", "market_spot_v2.py")]))
        if not steps:
            return

        self.running = True
        self.stop_flag.clear()
        self._upd_proc = None
        # 看门狗阈值：拉K线要先拉股票池、再攒够一批才打印，开头几十秒本来就安静
        if want_kline or want_train or want_full:
            self._stall_limit = 90
        else:
            self._stall_limit = 45
        self.btn_run.configure(state="disabled")
        self.btn_download.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_stop_snap.configure(state="normal")
        self._set_update_buttons("disabled")
        self.status_var.set("训练中…" if want_train else "数据更新中…")
        self.log_line("任务开始：" + " → ".join(t for t, _ in steps))
        if want_score:
            self.log_line("打分模型：%s" % os.path.basename(self._selected_model()))
        if only is None:
            self.log_line("提示：拉K线全市场约 30 分钟，期间可继续看日志，别关窗口")
        if want_train:
            self.log_line("提示：训练全流程（重建面板 5~10 分 + 造样本 30~120 分 + 训练 5~10 分），"
                          "耗时看机器；训练前会自动备份生产模型")
        threading.Thread(target=self._pipeline_worker, args=(steps, prog),
                         daemon=True).start()

    def _pipeline_worker(self, steps, prog):
        ok_all = True
        for title, cmd in steps:
            if self.stop_flag.is_set():
                break
            self.queue.put(("log", "【%s】开始" % title))
            try:
                flags = 0
                if os.name == "nt":
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                # 子进程统一按 UTF-8 输出；同时兼容个别脚本写死 GBK 的情况，
                # 逐行按字节读、先试 utf-8 再退回 gbk，避免整段变成方块乱码
                env = dict(os.environ)
                env["PYTHONUTF8"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"
                p = subprocess.Popen(cmd, cwd=prog, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=1,
                                     creationflags=flags, env=env)
                self._upd_proc = p
                for raw in p.stdout:
                    line = _decode_line(raw).rstrip()
                    if line:
                        self.queue.put(("log", "  " + line[-300:]))
                    if self.stop_flag.is_set():
                        try:
                            p.terminate()
                        except Exception:
                            pass
                        break
                rc = p.wait()
                self._upd_proc = None
                if rc != 0:
                    ok_all = False
                    self.queue.put(("log", "【%s】失败，退出码 %s" % (title, rc)))
                    break
                self.queue.put(("log", "【%s】完成" % title))
            except Exception as e:
                ok_all = False
                self.queue.put(("log", "【%s】异常：%s: %s"
                                % (title, type(e).__name__, e)))
                break
        self.queue.put(("upd_done", {"ok": ok_all, "stopped": self.stop_flag.is_set(),
                                      "train": any("train_model" in " ".join(c)
                                                   for _, c in steps),
                                      "task": steps[0][0] if steps else ""}))

    def _on_pipeline_done(self, info):
        self._upd_proc = None
        self._finish_run()
        self.refresh_local_files()
        is_train = bool(info.get("train"))
        if info.get("stopped"):
            self.log_line("已停止（" + ("训练" if is_train else "数据更新") + "）")
            self._refresh_train_state()
            return
        if not info.get("ok"):
            if is_train:
                self.log_line("训练未完成，原因见上面的日志；生产模型仍可用，"
                              "失败前的备份在 归档\\代码备份\\")
            else:
                self.log_line("数据更新未完成，原因见上面的日志")
            self._refresh_train_state()
            return
        if is_train:
            self._refresh_model_list()     # 新训练出的 rank_model.txt 自动成为当前模型
            self._refresh_train_state()
            self.log_line("训练完成，当前模型已切到最新：%s" % self.model_var.get())
            self.log_line("下一步：点「只打分」用新模型重出池子，"
                          "或跑一次回测确认指标没退化（lgb_backtest_v2.py）")
        best = None
        try:
            for f in os.listdir(OUT_DIR):
                if f.startswith("data_") and f.endswith("_lgb.csv"):
                    p = os.path.join(OUT_DIR, f)
                    mt = os.path.getmtime(p)
                    if best is None or mt > best[0]:
                        best = (mt, f)
        except Exception:
            pass
        if best:
            self.local_var.set(best[1])
            self._update_local_info()
            self.log_line("已自动选中最新池文件：%s" % best[1])
            d = self._date_from_name(os.path.join(OUT_DIR, best[1]))
            if d:
                self.date_var.set(d)
        self.log_line("数据更新完成，可直接点「开始选股」")

    def _scan_worker(self, source, date_s, conds, limit, start_at=1, scope=None, local_path=""):
        try:
            if source == "本地数据":
                self._scan_local(local_path, conds, limit, start_at, scope, date_s)
                return

            source = self._effective_source(source)

            if source == "baostock":
                ok, msg = login_baostock()
                if not ok:
                    self.queue.put(("error", f"baostock 登录失败：{msg}，可改用 akshare 源"))
                    return
                self._bs_logged = True

            universe = get_universe(source)
            if universe is None or universe.empty:
                self.queue.put(("error", "股票池为空：数据源可能被限流或网络不通"))
                return

            # 自动识别最近有效交易日
            if not date_s or date_s.lower() == "auto":
                code0 = universe.iloc[0]["ts_code"]
                guess = self._guess_date_network(source, code0)
                if not guess:
                    self.queue.put(("error", "无法自动识别交易日：数据源没有返回任何行情"))
                    return
                date_s = guess
                self.queue.put(("date", date_s))
                self.queue.put(("log", f"自动识别交易日：{date_s}"))

            if scope:
                universe = universe[universe["ts_code"].str.startswith(scope)]
            universe = universe.iloc[max(0, start_at - 1):]
            if limit > 0:
                universe = universe.head(limit)
            total = len(universe)
            if total == 0:
                self.queue.put(("error", "没有待扫描的股票（范围或起始序号超出股票池）"))
                return
            self.queue.put(("total", total))
            self.queue.put(("log", f"股票池 {total} 只，开始抓取…"))

            t0 = time.time()
            hits, tested, failed = [], 0, 0
            nodata = 0
            fail_examples = []
            need_kj_net = any(k in conds for k in KJ_KEYS)
            kjf_net = None
            if need_kj_net:
                try:
                    import kj_cond_v2 as kjf_net
                    self.queue.put(("log", "日K买点条件：用本次抓到的 K 线现算字段"))
                except Exception as _e:
                    self.queue.put(("log", f"日K买点不可用（{_e}），相关条件跳过"))
            # 自动降级链：东财 → 新浪 → baostock
            order = [s for s in ("akshare-新浪", "akshare-腾讯", "akshare-东财", "baostock")
                     if (s.startswith("akshare") and HAS_AK) or (s == "baostock" and HAS_BS)]
            if not order:
                self.queue.put(("error", "没有任何可用数据源（akshare / baostock 都不可用）"))
                return
            if source in order:
                order.remove(source)
                order.insert(0, source)
            cur = 0
            consec_fail = 0
            self.queue.put(("log", f"数据源顺序：{' → '.join(order)}"))

            # ===== 后台保存：本次扫描的全部股票（含未命中 / 取数失败）=====
            raw_path = os.path.join(
                OUT_DIR, f"scan_{date_s}_{datetime.datetime.now().strftime('%H%M%S')}.csv")
            buf = []

            def flush_raw():
                if not buf:
                    return
                pd.DataFrame(buf).reindex(columns=RAW_COLS).to_csv(
                    raw_path, mode="a",
                    header=not os.path.exists(raw_path),
                    index=False, encoding="utf-8-sig")
                buf.clear()

            self.queue.put(("log", f"全量数据将保存到：{raw_path}"))
            # ==========================================================

            for i, (_, row) in enumerate(universe.iterrows(), start=1):
                if self.stop_flag.is_set():
                    break

                code, name = row["ts_code"], row["name"]
                tested += 1
                self.queue.put(("cur", code, name))
                try:
                    src = order[cur]
                    if src == "baostock" and not self._bs_logged:
                        ok, msg = login_baostock()
                        if not ok:
                            raise RuntimeError(f"baostock 登录失败：{msg}")
                        self._bs_logged = True

                    d = _fmt_date(date_s)
                    start = (pd.to_datetime(d) - pd.Timedelta(days=130)).strftime("%Y-%m-%d")
                    df = fetch_hist(src, code, start, d)
                    consec_fail = 0
                    m = metrics_from_hist(df, date_s)
                    if m is None:
                        nodata += 1          # 只计数，不写入文件，避免污染本地数据
                    else:
                        m["code"] = code
                        m["name"] = name
                        if kjf_net is not None:
                            try:
                                f = kjf_net.from_df(df, date_s)
                                if f:
                                    m.update(f)
                                else:
                                    m["kj_ok"] = False
                            except Exception:
                                m["kj_ok"] = False
                        ok = pass_cond(m, conds)
                        rec = dict(m)
                        rec["matched"] = 1 if ok else 0
                        rec["source"] = src
                        rec["note"] = ""
                        buf.append(rec)
                        if ok:
                            hits.append(m)
                            self.queue.put(("row", dict(m)))
                except Exception as e:
                    failed += 1
                    consec_fail += 1
                    if len(fail_examples) < 5:
                        fail_examples.append(f"{order[cur]}: {e}")
                    buf.append({"code": code, "name": name, "date": date_s,
                                "matched": 0, "source": order[cur],
                                "note": f"取数失败: {e}"})
                    if consec_fail >= 10 and cur < len(order) - 1:
                        cur += 1
                        consec_fail = 0
                        self.queue.put(("log",
                                        f"连续失败 10 只，自动切换数据源 → {order[cur]}"))

                self.queue.put(("progress", i, total, len(hits)))

                if i % 25 == 0:
                    flush_raw()
                    el = time.time() - t0
                    eta = el / i * (total - i) / 60
                    self.queue.put(("log", f"[{i}/{total}] 命中 {len(hits)}｜无数据 {nodata}｜"
                                            f"失败 {failed}｜已用 {el/60:.1f} 分"
                                            f"｜预计还需 {eta:.1f} 分"))

                time.sleep(0.05)

            if self.stop_flag.is_set():
                self.queue.put(("log", f"已停止：本次处理到第 {tested} 只，正在保存已抓取数据…"))

            flush_raw()
            for ex in fail_examples:
                self.queue.put(("log", f"失败样例：{ex}"))

            self.queue.put(("done", {
                "hits": hits, "tested": tested, "failed": failed, "date": date_s,
                "conds": conds, "stopped": self.stop_flag.is_set(),
                "raw_path": raw_path,
            }))
        except Exception:
            self.queue.put(("error", "扫描线程异常：\n" + traceback.format_exc()))

    # ---------- 自动识别交易日 ----------
    def _guess_date_network(self, source, ts_code):
        """取该股近 60 天数据里最后一根有收盘价的K线日期"""
        try:
            today = datetime.date.today()
            end = today.strftime("%Y-%m-%d")
            start = (today - datetime.timedelta(days=60)).strftime("%Y-%m-%d")
            df = fetch_hist(source, ts_code, start, end)
            if df is None or df.empty:
                return None
            df = df.dropna(subset=["close"])
            if df.empty:
                return None
            return str(df["date"].max()).replace("-", "")
        except Exception:
            return None

    def _resolve_available_date(self, date_s, universe, max_back=10):
        """指定日期没有任何源取到K线时，往回找最近一个有数据的交易日（跳过周末）"""
        if not date_s or len(date_s) != 8 or not date_s.isdigit():
            return date_s, ""
        try:
            d0 = datetime.datetime.strptime(date_s, "%Y%m%d").date()
        except Exception:
            return date_s, ""
        codes = list(universe["ts_code"].head(2))
        srcs = []
        if HAS_AK:
            srcs += ["akshare-新浪", "akshare-腾讯", "akshare-东财"]
        if HAS_BS:
            srcs.append("baostock")
        if not srcs or not codes:
            return date_s, ""
        for back in range(0, max_back + 1):
            d = d0 - datetime.timedelta(days=back)
            if d.weekday() >= 5:          # 周六周日直接跳过
                continue
            ds = d.strftime("%Y%m%d")
            for src in srcs:
                if self.stop_flag.is_set():
                    return date_s, ""
                for code in codes:
                    ok, _detail = self._probe_date(src, code, ds)
                    if ok:
                        if ds == date_s:
                            return date_s, ""
                        return ds, ("%s 各数据源都还没有当日K线，已自动改用最近交易日 %s（%s）"
                                    % (date_s, ds, os.path.basename(self.data_path(ds))))
        return date_s, ""

    # ---------- 探测某数据源能否取到当日K线 ----------
    def _probe_date(self, source, ts_code, date_s):
        """返回 (是否通过, 说明)。说明里带最后K线日期和行数，方便定位问题"""
        try:
            d = _fmt_date(date_s)
            start = (pd.to_datetime(d) - pd.Timedelta(days=20)).strftime("%Y-%m-%d")
            df = fetch_hist(source, ts_code, start, d)
            if df is None or df.empty:
                return False, "接口返回空数据"
            df = df.dropna(subset=["close"])
            if df.empty:
                return False, "返回数据里没有有效收盘价"
            last = str(df["date"].iloc[-1])
            if last == d:
                return True, f"最后一根 {last}，共 {len(df)} 行"
            return False, f"最后一根只有 {last}，没有 {d}（共 {len(df)} 行）"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 下载数据到本地 ----------
    def _download_worker(self, source, date_s, limit, start_at, scope, overwrite=False):
        try:
            if source == "baostock":
                ok, msg = login_baostock()
                if not ok:
                    self.queue.put(("error", f"baostock 登录失败：{msg}"))
                    return
                self._bs_logged = True

            universe = get_universe(source)
            if universe is None or universe.empty:
                self.queue.put(("error", "股票池为空：数据源可能被限流或网络不通"))
                return

            if not date_s or date_s.lower() == "auto":
                guess = self._guess_date_network(source, universe.iloc[0]["ts_code"])
                if not guess:
                    self.queue.put(("error", "无法自动识别交易日：数据源没有返回任何行情"))
                    return
                date_s = guess
                self.queue.put(("date", date_s))
                self.queue.put(("log", f"自动识别交易日：{date_s}"))

            # 指定日期取不到K线时，自动退到最近一个已收盘的交易日
            date_s, fb_note = self._resolve_available_date(date_s, universe)
            if fb_note:
                self.queue.put(("date", date_s))
                self.queue.put(("log", fb_note))

            path = self.data_path(date_s)
            done_codes = set()
            if overwrite and os.path.exists(path):
                try:
                    os.remove(path)
                    self.queue.put(("log", f"已按要求覆盖：删除旧文件 {os.path.basename(path)}"))
                except Exception as e:
                    self.queue.put(("log", f"删除旧文件失败：{e}"))
            if not overwrite and os.path.exists(path):
                try:
                    old = pd.read_csv(path, dtype={"code": str})
                    if list(old.columns) != RAW_COLS:
                        old = old.reindex(columns=RAW_COLS)
                        old.to_csv(path, index=False, encoding="utf-8-sig")
                        self.queue.put(("log", "旧文件列结构已统一为新格式（新增列先留空）"))
                    old["close"] = pd.to_numeric(old.get("close"), errors="coerce")
                    valid = old[old["close"].notna()]
                    if len(valid) < len(old):
                        valid.to_csv(path, index=False, encoding="utf-8-sig")
                        self.queue.put(("log",
                                        f"清理掉 {len(old) - len(valid)} 条无行情记录"))
                    done_codes = set(valid["code"].astype(str))
                    self.queue.put(("log", f"已有有效数据 {len(done_codes)} 只，将跳过重复"))
                except Exception:
                    done_codes = set()

            if scope:
                universe = universe[universe["ts_code"].str.startswith(scope)]
            universe = universe.iloc[max(0, start_at - 1):]
            if limit > 0:
                universe = universe.head(limit)
            universe = universe[~universe["ts_code"].isin(done_codes)]

            total = len(universe)
            if total == 0:
                self.queue.put(("log", "没有需要新下载的股票（本地已齐）"))
                self.queue.put(("done", {"hits": [], "tested": 0, "failed": 0,
                                         "date": date_s, "conds": {}, "stopped": False,
                                         "raw_path": path, "mode": "download"}))
                return

            self.queue.put(("total", total))
            self.queue.put(("log",
                            f"待下载 {total} 只 → {path}"
                            f"（{'覆盖模式' if overwrite else '增量模式'}）"))

            t0 = time.time()
            tested, failed, nodata = 0, 0, 0
            failed_list = []
            fail_examples = []
            buf = []

            order = [s for s in ("akshare-新浪", "akshare-腾讯", "akshare-东财", "baostock")
                     if (s.startswith("akshare") and HAS_AK) or (s == "baostock" and HAS_BS)]
            if source in order:
                order.remove(source)
                order.insert(0, source)
            cur, consec_fail = 0, 0
            self.queue.put(("log", f"数据源顺序：{' → '.join(order)}"))

            # 探测：这个日期在哪个源真能取到当天K线（多只样本探测，避免首只停牌/新股误判）
            probe_codes = universe["ts_code"].head(6).tolist()
            chosen = None
            probe_report = []
            for s in order:
                if s == "baostock" and not self._bs_logged:
                    ok, msg = login_baostock()
                    if not ok:
                        probe_report.append(f"{s}：登录失败（{msg}）")
                        self.queue.put(("log", f"探测 {s} 未通过：登录失败（{msg}）"))
                        continue
                    self._bs_logged = True

                ok_any, last_detail = False, "没有样本可探测"
                for pc in probe_codes:
                    ok_one, detail = self._probe_date(s, pc, date_s)
                    last_detail = f"{pc} → {detail}"
                    if ok_one:
                        ok_any = True
                        break
                    if self.stop_flag.is_set():
                        return
                if ok_any:
                    chosen = s
                    self.queue.put(("log", f"探测通过：{s}（{last_detail}）"))
                    break
                probe_report.append(f"{s}：{last_detail}")
                self.queue.put(("log", f"探测 {s} 未通过：{last_detail}"))

            if chosen is None:
                self.queue.put((
                    "error",
                    f"{date_s} 在全部数据源都取不到当天K线，无法下载。\n\n"
                    "各数据源探测结果：\n" + "\n".join("  • " + r for r in probe_report) +
                    "\n\n怎么判断：\n"
                    "1) 若显示“timed out / 网络接收错误 / 连接失败”→ 是网络问题，"
                    "换网络（如手机热点）或关掉代理/VPN 再试；\n"
                    "2) 若显示“最后一根只有 X，没有 Y”→ 该日期数据源还没有，"
                    "改填最近一个已收盘的交易日；\n"
                    "3) 若显示“接口返回空数据”→ 该源当天被限流，等 10~30 分钟再试。"
                ))
                return

            if chosen != order[cur]:
                cur = order.index(chosen)
            self.queue.put(("log", f"探测通过：本日使用数据源 {order[cur]}"))

            def flush_raw():
                if not buf:
                    return
                pd.DataFrame(buf).reindex(columns=RAW_COLS).to_csv(
                    path, mode="a", header=not os.path.exists(path),
                    index=False, encoding="utf-8-sig")
                buf.clear()

            for i, (_, row) in enumerate(universe.iterrows(), start=1):
                if self.stop_flag.is_set():
                    break
                code, name = row["ts_code"], row["name"]
                tested += 1
                self.queue.put(("cur", code, name))
                ok_done = False
                err_msg = ""
                for attempt in range(3):
                    try:
                        src = order[cur]
                        if src == "baostock" and not self._bs_logged:
                            ok, msg = login_baostock()
                            if not ok:
                                raise RuntimeError(f"baostock 登录失败：{msg}")
                            self._bs_logged = True

                        d = _fmt_date(date_s)
                        start = (pd.to_datetime(d) - pd.Timedelta(days=130)).strftime("%Y-%m-%d")
                        t_fetch = time.time()
                        df = fetch_hist(src, code, start, d)
                        cost = time.time() - t_fetch
                        if cost > 15:
                            self.queue.put(("log", f"慢请求：{code} 用了 {cost:.0f} 秒"))
                        m = metrics_from_hist(df, date_s)

                        if m is None:
                            nodata += 1          # 只计数，不写入文件，避免污染本地数据
                        else:
                            m["code"] = code
                            m["name"] = name
                            rec = dict(m)
                            rec["matched"] = 0
                            rec["source"] = src
                            rec["note"] = ""
                            buf.append(rec)
                        consec_fail = 0
                        ok_done = True
                        break
                    except Exception as e:
                        err_msg = f"{type(e).__name__}: {e}"
                        low = err_msg.lower()
                        if "登录" in err_msg or "login" in low or "未登录" in err_msg:
                            logout_baostock()      # 先释放旧会话再重登
                            self._bs_logged = False
                        if attempt < 2 and not self.stop_flag.is_set():
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break

                if not ok_done:
                    failed += 1
                    consec_fail += 1
                    failed_list.append([code, name, order[cur], err_msg])
                    if len(fail_examples) < 5:
                        fail_examples.append(f"{code} {order[cur]}: {err_msg}")
                    if consec_fail >= 10 and cur < len(order) - 1:
                        cur += 1
                        consec_fail = 0
                        self.queue.put(("log",
                                        f"连续失败 10 只，自动切换数据源 → {order[cur]}"))
                elif consec_fail >= 3:
                    pass

                if i % 800 == 0:
                    # 定期重登：先释放旧会话，避免服务端认为重复登录而拒连
                    logout_baostock()
                    self._bs_logged = False

                self.queue.put(("progress", i, total, 0))
                if i % 25 == 0:
                    flush_raw()
                    el = time.time() - t0
                    eta = el / i * (total - i) / 60
                    self.queue.put(("log", f"[{i}/{total}] 无数据 {nodata}｜失败 {failed}｜"
                                            f"已用 {el/60:.1f} 分｜预计还需 {eta:.1f} 分"))
                time.sleep(0.05)

            if self.stop_flag.is_set():
                self.queue.put(("log", f"已停止：处理到第 {tested} 只，正在写入文件…"))
            flush_raw()

            if failed_list:
                fail_path = os.path.join(OUT_DIR, f"failed_{date_s}.csv")
                pd.DataFrame(failed_list, columns=["code", "name", "source", "error"]).to_csv(
                    fail_path, index=False, encoding="utf-8-sig")
                self.queue.put(("log", f"失败清单已保存：{fail_path}（下次下载会自动重试这些）"))
                for fe in fail_examples:
                    self.queue.put(("log", f"  失败示例：{fe}"))

            self.queue.put(("done", {
                "hits": [], "tested": tested, "failed": failed, "date": date_s,
                "conds": {}, "stopped": self.stop_flag.is_set(),
                "raw_path": path, "mode": "download", "nodata": nodata,
            }))
        except Exception:
            self.queue.put(("error", "下载线程异常：\n" + traceback.format_exc()))

    # ---------- 本地数据筛选（不联网） ----------
    def _scan_local(self, path, conds, limit, start_at, scope, date_s,
                    mode="AND", topn=0, dd_cap=-12.0):
        if not path or not os.path.exists(path):
            self.queue.put(("error", "本地数据文件不存在"))
            return
        try:
            raw = pd.read_csv(path, dtype={"code": str})
        except Exception as e:
            self.queue.put(("error", f"读取本地文件失败：{e}"))
            return

        if "code" not in raw.columns:
            self.queue.put(("error", "本地文件缺少 code 列，可能不是扫描导出的数据"))
            return

        total_all = len(raw)
        self.queue.put(("log", f"{os.path.basename(path)} 共 {total_all} 条记录"))
        miss = [k for k in ("smooth", "dd20", "upvol", "bias20") if k not in raw.columns]
        if miss and any(k in conds for k in ("smooth", "dd20", "upvol", "bias20_cap")):
            self.queue.put(("log",
                            f"注意：该文件没有 {', '.join(miss)} 列（旧格式），"
                            "相关条件/打分自动降级；重新下载该日数据后即可生效"))
        if limit > 0 and total_all > limit:
            self.queue.put(("log", f"提醒：数量填了 {limit}，命中后会按评分取前 {limit} 只；"
                                    f"要保留全部命中，请把数量改成「全部」"))

        # v63：交易日一律以池文件 date 列的最大值为准，界面填的今天/其它日期只作兜底
        pool_date = None
        if "date" in raw.columns:
            try:
                pool_date = pd.to_datetime(raw["date"], errors="coerce") \
                    .dt.strftime("%Y%m%d").max()
            except Exception:
                pool_date = None
        if pool_date:
            if date_s and str(date_s).lower() != "auto" and pool_date != str(date_s):
                self.queue.put(("log", f"池文件日期 {pool_date} 与界面 {date_s} 不一致，按池文件 {pool_date} 计算"))
            date_s = pool_date
        elif not date_s or str(date_s).lower() == "auto":
            date_s = datetime.date.today().strftime("%Y%m%d")
        self.queue.put(("date", date_s))
        self.queue.put(("log", f"本地池交易日：{date_s}"))

        if scope:
            raw = raw[raw["code"].astype(str).str.startswith(scope)]
        # 注意：这里不再先按序号切片。序号/数量改为「命中之后按评分取第几到第几只」，
        # 否则模型池按分数降序时，头部全是低换手缩量大票，一取前 N 条就必然空。
        total = len(raw)
        if total == 0:
            self.queue.put(("error", "本地文件里没有可筛选的数据（范围/序号超出）"))
            return

        self.queue.put(("total", total))
        self.queue.put(("log", f"本地数据：{os.path.basename(path)}，待筛选 {total} 条"))

        hits = []
        gate = gate_conds(conds, mode)

        # 先用整份文件做当日截面分位打分（0~100），再按门槛过滤，分数才具有可比性
        recs = []
        for r in raw.to_dict("records"):
            m = {
                "code": r.get("code"),
                "name": r.get("name"),
                "date": r.get("date"),
                "close": _num(r.get("close")),
                "pct_chg": _num(r.get("pct_chg")),
                "amount_yi": _num(r.get("amount_yi")),
                "turnover": _num(r.get("turnover")),
                "amplitude": _num(r.get("amplitude")),
                "ret20": _num(r.get("ret20")),
                "vol_ratio": _num(r.get("vol_ratio")),
                "above_ma20": _bool(r.get("above_ma20")),
                "ma20_up": _bool(r.get("ma20_up")),
            }
            # 质量因子 / 偏离度（新格式数据里才有，旧文件自动跳过）
            for _k in ("smooth", "dd20", "upvol", "bias20"):
                _v = r.get(_k)
                if _v is not None and pd.notna(_v):
                    try:
                        m[_k] = float(_v)
                    except Exception:
                        pass
            recs.append(m)

        attach_pct_scores(recs)
        self.queue.put(("log", f"分位评分完成：{len(recs)} 只，因子权重 "
                                "顺滑30/回撤30/量比15/放量15/成交10"))

        # v57：勾了「日K买点」时，对已过其它条件的候选读本地 K 线补字段
        need_kj = any(k in gate for k in KJ_KEYS)
        kj_gate = {k: v for k, v in gate.items() if k not in KJ_KEYS}
        if need_kj:
            try:
                import kj_cond_v2 as kjf
            except Exception as _e:
                kjf = None
                self.queue.put(("log", f"日K买点不可用（{_e}），相关条件按“缺数据跳过”处理"))
            if kjf is not None:
                t_kj = time.time()
                if "idx_above" in gate:
                    _iv = kjf.idx_ok()
                    if _iv is False:
                        self.queue.put(("log",
                                        "⚠ 上证当前不在 50 日线上，「大盘在50日线上」这条会把全部票拦下"
                                        "（想先看个股就先取消这条勾选）"))
                    elif _iv is None:
                        self.queue.put(("log",
                                        "⚠ 大盘 50 日线数据取不到，这条按“跳过”处理"))
                cand = [m for m in recs
                        if not pd.isna(m["close"]) and pass_cond(m, kj_gate)]
                self.queue.put(("log", f"日K买点：{len(cand)} 只候选读本地 K 线算字段…"))
                miss = 0
                nfund = 0
                for j, m in enumerate(cand, start=1):
                    if self.stop_flag.is_set():
                        break
                    f = kjf.from_local(m["code"], date_s)
                    if f:
                        m.update(f)
                        if m.get("fund5") is not None:
                            nfund += 1
                    else:
                        m["kj_ok"] = False
                        miss += 1
                    if j % 500 == 0:
                        self.queue.put(("log", f"  K线字段 {j}/{len(cand)}，缺K线/日期不符 {miss}"))
                self.queue.put(("log",
                                f"日K买点字段完成：候选 {len(cand)} 只，缺K线/日期不符 {miss} 只"
                                f"（这些票日K条件跳过），用时 {time.time() - t_kj:.1f} 秒"))
                if "kj_fund5" in gate:
                    if nfund * 3 < len(cand):
                        self.queue.put(("log",
                                        f"⚠ 本地资金库只有 {nfund}/{len(cand)} 只有 5 日主力数据，"
                                        "「5日主力净流入>0」对多数票只能跳过（可在日K页逐只打开补数）"))

        dropped_dd = 0
        for i, m in enumerate(recs, start=1):
            if self.stop_flag.is_set():
                break

            ok = (not pd.isna(m["close"])) and pass_cond(m, gate)
            if ok and dd_cap and _known(m, "dd20") and m["dd20"] < dd_cap:
                ok = False                      # 回撤兜底：超上限直接剔除
                dropped_dd += 1
            if ok:
                hits.append(m)

            self.queue.put(("progress", i, len(recs), len(hits)))

        if dd_cap:
            if dropped_dd:
                self.queue.put(("log", f"回撤兜底（≤{dd_cap}% 剔除）：拦下 {dropped_dd} 只"))
            else:
                self.queue.put(("log", f"回撤兜底（≤{dd_cap}%）：无票触发"))

        gated = len(hits)

        # 门槛后按评分降序排序，再按「起始序号 / 数量」截取这一段（序号指命中名单里的排名）
        hits.sort(key=lambda x: x.get("score") or 0, reverse=True)
        if start_at > 1 or limit > 0:
            end = (start_at - 1 + limit) if limit > 0 else None
            picked = hits[(start_at - 1):end]
            hi_txt = (start_at - 1 + limit) if limit > 0 else gated
            self.queue.put(("log",
                            f"门槛后 {gated} 只 → 按评分排序取第 {start_at}~{hi_txt} 只，"
                            f"保留 {len(picked)} 只"))
            hits = picked

        for m in hits:
            self.queue.put(("row", dict(m)))

        if topn > 0 and len(hits) > topn:
            hits = sorted(hits, key=lambda x: x.get("score") or 0, reverse=True)[:topn]
            self.queue.put(("log", f"评分取前 {topn}：门槛后 {gated} 只 "
                                    f"→ 保留评分最高的 {len(hits)} 只"))
        elif topn > 0:
            self.queue.put(("log", f"门槛后只有 {gated} 只，不足 {topn} 只，全部保留"))

        self.queue.put(("done", {
            "hits": hits, "tested": total, "failed": 0, "date": date_s,
            "conds": conds, "stopped": self.stop_flag.is_set(),
            "raw_path": "", "gated": gated, "mode": mode, "topn": topn,
        }))

    # ---------- 队列 ----------
    def _poll_queue(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]

                if kind == "date":
                    self.date_var.set(item[1])
                elif kind == "cur":
                    self._last_code = f"{item[1]} {item[2]}"
                    self._last_tick = time.time()
                    self._stall_warned = False
                    self.status_var.set(f"正在处理 {self._last_code}")
                elif kind == "total":
                    self.status_var.set(f"共 {item[1]} 只待扫描")
                    self.progress["maximum"] = max(1, item[1])
                elif kind == "progress":
                    self._last_tick = time.time()
                    self._stall_warned = False
                    i, total, hits = item[1], item[2], item[3]
                    self.progress["value"] = i
                    self.status_var.set(
                        f"{i}/{total}｜命中 {hits} 只｜正在处理 {getattr(self, '_last_code', '')}")
                elif kind == "row":
                    r = item[1]
                    try:
                        r["score"] = score_of(r)
                    except Exception:
                        r["score"] = 0.0
                    self.results.append(r)
                    self.tree.insert("", "end",
                                     values=[self._fmt_cell(r, c[0]) for c in RESULT_COLS],
                                     tags=("even" if len(self.results) % 2 == 0 else "odd",))
                    self.result_title.configure(text=f"筛选结果：{len(self.results)} 只")
                elif kind == "log":
                    self._last_tick = time.time()      # 训练/下载有日志就说明没卡死
                    self._stall_warned = False
                    self.log_line(item[1])
                elif kind == "bt_status":
                    if getattr(self, "bt_state_lbl", None) is not None:
                        self.bt_state_lbl.configure(text=item[1])
                elif kind == "nl_result":
                    self._apply_nl_result(item[1])
                elif kind == "hot_picks":
                    picks, src = item[1]
                    self._hot_refreshing = False
                    if picks:
                        self._hot_picks = picks
                        self._hot_fresh = (src == "ok")
                        self._hot_refresh()
                elif kind == "error":
                    self.log_line(item[1])
                    messagebox.showerror("出错", item[1])
                    self._finish_run()
                elif kind == "done":
                    self._on_scan_done(item[1])
                elif kind == "upd_done":
                    self._on_pipeline_done(item[1])
                elif kind == "t_scan_done":
                    self._t_apply(item[1][0], item[1][1])
                elif kind == "t_scan_progress":
                    self.log_line(item[1])
                    try:                                  # "[3/10] …" → 按钮上显示进度
                        i_n = item[1].split("]")[0].strip("[")
                        self.t_btn_run.configure(text=f"排查中 {i_n}")
                    except Exception:
                        pass
                elif kind == "st_scan_done":
                    self._st_apply(*item[1])
                elif kind == "st_basic_done":
                    self._st_apply_basic(*item[1])
                elif kind == "st_tech_done":
                    self._st_apply_tech(*item[1])
                elif kind == "st_noticeagent_done":
                    self._st_apply_noticeagent(*item[1])
                elif kind == "rv_done":
                    self._rv_apply(*item[1])
                elif kind == "rv_status":
                    self._rv_apply_status(*item[1])
                elif kind == "st_llm_test_done":
                    self._st_apply_llm_test(*item[1])
                elif kind == "rv_llm_test_done":
                    self._rv_apply_llm_test(*item[1])
                elif kind == "kl_aux":
                    self._kl_apply_aux(*item[1])
                elif kind == "kl_kline":
                    self._kl_apply_kline(*item[1])
                elif kind == "kl_minute":
                    self._kl_apply_minute(*item[1])
                elif kind == "kl_rt":
                    self._kl_apply_rt(*item[1])
                elif kind == "section":
                    self._apply_section(item[1])
                elif kind == "section_err":
                    self._section_loading = False
                    self.log_line(item[1])
                elif kind == "section_recheck_done":
                    # v245：截面形态/买点回查线程完成，清忙标志后按补齐字段完整重筛
                    self._section_recheck_busy = False
                    self._filter_section()
                elif kind == "section_auto_done":
                    # v165：自动链路截面子进程已写完磁盘缓存；内存未持有截面则重读上屏，
                    # 重读仍空（子进程失败）再起内存 worker 兜底。
                    self._section_loading = False
                    if self._section_rows is None:
                        self._load_section_cache()
                        if self._section_rows is not None:
                            self._filter_section()
                            self._start_pick_rt()
                        elif not self._section_auto_busy:
                            self._section_loading = True
                            threading.Thread(target=self._section_worker, daemon=True).start()
                elif kind == "pick_rt":
                    self._apply_pick_rt(item[1])
                elif kind == "watch_rt":
                    self._apply_watch_rt(item[1])
        except queue.Empty:
            pass
        except Exception as e:
            # 单个消息处理出错也不能让轮询停摆，否则界面看起来就是「点了没反应」
            try:
                self.log_line(f"消息处理异常：{type(e).__name__}: {e}")
            except Exception:
                pass

        # 卡死看门狗：超过阈值没有任何进度才提示（拉K线/训练阈值为 90 秒）
        if self.running and not self._stall_warned:
            limit = getattr(self, "_stall_limit", 40)
            if time.time() - self._last_tick > limit:
                self._stall_warned = True
                if limit >= 90:
                    self.log_line(f"⚠ 已 {limit} 秒没有任何输出。拉K线/训练开头要拉股票池、攒批次，"
                                  "本来就安静；再等一会还没动静就点「停止」换个数据源"
                                  "（新浪 / 东财 / baostock）")
                else:
                    self.log_line(f"⚠ 已 {limit} 秒没有任何进度，当前数据源可能被限流或网络卡住。"
                                  "建议点「停止」后换一个数据源（新浪 / 东财 / baostock）再试")
        self.root.after(120, self._poll_queue)

    def _on_scan_done(self, stats):
        # v66：先复位按钮/运行态，再渲染结果；渲染/保存抛异常也不能把「开始选股」卡在禁用态
        self._finish_run()
        try:
            if stats.get("mode") == "download":
                flag = "（已手动停止）" if stats.get("stopped") else ""
                self.log_line(f"下载结束{flag}：处理 {stats['tested']} 只，无数据 "
                              f"{stats.get('nodata', 0)} 只，失败 {stats['failed']} 只")
                self.log_line(f"本地数据文件：{stats['raw_path']}")
                self.status_var.set(f"下载完成｜{stats['tested']} 只")
                self.date_var.set(stats.get("date", self.date_var.get()))
                self.refresh_local_files()
                return

            hits, tested, failed = stats["hits"], stats["tested"], stats["failed"]
            flag = "（已手动停止）" if stats["stopped"] else ""
            self.log_line(f"选股结束{flag}：检测 {tested} 只，命中 {len(hits)} 只")
            raw_path = stats.get("raw_path")
            if raw_path:
                self.log_line(f"本次筛选明细已保存：{raw_path}")
            gated, topn = stats.get("gated"), stats.get("topn") or 0
            ncond = getattr(self, "_scan_ncond", 0)
            tail = f"｜条件 {ncond} 条" if ncond else ""
            if gated is not None and topn:
                self.result_title.configure(
                    text=f"筛选结果：{len(hits)} 只（门槛后 {gated} 只，取评分前 {topn}{tail}）")
            else:
                self.result_title.configure(
                    text=f"筛选结果：{len(hits)} 只（按评分排序{tail}）")
            self.results = list(hits)
            if self.results and any("score" not in r for r in self.results):
                attach_pct_scores(self.results)     # 网络扫描路径：结果集内归一化
            if self.results:
                self.results.sort(key=lambda x: x.get("score", 0) or 0, reverse=True)
                self._render_pick()
                top = self.results[:10]
                self.log_line("评分前 10：" + "，".join(
                    f"{r.get('name','')}({r.get('score', 0)})" for r in top))
            self.status_var.set(f"完成｜检测 {tested}｜命中 {len(hits)}")
            stats.setdefault("cond_state", getattr(self, "_scan_cond_snap", None))
            self._last_scan = stats
            if hits:
                if self.btn_save is not None:
                    self.btn_save.configure(state="normal")
                self.set_export_state("normal")
                if getattr(self, "autosave_var", None) is not None and self.autosave_var.get():
                    try:
                        self.save_result(auto=True)
                    except Exception as e:
                        self.log_line(f"自动保存失败：{e}")
        except Exception as e:
            try:
                self.log_line(f"结果处理异常（按钮已恢复）：{type(e).__name__}: {e}")
            except Exception:
                pass

    def _finish_run(self):
        self.running = False
        self.btn_run.configure(state="normal")
        self.btn_download.configure(state="normal")
        # v65：停止按钮空闲时也保持亮色；stop_scan 内有 running 守卫，空闲点击不会误停
        self.btn_stop.configure(state="normal")
        self.btn_stop_snap.configure(state="normal")
        self._set_update_buttons("normal")

    # ---------- 保存 / 历史 ----------
    def _history_base_name(self):
        """历史方案的名称前缀：用哪份数据就用它的文件名（去掉 .csv）
        —— 本地池 → data_20261203_lgb 这种；走网络 → 数据源_交易日"""
        try:
            p = self._selected_local_file()
        except Exception:
            p = None
        if p:
            return os.path.splitext(os.path.basename(p))[0]
        src = (self.source_var.get() or "选股").strip().replace(" ", "")
        d = (self.date_var.get().strip() or "auto").replace(" ", "")
        return f"{src}_{d}"

    def save_result(self, auto=False):
        if not self.results:
            if not auto:
                messagebox.showinfo("提示", "没有结果可保存")
            return
        # 命名：数据名 + 保存时刻（月日_时分）+ 几只股票
        now = datetime.datetime.now()
        default = (f"{self._history_base_name()}_{now.strftime('%m%d_%H%M')}"
                   f"_{len(self.results)}只")
        if auto:
            name = default
        else:
            name = simpledialog.askstring("保存方案",
                                          "方案名（默认＝数据名_时间_只数，可改）：",
                                          initialvalue=default)
            if not name or not name.strip():
                return
        name = name.strip().replace("/", "_").replace("\\", "_")

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"{ts}_{name}.csv"
        fpath = os.path.join(HIST_DIR, fname)

        pd.DataFrame(self.results).to_csv(fpath, index=False, encoding="utf-8-sig")

        last = self._last_scan or {}
        meta = {
            "file": fname,
            "name": name,
            "source": last.get("source", self.source_var.get()),
            "date": last.get("date", self.date_var.get().strip()),
            "count": len(self.results),
            "created": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "conds": last.get("cond_text", ""),
            "conds_state": last.get("cond_state") or self._cond_state(),   # v61：可一键复现的条件快照
        }
        idx = self._load_index()
        idx.insert(0, meta)
        with open(INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)

        self.refresh_history()
        self.log_line(f"已存入历史：{fname}（{len(self.results)} 只）")
        if not auto:
            messagebox.showinfo("保存成功", f"已存入历史：{name}\n共 {len(self.results)} 只")

    def save_watchlist(self):
        """v98：把当前命中名单逐只追加进固定自选清单（去重、不覆盖原有行）；
        不再生成时间戳快照 csv/json，清单 `out\\自选\\自选股.csv` 是唯一自选数据。"""
        if not self.results:
            messagebox.showinfo("提示", "当前没有结果可保存")
            return
        items = []
        for r in self.results:
            c6 = self._plain_code(r.get("code") or r.get("sym"))
            if not c6:
                continue
            items.append({
                "code": c6,
                "name": r.get("name"),
                "price": r.get("close"),
                "industry": r.get("industry"),
            })
        added, dup = self._watchlist_add(items)
        total = len(self._watchlist_read())
        self.log_line(f"自选：追加 {len(added)} 只，已存在 {len(dup)} 只，清单共 {total} 只")
        messagebox.showinfo("已加入自选",
                            f"新增 {len(added)} 只，已在清单 {len(dup)} 只。\n"
                            f"清单共 {total} 只：\n{self._watchlist_path()}")
        self._refresh_watch_tab()

    def export_excel(self):
        """把当前结果表一键导出为 Excel（.xlsx），带表头样式、冻结首行、画好列宽"""
        from tkinter import filedialog
        if not self.results:
            messagebox.showinfo("提示", "当前没有结果可导出，请先跑一次选股")
            return
        cols = [(k, t, w) for k, t, w in RESULT_COLS]
        df = pd.DataFrame(self.results)
        for k, _, _ in cols:
            if k not in df.columns:
                df[k] = None
        df = df[[k for k, _, _ in cols]]
        df.columns = [t for _, t, _ in cols]

        default = datetime.datetime.now().strftime("选股结果_%m%d_%H%M") + ".xlsx"
        path = filedialog.asksaveasfilename(
            title="导出电子表格", defaultextension=".xlsx", initialdir=OUT_DIR,
            initialfile=default,
            filetypes=[("Excel 工作簿 (*.xlsx)", "*.xlsx")])
        if not path:
            return
        # 只出 xlsx：无论用户是否手打了 .xls / .csv，一律按 Excel 工作簿存
        root_name, ext = os.path.splitext(path)
        if ext.lower() != ".xlsx":
            path = root_name + ".xlsx"
        try:
            try:
                from openpyxl.styles import Alignment, Font, PatternFill
                from openpyxl.utils import get_column_letter
            except ImportError:
                messagebox.showerror("缺少组件",
                                     "没有安装 openpyxl，无法生成 Excel。\n请先执行：pip install openpyxl")
                return
            with pd.ExcelWriter(path, engine="openpyxl") as w:
                df.to_excel(w, index=False, sheet_name="选股结果")
                ws = w.book.active
                hdr_fill = PatternFill("solid", fgColor="DCE6F1")
                for j, (_, title, width) in enumerate(cols, start=1):
                    cell = ws.cell(row=1, column=j, value=title)
                    cell.font = Font(bold=True)
                    cell.fill = hdr_fill
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    ws.column_dimensions[get_column_letter(j)].width = max(9, width / 7.2)
                for row in range(2, ws.max_row + 1):
                    for j in range(1, len(cols) + 1):
                        c = ws.cell(row=row, column=j)
                        if isinstance(c.value, float):
                            c.number_format = "0.00"
                        c.alignment = Alignment(horizontal="center")
                ws.freeze_panes = "A2"
                ws.auto_filter.ref = ws.dimensions
        except Exception as e:
            messagebox.showerror("导出失败", f"{type(e).__name__}: {e}")
            self.log_line(f"导出电子表格失败：{e}")
            return
        self.log_line(f"已导出电子表格：{os.path.basename(path)}（{len(df)} 只）")
        messagebox.showinfo("导出成功", f"已导出 {len(df)} 只到：\n{path}")

    @staticmethod
    def _plain_code(raw):
        """把 sz.000001 / SH600000 / 600000.SH 之类的写法统一成纯 6 位代码"""
        s = str(raw).strip().lower()
        for p in ("sh.", "sz.", "bj.", "sh", "sz", "bj"):
            if s.startswith(p) and any(ch.isdigit() for ch in s):
                s = s[len(p):]
                break
        s = s.split(".")[0]
        digits = "".join(ch for ch in s if ch.isdigit())
        return digits.zfill(6)[-6:] if digits else ""

    def export_ths_codes(self):
        """导出同花顺「手动上传 / 自选股导入」认的文件（txt 或 真 xls）：
        - 首行必须有「股票代码 / 股票名称」表头，否则同花顺报“仅支持具有股票名称或股票代码内容的文件”
        - 同花顺只认 .xls（97-2003）和 .txt，.xlsx / .csv 一律不认
        """
        from tkinter import filedialog
        watch = self._watchlist_read()
        if not watch:
            messagebox.showinfo("提示", "自选清单为空，先加入自选")
            return
        rows, seen = [], set()
        for r in watch:
            c = self._plain_code(r.get("代码", ""))
            if not c or c in seen:
                continue
            seen.add(c)
            rows.append((c, str(r.get("名称", "") or "").strip()))
        if not rows:
            messagebox.showwarning("提示", "清单里没有可识别的股票代码")
            return

        default = datetime.datetime.now().strftime("同花顺自选_%m%d_%H%M") + ".xls"
        path = filedialog.asksaveasfilename(
            title="导出同花顺自选（xls / txt）", defaultextension=".xls",
            initialdir=OUT_DIR, initialfile=default,
            filetypes=[("Excel 97-2003 工作簿 (*.xls)", "*.xls"),
                       ("文本文件 (*.txt)", "*.txt")])
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".xls", ".txt"):
            path += ".xls"
            ext = ".xls"
        try:
            if ext == ".txt":
                lines = ["股票代码\t股票名称"] + [f"{c}\t{n}" for c, n in rows]
                with open(path, "w", encoding="utf-8", newline="\r\n") as f:
                    f.write("\n".join(lines) + "\n")
            else:
                try:
                    import xlwt
                except ImportError:
                    messagebox.showerror("缺少组件",
                                         "没有安装 xlwt，无法生成 .xls。\n请先执行：pip install xlwt")
                    return
                if len(rows) > 65000:
                    messagebox.showwarning("提示", "结果超过 6.5 万只，xls 单表放不下，请改用 txt")
                    return
                wb = xlwt.Workbook(encoding="utf-8")
                ws = wb.add_sheet("自选股")
                hdr = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour ice_blue;"
                                  " align: horiz center, vert center")
                cell_fmt = xlwt.easyxf("align: horiz center")
                ws.write(0, 0, "股票代码", hdr)
                ws.write(0, 1, "股票名称", hdr)
                ws.col(0).width = 3600
                ws.col(1).width = 7000
                for i, (c, n) in enumerate(rows, start=1):
                    ws.write(i, 0, c, cell_fmt)   # 写字符串，保住 000001 的前导 0
                    ws.write(i, 1, n, cell_fmt)
                wb.save(path)
        except Exception as e:
            messagebox.showerror("导出失败", f"{type(e).__name__}: {e}")
            self.log_line(f"导出同花顺自选失败：{e}")
            return
        self.log_line(f"已导出同花顺自选：{os.path.basename(path)}（{len(rows)} 只）")
        messagebox.showinfo("导出成功",
                            f"已导出 {len(rows)} 只到：\n{path}\n\n"
                            "上传时若还要选文件，用同花顺的「手动上传」，"
                            "第一行表头「股票代码」别删，格式选 xls（或 txt）。")

    def _load_index(self):
        if not os.path.exists(INDEX_FILE):
            return []
        try:
            with open(INDEX_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def refresh_history(self):
        self._history = self._load_index()
        if not getattr(self, "hist_list", None):
            return                      # v88：历史列表界面入口已移除，仅维护内存索引
        self.hist_list.delete(0, "end")
        for it in self._history:
            # 列表只显示方案名：名称里已经带了数据名和时间，行首就不用再挂一遍保存日期
            self.hist_list.insert("end", it["name"])

    def load_history(self):
        if not getattr(self, "hist_list", None):
            return                      # v88：历史列表入口已移除
        sel = self.hist_list.curselection()
        idx = sel[0] if sel else -1
        if idx < 0 or idx >= len(self._history):
            messagebox.showinfo("提示", "请先选中一条历史方案")
            return
        item = self._history[idx]
        path = os.path.join(HIST_DIR, item["file"])
        if not os.path.exists(path):
            messagebox.showerror("失败", "对应结果文件不存在")
            return
        df = pd.read_csv(path, dtype={"code": str})
        self.results = df.to_dict("records")
        for r in self.results:
            r.setdefault("sym", r.get("code", ""))
        self._render_pick()
        self.result_title.configure(text=f"历史方案：{item['name']}（{len(df)} 只）")
        self.log_line(f"已加载历史方案：{item['name']}｜{item['date']}｜{len(df)} 只")
        # v61：老方案（v60 及以前）没有条件快照，只有文字；有快照就一键恢复
        st = item.get("conds_state")
        if st and self._apply_cond_state(st):
            n, kj = self._cond_on_count()
            self.log_line(f"已恢复该方案当时的条件：回撤兜底≤{self.ddcap_var.get()}%、"
                          f"已勾 {n} 条（其中日K {kj} 条）")
        elif item.get("conds"):
            self.log_line(f"该方案当时的条件（旧版仅存文字，不能自动勾）：{item['conds']}")
        if self.btn_save is not None:
            self.btn_save.configure(state="normal")
        self.set_export_state("normal")

    def delete_history(self):
        if not getattr(self, "hist_list", None):
            return                      # v88：历史列表入口已移除
        sel = self.hist_list.curselection()
        idx = sel[0] if sel else -1
        if idx < 0 or idx >= len(self._history):
            return
        item = self._history[idx]
        if not messagebox.askyesno("确认", f"删除方案「{item['name']}」？"):
            return
        path = os.path.join(HIST_DIR, item["file"])
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
        idx = [x for x in self._load_index() if x["file"] != item["file"]]
        with open(INDEX_FILE, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)
        self.refresh_history()
        self.log_line(f"已删除方案：{item['name']}")

    def _on_close(self):
        self._stop_pick_rt()
        self._stop_watch_rt()
        self._stop_full_tick()
        self._stop_kline_guard()
        try:
            if self._auto_kline_proc is not None:
                self._auto_kline_proc.terminate()
        except Exception:
            pass
        try:
            if getattr(self, "_rv_proc", None) is not None:
                self._rv_proc.terminate()
        except Exception:
            pass
        try:
            if HAS_BS and self._bs_logged:
                bs.logout()
        except Exception:
            pass
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        root.call("tk", "scaling", 1.2)
    except Exception:
        pass
    app = ScreenerApp(root)
    app.refresh_history()
    root.mainloop()


if __name__ == "__main__":
    main()
