import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { BrowserRouter } from 'react-router-dom';
import Sidebar from '../Sidebar';
import useChannelsStore from '../../store/channels';
import useSettingsStore from '../../store/settings';
import useAuthStore from '../../store/auth';
import { usePluginStore } from '../../store/plugins';
import { copyToClipboard } from '../../utils';
import { USER_LEVELS } from '../../constants';

// Mock stores
vi.mock('../../store/channels');
vi.mock('../../store/settings');
vi.mock('../../store/auth');
vi.mock('../../store/plugins');
vi.mock('../../utils', () => ({
  copyToClipboard: vi.fn(),
}));

vi.mock('../NotificationCenter', () => ({
  default: () => (
    <div data-testid="notification-center">Notification Center</div>
  ),
}));

vi.mock('../AboutModal', () => ({
  default: () => null,
}));

// Mock lucide-react icons: spread actual module so settingsNav icons are available,
// override specific ones with testid-bearing stubs for assertions.
vi.mock('lucide-react', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ListOrdered: ({ onClick }) => (
      <div data-testid="list-ordered-icon" onClick={onClick} />
    ),
    Play: ({ onClick }) => <div data-testid="play-icon" onClick={onClick} />,
    Database: ({ onClick }) => (
      <div data-testid="database-icon" onClick={onClick} />
    ),
    LayoutGrid: ({ onClick }) => (
      <div data-testid="layout-grid-icon" onClick={onClick} />
    ),
    Settings: ({ onClick }) => (
      <div data-testid="settings-icon" onClick={onClick} />
    ),
    Copy: ({ onClick }) => <div data-testid="copy-icon" onClick={onClick} />,
    ChartLine: ({ onClick }) => (
      <div data-testid="chart-line-icon" onClick={onClick} />
    ),
    Video: ({ onClick }) => <div data-testid="video-icon" onClick={onClick} />,
    PlugZap: ({ onClick }) => (
      <div data-testid="plug-zap-icon" onClick={onClick} />
    ),
    LogOut: ({ onClick }) => (
      <div data-testid="logout-icon" onClick={onClick} />
    ),
    User: ({ onClick }) => <div data-testid="user-icon" onClick={onClick} />,
    FileImage: ({ onClick }) => (
      <div data-testid="file-image-icon" onClick={onClick} />
    ),
    Webhook: () => <div data-testid="webhook-icon" />,
    ChevronRight: () => <div data-testid="chevron-right-icon" />,
    MonitorCog: () => <div data-testid="monitor-cog-icon" />,
    Heart: () => <div data-testid="heart-icon" />,
    Package: () => <div data-testid="package-icon" />,
    Download: () => <div data-testid="download-icon" />,
    HelpCircle: () => <div data-testid="help-circle-icon" />,
    ArrowLeft: () => <div data-testid="arrow-left-icon" />,
  };
});

// Mock UserForm component
vi.mock('../forms/User', () => ({
  default: ({ isOpen, onClose, user }) =>
    isOpen ? (
      <div data-testid="user-form">
        User Form for {user?.username}
        <button onClick={onClose}>Close</button>
      </div>
    ) : null,
}));

vi.mock('@mantine/core', async () => {
  return {
    Avatar: ({ children, ...props }) => <div aria-hidden={props['aria-hidden']}>{children}</div>,
    Group: ({ children, onClick, ...props }) => (
      <div onClick={onClick} {...props}>
        {children}
      </div>
    ),
    Stack: ({ children }) => <div>{children}</div>,
    Box: ({ children }) => <div>{children}</div>,
    Text: ({ children }) => <div>{children}</div>,
    UnstyledButton: ({
      children,
      onClick,
      component,
      to,
      className,
      ...rest
    }) => {
      const Component = component || 'button';

      return (
        <Component onClick={onClick} to={to} className={className} {...rest}>
          {children}
        </Component>
      );
    },
    ActionIcon: ({ children, onClick, ...props }) => (
      <button onClick={onClick} {...props}>
        {children}
      </button>
    ),
    AppShellNavbar: ({ children, style, width, ...props }) => (
      <nav
        style={{
          ...style,
          width:
            typeof width?.base === 'number' ? `${width.base}px` : width?.base,
        }}
        {...props}
      >
        {children}
      </nav>
    ),
    ScrollArea: ({ children }) => <div>{children}</div>,
    Skeleton: ({ height }) => <div data-testid="skeleton" style={{ height }} />,
    Tooltip: ({ children }) => <>{children}</>,
  };
});

