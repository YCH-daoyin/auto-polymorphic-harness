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
import subprocess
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


_WEAK_PUNCT = set("，,、；;：:…—")
_SPEECH_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def _split_timing_clauses(text: str) -> list[str]:
    parts: list[str] = []
    cur = ""
    i = 0
    while i < len(text):
        ch = text[i]
        cur += ch
        if ch in _WEAK_PUNCT:
            while i + 1 < len(text) and text[i + 1] in _WEAK_PUNCT:
                i += 1
                cur += text[i]
            if cur.strip():
                parts.append(cur)
                cur = ""
        i += 1
    if cur.strip():
        parts.append(cur)
    return parts or ([text] if text else [])


def _char_weight(ch: str) -> float:
    if not ch:
        return 0.0
    if "\u4e00" <= ch <= "\u9fff":
        return 190.0
    if ch.isdigit():
        return 90.0
    if ch.isascii() and ch.isalnum():
        return 70.0
    return 0.0


def _pause_weight(ch: str) -> float:
    if ch in "，,、":
        return 120.0
    if ch in "；;：:":
        return 150.0
    if ch in "…—":
        return 170.0
    if ch in "。！？!?":
        return 220.0
    return 0.0


def _pcm_silences(pcm: bytes, sr: int = DEEPSEEK_PCM_RATE) -> tuple[list[tuple[float, float]], float]:
    """从 16bit 单声道 PCM 找静音区间（10ms 帧 RMS）；缺 numpy 时返回空列表。"""
    dur_ms = len(pcm) / 2.0 / sr * 1000.0
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return [], dur_ms
    if not pcm or len(pcm) % 2:
        pcm = pcm[: len(pcm) // 2 * 2]
    if not pcm:
        return [], dur_ms
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    hop = int(sr * 0.01)
    nf = len(samples) // hop
    if nf <= 0:
        return [], dur_ms
    frames = samples[: nf * hop].reshape(nf, hop)
    rms = np.sqrt((frames * frames).mean(axis=1) + 1e-12)
    p90 = float(np.percentile(rms, 90))
    thresh = max(0.003, min(0.02, p90 * 0.12))
    active = rms > thresh
    sil: list[tuple[float, float]] = []
    start: int | None = None
    for idx, is_active in enumerate(active):
        if not is_active and start is None:
            start = idx
        elif is_active and start is not None:
            if idx - start >= 2:
                sil.append((start * 10.0, idx * 10.0))
            start = None
    if start is not None and nf - start >= 2:
        sil.append((start * 10.0, nf * 10.0))
    return sil, dur_ms


def _chunk_timing(chunk: str, pcm: bytes, offset_ms: float) -> dict[str, Any]:
    """为单个 TTS 子句生成精确停顿/逐字时间（基于真实 PCM 能量）。"""
    sil, dur_ms = _pcm_silences(pcm)
    speech_start = 0.0
    speech_end = dur_ms
    lead = [s for s in sil if s[0] <= 25.0]
    if lead:
        e = min(lead[0][1], dur_ms * 0.45)
        if e >= 20.0:
            speech_start = e
    trail = [s for s in sil if s[1] >= dur_ms - 25.0]
    if trail:
        st = max(trail[-1][0], dur_ms * 0.55)
        if dur_ms - st >= 20.0:
            speech_end = st
    if speech_end <= speech_start + 30.0:
        speech_start, speech_end = 0.0, dur_ms
    internal = [
        (s, e) for s, e in sil
        if s > speech_start + 25.0 and e < speech_end - 25.0 and (e - s) >= 30.0
    ]

    parts = _split_timing_clauses(chunk)
    speech_weights = [sum(_char_weight(c) for c in part) for part in parts]
    pause_weights = [sum(_pause_weight(c) for c in part) for part in parts]
    total_w = max(1.0, sum(speech_weights) + sum(pause_weights[:-1]))
    span = max(1.0, speech_end - speech_start)
    expected: list[float] = []
    cum = 0.0
    for k in range(len(parts) - 1):
        cum += speech_weights[k] + pause_weights[k]
        expected.append(speech_start + span * cum / total_w)

    used: set[int] = set()
    pauses: list[tuple[float, float]] = []
    for exp in expected:
        best: int | None = None
        best_d = 1e9
        for idx, (s, e) in enumerate(internal):
            if idx in used:
                continue
            d = abs((s + e) / 2.0 - exp)
            if d < best_d:
                best_d = d
                best = idx
        if best is not None and best_d <= max(140.0, span * 0.18):
            used.add(best)
            pauses.append(internal[best])
        else:
            pauses.append((exp, exp))

    clamped: list[tuple[float, float]] = []
    prev = speech_start
    for k, (s, e) in enumerate(pauses):
        s = max(prev + 5.0, min(speech_end - 5.0, s))
        e = max(s, min(speech_end, e))
        clamped.append((s, e))
        prev = e

    clauses: list[dict[str, Any]] = []
    char_times: list[list[float]] = []
    prev_end = speech_start
    part_offset = 0
    for k, part in enumerate(parts):
        if k < len(clamped):
            speech_clause_end = clamped[k][0]
            pause_end = clamped[k][1]
        else:
            speech_clause_end = speech_end
            pause_end = speech_end
        clause_start = prev_end
        if speech_clause_end < clause_start + 10.0:
            speech_clause_end = min(speech_end, clause_start + 10.0)
        weights = [_char_weight(c) for c in part]
        sw = sum(weights)
        local_times: list[tuple[float, float]] = [(clause_start, clause_start)] * len(part)
        if sw > 0:
            cursor = clause_start
            total_dur = max(0.0, speech_clause_end - clause_start)
            for j, (ch, w) in enumerate(zip(part, weights)):
                if w > 0:
                    d = total_dur * w / sw
                    local_times[j] = (cursor, cursor + d)
                    cursor += d
                else:
                    local_times[j] = (cursor, cursor)
            # 把非语音字符（标点）放到语音结束后的停顿区间里
            punct_idx = [j for j, ch in enumerate(part) if _char_weight(ch) <= 0.0]
            if punct_idx:
                p0 = cursor
                p1 = max(p0, pause_end)
                for n, j in enumerate(punct_idx):
                    a = p0 + (p1 - p0) * n / max(1, len(punct_idx))
                    b = p0 + (p1 - p0) * (n + 1) / max(1, len(punct_idx))
                    local_times[j] = (a, b)
        for t0, t1 in local_times:
            char_times.append([round(offset_ms + t0, 1), round(offset_ms + t1, 1)])

        # 字幕用 clause span 延续过停顿，避免停顿期字幕闪烁；speech_end_ms 保留真实发声结束
        next_start = clamped[k][1] if k < len(clamped) else speech_end
        display_end = next_start if k < len(clamped) else (dur_ms if not trail else speech_end)
        clauses.append({
            "text": part,
            "char_start": part_offset,
            "char_end": part_offset + len(part),
            "start_ms": round(offset_ms + clause_start, 1),
            "end_ms": round(offset_ms + max(clause_start + 1.0, display_end), 1),
            "speech_end_ms": round(offset_ms + speech_clause_end, 1),
        })
        part_offset += len(part)
        prev_end = pause_end

    return {
        "duration_ms": dur_ms,
        "speech_start_ms": round(offset_ms + speech_start, 1),
        "speech_end_ms": round(offset_ms + speech_end, 1),
        "clauses": clauses,
        "char_times": char_times,
    }


def _build_timing(original_text: str, chunks: list[str], pcms: list[bytes]) -> dict[str, Any] | None:
    """合并各 TTS 子句时间，并映射回原始 chunk 文本（便于前端严格校验/对齐）。"""
    if not chunks or len(chunks) != len(pcms):
        return None
    clean_parts: list[str] = []
    clean_clauses: list[dict[str, Any]] = []
    clean_char_times: list[list[float]] = []
    offset = 0.0
    for chunk, pcm in zip(chunks, pcms):
        if not pcm:
            return None
        local = _chunk_timing(chunk, pcm, offset)
        base_idx = sum(len(p) for p in clean_parts)
        clean_parts.append(chunk)
        clean_char_times.extend(local["char_times"])
        for cl in local["clauses"]:
            clean_clauses.append({
                **cl,
                "char_start": cl["char_start"] + base_idx,
                "char_end": cl["char_end"] + base_idx,
            })
        offset += local["duration_ms"]
    clean_text = "".join(clean_parts)
    total_ms = offset
    if clean_text == original_text:
        return {
            "v": 1,
            "text": original_text,
            "total_ms": round(total_ms, 1),
            "clauses": clean_clauses,
            "char_times": clean_char_times,
        }
    # 清洗后的文本通常是原文的子序列（去掉 Markdown）；逐字映射，失败就返回 None 让前端回退估算
    clean_to_orig: list[int] = []
    oi = 0
    for ch in clean_text:
        j = original_text.find(ch, oi)
        if j < 0:
            if ch.isspace():
                clean_to_orig.append(min(oi, max(0, len(original_text) - 1)))
                continue
            return None
        clean_to_orig.append(j)
        oi = j + 1
    orig_times: list[list[float] | None] = [None] * len(original_text)
    for ci, (t0, t1) in enumerate(clean_char_times):
        orig_times[clean_to_orig[ci]] = [t0, t1]
    last = 0.0
    for i in range(len(original_text)):
        if orig_times[i] is None:
            orig_times[i] = [round(last, 1), round(last, 1)]
        else:
            last = float(orig_times[i][1])
    orig_clauses: list[dict[str, Any]] = []
    for cl in clean_clauses:
        a = cl.get("char_start", 0)
        b = cl.get("char_end", a)
        if a >= len(clean_to_orig) or b <= a:
            continue
        oa = clean_to_orig[a]
        ob = clean_to_orig[min(len(clean_to_orig) - 1, b - 1)] + 1
        orig_clauses.append({
            **cl,
            "text": original_text[oa:ob],
            "char_start": oa,
            "char_end": ob,
        })
    if not orig_clauses:
        return None
    return {
        "v": 1,
        "text": original_text,
        "total_ms": round(total_ms, 1),
        "clauses": orig_clauses,
        "char_times": orig_times,
    }


async def synthesize_mozi_timed(text: str) -> tuple[bytes, str, str, dict[str, Any] | None]:
    """把文字合成成 WAV/MP3 字节 + 精确子句/逐字时间；使用 DeepSeek 女声 stella。"""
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
                    # 收到 finish 后服务端不会立刻回 close 帧；原来 3s 会白等 ~1.1s，缩短到 50ms
                    close_timeout=0.05,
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
    timed_chunks: list[str] = []
    timed_pcms: list[bytes] = []
    errors: list[BaseException] = []
    for chunk, result in zip(chunks, results):
        if isinstance(result, bytes) and result:
            audio_parts.append(result)
            timed_chunks.append(chunk)
            timed_pcms.append(result)
        elif isinstance(result, BaseException):
            errors.append(result)
    if not audio_parts:
        if errors:
            raise errors[0]
        raise RuntimeError("DeepSeek TTS 没有返回音频")
    pcm = b"".join(audio_parts)
    timing = _build_timing(text, timed_chunks, timed_pcms) if len(timed_chunks) == len(chunks) else None
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(DEEPSEEK_PCM_RATE)
        wav.writeframes(pcm)
    wav_bytes = out.getvalue()
    # 24kHz/16bit 单声道 WAV 一分钟就近 3MB；整段 base64 塞进一个 RPC 响应会超过
    # 网关出站帧预算（agent-gateway 2.5MB）导致连接被 1013 关闭、前端收不到语音。
    # 压成 MP3 后体积只有零头，音质和播放接口不变；ffmpeg 不可用时仍回退 WAV。
    mp3 = await asyncio.to_thread(_encode_mp3, wav_bytes)
    if mp3:
        return mp3, "audio/mpeg", f"deepseek:{config['voiceId']}", timing
    return wav_bytes, "audio/wav", f"deepseek:{config['voiceId']}", timing


async def synthesize_mozi(text: str) -> tuple[bytes, str, str]:
    """兼容旧调用：只返回音频字节/mime/model（丢弃 timing）。"""
    audio, mime, model, _timing = await synthesize_mozi_timed(text)
    return audio, mime, model


def _encode_mp3(wav_bytes: bytes) -> bytes:
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "wav", "-i", "pipe:0",
                "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "48k",
                "-f", "mp3", "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return b""
    if proc.returncode != 0 or not proc.stdout:
        return b""
    return proc.stdout
