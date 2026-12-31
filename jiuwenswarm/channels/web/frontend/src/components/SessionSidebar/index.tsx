/**
 * SessionSidebar Component
 *
 * Redesigned sidebar with logo and navigation.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { COMPANION_UI_PROFILE } from '../../config/companionUiProfile';
import { useTranslation } from 'react-i18next';
import { Ellipsis } from 'lucide-react';
import './SessionSidebar.css';
import PlusIcon from '../../assets/sidebar/plus.svg?react';
import SettingsIcon from '../../assets/settings/app-navigation/settings.svg?react';
import WorkIcon from '../../assets/工作.svg?react';
import PluginIcon from '../../assets/agent-management/extension.svg?react';
import type { SidebarNavKey } from '../../utils/frontendPlatform';
import type {
  ApplicationPluginContribution,
  ApplicationPluginNavKey,
} from '../../applicationPlugins/types';
import { EnterpriseContextSwitcher } from './EnterpriseContextSwitcher';
import { JiuwenMateModeSwitch } from '../../features/jiuwenmate/components/JiuwenMateModeSwitch';
import {
  AnchoredMenu,
  WebUIHost,
  WebUINavigationHost,
  useAppearancePart,
  type WebUIStyleOverrides,
} from '../../features/webui';
import { SidebarBrandLogo } from './SidebarBrandLogo';

const pluginNavigationStyles: WebUIStyleOverrides = {
  Button: {
    unstyled: true,
    className: 'icon-rail-nav-item disabled:cursor-not-allowed disabled:opacity-50',
    activeClassName: 'icon-rail-nav-item--active',
    icon: <PluginIcon aria-hidden />,
    iconClassName: 'icon-rail-nav-item__icon',
    labelClassName: 'icon-rail-nav-item__label',
  },
  Box: { unstyled: true, className: 'flex min-w-0 w-full flex-col items-center' },
};

type MainNavKey = SidebarNavKey | 'connectorMarket' | 'webui' | ApplicationPluginNavKey;

interface SessionSidebarProps {
  webUIReady?: boolean;
  activeNav: MainNavKey;
  onNavigate: (nav: MainNavKey) => void;
  onNewSession?: () => void;
  showNewSession?: boolean;
  hiddenNavItems?: MainNavKey[];
  applicationPlugins?: ApplicationPluginContribution[];
  /** 导航图标 hover 变化：进入传 key、移出传 null（multi-session 侧栏收起态的 hover 预览用） */
  onNavItemHover?: (key: MainNavKey | null) => void;
  onNavItemPointerDownCapture?: (key: MainNavKey) => void;
  onToggleJiuwenMate?: () => void;
}

interface NavItem {
  key: MainNavKey;
  labelKey?: string;
  label?: string;
  icon: React.ReactNode;
  position?: number;
}

