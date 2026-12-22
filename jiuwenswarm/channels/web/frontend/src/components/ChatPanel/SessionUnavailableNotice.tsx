/**
 * 「此会话已不可继续使用」提示条
 *
 * 只在该会话被标记为不可用时出现；标记按会话存在 localStorage（见 features/sessionUnavailable），
 * 所以刷新后仍可见，且不会在别的会话里误显示。
 *
 * 文案约束：不出现任何内部技术词，也不承诺「已自动新建会话」（后端不会新建）。
 */
import { useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle } from 'lucide-react';
import {
  isSessionUnavailable,
  subscribeSessionUnavailable,
} from '../../features/sessionUnavailable';

interface Props {
  sessionId: string | null;
}

/** 订阅某会话的「不可用」标记；供提示条与输入框共用，避免两处逻辑分叉。 */
export function useSessionUnavailable(sessionId: string | null): boolean {
  return useSyncExternalStore(
    subscribeSessionUnavailable,
    () => isSessionUnavailable(sessionId),
    () => false,
  );
}

export function SessionUnavailableNotice({ sessionId }: Props) {
  const { t } = useTranslation();
  const unavailable = useSessionUnavailable(sessionId);

  if (!unavailable) return null;

  return (
    <div
      className="mb-3 flex justify-center"
      role="status"
      aria-live="polite"
      data-testid="chat-panel-session-unavailable"
    >
      <div className="flex w-full max-w-[640px] items-start gap-2.5 rounded-lg border border-amber-400/40 bg-amber-500/10 px-3.5 py-2.5">
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" strokeWidth={2} />
        <div className="min-w-0">
          <div className="text-sm font-semibold text-text-strong" data-testid="chat-panel-session-unavailable-title">
            {t('chat.sessionUnavailableTitle')}
          </div>
          <div className="mt-0.5 text-sm text-text-muted" data-testid="chat-panel-session-unavailable-hint">
            {t('chat.sessionUnavailableHint')}
          </div>
        </div>
      </div>
    </div>
  );
}
