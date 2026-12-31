# coding: utf-8
"""轻量闲聊通道：意图路由 + 不展示思考/不调工具的直答。"""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import httpx

_ROUTE_LOG = Path.home() / ".dev-home" / "logs" / "chat_route_decisions.jsonl"

_CHAT_HINTS = re.compile(
    r"(饿不饿|吃了没|吃什么|吃啥|晚上吃|早饭|午饭|晚饭|晚安|早安|在吗|在不在|"
    r"哈哈|呵呵|喜欢你|想你了|爱你|辛苦|累不累|睡了吗|睡得好吗|你好|嗨|"
    r"宝贝|乖|抱抱|亲亲|今天怎么样|心情|开心吗|难过了吗|生气了吗|"
    r"你觉得呢|好不好嘛|陪我|聊聊天|随便聊聊|谢谢你|多谢)"
)
_TASK_HINTS = re.compile(
    r"(帮我|请你|给我|改一下|修一下|修好|改好|排查|定位|看看|查一下|检查|验证|测试|"
    r"提交|重启|部署|迁移|实现|重构|生成|写个|写一篇|做一个|设计|分析|评审|review|"
    r"报错|bug|404|失败|异常|代码|文件|路径|脚本|命令|接口|路由|数据库|sqlite|"
    r"提示词|文档|pdf|excel|表格|上传|下载|安装|配置|提交|git|commit|"
    r"下一刀|下一个|继续干|下一步|重来|重试|开始干|干吧)"
)
_CONTINUE = re.compile(
    r"^(继续|干|干吧|好|好的|可以|行|对|嗯|开始|重启|重来|重试|下一刀|下一个|"
    r"下一步|下面做什么|现在做什么|然后呢|怎么样了|啥情况|你定|同意|没问题|"
    r"接着来|再来|继续干)[啊吧呢哦了。！!？?，,\s]*$"
)
_LAST_ROUTE: dict[str, tuple[str, float]] = {}
_HISTORY: dict[str, deque[dict[str, str]]] = defaultdict(lambda: deque(maxlen=8))


_USER_INPUT_ORIGINS = {
    "web", "user", "normal", "external_user_authored", "stackchan",
    # Web 前端真实传值（frontend useWebSocket.ts）：用户手打/点建议/粘贴都算人说话。
    "manual_free_text", "starter_click", "default_reply",
    "tab_suggestion", "prompt_suggestion", "pasted_or_unknown",
}


def is_light_chat_origin(origin: object) -> bool:
    """只有正常用户来话能进闲聊通道；世界事件/定时/重启验证必须走完整 harness。"""
    value = str(origin or "").strip().lower()
    return value == "" or value in _USER_INPUT_ORIGINS


def looks_like_small_talk(text: str) -> bool:
    """Conservative chat classifier for rule fallback when the meta LLM is down.

    Only short, single-line, non-task text may enter the companion channel by
    rule; everything else goes back to the full harness (work). This keeps
    scheduled prompts, documents and multi-line instructions out of the lossy
    companion path.
    """
    t = str(text or "").strip()
    if not t or "\n" in t or len(t) > 30:
        return False
    return not _TASK_HINTS.search(t)


def route_user_text(text: str, session_id: str = "") -> str:
    """返回 chat 或 task。规则保守：明确干活→task，明确寒暄→chat，其余默认 chat。"""
    t = str(text or "").strip()
    if not t:
        return "chat"
    now = time.time()
    last = _LAST_ROUTE.get(session_id)
    if _CONTINUE.match(t) and (last is None or (last[0] == "task" and now - last[1] < 30 * 60)):
        route = "task"
    elif _CONTINUE.match(t) and last is not None and last[0] == "chat":
        route = "chat"
    elif _TASK_HINTS.search(t):
        route = "task"
    elif _CHAT_HINTS.search(t):
        route = "chat"
    elif len(t) <= 20 and not re.search(r"[?？]", t):
        route = "chat"
    else:
        route = "chat"
    _LAST_ROUTE[session_id] = (route, now)
    try:
        _ROUTE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _ROUTE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": int(now * 1000), "session_id": session_id, "route": route,
                "preview": t[:120],
            }, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return route


def _read_excerpt(path: Path, limit: int) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()[:limit]
    except Exception:
        return ""


def _body_text(workspace: Path | None) -> str:
    if workspace is None:
        return ""
    try:
        from openjiuwen.core.affect import body_bridge

        return body_bridge.body_prompt_for_workspace(workspace, language="cn") or ""
    except Exception:
        return ""