const MAX_VISIBLE_NAV_ITEMS = 8;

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
  webUIReady = true,
  activeNav,
  onNavigate,
  onNewSession,
  showNewSession = true,
  hiddenNavItems = [],
  applicationPlugins = [],
  onNavItemHover,
  onNavItemPointerDownCapture,
  onToggleJiuwenMate,
}: SessionSidebarProps) {
  const { t } = useTranslation();
  const sidebarStyle = useAppearancePart('colors')?.surfaces?.sidebar;
  const footerMountOptions = useMemo(() => ({ notifyReady: webUIReady }), [webUIReady]);
  const [overflowOpen, setOverflowOpen] = useState(false);
  const overflowTriggerRef = useRef<HTMLButtonElement>(null);
  // Plugin entries (application.menu) that do not fit are rendered into this element of the menu.
  const [webUIOverflowContainer, setWebUIOverflowContainer] = useState<HTMLElement | null>(null);
  const [webUIOverflowCount, setWebUIOverflowCount] = useState(0);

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
    .map((plugin, index) => ({
      key: plugin.nav_key as MainNavKey,
      labelKey: plugin.title_i18n_key,
      label: plugin.title,
      icon: <PluginIcon aria-hidden />,
      position: plugin.position ?? mainNavItems.length + index,
    }));
  const allNavItems: NavItem[] = [
    ...mainNavItems.map((item, index) => ({ ...item, position: index })),
    ...applicationPluginItems,
  ];
  const availableNavItems = allNavItems
    .filter((item) => !hiddenNavItems.includes(item.key))
    .sort((left, right) => (left.position ?? 0) - (right.position ?? 0));
  const visibleMainNavItems = availableNavItems.slice(0, MAX_VISIBLE_NAV_ITEMS);
  const overflowNavItems = availableNavItems.slice(MAX_VISIBLE_NAV_ITEMS);
  // Built-in and plugin entries share one budget and one "more" menu.
  const webUIVisibleBudget = Math.max(0, MAX_VISIBLE_NAV_ITEMS - visibleMainNavItems.length);
  const overflowTotal = overflowNavItems.length + webUIOverflowCount;
  // 观测面板是技能/扩展/RSI/约定等后台能力的统一入口；进入这些子页面时观测项保持选中。
  const observabilitySubpages: readonly string[] = [
    'skills', 'connectorMarket', 'experiments', 'agents', 'cron',
    'personalContext', 'personalContextSettings', 'updatepanel',
  ];
  const isNavItemActive = (item: NavItem) =>
    activeNav === item.key || (item.key === 'observability' && observabilitySubpages.includes(activeNav));

  const closeOverflow = useCallback(() => setOverflowOpen(false), []);

  const webUIOverflow = useMemo(
    () => ({
      container: webUIOverflowContainer,
      onCountChange: setWebUIOverflowCount,
      onActivate: closeOverflow,
    }),
    [webUIOverflowContainer, closeOverflow],
  );

  useEffect(() => {
    if (overflowTotal === 0) setOverflowOpen(false);
  }, [overflowTotal]);

  const renderNavItem = (item: NavItem, inOverflow = false) => {
    const label = getNavItemLabel(item);
    return (
      <button
        key={item.key}
        type="button"
        role={inOverflow ? 'menuitem' : undefined}
        className={`icon-rail-nav-item${isNavItemActive(item) ? ' icon-rail-nav-item--active' : ''}`}
        onClick={() => {
          handleNavClick(item.key);
          if (inOverflow) setOverflowOpen(false);
        }}
        onPointerDownCapture={() => onNavItemPointerDownCapture?.(item.key)}
        onMouseEnter={() => onNavItemHover?.(item.key)}
        onMouseLeave={() => onNavItemHover?.(null)}
        aria-label={label}
        title={label}
        data-testid="session-sidebar-nav-item"
        data-variant={item.key}
        data-model-setup-guide-target={item.key === 'settings' ? 'settings' : undefined}
      >
        <span className="icon-rail-nav-item__icon">{item.icon}</span>
        <span className={`icon-rail-nav-item__label${item.key === 'personalContext' ? ' icon-rail-nav-item__label--multiline' : ''}`}>
          {label}
        </span>
      </button>
    );
  };

  return (
    <aside style={sidebarStyle} className="sidebar sidebar--icon-rail" data-testid="session-sidebar-rail">
      <div className="icon-rail-logo" data-testid="session-sidebar-logo">
        <SidebarBrandLogo />
      </div>
      <div className="icon-rail-scroll">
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

        {visibleMainNavItems.map((item) => renderNavItem(item))}

        <WebUINavigationHost
          slotId="application.menu"
          className="min-w-0 w-full items-center"
          style={{ gap: 0 }}
          instanceClassName="flex min-w-0 w-full flex-col items-center"
          styles={pluginNavigationStyles}
          maxVisible={webUIVisibleBudget}
          overflow={webUIOverflow}
        />

        {overflowTotal > 0 && (
          <div className="icon-rail-overflow">
            <button
              ref={overflowTriggerRef}
              type="button"
              className={`icon-rail-nav-item icon-rail-overflow-trigger${overflowNavItems.some(isNavItemActive) ? ' icon-rail-nav-item--active' : ''}`}
              onClick={() => setOverflowOpen((open) => !open)}
              aria-label={t('nav.more')}
              title={t('nav.more')}
              aria-expanded={overflowOpen}
              aria-haspopup="menu"
              data-testid="session-sidebar-overflow-button"
            >
              <span className="icon-rail-nav-item__icon"><Ellipsis size={16} aria-hidden="true" /></span>
              <span className="icon-rail-nav-item__label">{t('nav.more')}</span>
            </button>
            {overflowOpen && (
              <AnchoredMenu
                anchorRef={overflowTriggerRef}
                onClose={closeOverflow}
                className="icon-rail-overflow-menu"
                style={sidebarStyle}
                testId="session-sidebar-overflow-menu"
              >
                {overflowNavItems.map((item) => renderNavItem(item, true))}
                <div
                  ref={setWebUIOverflowContainer}
                  className="icon-rail-overflow-webui"
                  data-testid="session-sidebar-overflow-webui"
                />
              </AnchoredMenu>
            )}
          </div>
        )}
        <div className="icon-rail-spacer" />

      </div>
      {onToggleJiuwenMate ? (
        <JiuwenMateModeSwitch
          active={false}
          label={t('jiuwenmate.mode.enter')}
          onToggle={onToggleJiuwenMate}
        />
      ) : null}
      <EnterpriseContextSwitcher />
      <WebUIHost slotId="application.sidebar.footer" sessionId=""
        mountOptions={footerMountOptions}
        className="icon-rail-user-slot" instanceClassName="flex justify-center"
      />
    </aside>
  );
}
