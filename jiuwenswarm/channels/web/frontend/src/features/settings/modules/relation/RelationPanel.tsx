import { useCallback, useEffect, useState } from 'react';
import { HeartHandshake, Loader2, RotateCcw, Trash2 } from 'lucide-react';
import { webRequest } from '../../../../services/webClient';

/**
 * 关系层用户可见面板（P2-25 方案 C 的「面板」部分）。
 *
 * 只展示三档位文案（画像 / 情绪 / 羁绊），**不渲染** relation_state 量化分数、
 * relation_level 标签或羁绊内部维度（interaction_frequency / reminder_acceptance /
 * feedback_quality / emotion_stability / emotion_response_quality），对齐 P2-25 §②：
 * 给用户看「记住了什么、关系大致到哪、最近情绪趋势」，不给量化分数、不给内部维度。
 */

/** relation.view 返回结构（仅声明面板需要渲染的字段，其余字段一律不读取、不渲染）。 */
interface RelationProfile {
  preferences?: string[];
}
interface RelationView {
  enabled?: boolean;
  message?: string;
  profile?: RelationProfile;
  bond?: { consecutive_days?: number };
  emotion?: { recent_labels?: string[] };
}

/** memory.status 返回结构（记忆健康度：正常/异常 + 用户可懂异常说明）。 */
interface MemoryStatus {
  status?: 'normal' | 'abnormal';
  message?: string;
}

function profileTierText(view: RelationView): string {
  const prefs = view.profile?.preferences;
  if (prefs && prefs.length > 0) return `记得你偏好 ${prefs.join('、')}`;
  return '暂无画像记录';
}

function emotionTierText(view: RelationView): string {
  const labels = view.emotion?.recent_labels;
  if (labels && labels.length > 0) return `最近偏${labels[labels.length - 1]}`;
  return '暂无情绪记录';
}

function bondTierText(view: RelationView): string {
  const days = view.bond?.consecutive_days;
  if (typeof days === 'number' && days > 0) return `互动 ${days} 天`;
  return '暂无互动记录';
}

const actionButtonClass =
  'inline-flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-text-muted transition-colors hover:text-text-strong hover:bg-secondary disabled:opacity-50';

