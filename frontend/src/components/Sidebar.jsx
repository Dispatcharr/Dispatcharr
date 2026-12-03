import React, { useState, useMemo, useEffect } from 'react';
import { Link, matchPath, useLocation, useNavigate } from 'react-router-dom';
import { copyToClipboard } from '../utils';
import {
  ArrowLeft,
  ChevronRight,
  Copy,
  Heart,
  HelpCircle,
  LogOut,
  PanelLeftClose,
  PanelLeftOpen,
  LayoutDashboard,
  Settings,
  ChartBar,
  Clock,
  Database,
  FileText,
  Folder,
  Globe,
  List,
  Play,
  Search,
  SlidersHorizontal,
  Info,
} from 'lucide-react';
import { getVisibleSettingsGroups } from '../config/settingsNav';
import { buildPluginsNavEntries } from '../config/pluginsNav';
import { SlidingPanels, usePanelNav } from './SlidingPanels';
import AboutModal from './AboutModal';
import { getOrderedNavItems, isGroupBoundary } from '../config/navigation';
import {
  Avatar,
  Box,
  Group,
  Stack,
  Text,
  UnstyledButton,
  ActionIcon,
  AppShellNavbar,
  ScrollArea,
  Skeleton,
  Tooltip,
} from '@mantine/core';
import { Download } from 'lucide-react';
import logo from '../images/logo.png';
import useChannelsStore from '../store/channels';
import './sidebar.css';
import useSettingsStore from '../store/settings';
import useAuthStore from '../store/auth';
import { usePluginStore } from '../store/plugins';
import { USER_LEVELS } from '../constants';
import { canViewDvr } from '../utils/dvrAccess';
import { canViewVod } from '../utils/vodAccess';
import UserForm from './forms/User';
import NotificationCenter from './NotificationCenter';
import { SafeModeSidebar } from './SafeModeNotice';

// ─── Small shared components ─────────────────────────────────────────────────

const NAV_ICON_SIZE = 19;
const NAV_LABEL_SIZE = 'sm';
const PLUGIN_PAGE_ICONS = {
  dashboard: LayoutDashboard,
  chart: ChartBar,
  clock: Clock,
  database: Database,
  file: FileText,
  folder: Folder,
  globe: Globe,
  list: List,
  play: Play,
  search: Search,
  settings: Settings,
  sliders: SlidersHorizontal,
};

function groupPluginPages(pages) {
  const groups = new Map();
  for (const page of pages) {
    const category = page.category || 'Plugin Pages';
    if (!groups.has(category)) groups.set(category, []);
    groups.get(category).push(page);
  }
  return [...groups.entries()];
}

const DonateButton = ({ tooltipPosition = 'top' }) => (
  <Tooltip label="Support Dispatcharr" position={tooltipPosition}>
    <ActionIcon
      component="a"
      href="https://opencollective.com/dispatcharr/contribute"
      target="_blank"
      rel="noopener noreferrer"
      variant="transparent"
      color="pink"
    >
      <Heart size={20} />
    </ActionIcon>
  </Tooltip>
);

/** Horizontal rule between sidebar sections; key is supplied by the caller. */
const NavDivider = () => (
  <Box style={{ borderTop: '1px solid #2A2A2E', margin: '4px 4px 6px' }} />
);

/**
 * One row in the sidebar nav: Tooltip > UnstyledButton > Icon + label (+ trailing).
 * Pass `to` for a react-router Link; pass `onClick` for an action row (settings
 * toggle, section nav, back). `trailing` renders after the label when expanded
 * (a badge or a chevron).
 */
