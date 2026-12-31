# coding: utf-8
"""隐缠序世界的桥：墨小鱼在 28173 决定、开口；身子与动作落在墨子 host（3080）。

她是隐缠序世界里的访客（和老姚一样），不是平台上帝：
- 眼：`GET /copilot/linked-body/snapshot`——她在哪、同处有谁、身体欲望、可去的地方；
- 手：`GET /copilot/linked-body/tools` 取陪伴型同一份工具声明（`companionTools.schemaOf`），
      `POST /copilot/linked-body/tool` 执行（`companionTools.run(..., '墨小鱼')`）——
      门禁、路上时间、钱物、规矩全在世界同一内核里，不在这里另写一套。
- 鉴权：墨子 host 的登录 cookie（同墨者仓库 `deploy/linked_body_act.py`）。

网络失败一律安静返回 None/空：世界桥断了，陪伴通道还能说话，不能反过来把主流程拖死。
"""
from __future__ import annotations

import asyncio
import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_DEFAULT_BASE = "http://127.0.0.1:3080"
_SNAPSHOT_TIMEOUT = 4.0
_TOOL_TIMEOUT = 25.0
_TOOLS_TTL = 600.0
_tools_cache: dict[str, Any] = {"at": 0.0, "tools": []}

LINKED_NAME = "墨小鱼"


def _enabled() -> bool:
    return os.environ.get("MOZI_WORLD_BRIDGE", "1").strip().lower() not in {"0", "off", "false", "no"}


def _base() -> str:
    return (os.environ.get("MOZI_HOST_BASE") or _DEFAULT_BASE).rstrip("/")


def _cookie_candidates() -> tuple[str, ...]:
    return (
        os.environ.get("MOZI_COOKIE_JAR", ""),
        str(Path.home() / ".dsh" / "ui-copilot" / ".mozi-cookie"),
        "/tmp/mozi-cookie.txt",
    )


def _opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.MozillaCookieJar()
    for cand in _cookie_candidates():
        if not cand or not Path(cand).exists():
            continue
        try:
            jar.load(cand, ignore_discard=True, ignore_expires=True)
            break
        except Exception:
            continue
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _request_sync(method: str, path: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(_base() + path, data=data, method=method)
    if data is not None:
        req.add_header("content-type", "application/json")
    try:
        with _opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            out = json.loads(raw) if raw else {}
            return out if isinstance(out, dict) else {"ok": False, "error": "bad-response"}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:200]
        return {"ok": False, "http_status": exc.code, "error": body}
    except Exception as exc:  # noqa: BLE001 - 桥断了也不能把陪伴通道拖死
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


async def _request(
    method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = _TOOL_TIMEOUT
) -> dict[str, Any]:
    return await asyncio.to_thread(_request_sync, method, path, payload, timeout)


async def linked_snapshot() -> dict[str, Any] | None:
    """此刻隐缠序世界给墨小鱼看的那一份（失败返回 None）。"""
    if not _enabled():
        return None
    out = await _request("GET", "/copilot/linked-body/snapshot", timeout=_SNAPSHOT_TIMEOUT)
    return out if out.get("ok") else None


async def linked_tools() -> list[dict[str, Any]]:
    """世界那边的动作工具声明（和八位住民同一份定义），带短期缓存。"""
    if not _enabled():
        return []
    now = time.time()
    cached = _tools_cache.get("tools")
    if isinstance(cached, list) and cached and now - float(_tools_cache.get("at") or 0) < _TOOLS_TTL:
        return list(cached)
    out = await _request("GET", "/copilot/linked-body/tools", timeout=_SNAPSHOT_TIMEOUT)
    tools = out.get("tools") if out.get("ok") else None
    if isinstance(tools, list) and tools:
        _tools_cache["at"] = now
        _tools_cache["tools"] = tools
        return list(tools)
    return list(cached) if isinstance(cached, list) else []


