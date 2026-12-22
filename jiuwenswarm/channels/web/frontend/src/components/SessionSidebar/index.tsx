/**
 * SessionSidebar Component
 *
 * Redesigned sidebar with logo and navigation.
 */

import { useCallback } from 'react';
import { COMPANION_UI_PROFILE } from '../../config/companionUiProfile';
import { useTranslation } from 'react-i18next';
import './SessionSidebar.css';
import PlusIcon from '../../assets/sidebar/plus.svg?react';
import logoIcon from '/logo.svg';
import SettingsIcon from '../../assets/settings/app-navigation/settings.svg?react';
import WorkIcon from '../../assets/工作.svg?react';
import PluginIcon from '../../assets/agent-management/extension.svg?react';
import type { SidebarNavKey } from '../../utils/frontendPlatform';
import type {
  ApplicationPluginContribution,
  ApplicationPluginNavKey,
} from '../../applicationPlugins/types';
import { EnterpriseContextSwitcher } from './EnterpriseContextSwitcher';

type MainNavKey = SidebarNavKey | 'connectorMarket' | ApplicationPluginNavKey;

interface SessionSidebarProps {
  activeNav: MainNavKey;
  onNavigate: (nav: MainNavKey) => void;
  onNewSession?: () => void;
  showNewSession?: boolean;
  hiddenNavItems?: MainNavKey[];
  applicationPlugins?: ApplicationPluginContribution[];
  /** 导航图标 hover 变化：进入传 key、移出传 null（multi-session 侧栏收起态的 hover 预览用） */
  onNavItemHover?: (key: MainNavKey | null) => void;
  onNavItemPointerDownCapture?: (key: MainNavKey) => void;
}

interface NavItem {
  key: MainNavKey;
  labelKey?: string;
  label?: string;
  icon: React.ReactNode;
}

const observabilityNavIcon = (
  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
    <path d="M2.5 12s3.6-6 9.5-6 9.5 6 9.5 6-3.6 6-9.5 6-9.5-6-9.5-6Z" />
    <circle cx="12" cy="12" r="2.8" />
  </svg>
);

/**
 * 陪伴形态主界面只留三样：主对话、可观测面板、设置。
 * 技能/扩展/RSI/专家团不再当一级入口，统一收进「观测」。
 */
const mainNavItems: NavItem[] = [
  { key: 'chat', labelKey: 'nav.companion', icon: <WorkIcon aria-hidden /> },
  { key: 'observability', labelKey: 'nav.observability', icon: observabilityNavIcon },
  { key: 'settings', labelKey: 'nav.settings', icon: <SettingsIcon aria-hidden /> },
];

export function SessionSidebar({
  activeNav,
  onNavigate,
  onNewSession,
  showNewSession = true,
  hiddenNavItems = [],
  applicationPlugins = [],
  onNavItemHover,
  onNavItemPointerDownCapture,
}: SessionSidebarProps) {
  const { t } = useTranslation();

  const handleNewSession = useCallback(() => {
    onNavigate('chat');
    if (onNewSession) {
      onNewSession();
    }
  }, [onNavigate, onNewSession]);

  const handleNavClick = (nav: MainNavKey) => {
    onNavigate(nav);
  };

  const getNavItemLabel = (item: NavItem) => (item.key === 'chat' ? COMPANION_UI_PROFILE.assistantName : item.labelKey ? t(item.labelKey) : item.label || item.key);
  const applicationPluginItems: NavItem[] = applicationPlugins
    .filter((plugin) => plugin.enabled !== false)
    .map((plugin) => ({
      key: plugin.nav_key as MainNavKey,
      labelKey: plugin.title_i18n_key,
      label: plugin.title,
      icon: <PluginIcon aria-hidden />,
    }));
  const visibleMainNavItems = [...mainNavItems, ...applicationPluginItems].filter(
    (item) => !hiddenNavItems.includes(item.key),
  );
  // 观测面板是技能/扩展/RSI/约定等后台能力的统一入口；进入这些子页面时观测项保持选中。
  const observabilitySubpages: readonly string[] = [
    'skills', 'connectorMarket', 'experiments', 'agents', 'cron',
    'personalContext', 'personalContextSettings', 'updatepanel',
  ];
  const isNavItemActive = (item: NavItem) =>
    activeNav === item.key || (item.key === 'observability' && observabilitySubpages.includes(activeNav));

  return (
    <aside className="sidebar sidebar--icon-rail" data-testid="session-sidebar-rail">
      <div className="icon-rail-logo" data-testid="session-sidebar-logo">
        <img src={logoIcon} alt="Logo" width="28" height="28" />
      </div>

      {showNewSession && (
        <button
          className="icon-rail-nav-item"
          onClick={handleNewSession}
          data-testid="session-sidebar-new-session-button"
        >
          <span className="icon-rail-nav-item__icon">
            <PlusIcon aria-hidden width="16" height="16" />
          </span>
          <span className="icon-rail-nav-item__label">{t('chat.newSession')}</span>
        </button>
      )}

      {visibleMainNavItems.map((item) => (
        <button
          key={item.key}
          className={`icon-rail-nav-item${isNavItemActive(item) ? ' icon-rail-nav-item--active' : ''}`}
          onClick={() => handleNavClick(item.key)}
          onPointerDownCapture={() => onNavItemPointerDownCapture?.(item.key)}
          onMouseEnter={() => onNavItemHover?.(item.key)}
          onMouseLeave={() => onNavItemHover?.(null)}
          data-testid="session-sidebar-nav-item"
          data-variant={item.key}
          data-model-setup-guide-target={item.key === 'settings' ? 'settings' : undefined}
        >
          <span className="icon-rail-nav-item__icon">{item.icon}</span>
          <span
            className={`icon-rail-nav-item__label${item.key === 'personalContext' ? ' icon-rail-nav-item__label--multiline' : ''}`}
          >
            {getNavItemLabel(item)}
          </span>
        </button>
      ))}

      <div className="icon-rail-spacer" />
      <EnterpriseContextSwitcher />
    </aside>
  );
}