const NavRow = ({
  icon: Icon,
  label,
  isActive,
  collapsed,
  to,
  onClick,
  trailing,
  fontWeight,
  temporary = false,
}) => {
  const button = (
    <UnstyledButton
      {...(to ? { component: Link, to, onClick } : { onClick })}
      className={`navlink${isActive ? ' navlink-active' : ''}${collapsed ? ' navlink-collapsed' : ''}${temporary ? ' navlink-temporary' : ''}`}
      style={{ width: '100%' }}
    >
      {Icon && <Icon size={NAV_ICON_SIZE} />}
      {!collapsed && (
        <Text
          size={NAV_LABEL_SIZE}
          fw={fontWeight}
          style={{
            whiteSpace: 'nowrap',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            flex: 1,
            minWidth: 0,
          }}
        >
          {label}
        </Text>
      )}
      {!collapsed && trailing}
    </UnstyledButton>
  );

  // Tooltip is only ever shown while collapsed (label text is hidden then);
  // skip mounting it entirely in the expanded state to avoid the floating-ui
  // hover/focus/positioning setup it carries even when `disabled`.
  return collapsed ? (
    <Tooltip label={label} position="right" withArrow>
      {button}
    </Tooltip>
  ) : (
    button
  );
};

/** A single leaf nav item that navigates to item.path. */
const NavItem = ({ item, isActive, collapsed }) => (
  <NavRow
    icon={item.icon}
    label={item.label}
    isActive={isActive}
    collapsed={collapsed}
    to={item.path}
    trailing={
      !collapsed &&
      item.badge && (
        <Text
          size={NAV_LABEL_SIZE}
          style={{ color: '#D4D4D8', whiteSpace: 'nowrap' }}
        >
          {item.badge}
        </Text>
      )
    }
  />
);

/**
 * Nav row that opens the sidebar's settings sub-panel; it only ever
 * navigates via a section row inside the panel, not this top-level row.
 */
const PanelRow = ({ item, collapsed, isActive, onOpen }) => (
  <NavRow
    icon={item.icon}
    label={item.label}
    isActive={isActive}
    collapsed={collapsed}
    onClick={onOpen}
    trailing={
      !collapsed && (
        <ChevronRight size={14} style={{ flexShrink: 0, opacity: 0.5 }} />
      )
    }
  />
);

/** A pinned/listed plugin row: shows the plugin's logo (or a monogram fallback), not a generic icon. */
const PluginNavItem = ({ entry, isActive, collapsed, onClick, hasPages, temporary }) => (
  <NavRow
    icon={() => (
      <Avatar src={entry.logoUrl} radius="sm" size={NAV_ICON_SIZE} alt="">
        {entry.label?.[0]?.toUpperCase()}
      </Avatar>
    )}
    label={entry.label}
    isActive={isActive}
    collapsed={collapsed}
    to={entry.path}
    onClick={onClick}
    temporary={temporary}
    trailing={
      !collapsed && (entry.updateAvailable || hasPages) && (
        <Group gap="xs" wrap="nowrap">
          {entry.updateAvailable && <Box
            title="Update available"
            style={{
              width: 6,
              height: 6,
              borderRadius: '50%',
              backgroundColor: 'var(--mantine-color-yellow-5)',
              flexShrink: 0,
            }}
          />}
          {hasPages && <ChevronRight size={14} style={{ flexShrink: 0, opacity: 0.5 }} />}
        </Group>
      )
    }
  />
);

/** Flat group with a decorative heading, matches the settings sub-panel design language. */
function NavGroup({
  label,
  paths,
  location,
  collapsed,
  onSettingsClick,
  settingsPanelOpen,
}) {
  return (
    <Box style={{ width: '100%' }}>
      {!collapsed && (
        <Text
          size="xs"
          fw={700}
          tt="uppercase"
          c="dimmed"
          style={{
            padding: '2px 10px 4px',
            letterSpacing: '0.05em',
            whiteSpace: 'nowrap',
          }}
        >
          {label}
        </Text>
      )}
      <Stack gap={4}>
        {paths.map((child) => {
          if (child.panel === 'settings' && onSettingsClick) {
            return (
              <PanelRow
                key={child.path}
                item={child}
                collapsed={collapsed}
                isActive={
                  settingsPanelOpen || location.pathname.startsWith('/settings')
                }
                onOpen={onSettingsClick}
              />
            );
          }
          return (
            <NavItem
              key={child.path}
              item={child}
              isActive={location.pathname === child.path}
              collapsed={collapsed}
            />
          );
        })}
      </Stack>
    </Box>
  );
}

