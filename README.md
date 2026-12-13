# 智能选股（Stock Screener）

**仓库镜像**（内容一致，二选一访问）：
- Gitee：<https://gitee.com/muxiaoyu240/stock-screener>
- GitHub：<https://github.com/muxiaoyu240/stock-screener>

> 一个本地运行的 A 股**条件筛选与复盘工具**：基于公开行情与财务数据，按你勾选的多维度条件从全市场截面中筛出候选，配合本地日 K 线、资金流、风险排查与可选的大模型个股分析做复核。

⚠️ **免责声明**：本项目仅用于**技术研究与数据条件筛选**，**不构成任何投资建议，不预测涨跌，不荐股，不提供买卖点 / 目标价 / 仓位建议，不承诺任何收益**。股市有风险，决策与后果由使用者自行承担。所有行情、财务数据来自下方公开接口，数据准确性以官方披露为准。

---

## 功能特性

- **多维度规则选股**：涨幅、现价、换手、振幅、量比、所属行业 / 概念、财务（ROE、净利润、净利润增速、现金流）、主力资金等条件勾选后即时筛选；ST / 风险警示股、亏损股可单独归类或开关剔除。
- **自然语言条件**：口语化描述（如“近 5 日涨超 3%、资金为正、每股收益大于 0.5 元”）由本地翻译器转为可计算条件，并内置常用热门组合话术。
- **自选清单**：命中名单可追加到固定自选清单，支持导出同花顺识别的 `.xls` / `.txt`。
- **截面回看与连续在榜**：按历史打分池 / 截面回看，支持多池交集筛选连续在榜个股。
- **风险排查**：基于公告关键词与财报规则，把 ST / 退市 / 立案调查 / 处罚违规 / 亏损 / 减持解禁 / 质押诉讼等分组标注，命中负面档可剔除。
- **个股分析（可选大模型）**：基本面、技术面、公告解析三类本地 agent；可接入任意 OpenAI 兼容接口（如 DeepSeek），未配置 Key 或调用失败时自动回退本地规则。
- **日 K 线**：本地复权日线，均线 / 成交量 / 主力资金副图，经典蜡烛形态标注，十字光标平移缩放，支持周线 / 月线 / 分时，盘中可刷新实时报价。
- **每日复盘**：指数表现、涨跌家数、涨跌停 / 炸板 / 连板近似、强弱板块与风险信号的本地归纳。
- **LightGBM 打分（可选）**：规则选股之外提供模型分与分位；模型需自行训练，仓库**不附带训练好的权重**（见下文「模型与训练」）。
- **键盘精灵**：按代码 / 名称 / 拼音首字母简拼快速检索个股。

## 环境要求

- 64 位 Python 3.10+（开发与实测环境为 Python 3.12；akshare 在 32 位 Python 上无轮子）
- Windows / macOS / Linux 均可运行界面（tkinter 随 Python 安装）；行情接口以 A 股为准

## 快速开始

```bash
# 1. 安装依赖
python -m pip install -r requirements.txt

# 2. （可选）配置大模型：把样例复制到 cache/ 后填写 api_key；不配置则全程本地规则运行
cp config.example.json cache/llm_config.json   # Windows: copy config.example.json cache\llm_config.json

# 3. 启动界面
python app.py
```

首次使用建议先在「数据与模型」页点 **一键更新全部**：增量补 K 线 → 刷新基础资料 / 快照 / 财务库 → 生成打分池（打分需已有模型，见下）。也可命令行准备数据：

```bash
python tools/download_all_5y_v3.py --years 5 --adjust qfq   # 全量下载近 5 年日线（首次）
python tools/update_kline_v5.py --days 90 --workers 6         # 日常增量补 K 线
```

## 模型与训练

仓库**不附带** LightGBM 模型权重（`rank_model.txt`）与训练元信息。规则条件选股不依赖模型即可使用；如需模型打分，自行训练：

```bash
python scripts/train_model_v1.py          # 重建面板 → 构造样本 → LightGBM 训练（全程本地）
python scripts/lgb_predict_v2.py --write-pool   # 用训练出的模型生成打分池
python scripts/lgb_backtest_v2.py         # 可选：回测核对指标是否退化
```

> 训练耗时与机器、样本量相关；训练前会自动备份旧模型。没有模型时，界面模型分列留空，不影响规则筛选。

## 目录结构

```
stock-screener/
├── app.py                  # 界面入口（tkinter 主程序）
├── tools/                  # 运行链模块：行情/资金/财务/概念/情绪/公告/分析 agent/打分/日K
├── scripts/                # 可选：数据下载、样本构造、模型训练/预测/回测、流通股本标定
├── docs/                   # 数据字典、公告研判细则、自然语言翻译规则等参考文档
├── config.example.json     # 大模型配置样例（真实配置写 cache/，已被忽略）
├── requirements.txt
├── LICENSE                  # MIT
└── .gitignore
```

运行时生成的 `cache/`（配置、上次勾选条件）、`history/`（方案 / 周期设置）、`out/`（K 线库、打分池、自选、分析存档、模型）均不进版本库。

## 数据来源

行情、财务、概念 / 板块、资金流等数据通过 [akshare](https://github.com/akfamily/akshare)、[baostock](http://baostock.com) 等公开接口获取；实时报价走新浪 / 腾讯 / 东财公开行情。接口限流或不可用时，相关列留空并在日志说明，不编造数据。

## 配置说明

- 大模型配置字段：`mode`（`local` 不走模型 / `preset` 预设 / `custom` 自定义 OpenAI 兼容接口）、`base_url`、`model`、`api_key`、`temperature`、`timeout`。
- `api_key` 只保存在本地 `cache/llm_config.json`，该目录已被 `.gitignore` 排除，**不会上传**。

## 免责声明（重申）

本项目为个人学习与研究用途的开源工具，输出结果仅为按条件筛选出的数据列表与本地规则归纳，**不构成投资建议**。作者不对任何因使用本工具而产生的盈亏负责。请结合官方披露信息独立判断，注意投资风险。

## License

[MIT](LICENSE)

## 贡献

欢迎 Issue 与 Pull Request。提交前请确认：不包含任何个人密钥、自选名单或本地运行产物；新增依赖写入 `requirements.txt`；代码在干净环境可启动、规则选股流程可跑通。
