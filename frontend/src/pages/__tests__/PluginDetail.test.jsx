import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import PluginDetail from '../PluginDetail';
import { refreshAfterPluginAction, usePluginStore } from '../../store/plugins';
import useSettingsStore from '../../store/settings';
import useAuthStore from '../../store/auth';
import { reloadPlugin, runPluginAction } from '../../utils/pages/PluginsUtils';
import { useMediaQuery } from '@mantine/hooks';
import { showNotification } from '../../utils/notificationUtils.js';

vi.mock('@mantine/hooks', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useMediaQuery: vi.fn(() => false),
    useElementSize: vi.fn(() => ({ ref: vi.fn(), width: 0 })),
  };
});

const mockNavigate = vi.fn();
vi.mock('react-router-dom', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => mockNavigate,
    useParams: () => ({ key: mockParams.key, '*': mockParams.page }),
  };
});

const mockParams = { key: 'test-plugin' };

// <PluginEnableConfirmModal/> (rendered unconditionally by PluginDetail.jsx)
// reads this off the store hook on every render, regardless of what a given
// test's selector state is otherwise testing.
const enableConfirmDefaults = {
  enableConfirm: { opened: false, plugin: null, resolve: null },
  resolveEnableConfirmation: vi.fn(),
};

vi.mock('../../store/plugins', () => ({
  usePluginStore: Object.assign(vi.fn(), { getState: vi.fn() }),
  refreshAfterPluginAction: vi.fn(),
  needsCapabilityAck: (plugin) => {
    if (!plugin) return true;
    const acked = new Set(plugin.acknowledged_capabilities || []);
    return (plugin.capabilities || []).some((c) => !acked.has(c.id));
  },
}));
vi.mock('../../store/settings');
vi.mock('../../store/auth');

vi.mock('../../utils/pages/PluginsUtils', () => ({
  deletePluginByKey: vi.fn(),
  reloadPlugin: vi.fn(),
  runPluginAction: vi.fn(),
  setPluginEnabled: vi.fn(),
  updatePluginSettings: vi.fn(),
}));

vi.mock('../../utils/notificationUtils.js', () => ({
  showNotification: vi.fn(),
}));

vi.mock('../../components/PluginHeader.jsx', () => ({
  default: ({ plugin }) => <div>{plugin.name}</div>,
}));

vi.mock('../../components/PluginDetailPanel.jsx', () => ({
  default: () => <div data-testid="plugin-detail-panel" />,
}));

vi.mock('../../components/PluginFrontend.jsx', () => ({
  default: ({ page }) => <div data-testid="plugin-frontend">{page}</div>,
}));

vi.mock('../../components/EvenlyWrappedPills.jsx', () => ({
  default: ({ items }) => <div>{items.map((item) => <span key={item.key}>{item.node}</span>)}</div>,
}));

vi.mock('../../components/PluginFieldList.jsx', () => ({
  default: ({ updateField, settings }) => (
    <div data-testid="plugin-field-list">
      <span data-testid="greeting-value">{settings?.greeting}</span>
      <span data-testid="other-value">{settings?.other}</span>
      <button onClick={() => updateField('greeting', 'changed')}>change-field</button>
      <button onClick={() => updateField('greeting', 'hello')}>revert-field</button>
    </div>
  ),
}));

vi.mock('../../components/PluginActionList.jsx', () => ({
  PluginActionList: ({ plugin, handlePluginRun }) => (
    <div data-testid="plugin-action-list">
      <button onClick={() => handlePluginRun(plugin.actions[0])}>run-action</button>
    </div>
  ),
  PluginActionStatus: () => null,
  PluginTaskList: () => <div data-testid="plugin-task-list" />,
}));

