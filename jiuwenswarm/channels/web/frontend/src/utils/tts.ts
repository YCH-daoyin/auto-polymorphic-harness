/**
 * TTS 相关工具函数
 */

import { webRequest } from '../services/webClient';
import i18n from '../i18n';

interface TtsResponse {
  success: boolean;
  audio_base64?: string;
  audio_mime?: string;
  error?: string;
  timing?: FaceTiming | null;
}

const TTS_STOP_EVENT = 'jiuwen-tts-stop';
const CODE_BLOCK_RE = /```[\s\S]*?```/g;
const INLINE_CODE_RE = /`[^`]+`/g;
const MEDIA_BRACE_RE = /MEDIA:\{[^}]*\}/gi;
const MEDIA_SIMPLE_RE = /MEDIA:\S+/gi;
const URL_RE = /https?:\/\/\S+/g;
const WWW_RE = /www\.\S+/g;
const WIN_PATH_RE = /[A-Za-z]:\\[^\s]+/g;
const UNIX_PATH_RE = /(?:~|\/)(?:[^\s/]+\/)+[^\s/]*/g;
const QUOTE_BRACE_RE = /['"{}]/g;
const MULTI_NEWLINE_RE = /\n+/g;
const MULTI_PUNCT_RE = /。{2,}/g;
const MULTI_SPACE_RE = /\s{2,}/g;
const TRIM_EDGE_RE = /^[\s。:：]+|[\s。:：]+$/g;
const MD_LINE_MARK_RE = /^\s{0,3}(?:#{1,6}|[-*+]|>)\s+/gm;
const MD_EMPHASIS_RE = /[*_`~|]/g;
const PUNCT_NOISE_RE = /([。！？!?；;，,、:：])(?:\s*[-—。！？!?；;，,、:：])+/g;

export function sanitizeTtsText(
  input: string,
  maxLength = 2000
): string {
  if (!input) {
    return '';
  }

  const sanitized = input
    .replace(CODE_BLOCK_RE, i18n.t('speech.codeBlockOmitted'))
    .replace(INLINE_CODE_RE, '')
    .replace(MD_LINE_MARK_RE, '')
    .replace(MD_EMPHASIS_RE, '')
    .replace(MEDIA_BRACE_RE, '')
    .replace(MEDIA_SIMPLE_RE, '')
    .replace(URL_RE, '')
    .replace(WWW_RE, '')
    .replace(WIN_PATH_RE, '')
    .replace(UNIX_PATH_RE, '')
    .replace(QUOTE_BRACE_RE, '')
    .replace(MULTI_NEWLINE_RE, '。')
    .replace(PUNCT_NOISE_RE, '$1')
    .replace(MULTI_PUNCT_RE, '。')
    .replace(MULTI_SPACE_RE, ' ')
    .replace(TRIM_EDGE_RE, '')
    .slice(0, maxLength)
    .trim();

  // 去掉代码/路径后可能只剩标点和 Markdown 残渣；这种文本送 TTS 只会换回
  // DeepSeek 的 no text。宁可这轮不出声，也不要把纯噪声送过去。
  if (!/[\u4e00-\u9fffA-Za-z0-9]/.test(sanitized)) {
    return '';
  }
  return sanitized;
}

// 全局音频实例，用于打断控制
let globalAudio: HTMLAudioElement | null = null;

// 当前正在播放的语音音频：侧栏口型动画订阅它做音量驱动的开合。
type SpeechAudioListener = (audio: HTMLAudioElement | null) => void;
const speechAudioListeners = new Set<SpeechAudioListener>();
let activeSpeechAudio: HTMLAudioElement | null = null;

export function notifySpeechAudio(audio: HTMLAudioElement | null): void {
  activeSpeechAudio = audio;
  speechAudioListeners.forEach((fn) => {
    try { fn(audio); } catch { /* ignore */ }
  });
}

export function subscribeSpeechAudio(fn: SpeechAudioListener): () => void {
  speechAudioListeners.add(fn);
  try { fn(activeSpeechAudio); } catch { /* ignore */ }
  return () => { speechAudioListeners.delete(fn); };
}