const mockChannels = ['channel-1', 'channel-2', 'channel-3'];

const mockEnvironment = {
  public_ip: '192.168.1.1',
  country_code: 'US',
  country_name: 'United States',
};

const mockVersion = {
  version: '1.2.3',
  timestamp: '20240115',
};

const mockAdminUser = {
  id: 1,
  username: 'admin',
  first_name: 'Admin',
  user_level: USER_LEVELS.ADMIN,
};

const mockRegularUser = {
  id: 2,
  username: 'user',
  first_name: 'John',
  user_level: USER_LEVELS.USER,
};

const renderSidebar = (props = {}) => {
  const defaultProps = {
    collapsed: false,
    toggleDrawer: vi.fn(),
    drawerWidth: 250,
    miniDrawerWidth: 80,
  };

  return render(
    <BrowserRouter>
      <Sidebar {...defaultProps} {...props} />
    </BrowserRouter>
  );
};

describe('Sidebar', () => {
  beforeEach(() => {
    vi.clearAllMocks();

    useChannelsStore.mockReturnValue(mockChannels);
    usePluginStore.mockImplementation((selector) => selector({ plugins: [] }));
    useSettingsStore.mockImplementation((selector) => {
      const state = {
        environment: mockEnvironment,
        version: mockVersion,
      };
      return selector(state);
    });
    useAuthStore.mockImplementation((selector) => {
      const state = {
        isAuthenticated: true,
        user: mockAdminUser,
        logout: vi.fn(),
        getNavOrder: () => null,
        getHiddenNav: () => [],
        getPinnedPlugins: () => [],
        togglePinnedPlugin: vi.fn(),
      };
      return selector(state);
    });
  });

  it('shows an unpinned active plugin and opens its page navigation', async () => {
    window.history.replaceState({}, '', '/plugins/example/overview');
    usePluginStore.mockImplementation((selector) => selector({ plugins: [{
      key: 'example', name: 'Example plugin', enabled: true,
      frontend: { pages: [{ id: 'overview', label: 'Overview', icon: 'chart' }] },
    }] }));
    try {
      renderSidebar();
      expect(await screen.findAllByRole('link', { name: 'Overview' })).toHaveLength(2);
      expect(screen.getByText('Plugin Config')).toBeInTheDocument();
      expect(screen.getByText('Plugin Pages')).toBeInTheDocument();
      expect(screen.getByText('The pages below are provided and managed by Example plugin.')).toBeInTheDocument();
      expect(screen.getAllByRole('link', { name: 'Overview' }).map((link) => link.getAttribute('href')))
        .toEqual(['/plugins/example', '/plugins/example/overview']);
      expect(screen.getAllByRole('link', { name: 'Overview' })[0].querySelector('[aria-hidden="true"]')).toHaveTextContent('E');
      expect(screen.getByRole('link', { name: /Example plugin/ })).toHaveAttribute('href', '/plugins/example');
      expect(screen.getByRole('link', { name: /Example plugin/ })).toHaveClass('navlink-temporary');
      expect(within(screen.getByRole('link', { name: /Example plugin/ })).getByTestId('chevron-right-icon')).toBeInTheDocument();
      fireEvent.click(screen.getByText('Back'));
      fireEvent.click(screen.getByRole('link', { name: /Example plugin/ }));
      expect(await screen.findAllByRole('link', { name: 'Overview' })).toHaveLength(2);
      expect(window.location.pathname).toBe('/plugins/example/overview');
      expect(screen.getAllByRole('link', { name: 'Overview' })[1]).toHaveClass('navlink-active');
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });

  it('does not open page navigation for a plugin without pages', () => {
    window.history.replaceState({}, '', '/plugins/example');
    usePluginStore.mockImplementation((selector) => selector({ plugins: [{
      key: 'example', name: 'Example plugin', enabled: true,
    }] }));
    try {
      renderSidebar();
      expect(screen.getByRole('link', { name: /Example plugin/ })).toBeInTheDocument();
      expect(within(screen.getByRole('link', { name: /Example plugin/ })).queryByTestId('chevron-right-icon')).not.toBeInTheDocument();
      expect(screen.queryByText('Plugin Config')).not.toBeInTheDocument();
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });

  it('groups plugin pages by category and defaults uncategorized pages', async () => {
    window.history.replaceState({}, '', '/plugins/example');
    usePluginStore.mockImplementation((selector) => selector({ plugins: [{
      key: 'example', name: 'Example plugin', enabled: true,
      frontend: { pages: [
        { id: 'summary', label: 'Summary', category: 'Reports' },
        { id: 'activity', label: 'Activity' },
        { id: 'history', label: 'History', category: 'Reports' },
        { id: 'setup', label: 'Setup', category: 'Tools' },
      ] },
    }] }));
    try {
      renderSidebar();
      const reports = await screen.findByText('Reports');
      const fallback = screen.getByText('Plugin Pages');
      const tools = screen.getByText('Tools');
      expect(reports.compareDocumentPosition(fallback) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(fallback.compareDocumentPosition(tools) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(screen.getByRole('link', { name: 'History' })).toHaveAttribute('href', '/plugins/example/history');
      expect(screen.getByText(/pages below are provided and managed by/i).compareDocumentPosition(reports) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });

  describe('Brand Section', () => {
    it('should render logo and brand name when expanded', () => {
      const { container } = renderSidebar();

      expect(screen.getByText('Dispatcharr')).toBeInTheDocument();
      const logo = container.querySelectorAll(
        'img[src="/src/images/logo.png"]'
      );
      expect(logo).toHaveLength(1);
    });

    it('should hide brand name when collapsed', () => {
      renderSidebar({ collapsed: true });
      expect(screen.queryByText('Dispatcharr')).not.toBeInTheDocument();
      const toggle = screen.getByRole('button', { name: 'Expand sidebar' });
      expect(toggle.querySelector('img')).toHaveAttribute(
        'src',
        '/src/images/logo.png'
      );
      expect(toggle.querySelector('.sidebar-toggle-expand')).toBeInTheDocument();
    });

    it('does not toggle the expanded sidebar when the brand is clicked', () => {
      const toggleDrawer = vi.fn();
      renderSidebar({ toggleDrawer });

      const brand = screen.getByText('Dispatcharr').closest('div');
      fireEvent.click(brand);

      expect(toggleDrawer).not.toHaveBeenCalled();
    });

    it('should toggle drawer once from the collapse button', () => {
      const toggleDrawer = vi.fn();
      renderSidebar({ toggleDrawer });

      fireEvent.click(screen.getByRole('button', { name: 'Collapse sidebar' }));

      expect(toggleDrawer).toHaveBeenCalledTimes(1);
      expect(
        screen.queryByRole('button', { name: 'Expand sidebar' })
      ).not.toBeInTheDocument();
    });

    it('should toggle drawer once from the expand button when collapsed', () => {
      const toggleDrawer = vi.fn();
      renderSidebar({ collapsed: true, toggleDrawer });

      fireEvent.click(screen.getByRole('button', { name: 'Expand sidebar' }));

      expect(toggleDrawer).toHaveBeenCalledTimes(1);
      expect(
        screen.queryByRole('button', { name: 'Collapse sidebar' })
      ).not.toBeInTheDocument();
    });

    it('keeps keyboard focus on the toggle in both states', async () => {
      const user = userEvent.setup();
      const StatefulSidebar = () => {
        const [collapsed, setCollapsed] = useState(false);
        return (
          <Sidebar
            collapsed={collapsed}
            toggleDrawer={() => setCollapsed((value) => !value)}
            drawerWidth={250}
            miniDrawerWidth={80}
          />
        );
      };

      render(
        <BrowserRouter>
          <StatefulSidebar />
        </BrowserRouter>
      );

      const toggle = screen.getByRole('button', { name: 'Collapse sidebar' });
      toggle.focus();
      await user.keyboard('{Enter}');
      expect(screen.getByRole('button', { name: 'Expand sidebar' })).toBe(
        toggle
      );
      expect(toggle).toHaveFocus();
      expect(toggle).toHaveAttribute('aria-expanded', 'false');

      await user.keyboard(' ');
      expect(screen.getByRole('button', { name: 'Collapse sidebar' })).toBe(
        toggle
      );
      expect(toggle).toHaveFocus();
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
    });
  });

  describe('Navigation Links - Admin User', () => {
    it('should render all admin navigation items', async () => {
      renderSidebar();

      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByText('VODs')).toBeInTheDocument();
      expect(screen.getByText('M3U & EPG Manager')).toBeInTheDocument();
      expect(screen.getByText('TV Guide')).toBeInTheDocument();
      expect(screen.getByText('DVR')).toBeInTheDocument();
      expect(screen.getByText('Stats')).toBeInTheDocument();
      expect(screen.getByText('Plugins')).toBeInTheDocument();
      expect(screen.getByText('My Plugins')).toBeInTheDocument();

      // Expand System group to access Users
      const systemButton = screen.getByText('System');
      fireEvent.click(systemButton);

      await waitFor(() => {
        expect(screen.getByText('Users')).toBeInTheDocument();
        expect(screen.getByText('Logo Manager')).toBeInTheDocument();
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });
    });

    it('should display channel count badge', () => {
      renderSidebar();
      expect(screen.getByText('(3)')).toBeInTheDocument();
    });

    it('should hide labels and badges when collapsed', () => {
      renderSidebar({ collapsed: true });

      expect(screen.queryByText('Channels')).not.toBeInTheDocument();
      expect(screen.queryByText('(3)')).not.toBeInTheDocument();
    });
  });

  describe('Settings Sub-Panel', () => {
    it('opens and renders its sections when the Settings row is clicked', async () => {
      renderSidebar();

      // Settings is nested under the System group for admin users.
      fireEvent.click(screen.getByText('System'));
      await waitFor(() => {
        expect(screen.getByText('Settings')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByText('Settings'));

      // Use a section unique to the sub-panel to avoid colliding with
      // primary-panel group headings like 'System' or 'DVR'.
      await waitFor(() => {
        expect(screen.getByText('Backup & Restore')).toBeInTheDocument();
      });
    });
  });

  describe('Navigation Links - Regular User', () => {
    beforeEach(() => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: true,
          user: mockRegularUser,
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });
    });

    it('should render limited navigation items for regular user', () => {
      renderSidebar();

      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByText('VODs')).toBeInTheDocument();
      expect(screen.getByText('TV Guide')).toBeInTheDocument();
      expect(screen.getByText('Settings')).toBeInTheDocument();
      // DVR view and VOD default on for standard users with no custom_properties.
      expect(screen.getByText('DVR')).toBeInTheDocument();

      expect(screen.queryByText('M3U & EPG Manager')).not.toBeInTheDocument();
      expect(screen.queryByText('Stats')).not.toBeInTheDocument();
      expect(screen.queryByText('Plugins')).not.toBeInTheDocument();
      expect(screen.queryByText('Users')).not.toBeInTheDocument();
      expect(screen.queryByText('Logo Manager')).not.toBeInTheDocument();
    });
  });

  describe('Navigation Links - Log persistence', () => {
    it('shows Logs while persist is on or unset', async () => {
      renderSidebar();
      fireEvent.click(screen.getByText('System'));
      await waitFor(() => {
        expect(screen.getByText('Logs')).toBeInTheDocument();
      });
    });

    it('hides Logs when log persistence is off', async () => {
      useSettingsStore.mockImplementation((selector) =>
        selector({
          environment: mockEnvironment,
          version: mockVersion,
          settings: {
            system_settings: { value: { log_persist: false } },
          },
        })
      );
      renderSidebar();
      fireEvent.click(screen.getByText('System'));
      await waitFor(() => {
        expect(screen.getByText('Logo Manager')).toBeInTheDocument();
      });
      expect(screen.queryByText('Logs')).not.toBeInTheDocument();
    });
  });

  describe('Navigation Links - Regular User without DVR view', () => {
    beforeEach(() => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: true,
          user: {
            ...mockRegularUser,
            custom_properties: { dvr_access: 'none' },
          },
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });
    });

    it('hides DVR when the user has been explicitly denied view access', () => {
      renderSidebar();

      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByText('TV Guide')).toBeInTheDocument();
      expect(screen.getByText('VODs')).toBeInTheDocument();
      expect(screen.queryByText('DVR')).not.toBeInTheDocument();
    });
  });

  describe('Navigation Links - Regular User without VOD access', () => {
    beforeEach(() => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: true,
          user: {
            ...mockRegularUser,
            custom_properties: {
              vod_movies_enabled: false,
              vod_series_enabled: false,
            },
          },
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });
    });

    it('hides VODs when both VOD flags are disabled', () => {
      renderSidebar();

      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByText('TV Guide')).toBeInTheDocument();
      expect(screen.queryByText('VODs')).not.toBeInTheDocument();
    });
  });

  describe('Profile Section - Authenticated', () => {
    it('should render public IP with country flag', () => {
      renderSidebar();

      expect(screen.getByText('Public IP')).toBeInTheDocument();

      const flag = screen.getByAltText('United States');
      expect(flag).toHaveAttribute('src', 'https://flagcdn.com/16x12/us.png');
    });

    it('should copy public IP to clipboard when copy button is clicked', async () => {
      copyToClipboard.mockResolvedValue();
      renderSidebar();

      const copyButton = screen.getByTestId('copy-icon').closest('button');
      fireEvent.click(copyButton);

      await waitFor(() => {
        expect(copyToClipboard).toHaveBeenCalledWith('192.168.1.1', {
          successTitle: 'Success',
          successMessage: 'Public IP copied to clipboard',
        });
      });
    });

    it('should render user avatar and name', () => {
      renderSidebar();

      expect(screen.getByText('Admin')).toBeInTheDocument();
    });

    it('should fallback to username if first_name is not set', () => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: true,
          user: { ...mockAdminUser, first_name: null },
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });

      renderSidebar();
      expect(screen.getByText('admin')).toBeInTheDocument();
    });

    it('should open user form when username is clicked', () => {
      renderSidebar();

      const nameButton = screen.getByText('Admin');
      fireEvent.click(nameButton);

      expect(screen.getByTestId('user-form')).toBeInTheDocument();
      expect(screen.getByText('User Form for admin')).toBeInTheDocument();
    });

    it('should open user form when avatar is clicked and sidebar is expanded', () => {
      renderSidebar();

      fireEvent.click(screen.getByRole('button', { name: 'Open user form' }));

      expect(screen.getByText('User Form for admin')).toBeInTheDocument();
    });

    it('should open user form when username avatar is clicked and sidebar is collapsed', () => {
      renderSidebar({ collapsed: true });

      fireEvent.click(screen.getByRole('button', { name: 'Open user form' }));

      expect(screen.getByTestId('user-form')).toBeInTheDocument();
      expect(screen.getByText('User Form for admin')).toBeInTheDocument();
    });

    it('should close user form when close button is clicked', () => {
      renderSidebar();

      const nameButton = screen.getByText('Admin');
      fireEvent.click(nameButton);

      expect(screen.getByTestId('user-form')).toBeInTheDocument();

      const closeButton = screen.getByText('Close');
      fireEvent.click(closeButton);

      expect(screen.queryByTestId('user-form')).not.toBeInTheDocument();
    });

    it('should logout when logout button is clicked', () => {
      const mockLogout = vi.fn();
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: true,
          user: mockAdminUser,
          logout: mockLogout,
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });

      renderSidebar();

      const logoutIcon = screen.getByTestId('logout-icon');
      fireEvent.click(logoutIcon);

      expect(mockLogout).toHaveBeenCalledTimes(1);
    });

    it('should hide profile details when collapsed', () => {
      renderSidebar({ collapsed: true });

      expect(screen.queryByDisplayValue('192.168.1.1')).not.toBeInTheDocument();
      expect(screen.queryByText('Admin')).not.toBeInTheDocument();
    });
  });

  describe('Profile Section - Not Authenticated', () => {
    beforeEach(() => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: false,
          user: null,
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });
    });

    it('should not render profile section when not authenticated', () => {
      renderSidebar();

      expect(screen.queryByDisplayValue('192.168.1.1')).not.toBeInTheDocument();
      expect(screen.queryByText('Admin')).not.toBeInTheDocument();
    });
  });

  describe('Version Display', () => {
    it('should render version when expanded', () => {
      renderSidebar();
      expect(screen.getByText('v1.2.3-20240115')).toBeInTheDocument();
    });

    it('should render version without timestamp if not available', () => {
      useSettingsStore.mockImplementation((selector) => {
        const state = {
          environment: mockEnvironment,
          version: { version: '1.2.3' },
        };
        return selector(state);
      });

      renderSidebar();
      expect(screen.getByText('v1.2.3')).toBeInTheDocument();
    });

    it('should render default version if not loaded', () => {
      useSettingsStore.mockImplementation((selector) => {
        const state = {
          environment: mockEnvironment,
          version: null,
        };
        return selector(state);
      });

      renderSidebar();
      expect(screen.getByText('v0.0.0')).toBeInTheDocument();
    });

    it('should hide version when collapsed', () => {
      renderSidebar({ collapsed: true });
      expect(screen.queryByText(/v1.2.3-20240115/)).not.toBeInTheDocument();
    });
  });

  describe('Collapsed State', () => {
    it('should apply collapsed class to navigation links', () => {
      renderSidebar({ collapsed: true });

      const links = screen.getAllByRole('link');
      links.forEach((link) => {
        expect(link).toHaveClass('navlink-collapsed');
      });
    });

    it('should adjust width based on collapsed state', () => {
      const { rerender } = renderSidebar({
        collapsed: false,
        drawerWidth: 250,
      });
      const navbar = screen.getByRole('navigation');

      expect(navbar).toHaveStyle({ width: '250px' });

      rerender(
        <BrowserRouter>
          <Sidebar
            collapsed={true}
            drawerWidth={250}
            miniDrawerWidth={80}
            toggleDrawer={vi.fn()}
          />
        </BrowserRouter>
      );

      expect(navbar).toHaveStyle({ width: '80px' });
    });
  });

  describe('Environment Edge Cases', () => {
    it('should handle missing country code gracefully', () => {
      useSettingsStore.mockImplementation((selector) => {
        const state = {
          environment: { public_ip: '192.168.1.1' },
          version: mockVersion,
        };
        return selector(state);
      });

      renderSidebar();
      expect(screen.getByText('Public IP')).toBeInTheDocument();
      expect(
        screen.queryByRole('img', { name: /flag/i })
      ).not.toBeInTheDocument();
    });

    it('should use country code as alt text if country name is missing', () => {
      useSettingsStore.mockImplementation((selector) => {
        const state = {
          environment: {
            public_ip: '192.168.1.1',
            country_code: 'US',
          },
          version: mockVersion,
        };
        return selector(state);
      });

      renderSidebar();
      const flag = screen.getByAltText('US');
      expect(flag).toBeInTheDocument();
    });
  });

  describe('NavGroup Component', () => {
    it('renders System group heading and children always visible', () => {
      renderSidebar();

      expect(screen.getByText('System')).toBeInTheDocument();
      expect(screen.getByText('Users')).toBeInTheDocument();
      expect(screen.getByText('Logo Manager')).toBeInTheDocument();
      expect(screen.getByText('Connect')).toBeInTheDocument();
    });

    it('does not render a separate Integrations heading', () => {
      renderSidebar();

      expect(screen.queryByText('Integrations')).not.toBeInTheDocument();
    });

    it('hides group headings when sidebar is collapsed', () => {
      renderSidebar({ collapsed: true });

      expect(screen.queryByText('System')).not.toBeInTheDocument();
    });
  });

  describe('NotificationCenter Integration', () => {
    it('should render NotificationCenter when authenticated and expanded', () => {
      renderSidebar();

      expect(screen.getByTestId('notification-center')).toBeInTheDocument();
    });

    it('should render NotificationCenter when authenticated and collapsed', () => {
      renderSidebar({ collapsed: true });

      expect(screen.getByTestId('notification-center')).toBeInTheDocument();
    });

    it('should not render NotificationCenter when not authenticated', () => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: false,
          user: null,
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });

      renderSidebar();

      expect(
        screen.queryByTestId('notification-center')
      ).not.toBeInTheDocument();
    });

    it('should not render NotificationCenter when not authenticated and collapsed', () => {
      useAuthStore.mockImplementation((selector) => {
        const state = {
          isAuthenticated: false,
          user: null,
          logout: vi.fn(),
          getNavOrder: () => null,
          getHiddenNav: () => [],
          getPinnedPlugins: () => [],
          togglePinnedPlugin: vi.fn(),
        };
        return selector(state);
      });

      renderSidebar({ collapsed: true });

      expect(
        screen.queryByTestId('notification-center')
      ).not.toBeInTheDocument();
    });
  });

  describe('Channel Count Badge', () => {
    it('should display 0 when no channels exist', () => {
      useChannelsStore.mockReturnValue({});

      renderSidebar();

      expect(screen.getByText('(0)')).toBeInTheDocument();
    });

    it('should handle null channelIds gracefully', () => {
      useChannelsStore.mockReturnValue(null);

      renderSidebar();

      expect(screen.getByText('(0)')).toBeInTheDocument();
    });

    it('should handle array of channel IDs', () => {
      useChannelsStore.mockReturnValue(['channel-1', 'channel-2', 'channel-3']);

      renderSidebar();

      expect(screen.getByText('(3)')).toBeInTheDocument();
    });
  });
});