vi.mock('@mantine/core', async () => {
  return {
    ActionIcon: ({ children, onClick, ...props }) => <button onClick={onClick} {...props}>{children}</button>,
    AppShellMain: ({ children }) => <div>{children}</div>,
    Badge: ({ children }) => <span>{children}</span>,
    Box: ({ children, ...props }) => <div {...props}>{children}</div>,
    Center: ({ children }) => <div>{children}</div>,
    Button: ({ children, onClick, loading, disabled }) => (
      <button onClick={onClick} disabled={loading || disabled}>
        {children}
      </button>
    ),
    Collapse: ({ children, in: opened }) => (opened ? <div>{children}</div> : null),
    Grid: Object.assign(
      ({ children }) => <div>{children}</div>,
      { Col: ({ children, className }) => <div className={className}>{children}</div> }
    ),
    Group: ({ children }) => <div>{children}</div>,
    Loader: () => <div data-testid="loader" />,
    Modal: ({ opened, children, title }) =>
      opened ? (
        <div data-testid="modal">
          <div>{title}</div>
          {children}
        </div>
      ) : null,
    Paper: ({ children }) => <div>{children}</div>,
    SegmentedControl: ({ value, onChange, disabled, data }) => (
      <select
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
      >
        {data.map((d) => (
          <option key={d.value} value={d.value}>
            {d.label}
          </option>
        ))}
      </select>
    ),
    Stack: ({ children }) => <div>{children}</div>,
    Text: ({ children, component: Component = 'span', className, 'aria-label': ariaLabel }) => <Component className={className} aria-label={ariaLabel}>{children}</Component>,
    Tooltip: ({ children }) => <>{children}</>,
    Transition: ({ mounted, children }) => (mounted ? children({}) : null),
    UnstyledButton: ({ children, onClick }) => (
      <button onClick={onClick}>{children}</button>
    ),
  };
});