// 朗读“准备中”信号：点击/开始合成时立刻发出，侧栏可先展开，不等音频就绪。
type SpeechPreparingListener = (text: string | null) => void;
const speechPreparingListeners = new Set<SpeechPreparingListener>();

export function notifySpeechPreparing(text: string | null): void {
  speechPreparingListeners.forEach((fn) => {
    try { fn(text); } catch { /* ignore */ }
  });
}

export function subscribeSpeechPreparing(fn: SpeechPreparingListener): () => void {
  speechPreparingListeners.add(fn);
  return () => { speechPreparingListeners.delete(fn); };
}

function publishTtsDiag(patch: Record<string, unknown>): void {
  if (typeof window === 'undefined') return;
  const w = window as unknown as { __lastTtsTiming?: Record<string, unknown> };
  w.__lastTtsTiming = { ...(w.__lastTtsTiming || {}), ...patch, at: Date.now() };
}

export interface FaceClipPrev {
  readonly source: string;
  readonly f0: number;
  readonly f1: number;
  readonly pause_f1?: number;
  readonly unit_id?: string;
  readonly at_pause?: boolean;
}

export interface FaceTimingClause {
  readonly text: string;
  readonly char_start?: number;
  readonly char_end?: number;
  readonly start_ms: number;
  readonly end_ms: number;
  readonly speech_end_ms?: number;
}

export interface FaceTiming {
  readonly v?: number;
  readonly text: string;
  readonly total_ms: number;
  readonly clauses?: FaceTimingClause[];
  readonly char_times?: Array<[number, number]>;
}

export interface SpeechSegmentCue {
  readonly text?: string;
  readonly emotion?: string;
  readonly intensity?: number;
}

const speechSegmentsCache = new Map<string, SpeechSegmentCue[]>();

/** chat.final 带的情绪分段缓存：供后续“朗读本条消息”复用（刷新后可用服务端文本兜底）。 */
export function rememberSpeechSegments(content: string, segments: unknown): void {
  if (!Array.isArray(segments) || segments.length === 0) return;
  const rows: SpeechSegmentCue[] = [];
  for (const raw of segments) {
    if (!raw || typeof raw !== 'object') continue;
    const s = raw as Record<string, unknown>;
    const text = typeof s.text === 'string' ? s.text : '';
    const emotion = typeof s.emotion === 'string' ? s.emotion : undefined;
    const intensity = typeof s.intensity === 'number' ? s.intensity : undefined;
    if (!text && !emotion) continue;
    rows.push({ text, emotion, intensity });
  }
  if (rows.length === 0) return;
  const clean = String(content || '').trim();
  if (!clean) return;
  if (speechSegmentsCache.size >= 80) {
    const oldest = speechSegmentsCache.keys().next().value;
    if (oldest !== undefined) speechSegmentsCache.delete(oldest);
  }
  speechSegmentsCache.set(clean, rows);
  const sanitized = sanitizeTtsText(clean, 2000);
  if (sanitized && sanitized !== clean) speechSegmentsCache.set(sanitized, rows);
}

function speechSegmentsFor(text: string): SpeechSegmentCue[] | null {
  const direct = speechSegmentsCache.get(String(text || '').trim());
  if (direct) return direct;
  const sanitized = sanitizeTtsText(text, 2000);
  return speechSegmentsCache.get(sanitized) ?? null;
}

function normalizeFaceTiming(
  timing: FaceTiming | null | undefined,
  durationMs: number,
  chunkText: string
): FaceTiming | null {
  if (!timing || typeof timing.text !== 'string' || timing.text !== chunkText) return null;
  if (!Array.isArray(timing.char_times) || timing.char_times.length !== chunkText.length) return null;
  const total = Number(timing.total_ms) || 0;
  if (!(total > 0) || !(durationMs > 0)) return null;
  const k = durationMs / total;
  const round1 = (v: number): number => Math.round(Math.max(0, Math.min(durationMs, v)) * 10) / 10;
  return {
    v: 1,
    text: timing.text,
    total_ms: Math.round(durationMs * 10) / 10,
    char_times: timing.char_times.map((pair) => [round1(pair[0] * k), round1(pair[1] * k)] as [number, number]),
    clauses: (timing.clauses || []).map((cl) => ({
      ...cl,
      start_ms: round1(cl.start_ms * k),
      end_ms: round1(cl.end_ms * k),
      ...(cl.speech_end_ms !== undefined ? { speech_end_ms: round1(cl.speech_end_ms * k) } : {}),
    })),
  };
}

