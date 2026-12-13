# -*- coding: utf-8 -*-
"""
llm_client_v1.py —— 三块个股分析 agent 共享的大模型客户端（OpenAI 兼容协议）。

- 首家适配 DeepSeek（base_url https://api.deepseek.com），也支持填其它
  OpenAI 兼容接口的 base_url 与模型名；
- 配置存 ``程序/cache/llm_config.json``（运行产物，已被 .gitignore 忽略，不进版本库）；
- 无 Key / 网络失败 / 解析失败一律返回 None，调用方回退本地规则 agent；
- 不内置任何凭证，Key 只从本地配置文件读。

配置字段::

    {
      "mode": "local" | "preset" | "custom",
      "base_url": "https://api.deepseek.com",
      "model": "deepseek-chat",
      "api_key": "sk-...",
      "temperature": 0.3,
      "timeout": 90
    }

CLI 自测：``python llm_client_v1.py test``
"""
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

CONFIG_NAME = "llm_config.json"

PRESET_MODELS = [
    ("deepseek-chat", "DeepSeek-V3（deepseek-chat）", "https://api.deepseek.com"),
    ("deepseek-reasoner", "DeepSeek-R1（deepseek-reasoner）",
     "https://api.deepseek.com"),
]

DEFAULT_CFG = {
    "mode": "local",            # local=不走模型；preset=下拉预设；custom=自定义接口
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-chat",
    "api_key": "",
    "temperature": 0.3,
    "timeout": 90,
}

# 发给模型的事实数据超过这个长度就截断，避免超长 prompt
FACTS_LIMIT = 12000


def _config_path():
    """工具/llm_client_v1.py -> 程序/工具 -> 程序/cache/llm_config.json。"""
    tool_dir = os.path.dirname(os.path.abspath(__file__))
    prog_dir = os.path.dirname(tool_dir)
    return os.path.join(prog_dir, "cache", CONFIG_NAME)


def load_config():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(_config_path(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for k, v in saved.items():
                if v is not None:
                    cfg[k] = v
    except Exception:
        pass
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(_config_path()), exist_ok=True)
    with open(_config_path(), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def is_enabled():
    cfg = load_config()
    return bool(cfg.get("mode") in ("preset", "custom")
                and cfg.get("api_key") and cfg.get("model")
                and cfg.get("base_url"))


def _facts_text(facts):
    try:
        txt = json.dumps(facts, ensure_ascii=False, indent=2, default=str)
    except Exception:
        txt = str(facts)
    if len(txt) > FACTS_LIMIT:
        txt = txt[:FACTS_LIMIT] + "\n……（其余事实数据已截断）"
    return txt


def _build_messages(role, facts, outline, extra_rules=None):
    principles = [
        "先列取到的事实，再给谨慎解释；区分「已披露事实 / 分析判断 / 待验证事项」。",
        "不把公告标题或单条指标直接判成利好或利空，不写确定结论。",
        "禁止出现买入 / 卖出 / 加仓 / 减仓 / 抄底 / 逃顶 / 目标价 / 仓位 / 满仓 / 空仓等建议表述。",
        "不使用必然 / 一定 / 稳赚 / 重大利好 / 重大利空等绝对化措辞。",
        "材料里缺金额、期限、风险、盈利假设等就明确写「未取到」，不推测、不编造。",
        "语言简洁克制，适合普通股民阅读；条目用 · 开头。",
    ]
    if extra_rules:
        principles.extend(extra_rules)
    sys_prompt = (
        f"你是一名 A 股个股分析助手的「{role}」。严格遵守以下原则：\n- "
        + "\n- ".join(principles)
    )
    outline_txt = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(outline))
    user_prompt = (
        "以下是本地采集到的事实数据（JSON，缺项表示未取到，不要补造）：\n"
        f"```json\n{_facts_text(facts)}\n```\n\n"
        f"请严格按下面章节顺序输出，每段都要保留，不要缺章：\n{outline_txt}\n\n"
        "只输出一个 JSON 对象，不要代码围栏、不要任何额外解释，格式：\n"
        '{"sections":[{"title":"章节标题（沿用上面原文）","body":"该段正文，'
        '条目用 · 开头，段内换行用 \\n"}]}'
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _post_chat(cfg, messages, timeout):
    """返回 (content, usage, elapsed_s, model)；usage 为 None 时说明接口未回用量。

    usage: {"prompt": int, "completion": int, "total": int}
    """
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": float(cfg.get("temperature", 0.3)),
        "stream": False,
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["api_key"],
            "User-Agent": "screener-llm/1.0",
        },
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        j = json.loads(resp.read().decode("utf-8", "replace"))
    elapsed = round(time.time() - t0, 2)
    content = j["choices"][0]["message"]["content"]
    raw_usage = j.get("usage") or {}
    usage = {
        "prompt": raw_usage.get("prompt_tokens"),
        "completion": raw_usage.get("completion_tokens"),
        "total": raw_usage.get("total_tokens"),
    }
    model = j.get("model") or cfg["model"]
    return content, usage, elapsed, model


def _extract_json(content):
    if not content:
        return None
    txt = content.strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt)
    try:
        return json.loads(txt)
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def _parse_sections(content, outline):
    obj = _extract_json(content)
    if not isinstance(obj, dict):
        return None
    raw = obj.get("sections")
    if not isinstance(raw, list) or not raw:
        return None
    secs = []
    for i, title in enumerate(outline):
        body = ""
        for r in raw:
            if isinstance(r, dict) and r.get("title"):
                if str(r["title"]).strip() == title or title[:4] in str(r["title"]):
                    body = str(r.get("body", "")).strip()
                    break
        if not body and i < len(raw) and isinstance(raw[i], dict):
            body = str(raw[i].get("body", "")).strip()
        secs.append({
            "title": title,
            "body": body or "（模型未生成该段，参见上方本地数据）",
        })
    return secs