describe('PluginDetail', () => {
  const mockPlugin = {
    key: 'test-plugin',
    name: 'Test Plugin',
    description: 'A test plugin',
    version: '1.0.0',
    enabled: true,
    ever_enabled: true,
    slug: 'test-plugin',
    source_repo: 1,
    is_managed: true,
    fields: [],
    actions: [],
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mockParams.key = 'test-plugin';
    mockParams.page = '';
    usePluginStore.mockImplementation((selector) =>
      selector({
        plugins: [mockPlugin],
        loading: false,
        installPlugin: vi.fn(),
        checkForUpdates: vi.fn(),
        ...enableConfirmDefaults,
      })
    );
    usePluginStore.getState = vi.fn(() => ({
      plugins: [mockPlugin],
      loading: false,
        fetchPlugins: vi.fn(),
        fetchAvailablePlugins: vi.fn(),
        checkForUpdates: vi.fn(),
      availablePlugins: [],
      updatePlugin: vi.fn(),
      removePlugin: vi.fn(),
      invalidatePlugins: vi.fn(),
      installPlugin: vi.fn(),
      hydratePluginTasks: vi.fn(),
      requestEnableConfirmation: vi.fn().mockResolvedValue(true),
    }));
    useSettingsStore.mockImplementation((selector) =>
      selector({ version: { version: '1.0.0' } })
    );
    useAuthStore.mockImplementation((selector) =>
      selector({
        user: { custom_properties: { pinnedPlugins: [] } },
        togglePinnedPlugin: vi.fn(),
      })
    );
  });

  it('renders plugin name and description', () => {
    render(<PluginDetail />);
    expect(screen.getByText('Test Plugin')).toBeInTheDocument();
    expect(screen.getByText('A test plugin')).toBeInTheDocument();
  });

  it.each([0])('does not render plugin pages for manifest v%i', (version) => {
    mockParams.page = 'overview';
    const plugin = { ...mockPlugin, manifest_version: version, frontend: null };
    usePluginStore.mockImplementation((selector) => selector({ plugins: [plugin], loading: false, ...enableConfirmDefaults }));
    render(<PluginDetail />);
    expect(screen.queryByTestId('plugin-frontend')).not.toBeInTheDocument();
    expect(screen.queryByText('Overview')).not.toBeInTheDocument();
  });

  it('renders a declared plugin page on a deep link', async () => {
    mockParams.page = 'overview';
    const plugin = { ...mockPlugin, manifest_version: 2, frontend: { pages: [{ id: 'overview', label: 'Overview' }] } };
    usePluginStore.mockImplementation((selector) => selector({ plugins: [plugin], loading: false, ...enableConfirmDefaults }));
    const { container } = render(<PluginDetail />);
    expect(await screen.findByTestId('plugin-frontend')).toHaveTextContent('overview');
    expect(container.querySelector('.plugin-detail-custom-content')).toBeInTheDocument();
    expect(screen.queryByText('Plugin Control')).not.toBeInTheDocument();
  });

  it('reserves the plugin scrollbar gutter until the page unmounts', () => {
    const { unmount } = render(<PluginDetail />);
    expect(document.documentElement).toHaveClass('plugin-page-scrollbar-gutter');
    unmount();
    expect(document.documentElement).not.toHaveClass('plugin-page-scrollbar-gutter');
  });

  it('labels the plugin task history section Tasks', () => {
    usePluginStore.mockImplementation((selector) => selector({
      plugins: [mockPlugin], loading: false, ...enableConfirmDefaults,
      pluginTasks: { run: { pluginKey: 'test-plugin', status: 'ok' } },
    }));
    render(<PluginDetail />);
    expect(screen.getByText('Tasks')).toBeInTheDocument();
    expect(screen.queryByText('Background Tasks')).not.toBeInTheDocument();
  });

  it('toggles pinning from the Plugin Control pane', () => {
    const mockToggle = vi.fn();
    useAuthStore.mockImplementation((selector) =>
      selector({
        user: { custom_properties: { pinnedPlugins: [] } },
        togglePinnedPlugin: mockToggle,
      })
    );
    render(<PluginDetail />);

    fireEvent.click(screen.getByLabelText('Pin to sidebar'));
    expect(mockToggle).toHaveBeenCalledWith('test-plugin');
  });

  it('keeps an accessible control heading with full and compact labels', () => {
    render(<PluginDetail />);
    const heading = screen.getByRole('heading', { name: 'Plugin Control' });
    expect(heading.querySelector('.plugin-control-title-full')).toHaveTextContent('Plugin Control');
    expect(heading.querySelector('.plugin-control-title-short')).toHaveTextContent('Control');
  });

  it('shows a not-found state and a back link when the plugin does not exist', () => {
    mockParams.key = 'missing-plugin';
    usePluginStore.mockImplementation((selector) =>
      selector({ plugins: [], loading: false, ...enableConfirmDefaults })
    );
    render(<PluginDetail />);
    expect(screen.getByText('Plugin not found.')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Back to Plugins'));
    expect(mockNavigate).toHaveBeenCalledWith('/plugins');
  });

  it('renders the shared PluginDetailPanel for managed plugins with a check-for-updates action', () => {
    render(<PluginDetail />);
    const panel = screen.getByTestId('plugin-detail-panel');
    expect(panel).toBeInTheDocument();
    expect(screen.getByText('Check for Updates')).toBeInTheDocument();
  });

  it('checks for updates when the button is clicked', async () => {
    const checkForUpdates = vi.fn().mockResolvedValue(undefined);
    usePluginStore.mockImplementation((selector) =>
      selector({
        plugins: [mockPlugin],
        loading: false,
        installPlugin: vi.fn(),
        checkForUpdates,
        ...enableConfirmDefaults,
      })
    );
    render(<PluginDetail />);

    fireEvent.click(screen.getByText('Check for Updates'));

    await waitFor(() => {
      expect(checkForUpdates).toHaveBeenCalled();
    });
  });

  it('shows the standalone Uninstall button for managed plugins when no version is selected yet', () => {
    // availablePlugins is empty in the default setup, so PluginDetail can't
    // resolve a selectedVersion, so it should default to showing the
    // standalone button rather than silently hiding the only uninstall path.
    render(<PluginDetail />);
    expect(screen.getByText('Uninstall Plugin')).toBeInTheDocument();
  });

  it('hides the standalone Uninstall button once the selected version matches the installed one', async () => {
    usePluginStore.getState = vi.fn(() => ({
      plugins: [mockPlugin],
      loading: false,
      fetchPlugins: vi.fn(),
      fetchAvailablePlugins: vi.fn(),
      availablePlugins: [
        {
          slug: 'test-plugin',
          repo_id: 1,
          latest_version: '1.0.0', // matches mockPlugin.version
        },
      ],
      updatePlugin: vi.fn(),
      removePlugin: vi.fn(),
      invalidatePlugins: vi.fn(),
      installPlugin: vi.fn(),
      hydratePluginTasks: vi.fn(),
    }));
    render(<PluginDetail />);

    await waitFor(() => {
      expect(screen.queryByText('Uninstall')).not.toBeInTheDocument();
    });
  });

  it('renders a standalone Uninstall button for unmanaged plugins', () => {
    usePluginStore.mockImplementation((selector) =>
      selector({
        plugins: [{ ...mockPlugin, slug: '', source_repo: null, is_managed: false }],
        loading: false,
        ...enableConfirmDefaults,
      })
    );
    render(<PluginDetail />);
    expect(screen.getByText('Uninstall Plugin')).toBeInTheDocument();
  });

  it('reloads plugin code when Reload Plugin is confirmed', async () => {
    reloadPlugin.mockResolvedValue({ success: true });
    render(<PluginDetail />);

    fireEvent.click(screen.getByText('Reload Plugin'));
    fireEvent.click(screen.getByText('Reload'));

    await waitFor(() => {
      expect(reloadPlugin).toHaveBeenCalledWith('test-plugin');
    });
  });

  describe('persistent save bar', () => {
    const pluginWithFields = {
      ...mockPlugin,
      fields: [{ id: 'greeting', label: 'Greeting', type: 'text' }],
      settings: { greeting: 'hello' },
    };

    beforeEach(() => {
      usePluginStore.mockImplementation((selector) =>
        selector({
          plugins: [pluginWithFields],
          loading: false,
          installPlugin: vi.fn(),
          ...enableConfirmDefaults,
        })
      );
    });

    it('is hidden when settings are unchanged', () => {
      render(<PluginDetail />);
      expect(screen.queryByText('Unsaved settings changes')).not.toBeInTheDocument();
    });

    it('appears when a field is changed', () => {
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('change-field'));
      expect(screen.getByText('Unsaved settings changes')).toBeInTheDocument();
    });

    it('preserves dirty edits when refreshed settings arrive', () => {
      const { rerender } = render(<PluginDetail />);
      fireEvent.click(screen.getByText('change-field'));
      usePluginStore.mockImplementation((selector) => selector({
        plugins: [{ ...pluginWithFields, settings: { greeting: 'server' } }],
        loading: false,
        ...enableConfirmDefaults,
      }));
      rerender(<PluginDetail />);
      expect(screen.getByTestId('greeting-value')).toHaveTextContent('changed');
      expect(screen.getByText('Unsaved settings changes')).toBeInTheDocument();
    });

    it('merges refreshed settings with locally edited fields', () => {
      const initial = { ...pluginWithFields, settings: { greeting: 'hello', other: 'old' } };
      usePluginStore.mockImplementation((selector) => selector({
        plugins: [initial], loading: false, ...enableConfirmDefaults,
      }));
      const { rerender } = render(<PluginDetail />);
      fireEvent.click(screen.getByText('change-field'));
      usePluginStore.mockImplementation((selector) => selector({
        plugins: [{ ...initial, settings: { greeting: 'server', other: 'new' } }],
        loading: false, ...enableConfirmDefaults,
      }));
      rerender(<PluginDetail />);
      expect(screen.getByTestId('greeting-value')).toHaveTextContent('changed');
      expect(screen.getByTestId('other-value')).toHaveTextContent('new');
      expect(screen.getByText('Unsaved settings changes')).toBeInTheDocument();
    });

    it('disappears again when the field is manually reverted to its saved value', () => {
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('change-field'));
      expect(screen.getByText('Unsaved settings changes')).toBeInTheDocument();

      fireEvent.click(screen.getByText('revert-field'));
      expect(screen.queryByText('Unsaved settings changes')).not.toBeInTheDocument();
    });

    it('discards local changes and hides the bar when Discard is clicked', () => {
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('change-field'));
      expect(screen.getByText('Unsaved settings changes')).toBeInTheDocument();

      fireEvent.click(screen.getByText('Discard'));
      expect(screen.queryByText('Unsaved settings changes')).not.toBeInTheDocument();
    });
  });

  describe('Actions collapse (single-column mode)', () => {
    const pluginWithActions = {
      ...mockPlugin,
      actions: [{ id: 'a1', label: 'Do Thing' }],
    };

    it('passes the started task trigger to the live task store', async () => {
      const startPluginTask = vi.fn();
      const state = usePluginStore.getState();
      usePluginStore.getState.mockReturnValue({ ...state, startPluginTask });
      runPluginAction.mockResolvedValue({ success: true, status: 'started', task_id: 'task-1', trigger: 'action' });
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('run-action'));
      await waitFor(() => expect(startPluginTask).toHaveBeenCalledWith('task-1', {
        pluginKey: 'test-plugin', plugin: 'Test Plugin', actionId: 'a1', actionLabel: 'Do Thing', trigger: 'action',
      }));
    });

    it('refreshes after a synchronous action result', async () => {
      const result = { _dispatcharr: { refresh: 'ui' } };
      runPluginAction.mockResolvedValue({ success: true, result });
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('run-action'));
      await waitFor(() => expect(refreshAfterPluginAction).toHaveBeenCalledWith(result));
    });

    it('reports an awaited error once', async () => {
      runPluginAction.mockResolvedValue({ success: false, error: 'failed', result: { status: 'error', items: [1] } });
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('run-action'));
      await waitFor(() => expect(showNotification).toHaveBeenCalledWith(expect.objectContaining({ message: 'failed', color: 'red' })));
      expect(showNotification).toHaveBeenCalledTimes(1);
    });

    it('reports a partial result as a warning', async () => {
      runPluginAction.mockResolvedValue({ success: true, result: { status: 'partial', message: 'Some failed' } });
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);
      fireEvent.click(screen.getByText('run-action'));
      await waitFor(() => expect(showNotification).toHaveBeenCalledWith(expect.objectContaining({ message: 'Some failed', color: 'orange' })));
    });

    it('always shows actions expanded in wide (multi-column) mode', () => {
      vi.mocked(useMediaQuery).mockReturnValue(false);
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);
      expect(screen.getByTestId('plugin-action-list')).toBeInTheDocument();
    });

    it('starts expanded but collapses on click in single-column mode', () => {
      vi.mocked(useMediaQuery).mockReturnValue(true);
      usePluginStore.mockImplementation((selector) =>
        selector({ plugins: [pluginWithActions], loading: false, ...enableConfirmDefaults })
      );
      render(<PluginDetail />);

      expect(screen.getByTestId('plugin-action-list')).toBeInTheDocument();

      fireEvent.click(screen.getByText('Actions'));
      expect(screen.queryByTestId('plugin-action-list')).not.toBeInTheDocument();

      fireEvent.click(screen.getByText('Actions'));
      expect(screen.getByTestId('plugin-action-list')).toBeInTheDocument();
    });
  });
});