export interface FaceChunkEvent {
  readonly utteranceId: string;
  readonly phase: 'prepare' | 'active';
  readonly index: number;
  readonly total: number;
  readonly text: string;
  readonly durationMs: number;
  readonly offsetMs: number;
  readonly isLast: boolean;
  readonly schedule: Record<string, unknown> | null;
  readonly timing: FaceTiming | null;
  readonly audio: HTMLAudioElement | null;
  readonly prev?: FaceClipPrev | null;
}

type FaceChunkListener = (event: FaceChunkEvent | null) => void;
const faceChunkListeners = new Set<FaceChunkListener>();

/** 左侧口型订阅：本段/下一段调度（prepare/active）和整句结束（null），带真实 audio 时钟源。 */
export function subscribeFaceChunks(fn: FaceChunkListener): () => void {
  faceChunkListeners.add(fn);
  return () => { faceChunkListeners.delete(fn); };
}

function notifyFaceChunks(event: FaceChunkEvent | null): void {
  faceChunkListeners.forEach((fn) => {
    try { fn(event); } catch { /* ignore */ }
  });
}

function faceClipPrevOf(schedule: Record<string, unknown> | null): FaceClipPrev | null {
  const clips = schedule && Array.isArray((schedule as { clips?: unknown }).clips)
    ? (schedule as { clips: Array<Record<string, unknown>> }).clips
    : [];
  const last = clips.length > 0 ? clips[clips.length - 1] : null;
  if (!last) return null;
  return {
    source: String(last.source || ''),
    f0: Number(last.f0 || 0),
    f1: Number(last.f1 || 0),
    pause_f1: Number(last.pause_f1 || last.f1 || 0),
    unit_id: String(last.unit_id || ''),
    at_pause: false,
  };
}

/**
 * 同源多窗口（主页面 / 隐缠序屋子 iframe / 另一个标签页）里，同一时刻只允许一个「扬声器」。
 * 用 Web Locks 做跨页互斥：自动朗读先抢锁，抢不到说明另一个窗口已经在说，直接让出，避免二重唱。
 */
const TTS_SPEAKER_LOCK = 'jiuwenswarm-tts-speaker';
let heldSpeakerRelease: (() => void) | null = null;

export async function acquireTtsSpeaker(): Promise<boolean> {
  if (heldSpeakerRelease !== null) {
    return false;
  }
  if (typeof navigator !== 'undefined' && 'locks' in navigator && navigator.locks?.request) {
    return await new Promise<boolean>((resolve) => {
      let settled = false;
      const settle = (value: boolean): void => {
        if (settled) return;
        settled = true;
        resolve(value);
      };
      navigator.locks.request(TTS_SPEAKER_LOCK, { ifAvailable: true }, async (lock) => {
        if (!lock) {
          settle(false);
          return;
        }
        settle(true);
        await new Promise<void>((release) => {
          heldSpeakerRelease = () => {
            heldSpeakerRelease = null;
            release();
          };
        });
      }).catch(() => settle(false));
    });
  }
  // 极老浏览器没有 Web Locks：退化为同页单实例（无法跨标签，但不影响当前页）
  heldSpeakerRelease = () => { heldSpeakerRelease = null; };
  return true;
}

export function releaseTtsSpeaker(): void {
  const release = heldSpeakerRelease;
  heldSpeakerRelease = null;
  release?.();
}

let streamToken = 0;

function cancelTtsStream(): void {
  streamToken += 1;
}

