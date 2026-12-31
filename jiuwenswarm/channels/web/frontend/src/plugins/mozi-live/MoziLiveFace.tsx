import { useEffect, useRef, useState } from 'react';
import { subscribeFaceChunks } from '../../utils/tts';

interface MoziLiveFaceProps {
  portraitSrc: string;
  assistantName: string;
  enabled?: boolean;
}

const FACE_HTTP_PORT = 8765;
const FACE_EVENTS_PORT = 8766;
const READY_TIMEOUT_MS = 8000;

function faceOrigin(): string {
  if (typeof window === 'undefined') return `http://127.0.0.1:${FACE_HTTP_PORT}`;
  const host = window.location.hostname || '127.0.0.1';
  const proto = window.location.protocol === 'https:' ? 'https:' : 'http:';
  return `${proto}//${host}:${FACE_HTTP_PORT}`;
}

/**
 * 左侧形象区的实时口型画面。
 *
 * 复用 PC 上唯一那套 clipdemo 实时页（iframe + postMessage 就绪通知），不在这里
 * 复制第二套渲染/选片逻辑。静态立绘始终垫在下面：口型桥未就绪、超时或用户
 * 主动切回静态时，看到的还是原来的墨小鱼，不会白框或破图。
 */
export default function MoziLiveFace({
  portraitSrc,
  assistantName,
  enabled = true,
}: MoziLiveFaceProps) {
  const [ready, setReady] = useState(false);
  const [failed, setFailed] = useState(false);
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const readyRef = useRef(false);
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const pendingMsgsRef = useRef<Array<Record<string, unknown>>>([]);
  const activeRef = useRef<{
    utteranceId: string;
    index: number;
    offsetMs: number;
    durationMs: number;
    isLast: boolean;
    audio: HTMLAudioElement | null;
  } | null>(null);

  const src = `${faceOrigin()}/facepack/clipdemo/index.html?live=1&embed=1&events_port=${FACE_EVENTS_PORT}&v=realtime1`;

  useEffect(() => {
    readyRef.current = false;
    setReady(false);
    setFailed(false);
    pendingMsgsRef.current = [];
    if (!enabled) {
      activeRef.current = null;
      return;
    }

    let alive = true;
    const expectedOrigin = faceOrigin();
    const onMessage = (event: MessageEvent) => {
      const frame = iframeRef.current;
      if (!frame || event.source !== frame.contentWindow || event.origin !== expectedOrigin) return;
      const data = event.data as { type?: unknown } | null;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'mozi-face-ready') {
        readyRef.current = true;
        if (frame.contentWindow && pendingMsgsRef.current.length > 0) {
          const queued = pendingMsgsRef.current;
          pendingMsgsRef.current = [];
          queued.forEach((msg) => frame.contentWindow?.postMessage(msg, '*'));
        }
        if (alive) {
          setFailed(false);
          setReady(true);
        }
      } else if (data.type === 'mozi-face-error') {
        readyRef.current = false;
        if (alive) {
          setReady(false);
          setFailed(true);
        }
      }
    };
    window.addEventListener('message', onMessage);
    const timer = window.setTimeout(() => {
      if (alive && !readyRef.current) setFailed(true);
    }, READY_TIMEOUT_MS);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      window.removeEventListener('message', onMessage);
    };
  }, [enabled]);

  // 音频主时钟 + 整句时间轴：chunk 只追加到同一 utterance，不再每个 chunk 重置到 REST
  useEffect(() => {
    const postToFace = (msg: Record<string, unknown>, queueIfNotReady = true) => {
      if (!enabledRef.current) return;
      const win = iframeRef.current?.contentWindow;
      if (readyRef.current && win) {
        win.postMessage(msg, '*');
        return;
      }
      if (queueIfNotReady) {
        const queue = pendingMsgsRef.current;
        queue.push(msg);
        if (queue.length > 16) queue.splice(0, queue.length - 16);
      }
    };

    let rafId = 0;
    const tick = () => {
      rafId = 0;
      const cur = activeRef.current;
      if (!cur) return;
      const win = iframeRef.current?.contentWindow;
      if (!readyRef.current || !win) {
        rafId = requestAnimationFrame(tick);
        return;
      }
      const audio = cur.audio;
      const localMs = audio
        ? Math.max(0, Math.min(cur.durationMs, (Number.isFinite(audio.currentTime) ? audio.currentTime : 0) * 1000))
        : 0;
      const playing = Boolean(audio && !audio.paused && !audio.ended);
      const ended = Boolean(audio && audio.ended && cur.isLast);
      win.postMessage({
        type: 'mozi-face-clock',
        sessionId: cur.utteranceId,
        index: cur.index,
        timeMs: cur.offsetMs + localMs,
        playing,
        ended,
      }, '*');
      if (ended) {
        win.postMessage({ type: 'mozi-face-session-end', sessionId: cur.utteranceId }, '*');
        activeRef.current = null;
        return;
      }
      rafId = requestAnimationFrame(tick);
    };
    const ensureClock = () => {
      if (!rafId) rafId = requestAnimationFrame(tick);
    };

    const off = subscribeFaceChunks((ev) => {
      if (ev === null) {
        activeRef.current = null;
        if (rafId) {
          cancelAnimationFrame(rafId);
          rafId = 0;
        }
        postToFace({ type: 'mozi-face-session-end' });
        return;
      }
      const chunkMsg: Record<string, unknown> = {
        type: 'mozi-face-chunk',
        sessionId: ev.utteranceId,
        index: ev.index,
        total: ev.total,
        text: ev.text,
        durationMs: ev.durationMs,
        offsetMs: ev.offsetMs,
        isLast: ev.isLast,
        schedule: ev.schedule,
        timing: ev.timing,
      };
      if (ev.phase === 'prepare') {
        if (!ev.schedule) return;
        postToFace(chunkMsg);
        return;
      }
      // active：若这一段调度失败，交回旧 SSE 路径驱动
      if (!ev.schedule) {
        activeRef.current = null;
        postToFace({ type: 'mozi-face-fallback' });
        return;
      }
      activeRef.current = {
        utteranceId: ev.utteranceId,
        index: ev.index,
        offsetMs: ev.offsetMs,
        durationMs: ev.durationMs,
        isLast: ev.isLast,
        audio: ev.audio,
      };
      postToFace(chunkMsg);
      ensureClock();
    });

    return () => {
      off();
      if (rafId) cancelAnimationFrame(rafId);
      activeRef.current = null;
    };
  }, []);

  return (
    <div
      className="mozi-live-face"
      data-testid="mozi-live-face"
      data-mode={enabled ? (ready ? 'live' : failed ? 'failed' : 'loading') : 'static'}
    >
      <img className="moxxiaoyu-sidebar__portrait" src={portraitSrc} alt={assistantName} />
      {enabled && !failed ? (
        <iframe
          ref={iframeRef}
          className="mozi-live-face__frame"
          data-testid="mozi-live-face-iframe"
          data-ready={ready ? 'true' : 'false'}
          src={src}
          title={`${assistantName} · 实时口型`}
          allow="autoplay"
          tabIndex={-1}
        />
      ) : null}
    </div>
  );
}
