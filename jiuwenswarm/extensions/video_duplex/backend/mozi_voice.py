"""墨小鱼的声音通道：复用墨子系统隐缠序世界的女声（DeepSeek TTS stella）。

配置来自 `~/.dsh/ui-copilot/voice-engine.json`（可通过 MOZI_VOICE_CONFIG 覆盖），
与 ui-copilot 的陪伴型 TTS 共用同一个 key 与 voiceId；不把 key 写进源码或日志。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
import wave
from pathlib import Path
from typing import Any

DEEPSEEK_TTS_URL = "wss://api.deepseek.com/v1/tools/tts"
DEEPSEEK_PCM_RATE = 24_000
_CHUNK_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;\n]?")
_SPEAKABLE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
_MARKUP_RE = re.compile(r"[*_`#|~]+")


def mozi_voice_config() -> dict[str, str] | None:
    path = Path(
        os.environ.get("MOZI_VOICE_CONFIG")
        or (Path.home() / ".dsh" / "ui-copilot" / "voice-engine.json")
    )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    api_key = str(raw.get("apiKey") or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not api_key:
        return None
    voice = str(os.environ.get("MOZI_VOICE_ID") or raw.get("voiceId") or "stella").strip()
    if voice not in {"stella", "tide"}:
        voice = "stella"
    return {"apiKey": api_key, "voiceId": voice}


def _speakable(text: str) -> bool:
    """只要还有字母/数字/汉字就可读；纯标点、Markdown 符号、路径碎片不送 TTS。"""
    return bool(_SPEAKABLE_RE.search(text))


def _clean_chunk(part: str) -> str:
    cleaned = _MARKUP_RE.sub("", part)
    cleaned = re.sub(r"^\s*[-•·]\s*", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(
        r"([。！？!?；;，,、:：])(?:\s*[-—。！？!?；;，,、:：])+",
        r"\1",
        cleaned,
    )
    return cleaned.strip()


def _chunks(text: str, limit: int = 120) -> list[str]:
    parts = [m.group(0).strip() for m in _CHUNK_RE.finditer(text) if m.group(0).strip()]
    out: list[str] = []
    for part in parts:
        cleaned = _clean_chunk(part)
        if not _speakable(cleaned):
            continue
        while len(cleaned) > limit:
            out.append(cleaned[:limit])
            cleaned = cleaned[limit:]
        if cleaned:
            out.append(cleaned)
    if out:
        return out
    # 整段都被标点/Markdown 噪声淹没时，先尝试去掉标记再兜底；
    # 如果仍然没有可读字符，返回空列表，让调用方明确报“没有可读文本”，
    # 而不是把纯标点发给 DeepSeek 换回一个含糊的 no text。
    fallback = _clean_chunk(re.sub(r"\s+", " ", text))
    if _speakable(fallback):
        return [fallback[i : i + limit] for i in range(0, len(fallback), limit)]
    return []


async def synthesize_mozi(text: str) -> tuple[bytes, str, str]:
    """把文字合成成 WAV 字节；使用与墨子系统相同的 DeepSeek 女声 stella。"""
    config = mozi_voice_config()
    if config is None:
        raise RuntimeError("墨小鱼语音配置不存在（~/.dsh/ui-copilot/voice-engine.json）")
    chunks = _chunks(text)
    if not chunks:
        raise RuntimeError("TTS 没有可读的文本")

    import websockets

    url = f"{DEEPSEEK_TTS_URL}?voice_id={config['voiceId']}&format=pcm"
    semaphore = asyncio.Semaphore(4)

    async def one(chunk: str) -> bytes:
        async with semaphore:
            pcm = bytearray()
            finish = "unknown"
            deadline = time.monotonic() + 45
            try:
                async with websockets.connect(
                    url,
                    additional_headers={"Authorization": f"Bearer {config['apiKey']}"},
                    open_timeout=10,
                    close_timeout=3,
                    max_size=4_000_000,
                ) as socket:
                    await socket.send(json.dumps({"event": "text", "text": chunk}, ensure_ascii=False))
                    await socket.send(json.dumps({"event": "finish_text"}))
                    while time.monotonic() < deadline:
                        message = await asyncio.wait_for(
                            socket.recv(), timeout=max(0.1, deadline - time.monotonic())
                        )
                        if isinstance(message, bytes):
                            pcm.extend(message)
                            continue
                        try:
                            event = json.loads(message)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(event, dict) and event.get("event") == "finish":
                            finish = str(event.get("code") or "unknown")
                            if finish != "success":
                                raise RuntimeError(
                                    f"DeepSeek TTS 失败: {event.get('message') or finish}"
                                )
                            break
                    else:
                        raise RuntimeError("DeepSeek TTS 等待结果超时")
            except TimeoutError as exc:
                raise RuntimeError("DeepSeek TTS 等待结果超时") from exc
            if finish != "success":
                raise RuntimeError("DeepSeek TTS 未收到完成事件")
            if not pcm:
                raise RuntimeError("DeepSeek TTS 没有返回音频")
            return bytes(pcm)

    results = await asyncio.gather(*(one(chunk) for chunk in chunks), return_exceptions=True)
    audio_parts: list[bytes] = []
    errors: list[BaseException] = []
    for result in results:
        if isinstance(result, bytes) and result:
            audio_parts.append(result)
        elif isinstance(result, BaseException):
            errors.append(result)
    if not audio_parts:
        if errors:
            raise errors[0]
        raise RuntimeError("DeepSeek TTS 没有返回音频")
    pcm = b"".join(audio_parts)
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(DEEPSEEK_PCM_RATE)
        wav.writeframes(pcm)
    return out.getvalue(), "audio/wav", f"deepseek:{config['voiceId']}"