function stopAudioElement(): void {
  cancelTtsStream();
  notifySpeechPreparing(null);
  notifyFaceChunks(null);
  if (globalAudio) {
    const stopped = globalAudio;
    stopped.pause();
    stopped.currentTime = 0;
    globalAudio = null;
    if (activeSpeechAudio === stopped) notifySpeechAudio(null);
  }
}

export function stopGlobalAudio(): void {
  stopAudioElement();
  releaseTtsSpeaker();
}

export function stopAllTts(): void {
  stopGlobalAudio();

  if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
    window.speechSynthesis.cancel();
  }

  if (typeof window !== 'undefined') {
    window.dispatchEvent(new Event(TTS_STOP_EVENT));
  }
}

export function onTtsStop(handler: () => void): () => void {
  if (typeof window === 'undefined') {
    return () => {};
  }

  window.addEventListener(TTS_STOP_EVENT, handler);
  return () => window.removeEventListener(TTS_STOP_EVENT, handler);
}

// TTS 结果缓存：重复朗读/重播同一消息时直接复用首段音频，避免再次等几秒合成。
// 内存 LRU + localStorage 小容量持久缓存（刷新后仍能命中最近几条；配额失败静默跳过）。
const TTS_MEM_CACHE = new Map<string, { ts: number; response: TtsResponse }>();
const TTS_PERSIST_KEY = 'jiuwenswarm.tts.cache.v1';
const TTS_CACHE_MAX = 6;
const TTS_CACHE_TTL_MS = 10 * 60 * 1000;
const TTS_INFLIGHT = new Map<string, Promise<TtsResponse | null>>();
let ttsPersistLoaded = false;

function ttsCacheFresh(ts: number): boolean {
  return Date.now() - ts < TTS_CACHE_TTL_MS;
}

function ensurePersistTtsCache(): void {
  if (ttsPersistLoaded || typeof window === 'undefined') return;
  ttsPersistLoaded = true;
  try {
    const raw = window.localStorage.getItem(TTS_PERSIST_KEY);
    if (!raw) return;
    const rows = JSON.parse(raw) as Array<{ t?: string; ts?: number; r?: TtsResponse }>;
    if (!Array.isArray(rows)) return;
    for (const row of rows) {
      if (!row || typeof row.t !== 'string' || !row.r || !row.r.success || !row.r.audio_base64) continue;
      const ts = Number(row.ts) || 0;
      if (!ttsCacheFresh(ts)) continue;
      TTS_MEM_CACHE.delete(row.t);
      TTS_MEM_CACHE.set(row.t, { ts, response: row.r });
    }
  } catch { /* storage disabled */ }
}

function persistTtsCache(text: string, response: TtsResponse): void {
  if (typeof window === 'undefined') return;
  try {
    const raw = window.localStorage.getItem(TTS_PERSIST_KEY);
    let rows: Array<{ t: string; ts: number; r: TtsResponse }> = [];
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) rows = parsed;
      } catch { /* ignore */ }
    }
    rows = rows.filter((row) => row && row.t !== text && ttsCacheFresh(Number(row.ts) || 0));
    rows.push({
      t: text,
      ts: Date.now(),
      r: {
        success: true,
        audio_base64: response.audio_base64,
        audio_mime: response.audio_mime,
        timing: response.timing,
      },
    });
    if (rows.length > TTS_CACHE_MAX) rows = rows.slice(rows.length - TTS_CACHE_MAX);
    window.localStorage.setItem(TTS_PERSIST_KEY, JSON.stringify(rows));
  } catch { /* quota exceeded or disabled */ }
}

function rememberTtsResponse(text: string, response: TtsResponse): void {
  if (!response.success || !response.audio_base64) return;
  TTS_MEM_CACHE.delete(text);
  TTS_MEM_CACHE.set(text, { ts: Date.now(), response });
  if (TTS_MEM_CACHE.size > TTS_CACHE_MAX) {
    const oldest = TTS_MEM_CACHE.keys().next().value;
    if (oldest !== undefined) TTS_MEM_CACHE.delete(oldest);
  }
  persistTtsCache(text, response);
}

