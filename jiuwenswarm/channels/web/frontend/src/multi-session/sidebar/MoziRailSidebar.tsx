import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import PanelCollapseIcon from '../../assets/panel-collapse.svg?react';
import { COMPANION_UI_PROFILE } from '../../config/companionUiProfile';
import { webClient } from '../../services/webClient';
import type { NewConversationOptions } from './ConversationSidebar';
import MoziLiveFace from '../../plugins/mozi-live/MoziLiveFace';
import './ConversationSidebar.css';

const Mozi3DAvatar = lazy(() => import('../../plugins/mozi3d/Mozi3DAvatar'));

export interface MoziRailSidebarProps {
  activeSessionId: string | null;
  onNew: (options?: NewConversationOptions) => void;
  onSelect: (session: any) => void;
  onSelectDesignSession?: (project: any, sessionId: string) => void;
  activeDesignSessionId?: string;
  designCanvasOpen?: boolean;
  onProjectRemoved?: (projectId: string, workMode: any) => void;
  onOpenCron?: () => void;
  isCronActive?: boolean;
  collapsed?: boolean;
  floating?: boolean;
  onToggleCollapse?: () => void;
  hideCollapseButton?: boolean;
  peek?: boolean;
  onMouseEnter?: () => void;
  onMouseLeave?: () => void;
}

type MoziRoute = 'companion' | 'work' | 'code' | 'design';

interface RouteDef {
  key: MoziRoute;
  label: string;
  subtitle: string;
  steps: string[];
  link: string;
}

const ROUTE_DEFS: Record<MoziRoute, RouteDef> = {
  companion: {
    key: 'companion',
    label: COMPANION_UI_PROFILE.routeLabels.companion,
    subtitle: '记忆官 → 三库召回 → 主 LLM → 写回',
    steps: ['记忆官', '三库召回', '主 LLM', '写回'],
    link: '读写 memory.db · 4 库',
  },
  work: {
    key: 'work',
    label: COMPANION_UI_PROFILE.routeLabels.work,
    subtitle: 'DeepAdapter · 任务状态层',
    steps: ['任务账本', '拆步骤', '工具调用', '写验证', '回答案'],
    link: '读 memory.db · 私有 task_ledger.db',
  },
  code: {
    key: 'code',
    label: COMPANION_UI_PROFILE.routeLabels.code,
    subtitle: 'CodeAdapter · MemoryRail',
    steps: ['MemoryRail', '编码记忆', '项目记忆', '改+跑', '自测'],
    link: '读 memory.db · 私有 coding_memory',
  },
  design: {
    key: 'design',
    label: COMPANION_UI_PROFILE.routeLabels.design,
    subtitle: 'DesignerAdapter · 隐藏子会话',
    steps: ['隐藏会话', '导演链', '分镜建图', '画布产出', '回流父会话'],
    link: '继承 memory.db · 私有 design_handoffs.json',
  },
};

const ROUTE_ORDER: MoziRoute[] = ['companion', 'work', 'code', 'design'];

/** 陪伴的四个库：一个真相库 + 三个由它派生的可重建索引 */
const COMPANION_DBS = [
  { badge: 'SQLite · 真源', name: 'memory.db', desc: '唯一真相 · 22 表 · 原话写回', derived: false },
  { badge: 'SQLite · 向量', name: 'companion_vectors.db', desc: 'bge-m3 语义索引 · 可重建', derived: true },
  { badge: 'SQLite · 图', name: 'companion_graph.db', desc: '实体 / 信念 / 关系 · 派生', derived: true },
  { badge: 'JSON · 槽', name: 'companion_workmem.json', desc: '七槽 · 衰减 0.85 · 可丢', derived: true },
];

interface ProbeState {
  sessionId: string;
  route: MoziRoute;
  why: string;
  confidence: number | null;
  sticky: boolean;
  by: string;
}

function normalizeRoute(raw: unknown): MoziRoute | null {
  const v = String(raw || '').trim().toLowerCase();
  if (v === 'companion' || v === 'work' || v === 'code' || v === 'design') {
    return v;
  }
  return null;
}

function payloadOf(evt: { payload?: unknown }): Record<string, unknown> {
  return evt && evt.payload && typeof evt.payload === 'object' ? (evt.payload as Record<string, unknown>) : {};
}

