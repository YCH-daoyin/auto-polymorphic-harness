/**
 * 会话不可用状态（前端本地标记）
 *
 * 背景：某个会话的运行态被置为「不可继续使用」后，服务端只在该会话的实时流里发一次事件，
 * 且当前**没有任何只读入口**能查到这个状态（已与后端确认）。所以这里用 localStorage 按会话
 * 记一条标记，保证「只提示一次 + 刷新后仍可见」。
 *
 * 边界（必须如实告知使用方）：**仅本机浏览器成立**；换浏览器、换设备或清缓存后标记会丢，
 * 此时刷新看不到提示——不是功能坏了，是本地标记没了。
 */

const STORAGE_KEY = 'jiuwenclaw_session_unavailable';
const EVENT_NAME = 'jiuwenclaw:session-unavailable';

export interface SessionUnavailableRecord {
  /** 该会话被标记为不可用的事件时间（unix 秒）；用于幂等判重。 */
  at: number;
}

type Store = Record<string, SessionUnavailableRecord>;

function readStore(): Store {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Store = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      const at = value && typeof value === 'object' ? (value as { at?: unknown }).at : undefined;
      if (typeof at === 'number' && Number.isFinite(at)) {
        out[key] = { at };
      }
    }
    return out;
  } catch {
    return {};
  }
}

function writeStore(store: Store): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(store));
  } catch {
    // 隐私模式 / 配额满：标记写不进去，退化为「本次打开有效」
  }
}

/**
 * 标记某会话不可用。
 *
 * @param sessionId 目标会话
 * @param at 事件时间（unix 秒）；重复帧会带同一个值，用来做幂等
 * @returns 状态是否发生变化（false = 已有同等或更新的记录，本次是重复帧）
 */
export function markSessionUnavailable(sessionId: string, at: number): boolean {
  if (!sessionId) return false;
  const store = readStore();
  const existing = store[sessionId];
  if (existing && existing.at >= at) {
    return false;
  }
  store[sessionId] = { at };
  writeStore(store);
  try {
    window.dispatchEvent(new CustomEvent(EVENT_NAME, { detail: { sessionId, at } }));
  } catch {
    // 事件派发失败不影响已落盘的标记
  }
  return true;
}

export function isSessionUnavailable(sessionId: string | null | undefined): boolean {
  if (!sessionId) return false;
  return Boolean(readStore()[sessionId]);
}

export function clearSessionUnavailable(sessionId: string): void {
  const store = readStore();
  if (!store[sessionId]) return;
  delete store[sessionId];
  writeStore(store);
  try {
    window.dispatchEvent(new CustomEvent(EVENT_NAME, { detail: { sessionId, at: 0 } }));
  } catch {
    // ignore
  }
}

/** 订阅标记变化（同 tab 内由 CustomEvent 触发，跨 tab 由 storage 事件触发）。 */
export function subscribeSessionUnavailable(listener: () => void): () => void {
  const onCustom = () => listener();
  const onStorage = (event: StorageEvent) => {
    if (event.key === STORAGE_KEY) listener();
  };
  window.addEventListener(EVENT_NAME, onCustom);
  window.addEventListener('storage', onStorage);
  return () => {
    window.removeEventListener(EVENT_NAME, onCustom);
    window.removeEventListener('storage', onStorage);
  };
}