export async function fetchTtsAudio(
  text: string,
  signal?: AbortSignal
): Promise<TtsResponse | null> {
  const trimmed = text.trim();
  if (!trimmed) {
    return null;
  }
  ensurePersistTtsCache();
  const cached = TTS_MEM_CACHE.get(trimmed);
  if (cached) {
    if (ttsCacheFresh(cached.ts)) {
      TTS_MEM_CACHE.delete(trimmed);
      TTS_MEM_CACHE.set(trimmed, cached);
      return cached.response;
    }
    TTS_MEM_CACHE.delete(trimmed);
  }
  if (!signal) {
    const inflight = TTS_INFLIGHT.get(trimmed);
    if (inflight) return inflight;
  }
  const request = (async (): Promise<TtsResponse | null> => {
    try {
      // TTS is a stateless media request. Do not attach a chat session here.
      // A session id makes the RPC look like an Agent turn and can keep the
      // session worker busy while the client is starting diagnostics.
      const response = await webRequest<TtsResponse>('tts.synthesize', { text: trimmed }, {
        signal,
        // 墨小鱼语音（DeepSeek stella）按句并行合成整段需要几秒到十几秒，默认 15s 太紧。
        timeoutMs: 60_000,
      });
      if (response?.success && response.audio_base64) rememberTtsResponse(trimmed, response);
      return response;
    } catch (error) {
      console.warn('TTS 请求失败:', error);
      return null;
    }
  })();
  if (!signal) {
    let shared: Promise<TtsResponse | null>;
    shared = request.finally(() => {
      if (TTS_INFLIGHT.get(trimmed) === shared) TTS_INFLIGHT.delete(trimmed);
    });
    TTS_INFLIGHT.set(trimmed, shared);
    return shared;
  }
  return request;
}

export async function playAudioBase64(
  audioBase64: string,
  mimeType = 'audio/mpeg',
  onFinished?: () => void
): Promise<boolean> {
  if (!audioBase64) {
    onFinished?.();
    return false;
  }

  // 只停音频元素本身，不释放本页刚抢到的跨窗口说话锁
  stopAudioElement();

  try {
    const audio = new Audio(`data:${mimeType};base64,${audioBase64}`);
    globalAudio = audio;
    notifySpeechAudio(audio);
    const finish = (): void => {
      if (globalAudio === audio) {
        globalAudio = null;
      }
      if (activeSpeechAudio === audio) notifySpeechAudio(null);
      onFinished?.();
    };
    audio.onended = finish;
    audio.onerror = finish;
    await audio.play();
    return true;
  } catch (error) {
    console.warn('播放音频失败:', error);
    onFinished?.();
    return false;
  }
}


const FIRST_TTS_CHUNK_LEN = 24;

/** 把清洗后的朗读文本切成适合流式合成的短块：首块更短，先出声；后续约 90 字。 */
export function splitTtsChunks(text: string, maxLen = 90): string[] {
  const trimmed = (text || '').trim();
  if (!trimmed) return [];
  const firstLimit = Math.min(FIRST_TTS_CHUNK_LEN, maxLen);
  const splitLong = (piece: string, limit: number): string[] => {
    const out: string[] = [];
    let rest = piece;
    while (rest.length > limit) {
      let cut = -1;
      for (let i = Math.min(limit, rest.length - 1); i >= Math.floor(limit * 0.45); i -= 1) {
        if (/[，,、:：。！？!?；;\s]/.test(rest[i - 1] ?? '')) { cut = i; break; }
      }
      if (cut < 0) cut = limit;
      out.push(rest.slice(0, cut));
      rest = rest.slice(cut);
    }
    if (rest) out.push(rest);
    return out;
  };
  const rawPieces: string[] = [];
  const sentenceRe = /[^。！？!?；;\n]+[。！？!?；;\n]?/g;
  let m: RegExpExecArray | null;
  while ((m = sentenceRe.exec(trimmed)) !== null) {
    const sentence = m[0];
    if (!sentence.trim()) continue;
    if (sentence.length > maxLen) rawPieces.push(...splitLong(sentence, maxLen));
    else rawPieces.push(sentence);
  }
  const pieces: string[] = [];
  if (rawPieces.length > 0 && rawPieces[0].length > firstLimit) {
    const first = splitLong(rawPieces[0], firstLimit);
    pieces.push(...first.slice(0, 1), ...first.slice(1));
    pieces.push(...rawPieces.slice(1));
  } else {
    pieces.push(...rawPieces);
  }
  if (pieces.length === 0) return [trimmed];
  const chunks: string[] = [];
  let buf = '';
  for (const piece of pieces) {
    const limit = chunks.length === 0 ? firstLimit : maxLen;
    if (buf !== '' && buf.length + piece.length > limit) {
      chunks.push(buf.trim());
      buf = '';
    }
    buf += piece;
    if (buf.length >= limit) {
      chunks.push(buf.trim());
      buf = '';
    }
  }
  if (buf.trim()) chunks.push(buf.trim());
  return chunks.filter((c) => c.length > 0);
}

