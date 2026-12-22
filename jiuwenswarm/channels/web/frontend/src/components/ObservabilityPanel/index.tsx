import { useEffect, useMemo, useState } from 'react';
import { webRequest } from '../../services/webClient';
import { useCronStore } from '../../stores/cronStore';
import { rsiTaskList } from '../../features/rsi/rsiApi';
import './ObservabilityPanel.css';

type AdvancedKey = 'agents' | 'skills' | 'connectorMarket' | 'experiments' | 'cron' | 'personalContext';

interface ObservabilityPanelProps {
  onOpen: (key: AdvancedKey) => void;
}

interface SkillSummary {
  name?: string;
  description?: string;
  source?: string;
}

interface PluginsPayload {
  skills?: SkillSummary[];
  plugins?: SkillSummary[];
}

interface RsiTaskSummary {
  id?: string;
  name?: string;
  status?: string;
  scenario?: string;
}

/**
 * 可观测面板：技能 / 扩展 / RSI / 约定都在后台自己发生，
 * 用户不需要在这里挑选或配置，只在这里看见她用过什么、长出了什么。
 */
export function ObservabilityPanel({ onOpen }: ObservabilityPanelProps): JSX.Element {
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [plugins, setPlugins] = useState<SkillSummary[]>([]);
  const [skillsState, setSkillsState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [rsiTasks, setRsiTasks] = useState<RsiTaskSummary[]>([]);
  const [rsiState, setRsiState] = useState<'loading' | 'ready' | 'error'>('loading');
  const jobs = useCronStore((state) => state.jobs);
  const jobsLoading = useCronStore((state) => state.isLoading);

  useEffect(() => {
    let alive = true;
    void webRequest<PluginsPayload>(
      'skills.list',
      { with_installed: true },
      { timeoutMs: 20_000 },
    ).then((data) => {
      if (!alive) return;
      setSkills(Array.isArray(data?.skills) ? data.skills : []);
      setPlugins(Array.isArray(data?.plugins) ? data.plugins : []);
      setSkillsState('ready');
    }).catch(() => {
      if (!alive) return;
      setSkillsState('error');
    });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    let alive = true;
    void rsiTaskList().then((tasks) => {
      if (!alive) return;
      setRsiTasks(Array.isArray(tasks) ? tasks as unknown as RsiTaskSummary[] : []);
      setRsiState('ready');
    }).catch(() => {
      if (!alive) return;
      setRsiState('error');
    });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    void useCronStore.getState().loadJobs().catch(() => undefined);
  }, []);

  const activeJobs = useMemo(() => jobs.filter((job) => job.enabled && !job.expired), [jobs]);
  const skillNames = useMemo(
    () => skills.map((skill) => skill.name).filter((name): name is string => Boolean(name)).slice(0, 8),
    [skills],
  );
  const pluginNames = useMemo(
    () => plugins.map((plugin) => plugin.name).filter((name): name is string => Boolean(name)).slice(0, 6),
    [plugins],
  );
  const recentJobs = useMemo(() => activeJobs.slice(0, 4), [activeJobs]);
  const recentRsi = useMemo(() => rsiTasks.slice(0, 3), [rsiTasks]);

  return (
    <div className="observability-panel" data-testid="observability-panel">
      <header className="observability-panel__header">
        <h1>观测</h1>
        <p>她的手自己长、自己用。这里不让你替她挑，只让你看见她用过什么、答应过什么。</p>
      </header>

      <section className="observability-card observability-card--wide">
        <div className="observability-card__head">
          <div>
            <h2>她记着的事</h2>
            <p>约定、提醒、到点会被唤醒的事。它们不是任务管理，是她记在心上的时间。</p>
          </div>
          <span className="observability-count">{activeJobs.length}</span>
        </div>
        {jobsLoading && activeJobs.length === 0 ? (
          <p className="observability-empty">正在看她记着的事…</p>
        ) : recentJobs.length === 0 ? (
          <p className="observability-empty">现在没有挂着的约定。你说“明早提醒我”这类话时，她会自己记下。</p>
        ) : (
          <ul className="observability-list">
            {recentJobs.map((job) => (
              <li key={job.id}>
                <span className="observability-list__main">{job.name || job.cron_expr}</span>
                <span className="observability-list__meta">{job.cron_expr}</span>
              </li>
            ))}
          </ul>
        )}
        <button type="button" className="observability-link" onClick={() => onOpen('cron')}>
          查看全部约定与唤醒记录 →
        </button>
      </section>

      <div className="observability-grid">
        <section className="observability-card">
          <div className="observability-card__head">
            <div>
              <h2>她用过的手</h2>
              <p>技能由她自己判断是否唤起；这里只留她会的和最近见过的。</p>
            </div>
            <span className="observability-count">{skillsState === 'ready' ? skills.length : '—'}</span>
          </div>
          {skillsState === 'loading' ? (
            <p className="observability-empty">正在看她的手…</p>
          ) : skillsState === 'error' ? (
            <p className="observability-empty">暂时读不到技能记录。</p>
          ) : skillNames.length === 0 ? (
            <p className="observability-empty">还没有学会的技能；经历会慢慢沉淀成手艺。</p>
          ) : (
            <div className="observability-chips">
              {skillNames.map((name) => <span key={name} className="observability-chip">{name}</span>)}
            </div>
          )}
        </section>

        <section className="observability-card">
          <div className="observability-card__head">
            <div>
              <h2>扩展</h2>
              <p>连接器与插件在后台提供能力，不需要你先理解再选。</p>
            </div>
            <span className="observability-count">{skillsState === 'ready' ? plugins.length : '—'}</span>
          </div>
          {skillsState === 'loading' ? (
            <p className="observability-empty">正在看扩展…</p>
          ) : pluginNames.length === 0 ? (
            <p className="observability-empty">当前没有安装的扩展。</p>
          ) : (
            <div className="observability-chips">
              {pluginNames.map((name) => <span key={name} className="observability-chip">{name}</span>)}
            </div>
          )}
        </section>

        <section className="observability-card">
          <div className="observability-card__head">
            <div>
              <h2>RSI · 自我演进</h2>
              <p>她自己的经验如何长成能力；这里只读观测，不用你发起或审批训练。</p>
            </div>
            <span className="observability-count">{rsiState === 'ready' ? rsiTasks.length : '—'}</span>
          </div>
          {rsiState === 'loading' ? (
            <p className="observability-empty">正在看她的演进记录…</p>
          ) : rsiState === 'error' || recentRsi.length === 0 ? (
            <p className="observability-empty">没有正在进行的 RSI 任务，或该能力未开启。</p>
          ) : (
            <ul className="observability-list">
              {recentRsi.map((task, index) => (
                <li key={task.id || index}>
                  <span className="observability-list__main">{task.name || task.id || '未命名任务'}</span>
                  <span className="observability-list__meta">{task.status || task.scenario || ''}</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      <section className="observability-advanced">
        <div>
          <h2>高级 / 工作区</h2>
          <p>这些是开发与办具体活时才需要的入口；日常对话里它们不该挡在你和她之间。</p>
        </div>
        <div className="observability-advanced__actions">
          <button type="button" onClick={() => onOpen('agents')}>专家与团队</button>
          <button type="button" onClick={() => onOpen('skills')}>技能管理</button>
          <button type="button" onClick={() => onOpen('connectorMarket')}>扩展管理</button>
          <button type="button" onClick={() => onOpen('experiments')}>RSI 实验台</button>
          <button type="button" onClick={() => onOpen('personalContext')}>知识</button>
        </div>
      </section>
    </div>
  );
}