/** 墨小鱼专属左侧栏：放大形象 + 实时探针（按每轮实际 route 点亮内部小血管）。 */
export function MoziRailSidebar(props: MoziRailSidebarProps) {
  const { t } = useTranslation();
  const { collapsed = false, floating = false, peek = false, onToggleCollapse, hideCollapseButton = false } = props;
  const showOverlay = floating && !collapsed && !peek;

  const [probe, setProbe] = useState<ProbeState | null>(null);
  const [avatar3dEnabled, setAvatar3dEnabled] = useState<boolean>(() => {
    try { return window.localStorage.getItem('mozi.avatar3d.enabled') === '1'; } catch { return false; }
  });
  const [liveFaceEnabled, setLiveFaceEnabled] = useState<boolean>(() => {
    try { return window.localStorage.getItem('mozi.avatarLive.enabled') !== '0'; } catch { return true; }
  });
  const [vrmUrl, setVrmUrl] = useState<string>(COMPANION_UI_PROFILE.modelSrc || '');
  useEffect(() => () => { if (vrmUrl) URL.revokeObjectURL(vrmUrl); }, [vrmUrl]);
  const [lit, setLit] = useState(0);
  const [probeCollapsed, setProbeCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem('mozi.probe.collapsed') === '1';
    } catch {
      return false;
    }
  });
  const timersRef = useRef<number[]>([]);
  const routeRef = useRef<MoziRoute | null>(null);
  const activeSessionRef = useRef<string | null>(props.activeSessionId);

  activeSessionRef.current = props.activeSessionId;

  useEffect(() => {
    const clearTimers = () => {
      timersRef.current.forEach((id) => window.clearTimeout(id));
      timersRef.current = [];
    };
    const scheduleFallback = (from: number, total: number) => {
      // 真实 chat.route.step 没到齐时的兜底推进（1.5s 一步），不让探针卡在第一步
      clearTimers();
      for (let i = from + 1; i <= total; i += 1) {
        timersRef.current.push(
          window.setTimeout(() => setLit((prev) => Math.max(prev, i)), (i - from) * 1500),
        );
      }
    };
    const lightUpTo = (total: number) => {
      clearTimers();
      if (total <= 0) {
        setLit(0);
        return;
      }
      setLit(1);
      scheduleFallback(1, total);
    };
    const matchesActive = (payload: Record<string, unknown>) => {
      const sid = String(payload.session_id || '');
      const active = activeSessionRef.current;
      if (!active) return true;
      return !sid || sid === active;
    };

    const offRoute = webClient.on('chat.route', (evt) => {
      const payload = payloadOf(evt);
      if (!matchesActive(payload)) return;
      const route = normalizeRoute(payload.route);
      if (!route) return;
      const conf = typeof payload.confidence === 'number' ? payload.confidence : null;
      setProbe({
        sessionId: String(payload.session_id || ''),
        route,
        why: String(payload.why || ''),
        confidence: conf,
        sticky: Boolean(payload.sticky),
        by: String(payload.by || ''),
      });
      routeRef.current = route;
      lightUpTo(ROUTE_DEFS[route].steps.length);
    });

    const offStep = webClient.on('chat.route.step', (evt) => {
      const payload = payloadOf(evt);
      if (!matchesActive(payload)) return;
      const route = normalizeRoute(payload.route) || routeRef.current;
      if (!route) return;
      const idx = typeof payload.index === 'number' ? payload.index : -1;
      if (idx < 0) return;
      const total = ROUTE_DEFS[route].steps.length;
      clearTimers();
      setLit(Math.min(idx + 1, total));
      scheduleFallback(idx + 1, total);
    });

    const offFinal = webClient.on('chat.final', (evt) => {
      const payload = payloadOf(evt);
      if (!matchesActive(payload)) return;
      // 兜底：chat.route 被网关漏掉时，用 chat.final 上的 mozi_route 补回路由
      const carried = normalizeRoute(payload.mozi_route);
      if (carried && routeRef.current !== carried) {
        routeRef.current = carried;
        setProbe({
          sessionId: String(payload.session_id || ''),
          route: carried,
          why: '',
          confidence: null,
          sticky: false,
          by: '',
        });
      }
      const route = routeRef.current;
      if (!route) return;
      clearTimers();
      setLit(ROUTE_DEFS[route].steps.length);
    });

    return () => {
      offRoute();
      offStep();
      offFinal();
      clearTimers();
    };
  }, []);

  const activeRoute = probe?.route ?? null;
  const totalSteps = activeRoute ? ROUTE_DEFS[activeRoute].steps.length : 0;
  const litSteps = Math.min(lit, totalSteps);

  const renderLane = (key: MoziRoute) => {
    const def = ROUTE_DEFS[key];
    const isActive = activeRoute === key;
    const laneClass = [
      'mozi-lane',
      `mozi-lane--${key}`,
      isActive ? 'is-active' : '',
      activeRoute && !isActive ? 'is-idle' : '',
    ]
      .filter(Boolean)
      .join(' ');
    return (
      <div className={laneClass} key={key} data-route={key}>
        <div className="mozi-lane__head">
          <span className="mozi-lane__dot" aria-hidden />
          <strong className="mozi-lane__label">{def.label}</strong>
          <span className="mozi-lane__sub">{def.subtitle}</span>
          <span className="mozi-lane__link">{def.link}</span>
        </div>

        <div className="mozi-lane__steps">
          {def.steps.map((step, idx) => (
            <span
              key={step}
              className={`mozi-step${isActive && idx < litSteps ? ' is-on' : ''}${isActive && idx === litSteps - 1 ? ' is-current' : ''}`}
            >
              {step}
            </span>
          ))}
        </div>

        {key === 'companion' ? (
          <div className="mozi-dbs">
            {COMPANION_DBS.map((db) => (
              <div
                key={db.name}
                className={`mozi-db${db.derived ? ' mozi-db--derived' : ' mozi-db--source'}`}
              >
                <span className="mozi-db__badge">{db.badge}</span>
                <strong className="mozi-db__name">{db.name}</strong>
                <small className="mozi-db__desc">{db.desc}</small>
              </div>
            ))}
          </div>
        ) : null}
      </div>
    );
  };

  const confidenceText =
    probe && probe.confidence !== null ? ` · 置信 ${probe.confidence.toFixed(2)}` : '';
  const whyText = probe
    ? `为什么：${probe.why || '—'}${confidenceText} · 粘性${probe.sticky ? '开' : '关'}${probe.by === 'rule' ? ' · 规则兜底' : ''}`
    : '等下一条消息：按实际 route 点亮对应分支';

  return (
    <>
      {showOverlay && (
        <div
          className="conversation-sidebar__overlay"
          data-testid="multi-session-sidebar-overlay"
          onClick={onToggleCollapse}
        />
      )}
      <aside
        className={`conversation-sidebar mozi-rail-sidebar${floating ? ' is-floating' : ''}${collapsed ? ' is-collapsed' : ''}`}
        onMouseEnter={props.onMouseEnter}
        onMouseLeave={props.onMouseLeave}
        aria-label="墨小鱼"
        data-testid="multi-session-sidebar"
      >
        <div className="conversation-sidebar__inner mozi-rail">
          {onToggleCollapse && !hideCollapseButton && (
            <button
              type="button"
              className="conversation-sidebar__mode-collapse mozi-rail__collapse"
              onClick={onToggleCollapse}
              aria-label={t(peek ? 'common.expandAndPin' : 'common.collapse')}
              title={t(peek ? 'common.expandAndPin' : 'common.collapse')}
              data-testid="multi-session-sidebar-collapse"
            >
              <PanelCollapseIcon aria-hidden />
            </button>
          )}

          <div className="moxxiaoyu-sidebar mozi-rail__portrait" aria-label="墨小鱼" data-testid="moxxiaoyu-sidebar">
            <div className="moxxiaoyu-sidebar__frame" data-mode={avatar3dEnabled ? '3d' : liveFaceEnabled ? 'live' : 'static'}>
              {avatar3dEnabled ? (
                <Suspense fallback={<img className="moxxiaoyu-sidebar__portrait" src={COMPANION_UI_PROFILE.portraitSrc} alt={COMPANION_UI_PROFILE.assistantName} />}>
                  <Mozi3DAvatar
                    modelUrl={vrmUrl}
                    portraitSrc={COMPANION_UI_PROFILE.portraitSrc}
                    assistantName={COMPANION_UI_PROFILE.assistantName}
                  />
                </Suspense>
              ) : (
                <MoziLiveFace
                  portraitSrc={COMPANION_UI_PROFILE.portraitSrc}
                  assistantName={COMPANION_UI_PROFILE.assistantName}
                  enabled={liveFaceEnabled}
                />
              )}
            </div>
            <span className="moxxiaoyu-sidebar__name">{COMPANION_UI_PROFILE.assistantName}</span>
            <div className="mozi-avatar-mode">
              {!avatar3dEnabled && (
                <button
                  type="button"
                  className="mozi-avatar-mode__btn"
                  data-testid="mozi-avatar-live-toggle"
                  onClick={() => {
                    const next = !liveFaceEnabled;
                    setLiveFaceEnabled(next);
                    try { window.localStorage.setItem('mozi.avatarLive.enabled', next ? '1' : '0'); } catch { /* ignore */ }
                  }}
                >
                  {liveFaceEnabled ? '回静态' : '口型'}
                </button>
              )}
              <button
                type="button"
                className="mozi-avatar-mode__btn"
                data-testid="mozi-avatar-3d-toggle"
                onClick={() => {
                  const next = !avatar3dEnabled;
                  setAvatar3dEnabled(next);
                  try { window.localStorage.setItem('mozi.avatar3d.enabled', next ? '1' : '0'); } catch { /* ignore */ }
                }}
              >
                {avatar3dEnabled ? (liveFaceEnabled ? '回口型' : '回静态') : '3D 尝试'}
              </button>
              {avatar3dEnabled && (
                <label className="mozi-avatar-mode__btn mozi-avatar-mode__file">
                  选 VRM
                  <input
                    type="file"
                    accept=".vrm,.glb"
                    style={{ display: 'none' }}
                    onChange={(e) => {
                      const file = e.target.files?.[0];
                      if (file) setVrmUrl(URL.createObjectURL(file));
                      e.target.value = '';
                    }}
                  />
                </label>
              )}
            </div>
          </div>

          <section
            className={`mozi-rail__arch mozi-probe${probeCollapsed ? ' is-collapsed' : ''}`}
            aria-label="墨小鱼内核探针"
            data-testid="mozi-arch-diagram"
          >
            <div className="mozi-probe__head">
              <span className="mozi-probe__live" aria-hidden />
              <span className="mozi-probe__title">实时探针</span>
              <span className={`mozi-probe__route${activeRoute ? ` is-${activeRoute}` : ''}`}>
                {activeRoute ? `${ROUTE_DEFS[activeRoute].label} · ${activeRoute}` : '待命'}
              </span>
              <button
                type="button"
                className="mozi-probe__toggle"
                aria-label={probeCollapsed ? '展开探针' : '收起探针'}
                title={probeCollapsed ? '展开探针' : '收起探针'}
                onClick={() => {
                  setProbeCollapsed((prev) => {
                    const next = !prev;
                    try {
                      window.localStorage.setItem('mozi.probe.collapsed', next ? '1' : '0');
                    } catch {
                      // ignore
                    }
                    return next;
                  });
                }}
              >
                {probeCollapsed ? '▸' : '▾'}
              </button>
            </div>
            <div className="mozi-probe__why">{whyText}</div>
            {probeCollapsed ? null : (
              <>
                <div className="mozi-flow">
              <div className="mozi-flow__input">
                <strong>一句话</strong>
                <small>Web / 飞书 / 语音</small>
              </div>
              <div className="mozi-flow__stem" aria-hidden />
              <div className={`mozi-flow__router${activeRoute ? ' is-active' : ''}`}>
                <strong>元 LLM 分流</strong>
                <small>四态判定 · 粘性 · 规则兜底 · 用户纠正</small>
              </div>

              <div className="mozi-lanes">{ROUTE_ORDER.map(renderLane)}</div>
            </div>

            <div className={`mozi-root${activeRoute ? ' is-active' : ''}`}>
              <strong>唯一记忆根 · memory.db</strong>
              <small>SQLite · 唯一真相 · 四分支共用 · 写回二路：陪伴原话 / 任务确认教训</small>
            </div>
                <div className="mozi-probe__foot">右缘绿线 = 记忆总线（读写 / 读 / 继承）· 虚线卡 = 由 memory.db 派生的可重建索引</div>
              </>
            )}
          </section>
        </div>
      </aside>
    </>
  );
}