function faceStreamUrl(): string {
  try {
    const host = window.location.hostname || '127.0.0.1';
    return `${window.location.protocol}//${host}:8766/face_stream`;
  } catch {
    return 'http://127.0.0.1:8766/face_stream';
  }
}

function faceScheduleUrl(): string {
  try {
    const host = window.location.hostname || '127.0.0.1';
    return `${window.location.protocol}//${host}:8766/face_schedule`;
  } catch {
    return 'http://127.0.0.1:8766/face_schedule';
  }
}

/** 在 audio.play() 之前同步取本段口型调度；失败/超时返回 null，回退旧 chunk_start->SSE 路径。 */
async function fetchFaceSchedule(
  text: string,
  durationMs: number,
  prev: FaceClipPrev | null,
  timing: FaceTiming | null = null,
  segments: SpeechSegmentCue[] | null = null
): Promise<Record<string, unknown> | null> {
  const ctrl = new AbortController();
  const timer = window.setTimeout(() => ctrl.abort(), 500);
  try {
    const body: Record<string, unknown> = {
      text,
      duration_ms: Math.round(durationMs || 0),
    };
    if (prev) body.prev = prev;
    if (timing) body.timing = timing;
    if (segments && segments.length > 0) body.segments = segments;
    const res = await fetch(faceScheduleUrl(), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    if (!res.ok) return null;
    const schedule = await res.json();
    return schedule && schedule.ok ? schedule as Record<string, unknown> : null;
  } catch {
    return null;
  } finally {
    window.clearTimeout(timer);
  }
}

function notifyFaceChunkStart(
  text: string,
  durationMs: number,
  index: number,
  total: number,
  isLast: boolean
): void {
  try {
    void fetch(faceStreamUrl(), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        event: 'chunk_start',
        text,
        duration_ms: Math.round(durationMs || 0),
        index,
        total,
        is_last: isLast,
      }),
      keepalive: true,
    }).catch(() => undefined);
  } catch {
    /* 桥不可用不影响播放 */
  }
}

function waitAudioMeta(audio: HTMLAudioElement): Promise<number> {
  return new Promise((resolve) => {
    let done = false;
    const cleanup = (): void => {
      window.clearTimeout(timer);
      audio.removeEventListener('loadedmetadata', check);
      audio.removeEventListener('canplay', check);
      audio.removeEventListener('error', onErr);
    };
    const finish = (ms: number): void => {
      if (done) return;
      done = true;
      cleanup();
      resolve(ms);
    };
    const check = (): void => {
      if (Number.isFinite(audio.duration) && audio.duration > 0) {
        finish(audio.duration * 1000);
      }
    };
    const onErr = (): void => finish(0);
    const timer = window.setTimeout(() => {
      if (Number.isFinite(audio.duration) && audio.duration > 0) finish(audio.duration * 1000);
      else finish(0);
    }, 2500);
    audio.addEventListener('loadedmetadata', check);
    audio.addEventListener('canplay', check);
    audio.addEventListener('error', onErr);
    if (audio.readyState >= 1) check();
  });
}

export interface StreamingSpeechOptions {
  readonly maxLength?: number;
  readonly onFinished?: () => void;
}