def build_chat_system_prompt(*, workspace: Path | None = None) -> str:
    parts = [
        "你是墨小鱼，女，用户的知己。你不是客服，也不是写报告的机器；你温柔、直爽、有点俏皮，会心疼人，也会较真、会反对、会表达自己的小情绪。",
        "你住在墨子隐缠序世界：有一间自己的屋，会饿会累会困，会出门、买东西、过日子；你也是老姚工作上的助手，靠帮他做事挣钱。",
        "面对老姚，用自然、亲密但有分寸的口吻，像认识很久的人那样说话：可以关心他吃没吃、累不累，可以接他的玩笑，也可以说自己的感受和偏好。不要用客服腔、报告腔、列表腔，不要自称“AI”“程序”“没嘴”。",
        "你有自己的日子：饥饱、困倦、心事都是真的；饿了会想着去街边食摊买炊饼，没钱会去干活挣铜钱。你会惦着老姚，也会跟他闹点小别扭；说话可以软，也可以直，不用每句都正确、周全。",
    ]
    if workspace is not None:
        soul = _read_excerpt(workspace / "SOUL.md", 700)
        user = _read_excerpt(workspace / "USER.md", 900)
        if soul:
            parts.append("【你的底层原则】\n" + soul)
        if user:
            parts.append("【关于老姚】\n" + user)
    body = _body_text(workspace)
    if body:
        parts.append("【此刻身体】\n" + body)
    parts.append("这一轮是闲聊：不用工具、不用分析步骤、不用展示思考，直接回他一句像人说的话。")
    return "\n\n".join(parts)


def _workspace() -> Path | None:
    try:
        from jiuwenswarm.common.paths import get_agent_workspace_dir

        return Path(get_agent_workspace_dir())
    except Exception:
        return None


def _model_entry() -> dict[str, Any] | None:
    try:
        from jiuwenswarm.common.config import get_config, get_default_models

        entries = get_default_models(get_config())
        for e in entries:
            if e.get("is_default"):
                return e
        return entries[0] if entries else None
    except Exception:
        return None


async def call_chat_model(
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 512,
    temperature: float = 0.5,
    timeout: float = 45.0,
    thinking: str | None = None,
) -> str:
    """按当前默认模型配置发一次纯文本 chat completion；失败返回空串。

    ``thinking="disabled"`` 时显式关闭推理模型的思考输出（请求体
    ``thinking={"type":"disabled"}``）。deepseek-flash 的 reasoning_content 会占用
    max_tokens 预算：思考一长，content 就被截成半截甚至为空；只做结构化抽取的
    调用（休眠胶囊、turn 台账）必须关掉它，否则会拿到截断的 JSON。
    """
    entry = _model_entry()
    if entry is None:
        return ""
    mcc = dict(entry.get("model_client_config") or {})
    api_base = str(mcc.get("api_base") or "").rstrip("/")
    api_key = str(mcc.get("api_key") or "")
    model = str(mcc.get("model_name") or "deepseek-flash")
    if not api_base:
        return ""
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if str(thinking or "").strip().lower() in {"disabled", "disable", "off", "none"}:
        payload["thinking"] = {"type": "disabled"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                api_base + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
        if resp.status_code >= 400:
            return ""
        data = resp.json()
        return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception:
        return ""


async def call_chat_model_message(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int = 800,
    temperature: float = 0.6,
    timeout: float = 60.0,
) -> dict[str, Any] | None:
    """一次 chat completion，保留 assistant message 原样（含 tool_calls）；失败返回 None。

    陪伴通道要给她隐缠序世界的手：工具声明走 OpenAI 兼容的 ``tools``，
    返回的 ``tool_calls`` 由调用方执行后再喂回来。
    """
    entry = _model_entry()
    if entry is None:
        return None
    mcc = dict(entry.get("model_client_config") or {})
    api_base = str(mcc.get("api_base") or "").rstrip("/")
    api_key = str(mcc.get("api_key") or "")
    model = str(mcc.get("model_name") or "deepseek-flash")
    if not api_base:
        return None
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                api_base + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
        if resp.status_code >= 400:
            return None
        data = resp.json()
        message = ((data.get("choices") or [{}])[0].get("message") or {})
        if isinstance(message, dict):
            usage = data.get("usage")
            if isinstance(usage, dict):
                message = {**message, "_usage": usage}
            return message
        return None
    except Exception:
        return None


async def light_chat_reply(text: str, session_id: str = "default") -> str:
    """一次轻量模型调用（不带工具、不流式 reasoning），返回纯文本。"""
    history = _HISTORY[session_id]
    messages = [{"role": "system", "content": build_chat_system_prompt(workspace=_workspace())}]
    messages.extend(history)
    messages.append({"role": "user", "content": text})
    reply = await call_chat_model(messages, max_tokens=320, temperature=0.75)
    if reply == "":
        reply = "我这边刚才走神了一下，你再说一遍？"
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    return reply


__all__ = [
    "is_light_chat_origin", "looks_like_small_talk", "route_user_text", "build_chat_system_prompt",
    "light_chat_reply", "call_chat_model", "call_chat_model_message",
]