def _usage_or_none(usage):
    if not isinstance(usage, dict):
        return None
    if all(v is None for v in (usage.get("prompt"), usage.get("completion"),
                                usage.get("total"))):
        return None
    return usage


def chat_sections(role, facts, outline, extra_rules=None):
    """调模型生成章节；返回 ``{"sections": [...]|None, "meta": {...}}``。

    meta 字段::

        mode: "llm" | "disabled" | "error"
        model: 实际模型名
        elapsed_s: 耗时（秒）
        usage: {"prompt","completion","total"} | None（接口未回用量时为 None）
        facts_chars: 送模型的事实文本长度
        reason: 未启用 / 失败原因（成功为 None）

    任何失败都带 meta 回传，调用方据此回退本地规则并在状态栏展示原因。
    """
    facts_text = _facts_text(facts)
    facts_chars = len(facts_text)
    cfg = load_config()
    if not is_enabled():
        return {"sections": None, "meta": {
            "mode": "disabled", "model": cfg.get("model", ""),
            "elapsed_s": 0.0, "usage": None, "facts_chars": facts_chars,
            "reason": "未配置模型或 API Key，已走本地规则"}}
    messages = _build_messages(role, facts, outline, extra_rules)
    try:
        content, usage, elapsed, model = _post_chat(
            cfg, messages, int(cfg.get("timeout", 90)))
        sections = _parse_sections(content, outline)
        if sections is None:
            return {"sections": None, "meta": {
                "mode": "error", "model": model, "elapsed_s": elapsed,
                "usage": _usage_or_none(usage), "facts_chars": facts_chars,
                "reason": "模型返回内容解析失败，已回退本地规则"}}
        return {"sections": sections, "meta": {
            "mode": "llm", "model": model, "elapsed_s": elapsed,
            "usage": _usage_or_none(usage), "facts_chars": facts_chars,
            "reason": None}}
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
            KeyError, ValueError, json.JSONDecodeError, OSError) as e:
        return {"sections": None, "meta": {
            "mode": "error", "model": cfg.get("model", ""), "elapsed_s": 0.0,
            "usage": None, "facts_chars": facts_chars,
            "reason": f"{type(e).__name__}: {e}"}}
    except Exception as e:
        return {"sections": None, "meta": {
            "mode": "error", "model": cfg.get("model", ""), "elapsed_s": 0.0,
            "usage": None, "facts_chars": facts_chars,
            "reason": f"{type(e).__name__}: {e}"}}


def test_connection():
    """返回 (ok, 消息)。供界面「测试连接」按钮调用。"""
    cfg = load_config()
    if not cfg.get("api_key"):
        return False, "未填写 API Key"
    if not cfg.get("model") or not cfg.get("base_url"):
        return False, "模型名或接口地址为空"
    try:
        content, _usage, _elapsed, _model = _post_chat(
            cfg,
            [{"role": "user", "content": "只回复两个字：正常"}],
            20,
        )
        return True, "连接成功：" + (content or "").strip()[:40]
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}：{e.reason}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        ok, msg = test_connection()
        print(("OK" if ok else "FAIL"), msg)
        sys.exit(0 if ok else 1)