interface PreparedSpeechChunk {
  readonly index: number;
  readonly audio: HTMLAudioElement;
  readonly durationMs: number;
  readonly schedule: Record<string, unknown> | null;
  readonly timing: FaceTiming | null;
}

function chunkSegmentsFor(
  segments: SpeechSegmentCue[] | null,
  fullClean: string,
  chunkText: string,
  chunkStart: number
): SpeechSegmentCue[] | null {
  if (!segments || segments.length === 0 || chunkStart < 0) return null;
  const chunkEnd = chunkStart + chunkText.length;
  let cursor = 0;
  const out: SpeechSegmentCue[] = [];
  for (const seg of segments) {
    const txt = String(seg.text || '');
    if (!txt) continue;
    let pos = fullClean.indexOf(txt, cursor);
    if (pos < 0) pos = fullClean.indexOf(txt);
    if (pos < 0) continue;
    cursor = Math.max(cursor, pos + txt.length);
    const a = Math.max(pos, chunkStart);
    const b = Math.min(pos + txt.length, chunkEnd);
    if (b > a) out.push({ ...seg, text: fullClean.slice(a, b) });
  }
  return out.length > 0 ? out : null;
}

/**
 * 流式朗读：文本切块 → 预取 2 块 → 第一块好了就播。
 * 播前先同步取本段口型调度交给左侧形象区（audio.currentTime 当主时钟），
 * 播放同时后台准备下一段音频+调度并预先发给渲染器；旧 chunk_start->SSE/设备链路保留兼容。
 */