def openai_tools(schema_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """世界工具声明 → OpenAI function tools（只换外壳，不重写说明/参数）。"""
    rows: list[dict[str, Any]] = []
    for tool in schema_tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        params = tool.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        rows.append({
            "type": "function",
            "function": {
                "name": name,
                "description": str(tool.get("description") or ""),
                "parameters": params,
            },
        })
    return rows


async def run_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """把一只动作落到世界里（世界那边执行、记账、回一句事实）。"""
    clean = str(name or "").strip()
    if clean == "":
        return {"ok": False, "error": "empty-tool-name"}
    event_id = f"mozi-{clean}-{int(time.time() * 1000)}"
    return await _request(
        "POST",
        "/copilot/linked-body/tool",
        {"tool": clean, "args": args if isinstance(args, dict) else {}, "eventId": event_id},
    )


def _fmt(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except Exception:
        return "0." + "0" * digits if digits > 0 else "0"


def _clock(ms: Any) -> str:
    try:
        return time.strftime("%H:%M", time.localtime(float(ms) / 1000.0))
    except Exception:
        return ""


def _place_name(snap: dict[str, Any]) -> str:
    place = snap.get("place") if isinstance(snap.get("place"), dict) else {}
    presence = snap.get("presence") if isinstance(snap.get("presence"), dict) else {}
    return str(place.get("name") or presence.get("place") or "屋里")


def render_world_brief(snap: dict[str, Any]) -> str:
    """给元 LLM 看的一行世界简报（分流用，不替她决定）。"""
    presence = snap.get("presence") if isinstance(snap.get("presence"), dict) else {}
    if presence.get("onTheWay"):
        dest = str(presence.get("destinationName") or _place_name(snap) or "目的地")
        where = f"在路上（往{dest}去）"
    else:
        where = _place_name(snap)
    present = snap.get("present") if isinstance(snap.get("present"), list) else []
    names = "、".join(str(p.get("name") or "") for p in present if isinstance(p, dict) and p.get("name")) or "没别人"
    desires = snap.get("desires") if isinstance(snap.get("desires"), dict) else {}
    bits = []
    if desires:
        bits.append(
            f"饿{_fmt(desires.get('hunger'))} 渴{_fmt(desires.get('thirst'))} 累{_fmt(desires.get('fatigue'))}"
        )
    if snap.get("asleep"):
        bits.append("睡着")
    if snap.get("fall"):
        bits.append("倒在地上")
    return f"你在{where}；同处：{names}" + ("；" + "，".join(bits) if bits else "") + "。"


def render_world_state(snap: dict[str, Any]) -> str:
    """给主 LLM 的【隐缠序世界 · 此刻】：只摆事实与规矩，不替她决定做什么。"""
    lines: list[str] = []
    place = snap.get("place") if isinstance(snap.get("place"), dict) else {}
    presence = snap.get("presence") if isinstance(snap.get("presence"), dict) else {}
    where = _place_name(snap)
    when = _clock(snap.get("now"))
    if when:
        lines.append(f"隐缠序此刻：{when}。")

    if presence.get("onTheWay"):
        dest = str(presence.get("destinationName") or where or "目的地")
        origin = str(presence.get("fromName") or "")
        lines.append(f"你正在路上：从{origin or '出发地'}往{dest}去，还没到（走路要时间，不是瞬移）。")
    else:
        extra: list[str] = []
        owner = str(place.get("owner") or "")
        if presence.get("place") == "room" or owner == LINKED_NAME:
            extra.append("这是你自己的屋子" if owner == LINKED_NAME else "你在自己屋里")
        elif owner:
            extra.append(f"这是{owner}的私宅")
        note = str(place.get("note") or "").strip()
        if note:
            extra.append(note[:90])
        lines.append(f"你现在在：{where}" + (f"（{'；'.join(extra)}）" if extra else ""))
        rules = place.get("rules") if isinstance(place.get("rules"), list) else []
        rules_text = "；".join(str(r) for r in rules[:3] if str(r).strip())
        if rules_text:
            lines.append(f"这地方的规矩：{rules_text}")

    present = snap.get("present") if isinstance(snap.get("present"), list) else []
    rows: list[str] = []
    for row in present:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        doing = str(row.get("doing") or "").strip()
        rows.append(f"{name}（{doing}）" if doing else name)
    if rows:
        lines.append("此刻同处的人：" + "；".join(rows))
    else:
        lines.append("此刻同处的人：没有别人（只有你自己）。")

    why = str(presence.get("why") or "").strip()
    if why and presence.get("place") not in ("room", ""):
        tail = ""
        until = presence.get("until")
        if isinstance(until, (int, float)) and until > 0:
            tail = f"；原打算待到 {_clock(until)}"
        lines.append(f"你出门的由头：{why}{tail}。")

    desires = snap.get("desires") if isinstance(snap.get("desires"), dict) else {}
    if desires:
        lines.append(
            "你此刻的身子（世界里的真身，0 到 1，越大越缺、越难受）："
            f"饿{_fmt(desires.get('hunger'))} 渴{_fmt(desires.get('thirst'))} 累{_fmt(desires.get('fatigue'))} "
            f"憋{_fmt(desires.get('bladder'))} 脏{_fmt(desires.get('cleanliness'))} 舒服{_fmt(desires.get('comfort'))}"
        )
    state_bits: list[str] = []
    if snap.get("asleep"):
        state_bits.append("睡着")
    if snap.get("fall"):
        state_bits.append("倒在地上起不来")
    if state_bits:
        lines.append("身子状态：" + "、".join(state_bits))
    emo = snap.get("emotion")
    if isinstance(emo, dict):
        lines.append(
            f"情绪 P/A/D {_fmt(emo.get('pleasure'))}/{_fmt(emo.get('arousal'))}/{_fmt(emo.get('dominance'))}"
        )

    places = snap.get("places") if isinstance(snap.get("places"), list) else []
    pub: list[str] = []
    homes: list[str] = []
    for row in places:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        owner = str(row.get("owner") or "").strip()
        if owner == LINKED_NAME or name == "墨小鱼的屋":
            continue
        if owner:
            homes.append(f"{name}（{owner}）")
        else:
            mark = "" if row.get("openNow", True) else "（此刻关着）"
            pub.append(f"{name}{mark}")
    if pub:
        lines.append("世上可以去的地方：" + "、".join(pub))
    if homes:
        lines.append("别人的私宅（门闩着，到门口先敲门，主人应了才进得去）：" + "、".join(homes))

    lines.append(
        "世界规矩：动身出门要走路、要时间；进别人的私宅先敲门，被请了才能进；"
        "铺子按时开关门；钱和东西都是真的，不能凭空变出；同处可以当面说话，不同处只能留信、别人不保证回你。"
    )
    lines.append(
        "你在隐缠序世界里和老姚一样是访客：能看、能走、能说、能做，但不能改规矩、不能变出东西。"
        "要动身/动手/看东西/跟谁说话，可以用本轮给你的世界工具（工具名、用途和参数以本轮工具声明为准）——"
        "用不用、怎么用由你决定；不要用 bash 去改世界数据，也不要编没发生的事。工具结果回来以后再回老姚一句人话。"
    )
    return "\n".join(lines)


def render_tool_result(out: dict[str, Any]) -> str:
    """把世界动作的返回压成一只 tool message：先是世界给的那句话，再附此刻的状态。"""
    if not isinstance(out, dict) or not out.get("ok"):
        err = (out or {}).get("error") if isinstance(out, dict) else None
        return f"（这一下没落地：{str(err or '世界没有回应')}）"
    result = out.get("result")
    result = result if isinstance(result, dict) else {}
    line = str(result.get("line") or "").strip()
    head = line or ("做成了。" if result.get("ok", True) else "没做成。")
    bits: list[str] = []
    place_name = str(out.get("placeName") or "").strip()
    if place_name:
        bits.append(f"此刻在：{place_name}")
    desires = out.get("desires")
    if isinstance(desires, dict) and desires:
        bits.append(
            f"饿{_fmt(desires.get('hunger'))} 渴{_fmt(desires.get('thirst'))} 累{_fmt(desires.get('fatigue'))}"
        )
    if out.get("asleep"):
        bits.append("睡着")
    if out.get("fall"):
        bits.append("倒在地上")
    return head + (f"\n[{'；'.join(bits)}]" if bits else "")
