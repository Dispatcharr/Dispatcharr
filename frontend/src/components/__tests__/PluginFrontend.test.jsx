import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import PluginFrontend from '../PluginFrontend';
import { createHostUi } from '../../plugin-sdk/v1/host';
import API from '../../api';
import { refreshAfterPluginAction, usePluginStore } from '../../store/plugins';

vi.mock('../../api', () => ({ default: { getPluginFrontendSource: vi.fn(), runPluginAction: vi.fn() } }));
vi.mock('@mantine/core', () => ({
  Alert: ({ title, children }) => <div>{title}: {children}</div>,
  Center: ({ children, ...props }) => <div role={props.role}>{children}</div>,
  Loader: () => <div>Loading</div>,
  Stack: ({ children }) => <div>{children}</div>,
  Text: ({ children }) => <span>{children}</span>,
}));
vi.mock('@mantine/hooks', () => ({}));
vi.mock('@mantine/charts', () => ({}));
vi.mock('@mantine/notifications', () => ({ notifications: { show: vi.fn() } }));
vi.mock('../../store/plugins', () => ({
  refreshAfterPluginAction: vi.fn(),
  usePluginStore: { getState: vi.fn() },
}));

describe('PluginFrontend', () => {
  it('rejects unknown contracts before fetching executable source', async () => {
    render(<PluginFrontend pluginKey="example" page="overview" contract={4} />);
    expect(await screen.findByText(/Unsupported plugin frontend contract: 4/)).toBeInTheDocument();
    expect(API.getPluginFrontendSource).not.toHaveBeenCalled();
  });

  it('passes action parameters and registers asynchronous tasks', async () => {
    const startPluginTask = vi.fn();
    usePluginStore.getState.mockReturnValue({ startPluginTask });
    API.runPluginAction.mockResolvedValue({ success: true, status: 'started', task_id: 'task-1', trigger: 'manual' });
    const sdk = createHostUi({ pluginKey: 'example', pluginName: 'Example', actions: [{ id: 'run', label: 'Run' }] });
    await sdk.runAction('run', { limit: 4 });
    expect(API.runPluginAction).toHaveBeenCalledWith('example', 'run', { limit: 4 });
    expect(startPluginTask).toHaveBeenCalledWith('task-1', {
      pluginKey: 'example', plugin: 'Example', actionId: 'run', actionLabel: 'Run', trigger: 'manual',
    });
  });

  it('passes successful synchronous results to the refresh handler', async () => {
    API.runPluginAction.mockResolvedValue({ success: true, result: { _dispatcharr: { refresh: 'ui' } } });
    const sdk = createHostUi({ pluginKey: 'example', actions: [{ id: 'run' }] });
    await sdk.runAction('run');
    expect(refreshAfterPluginAction).toHaveBeenCalledWith({ _dispatcharr: { refresh: 'ui' } });
  });

  it('refuses actions not declared by the plugin', async () => {
    const sdk = createHostUi({ pluginKey: 'example', actions: [{ id: 'allowed' }] });
    await expect(sdk.runAction('other')).rejects.toThrow('Unknown plugin action');
  });

  it('allows declared hidden actions through the page bridge', async () => {
    API.runPluginAction.mockResolvedValue({ success: true, result: {} });
    const ui = createHostUi({ pluginKey: 'example', actions: [{ id: 'page_data', hidden: true }] });
    await ui.runAction('page_data', { limit: 1 });
    expect(API.runPluginAction).toHaveBeenCalledWith('example', 'page_data', { limit: 1 });
  });

  it('uses an opaque-origin sandbox without same-origin privileges', () => {
    render(<PluginFrontend pluginKey="example" page="overview" contract={1} />);
    expect(screen.getByRole('status')).toHaveTextContent('Loading Page');
    const frame = screen.getByTitle('example plugin page');
    expect(frame).toHaveAttribute('sandbox', 'allow-scripts');
    expect(frame).toHaveAttribute('scrolling', 'no');
    expect(frame.getAttribute('srcdoc')).toContain("connect-src 'none'");
  });
});