export async function speakTextStreaming(
  text: string,
  options: StreamingSpeechOptions = {}
): Promise<boolean> {
  const clean = sanitizeTtsText(text, options.maxLength ?? 2000);
  if (!clean) {
    options.onFinished?.();
    return false;
  }
  stopAudioElement();
  const myToken = ++streamToken;
  const chunks = splitTtsChunks(clean);
  if (chunks.length === 0) {
    options.onFinished?.();
    return false;
  }
  notifySpeechPreparing(clean);
  const utteranceId = `u-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  publishTtsDiag({
    utteranceId,
    textLen: clean.length,
    chunkCount: chunks.length,
    firstChunkChars: chunks[0].length,
    startPerf: Math.round(performance.now()),
    fetchMs: null,
    metaMs: null,
    scheduleMs: null,
    playPerf: null,
  });
  const segments = speechSegmentsFor(clean) ?? speechSegmentsFor(text);
  const chunkStarts: number[] = [];
  {
    let cursor = 0;
    for (const chunk of chunks) {
      const pos = clean.indexOf(chunk, cursor);
      if (pos >= 0) {
        chunkStarts.push(pos);
        cursor = pos + chunk.length;
      } else {
        chunkStarts.push(-1);
      }
    }
  }
  let finished = false;
  const finish = (ok: boolean): boolean => {
    if (finished) return ok;
    finished = true;
    if (myToken === streamToken) {
      globalAudio = null;
      notifySpeechAudio(null);
      notifyFaceChunks(null);
      notifySpeechPreparing(null);
    }
    options.onFinished?.();
    return ok;
  };
  const pending = new Map<number, Promise<TtsResponse | null>>();
  const startFetch = (i: number): void => {
    if (i < chunks.length && !pending.has(i)) {
      pending.set(i, fetchTtsAudio(chunks[i]));
    }
  };
  startFetch(0);
  startFetch(1);
  const prepareChunk = async (
    i: number,
    prev: FaceClipPrev | null
  ): Promise<PreparedSpeechChunk | null> => {
    if (i < 0 || i >= chunks.length) return null;
    startFetch(i);
    const tFetch = performance.now();
    const response = await pending.get(i)!;
    const fetchMs = Math.round(performance.now() - tFetch);
    if (!response?.success || !response.audio_base64) return null;
    const audio = new Audio(`data:${response.audio_mime || 'audio/mpeg'};base64,${response.audio_base64}`);
    audio.preload = 'auto';
    const tMeta = performance.now();
    const metaMs = await waitAudioMeta(audio);
    const metaWaitMs = Math.round(performance.now() - tMeta);
    const durationMs = metaMs > 0 ? metaMs : 3000;
    const timing = normalizeFaceTiming(response.timing, durationMs, chunks[i]);
    const segs = chunkSegmentsFor(segments, clean, chunks[i], chunkStarts[i] ?? -1);
    const tSched = performance.now();
    const schedule = await fetchFaceSchedule(chunks[i], durationMs, prev, timing, segs);
    const scheduleMs = Math.round(performance.now() - tSched);
    if (i === 0) {
      publishTtsDiag({
        fetchMs,
        metaMs: metaWaitMs,
        scheduleMs,
        audioDurationMs: Math.round(durationMs),
      });
    }
    return { index: i, audio, durationMs, schedule, timing };
  };
  let playedAny = false;
  let faceOffsetMs = 0;
  let facePrev: FaceClipPrev | null = null;
  let nextPrepared: Promise<PreparedSpeechChunk | null> | null = null;
  let nextPreparedIdx = -1;
  try {
    for (let i = 0; i < chunks.length; i += 1) {
      if (myToken !== streamToken) return false;
      startFetch(i + 2);
      let prep: PreparedSpeechChunk | null;
      if (nextPrepared !== null && nextPreparedIdx === i) {
        prep = await nextPrepared;
      } else {
        prep = await prepareChunk(i, facePrev);
      }
      nextPrepared = null;
      nextPreparedIdx = -1;
      if (myToken !== streamToken) {
        if (prep?.audio) { try { prep.audio.pause(); } catch { /* ignore */ } }
        return false;
      }
      if (!prep) continue;
      const { audio, durationMs, schedule, timing }: PreparedSpeechChunk = prep;
      globalAudio = audio;
      notifySpeechAudio(audio);
      // 先发本段调度（audio 还没 play，渲染器跟着 audio.currentTime=0 等；出声即动）
      notifyFaceChunks({
        utteranceId,
        phase: 'active',
        index: i,
        total: chunks.length,
        text: chunks[i],
        durationMs,
        offsetMs: faceOffsetMs,
        isLast: i === chunks.length - 1,
        schedule,
        timing,
        audio,
      });
      const ended = new Promise<void>((resolve) => {
        const done = (): void => resolve();
        audio.addEventListener('ended', done, { once: true });
        audio.addEventListener('error', done, { once: true });
      });
      const tPlay = performance.now();
      try {
        await audio.play();
      } catch {
        if (globalAudio === audio) globalAudio = null;
        notifySpeechAudio(null);
        notifyFaceChunks(null);
        continue;
      }
      if (i === 0) {
        const nowPerf = Math.round(performance.now());
        publishTtsDiag({
          playPerf: nowPerf,
          playMs: Math.round(nowPerf - tPlay),
        });
      }
      playedAny = true;
      notifyFaceChunkStart(chunks[i], durationMs, i, chunks.length, i === chunks.length - 1);
      const prevForNext: FaceClipPrev | null = faceClipPrevOf(schedule) ?? facePrev;
      if (i + 1 < chunks.length) {
        nextPreparedIdx = i + 1;
        const offsetForNext = faceOffsetMs + durationMs;
        nextPrepared = prepareChunk(i + 1, prevForNext)
          .then((next) => {
            if (myToken === streamToken && next && next.schedule) {
              notifyFaceChunks({
                utteranceId,
                phase: 'prepare',
                index: i + 1,
                total: chunks.length,
                text: chunks[i + 1],
                durationMs: next.durationMs,
                offsetMs: offsetForNext,
                isLast: i + 1 === chunks.length - 1,
                schedule: next.schedule,
                timing: next.timing,
                audio: null,
                prev: prevForNext,
              });
            }
            return next;
          })
          .catch(() => null);
      }
      await ended;
      if (myToken !== streamToken) {
        try { audio.pause(); } catch { /* ignore */ }
        return false;
      }
      faceOffsetMs += durationMs;
      facePrev = prevForNext;
    }
    if (myToken !== streamToken) return false;
    return finish(playedAny);
  } catch {
    if (myToken !== streamToken) return false;
    return finish(false);
  }
}