/** Back button shown at the top of every sub-panel. */
const BackButton = ({ label, collapsed, onClick }) => (
  <NavRow
    icon={ArrowLeft}
    label={label}
    collapsed={collapsed}
    onClick={onClick}
    fontWeight={500}
  />
);

// ─── Sidebar ─────────────────────────────────────────────────────────────────

const Sidebar = ({ collapsed, toggleDrawer, drawerWidth, miniDrawerWidth }) => {
  const location = useLocation();
  const navigate = useNavigate();

  const channelIds = useChannelsStore((s) => s.channelIds);
  const environment = useSettingsStore((s) => s.environment);
  const logPersist =
    useSettingsStore((s) => s.settings?.system_settings?.value?.log_persist) !==
    false;
  const appVersion = useSettingsStore((s) => s.version);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const authUser = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);
  const getNavOrder = useAuthStore((s) => s.getNavOrder);
  const getHiddenNav = useAuthStore((s) => s.getHiddenNav);
  const getPinnedPlugins = useAuthStore((s) => s.getPinnedPlugins);
  const plugins = usePluginStore((s) => s.plugins);

  const [userFormOpen, setUserFormOpen] = useState(false);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [ipRevealed, setIpRevealed] = useState(false);

  const isAdmin = authUser && authUser.user_level >= USER_LEVELS.ADMIN;
  const userCanViewDvr = canViewDvr(authUser);
  const userCanViewVod = canViewVod(authUser);

  const navOrder = getNavOrder();
  const hiddenNav = getHiddenNav();
  const navItems = useMemo(() => {
    const ordered = getOrderedNavItems(navOrder, isAdmin, channelIds, {
      canViewDvr: userCanViewDvr,
      canViewVod: userCanViewVod,
      logPersist,
    });
    return ordered.filter((item) => !hiddenNav.includes(item.id));
  }, [
    navOrder,
    hiddenNav,
    isAdmin,
    userCanViewDvr,
    userCanViewVod,
    channelIds,
    logPersist,
  ]);

  const isSettingsPage = location.pathname.startsWith('/settings');
  const activeSettingsId = location.hash.replace('#', '');
  const visibleSettingsGroups = getVisibleSettingsGroups(isAdmin);
  const pluginRoute = matchPath('/plugins/:key/*', location.pathname);
  const activePlugin = plugins.find((plugin) => plugin.key === pluginRoute?.params.key);
  const pagePlugin = activePlugin?.enabled && activePlugin?.frontend?.pages?.length ? activePlugin : null;
  const pagePluginKey = pagePlugin?.key;
  const pluginPageNotice = `The pages below are provided and managed by ${pagePlugin?.name}.`;

  const pinnedPluginKeys = getPinnedPlugins();
  const pluginsNav = useMemo(
    () => buildPluginsNavEntries(plugins, pinnedPluginKeys),
    [plugins, pinnedPluginKeys]
  );
  const visiblePluginEntries = [...pluginsNav.pinned];
  if (activePlugin && !activePlugin.missing && !visiblePluginEntries.some((entry) => entry.id === activePlugin.key)) {
    visiblePluginEntries.push({
      id: activePlugin.key,
      label: activePlugin.name,
      logoUrl: activePlugin.logo_url,
      path: `/plugins/${encodeURIComponent(activePlugin.key)}`,
      updateAvailable: activePlugin.install_status === 'update_available',
    });
  }

  // Panel navigation state, drives the SlidingPanels component
  const nav = usePanelNav();
  // Destructure push so the stable setPanel reference appears in the dep array,
  // not the recreated nav object.
  const { push: pushPanel } = nav;

  // Which panel (if any) the current route should force open right now.
  const forceOpenType = pagePlugin ? 'plugin' : isSettingsPage ? 'settings' : null;
  // Whether the current route still belongs to a panel's scope at all -
  // false only once the location has left every panel-owning route entirely.
  const inAnyPanelScope = !!pagePlugin || isSettingsPage;

  // Sync route → panel state without causing loops.
  useEffect(() => {
    pushPanel((curr) => {
      if (forceOpenType && (curr?.type !== forceOpenType ||
          (forceOpenType === 'plugin' && curr?.key !== pagePluginKey)))
        return { type: forceOpenType, ...(pagePluginKey ? { key: pagePluginKey } : {}) };
      if (!inAnyPanelScope && curr) return null;
      return curr;
    });
  }, [forceOpenType, inAnyPanelScope, pagePluginKey, pushPanel]);

  const copyPublicIP = async () => {
    await copyToClipboard(environment.public_ip, {
      successTitle: 'Success',
      successMessage: 'Public IP copied to clipboard',
    });
  };

  const handleBack = () => {
    nav.close(); // close panel only, content stays on whatever is currently rendered
  };

  // ── Panel content ────────────────────────────────────────────────────────

  const primaryPanel = (
    <ScrollArea h="100%" type="scroll" scrollbars="y">
      <Stack
        gap={4}
        mt="lg"
        style={{ minHeight: 0, overflowX: 'hidden', paddingRight: 2 }}
      >
        {navItems.flatMap((item, idx) => {
          const withDivider = (el) =>
            isGroupBoundary(navItems, idx)
              ? [<NavDivider key={`div-${item.id}`} />, el]
              : [el];

          if (item.paths) {
            return withDivider(
              <NavGroup
                key={item.id}
                label={item.label}
                paths={item.paths}
                location={location}
                collapsed={collapsed}
                onSettingsClick={() => nav.push({ type: 'settings' })}
                settingsPanelOpen={nav.isOpen && nav.displayed?.type === 'settings'}
              />
            );
          }

          // Plugins: a heading, static "My Plugins" (opens the slide-over)
          // and "Find Plugins" rows, then any pinned plugins rendered
          // inline as their own rows, mirroring NavGroup's look.
          if (item.dynamicPinned && item.id === 'plugins') {
            return withDivider(
              <Box key={item.id} style={{ width: '100%' }}>
                {!collapsed && (
                  <Text
                    size="xs"
                    fw={700}
                    tt="uppercase"
                    c="dimmed"
                    style={{
                      padding: '2px 10px 4px',
                      letterSpacing: '0.05em',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {item.label}
                  </Text>
                )}
                <Stack gap={4}>
                  <NavItem
                    item={{ ...item, label: 'My Plugins' }}
                    isActive={location.pathname === item.path}
                    collapsed={collapsed}
                  />
                  <NavRow
                    icon={Download}
                    label={pluginsNav.findPlugins.label}
                    isActive={location.pathname === pluginsNav.findPlugins.path}
                    collapsed={collapsed}
                    to={pluginsNav.findPlugins.path}
                  />
                  {visiblePluginEntries.map((entry) => (
                    <PluginNavItem
                      key={entry.id}
                      entry={entry}
                      isActive={location.pathname === entry.path || location.pathname.startsWith(`${entry.path}/`)}
                      collapsed={collapsed}
                      temporary={!pinnedPluginKeys.includes(entry.id)}
                      hasPages={plugins.some((plugin) => plugin.key === entry.id && plugin.enabled && plugin.frontend?.pages?.length)}
                      onClick={entry.id === pagePlugin?.key ? (event) => {
                        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                        event.preventDefault();
                        nav.push({ type: 'plugin', key: entry.id });
                      } : undefined}
                    />
                  ))}
                </Stack>
              </Box>
            );
          }

          // Settings leaf item: open sidebar sub-panel instead of navigating
          if (item.panel === 'settings') {
            return withDivider(
              <PanelRow
                key={item.path}
                item={item}
                collapsed={collapsed}
                isActive={
                  (nav.isOpen && nav.displayed?.type === 'settings') ||
                  location.pathname.startsWith('/settings')
                }
                onOpen={() => nav.push({ type: 'settings' })}
              />
            );
          }

          return withDivider(
            <NavItem
              key={item.path}
              item={item}
              isActive={location.pathname === item.path}
              collapsed={collapsed}
            />
          );
        })}
      </Stack>
    </ScrollArea>
  );

  const secondaryPanel = (
    <Box style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <ScrollArea
        style={{ flex: 1, minHeight: 0 }}
        type="scroll"
        scrollbars="y"
      >
        <Stack gap={4} mt="xs" style={{ overflowX: 'hidden', paddingRight: 2 }}>
          {/* Settings sub-panel */}
          {nav.displayed?.type === 'settings' &&
            visibleSettingsGroups.map((group, gi) => (
              <Box key={group.id}>
                {gi > 0 && <NavDivider />}
                {!collapsed && (
                  <Text
                    size="xs"
                    fw={700}
                    tt="uppercase"
                    c="dimmed"
                    style={{
                      padding: '2px 10px 2px',
                      letterSpacing: '0.05em',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {group.label}
                  </Text>
                )}
                <Stack gap={4}>
                  {group.sections.map((section) => (
                    <NavRow
                      key={section.id}
                      icon={section.icon}
                      label={section.label}
                      isActive={activeSettingsId === section.id}
                      collapsed={collapsed}
                      onClick={() =>
                        navigate(`/settings#${section.id}`, {
                          replace: isSettingsPage,
                        })
                      }
                    />
                  ))}
                </Stack>
              </Box>
            ))}
          {nav.displayed?.type === 'plugin' && pagePlugin && (
            <Box>
              {!collapsed && <Text size="xs" fw={700} tt="uppercase" c="dimmed"
                style={{ padding: '2px 10px 4px', letterSpacing: '0.05em' }}>
                Plugin Config
              </Text>}
              <Stack gap={4}>
                <NavRow icon={() => (
                  <Avatar src={pagePlugin.logo_url} radius="sm" size={NAV_ICON_SIZE} alt="" aria-hidden="true">
                    {pagePlugin.name?.[0]?.toUpperCase()}
                  </Avatar>
                )} label="Overview" collapsed={collapsed}
                  isActive={!pluginRoute.params['*']}
                  to={`/plugins/${encodeURIComponent(pagePlugin.key)}`} />
                <NavDivider />
                <Tooltip label={pluginPageNotice} position="right" disabled={!collapsed}>
                  <Box role="note" aria-label={pluginPageNotice} tabIndex={collapsed ? 0 : undefined}
                    style={{ padding: collapsed ? 4 : 8, margin: collapsed ? '2px 0 4px 2px' : '2px 4px 4px',
                      width: collapsed ? '100%' : undefined, boxSizing: 'border-box',
                      color: 'var(--mantine-color-dimmed)', border: '1px solid var(--mantine-color-dark-4)',
                      borderRadius: 6 }}>
                    <Group gap="xs" align="center" justify={collapsed ? 'center' : 'flex-start'} wrap="nowrap">
                      <Info size={16} style={{ flexShrink: 0 }} />
                      {!collapsed && <Text size="xs">{pluginPageNotice}</Text>}
                    </Group>
                  </Box>
                </Tooltip>
                {groupPluginPages(pagePlugin.frontend.pages).map(([category, pages], index) => (
                  <Box key={category}>
                    {index > 0 && <NavDivider />}
                    {!collapsed && <Text size="xs" fw={700} tt="uppercase" c="dimmed"
                      style={{ padding: '2px 10px 4px', letterSpacing: '0.05em' }}>
                      {category}
                    </Text>}
                    <Stack gap={4}>
                      {pages.map((page) => (
                        <NavRow key={page.id} icon={Object.hasOwn(PLUGIN_PAGE_ICONS, page.icon) ? PLUGIN_PAGE_ICONS[page.icon] : LayoutDashboard} label={page.label} collapsed={collapsed}
                          isActive={pluginRoute.params['*'] === page.id}
                          to={`/plugins/${encodeURIComponent(pagePlugin.key)}/${page.id}`} />
                      ))}
                    </Stack>
                  </Box>
                ))}
              </Stack>
            </Box>
          )}
        </Stack>
      </ScrollArea>

      <Stack gap={4} style={{ padding: '4px 0 8px' }}>
        <BackButton label="Back" collapsed={collapsed} onClick={handleBack} />
      </Stack>
    </Box>
  );

  // ── Render ───────────────────────────────────────────────────────────────

  return (
    <AppShellNavbar
      width={{ base: collapsed ? miniDrawerWidth : drawerWidth }}
      p="xs"
      style={{
        backgroundColor: '#1A1A1E',
        borderRight: '1px solid #2A2A2E',
        minHeight: '100vh',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      <Group
        wrap="nowrap"
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 12,
          padding: collapsed ? '16px 0' : '16px 4px 16px 12px',
          fontSize: 18,
          fontWeight: 600,
          color: '#FFFFFF',
          justifyContent: collapsed ? 'center' : 'flex-start',
          whiteSpace: 'nowrap',
        }}
      >
        {!collapsed && (
          <>
            <img width={30} src={logo} alt="Dispatcharr" />
            <Text
              style={{
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                flex: 1,
                minWidth: 0,
              }}
            >
              Dispatcharr
            </Text>
          </>
        )}
        <Tooltip
          label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          position="right"
          withArrow
        >
          <UnstyledButton
            className={`sidebar-toggle${collapsed ? ' sidebar-toggle-collapsed' : ''}`}
            onClick={toggleDrawer}
            aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            aria-expanded={!collapsed}
          >
            {collapsed ? (
              <>
                <img className="sidebar-toggle-logo" width={30} src={logo} alt="" />
                <PanelLeftOpen className="sidebar-toggle-expand" size={20} />
              </>
            ) : (
              <PanelLeftClose size={20} style={{ opacity: 0.5 }} />
            )}
          </UnstyledButton>
        </Tooltip>
      </Group>

      <SafeModeSidebar collapsed={collapsed} />

      <SlidingPanels
        isOpen={nav.isOpen}
        primary={primaryPanel}
        secondary={secondaryPanel}
      />

      {/* Profile Section */}
      <Box
        style={{
          marginTop: 'auto',
          padding: '16px',
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          borderTop: '1px solid #2A2A2E',
          justifyContent: collapsed ? 'center' : 'flex-start',
        }}
      >
        {isAuthenticated && (
          <Stack gap="sm" style={{ width: '100%' }}>
            {!collapsed &&
              environment.ip_lookup_enabled !== false &&
              environment.ip_lookup_pending && (
                <Box>
                  <Text size="xs" fw={500} mb={4}>
                    Public IP
                  </Text>
                  <Skeleton height={36} radius="sm" />
                </Box>
              )}

            {!collapsed &&
              environment.ip_lookup_enabled !== false &&
              !environment.ip_lookup_pending &&
              environment.public_ip &&
              !environment.public_ip.startsWith('Error') && (
                <Box
                  onClick={() => setIpRevealed((v) => !v)}
                  style={{ cursor: 'pointer' }}
                >
                  <Text size="xs" fw={500} mb={4}>
                    Public IP
                  </Text>
                  <Box
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      border: '1px solid var(--mantine-color-default-border)',
                      borderRadius: 'var(--mantine-radius-sm)',
                      backgroundColor: 'var(--mantine-color-dark-6)',
                      height: '36px',
                      paddingLeft: '10px',
                      gap: '8px',
                    }}
                  >
                    {environment.country_code && (
                      <img
                        src={`https://flagcdn.com/16x12/${environment.country_code.toLowerCase()}.png`}
                        alt={
                          environment.country_name || environment.country_code
                        }
                        title={[
                          environment.country_name || environment.country_code,
                          environment.city,
                        ]
                          .filter(Boolean)
                          .join(', ')}
                        style={{ flexShrink: 0 }}
                      />
                    )}
                    <Box style={{ flex: 1, overflow: 'hidden' }}>
                      <span
                        style={{
                          display: 'block',
                          whiteSpace: 'nowrap',
                          fontSize: 'var(--mantine-font-size-sm)',
                          color: 'var(--mantine-color-text)',
                        }}
                      >
                        {(() => {
                          const ip = environment.public_ip;
                          const isIPv6 = ip.includes(':');
                          const sep = isIPv6 ? ':' : '.';
                          const parts = ip.split(sep);
                          const splitAt = isIPv6 ? 4 : 2;
                          return (
                            <>
                              {parts.slice(0, splitAt).join(sep) + sep}
                              <span
                                style={{
                                  filter: ipRevealed ? 'none' : 'blur(5px)',
                                  transition: 'filter 0.15s',
                                  userSelect: ipRevealed ? 'text' : 'none',
                                }}
                              >
                                {parts.slice(splitAt).join(sep)}
                              </span>
                            </>
                          );
                        })()}
                      </span>
                    </Box>
                    <ActionIcon
                      variant="transparent"
                      color="gray.9"
                      onClick={(e) => {
                        e.stopPropagation();
                        copyPublicIP();
                      }}
                      style={{ flexShrink: 0 }}
                    >
                      <Copy />
                    </ActionIcon>
                  </Box>
                </Box>
              )}

            {!collapsed && authUser && (
              <Group
                gap="xs"
                style={{ justifyContent: 'space-between', width: '100%' }}
              >
                <Group gap="xs">
                  <UnstyledButton
                    aria-label="Open user form"
                    onClick={() => setUserFormOpen(true)}
                  >
                    <Avatar src="" radius="xl" />
                  </UnstyledButton>
                  <UnstyledButton onClick={() => setUserFormOpen(true)}>
                    {authUser.first_name || authUser.username}
                  </UnstyledButton>
                </Group>
                <ActionIcon variant="transparent" color="white" size="xs">
                  <LogOut onClick={() => logout({ explicit: true })} />
                </ActionIcon>
              </Group>
            )}
            {collapsed && (
              <Group justify="center" style={{ width: '100%' }}>
                <UnstyledButton
                  aria-label="Open user form"
                  aria-description="Open the currently logged-in user form"
                  onClick={() => setUserFormOpen(true)}
                  data-testid="user-avatar-button"
                >
                  <Avatar src="" radius="xl" role />
                </UnstyledButton>
              </Group>
            )}
          </Stack>
        )}
      </Box>

      {/* Version and Notifications */}
      {!collapsed && (
        <Group
          gap="xs"
          wrap="nowrap"
          style={{ padding: '0 16px 16px', justifyContent: 'space-between' }}
        >
          <Tooltip
            label={`v${appVersion?.version || '0.0.0'}${appVersion?.timestamp ? `-${appVersion.timestamp}` : ''}`}
            position="top"
          >
            <Text
              size="xs"
              c="dimmed"
              style={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                minWidth: 0,
                flex: 1,
                cursor: 'pointer',
              }}
              onClick={() =>
                copyToClipboard(
                  `v${appVersion?.version || '0.0.0'}${appVersion?.timestamp ? `-${appVersion.timestamp}` : ''}`,
                  {
                    successTitle: 'Copied',
                    successMessage: 'Version copied to clipboard',
                  }
                )
              }
            >
              v{appVersion?.version || '0.0.0'}
              {appVersion?.timestamp ? `-${appVersion.timestamp}` : ''}
            </Text>
          </Tooltip>
          <Group gap="xs" wrap="nowrap">
            <Tooltip label="About" position="top">
              <ActionIcon
                variant="transparent"
                color="gray"
                onClick={() => setAboutOpen(true)}
              >
                <HelpCircle size={20} />
              </ActionIcon>
            </Tooltip>
            <DonateButton />
            {isAuthenticated && <NotificationCenter />}
          </Group>
        </Group>
      )}
      {collapsed && (
        <Box
          style={{
            padding: '0 16px 16px',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            gap: 8,
          }}
        >
          {isAuthenticated && <NotificationCenter />}
          <DonateButton tooltipPosition="right" />
          <Tooltip label="About" position="right">
            <ActionIcon
              variant="transparent"
              color="gray"
              onClick={() => setAboutOpen(true)}
            >
              <HelpCircle size={20} />
            </ActionIcon>
          </Tooltip>
        </Box>
      )}

      <UserForm
        user={authUser}
        isOpen={userFormOpen}
        onClose={() => setUserFormOpen(false)}
      />
      <AboutModal isOpen={aboutOpen} onClose={() => setAboutOpen(false)} />
    </AppShellNavbar>
  );
};

export default Sidebar;
