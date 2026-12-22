/**
 * TTS 相关工具函数
 */

import { webRequest } from '../services/webClient';

interface TtsResponse {
  success: boolean;
  audio_base64?: string;
  audio_mime?: string;
  error?: string;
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
  maxLength = 500
): string {
  if (!input) {
    return '';
  }

  const sanitized = input
    .replace(CODE_BLOCK_RE, '代码块已省略')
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

function stopAudioElement(): void {
  if (globalAudio) {
    globalAudio.pause();
    globalAudio.currentTime = 0;
    globalAudio = null;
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

export async function fetchTtsAudio(
  text: string,
  sessionId?: string,
  signal?: AbortSignal
): Promise<TtsResponse | null> {
  const trimmed = text.trim();
  if (!trimmed) {
    return null;
  }

  try {
    const params: Record<string, unknown> = { text: trimmed };
    if (sessionId) {
      params.session_id = sessionId;
    }
    const response = await webRequest<TtsResponse>('tts.synthesize', params, {
      signal,
      // 墨小鱼语音（DeepSeek stella）按句并行合成整段需要几秒到十几秒，默认 15s 太紧。
      timeoutMs: 60_000,
    });
    return response;
  } catch (error) {
    console.warn('TTS 请求失败:', error);
    return null;
  }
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
    const finish = (): void => {
      if (globalAudio === audio) {
        globalAudio = null;
      }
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