export function RelationPanel({ isConnected }: { isConnected: boolean }) {
  const [view, setView] = useState<RelationView | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [memoryStatus, setMemoryStatus] = useState<MemoryStatus | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await webRequest<RelationView>('relation.view');
      setView(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  // memory.status 独立拉取：失败不阻塞关系面板（状态灯降级不渲染）。
  const loadMemoryStatus = useCallback(async () => {
    try {
      const status = await webRequest<MemoryStatus>('memory.status');
      setMemoryStatus(status);
    } catch {
      setMemoryStatus(null);
    }
  }, []);

  useEffect(() => {
    if (isConnected) {
      void load();
      void loadMemoryStatus();
    }
  }, [isConnected, load, loadMemoryStatus]);

  const runAction = useCallback(
    async (id: string, action: () => Promise<unknown>) => {
      setBusy(id);
      setError(null);
      try {
        await action();
        await load();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(null);
      }
    },
    [load],
  );

  const deleteProfile = useCallback(() => {
    const firstPref = view?.profile?.preferences?.[0];
    return runAction('profile', () =>
      webRequest('relation.delete_field', { category: 'preferences', key: firstPref }),
    );
  }, [view, runAction]);

  const deleteEmotion = useCallback(
    () => runAction('emotion', () => webRequest('relation.delete_emotion')),
    [runAction],
  );

  const closeRelation = useCallback(
    () => runAction('bond', () => webRequest('relation.set_enabled', { enabled: false })),
    [runAction],
  );

  const reopenRelation = useCallback(
    () => runAction('reopen', () => webRequest('relation.set_enabled', { enabled: true })),
    [runAction],
  );

  // 记忆状态区块（状态灯 + 用户可懂异常说明；不露技术根因）。
  const memoryStatusBlock = memoryStatus ? (
    <div
      className="flex items-center gap-2 rounded-md border border-border bg-secondary/50 px-2.5 py-2"
      data-testid="relation-memory-status"
      data-memory-status={memoryStatus.status || 'unknown'}
    >
      <span
        className={`h-2 w-2 shrink-0 rounded-full ${memoryStatus.status === 'abnormal' ? 'bg-amber-400' : 'bg-emerald-400'}`}
        data-testid="relation-memory-status-light"
      />
      <span className="text-sm text-text-strong">
        记忆状态：{memoryStatus.status === 'abnormal' ? '异常' : '正常'}
      </span>
      {memoryStatus.status === 'abnormal' && memoryStatus.message ? (
        <span className="truncate text-xs text-text-muted" data-testid="relation-memory-status-message">
          {memoryStatus.message}
        </span>
      ) : null}
    </div>
  ) : null;

  if (!isConnected) {
    return (
      <div className="px-1 py-3 text-sm text-text-muted" data-testid="relation-panel">
        连接中…
      </div>
    );
  }

  if (loading && !view) {
    return (
      <div
        className="flex items-center gap-2 px-1 py-3 text-sm text-text-muted"
        data-testid="relation-panel"
      >
        <Loader2 className="h-4 w-4 animate-spin" />
        加载中…
      </div>
    );
  }

  if (error && !view) {
    return (
      <div className="px-1 py-3 text-sm text-text-muted" data-testid="relation-panel">
        加载失败：{error}
      </div>
    );
  }

  if (!view) return null;

  // 关系层已关闭：只给关闭提示 + 重新开启，不渲染任何画像。
  if (view.enabled === false) {
    return (
      <div
        className="flex flex-col gap-2 px-1 py-2"
        data-testid="relation-panel"
        data-relation-enabled="false"
      >
        {memoryStatusBlock}
        <p className="text-sm text-text-muted">{view.message || '画像功能已关闭'}</p>
        <button
          type="button"
          onClick={reopenRelation}
          disabled={busy === 'reopen'}
          className={actionButtonClass}
          data-testid="relation-reopen"
        >
          <RotateCcw className="h-3.5 w-3.5" />
          重新开启
        </button>
      </div>
    );
  }

  return (
    <div
      className="flex flex-col gap-3 px-1 py-2"
      data-testid="relation-panel"
      data-relation-enabled="true"
    >
      {memoryStatusBlock}
      {/* 画像档 */}
      <div
        className="flex items-center justify-between gap-2"
        data-testid="relation-tier-profile"
      >
        <span className="text-sm text-text-strong">{profileTierText(view)}</span>
        <button
          type="button"
          onClick={deleteProfile}
          disabled={busy === 'profile' || !view.profile?.preferences?.length}
          className={actionButtonClass}
          data-testid="relation-delete-profile"
        >
          <Trash2 className="h-3.5 w-3.5" />
          删除
        </button>
      </div>

      {/* 情绪档 */}
      <div
        className="flex items-center justify-between gap-2"
        data-testid="relation-tier-emotion"
      >
        <span className="text-sm text-text-strong">{emotionTierText(view)}</span>
        <button
          type="button"
          onClick={deleteEmotion}
          disabled={busy === 'emotion'}
          className={actionButtonClass}
          data-testid="relation-delete-emotion"
        >
          <Trash2 className="h-3.5 w-3.5" />
          删除
        </button>
      </div>

      {/* 羁绊档 */}
      <div
        className="flex items-center justify-between gap-2"
        data-testid="relation-tier-bond"
      >
        <span className="flex items-center gap-1.5 text-sm text-text-strong">
          <HeartHandshake className="h-4 w-4 text-text-muted" />
          {bondTierText(view)}
        </span>
        <button
          type="button"
          onClick={closeRelation}
          disabled={busy === 'bond'}
          className={actionButtonClass}
          data-testid="relation-close-bond"
        >
          关闭
        </button>
      </div>

      {error && <p className="text-xs text-text-muted">{error}</p>}
    </div>
  );
}
