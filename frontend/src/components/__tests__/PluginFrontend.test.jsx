import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PluginFrontend from '../PluginFrontend';
import { createHostUi } from '../../plugin-sdk/v1/host';
import API from '../../api';
import { refreshAfterPluginAction, usePluginStore } from '../../store/plugins';

vi.mock('../../api', () => ({ default: { getPluginFrontendSource: vi.fn(), runPluginAction: vi.fn(), requestPluginPage: vi.fn(), getPluginTaskHistory: vi.fn(), loadPluginImage: vi.fn() } }));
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

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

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

  it('routes page commands without declaring actions', async () => {
    API.requestPluginPage.mockResolvedValue({ success: true, result: { value: 1 } });
    const ui = createHostUi({ pluginKey: 'example', actions: [] });
    expect(await ui.request('styles.list', { limit: 1 })).toEqual({ success: true, result: { value: 1 } });
    expect(API.requestPluginPage).toHaveBeenCalledWith('example', 'styles.list', { limit: 1 });
  });

  it('looks up tasks only in the current plugin history', async () => {
    API.getPluginTaskHistory.mockResolvedValue([{ task_id: 'task-1', status: 'running' }]);
    const ui = createHostUi({ pluginKey: 'example', actions: [] });
    expect(await ui.getTask('task-1')).toMatchObject({ status: 'running' });
    expect(await ui.getTask('missing')).toBeNull();
    expect(API.getPluginTaskHistory).toHaveBeenCalledWith('example');
    await expect(ui.getTask('')).rejects.toThrow('Invalid task ID');
  });

  it('returns only raster data URLs from the image bridge', async () => {
    const ui = createHostUi({ pluginKey: 'example', actions: [] });
    API.loadPluginImage.mockResolvedValueOnce({ src: 'data:image/png;base64,YQ==' });
    expect(await ui.loadImage({ type: 'logo', id: 4 })).toBe('data:image/png;base64,YQ==');
    expect(API.loadPluginImage).toHaveBeenCalledWith('example', { type: 'logo', id: 4 });
    API.loadPluginImage.mockResolvedValueOnce({ src: 'data:image/svg+xml,<svg onload=alert(1)>' });
    await expect(ui.loadImage({ type: 'logo', id: 4 })).rejects.toThrow('Invalid image response');
  });

  it('downloads a file using a safe filename and content type', () => {
    vi.useFakeTimers();
    const create = vi.fn(() => 'blob:plugin');
    const revoke = vi.fn();
    vi.stubGlobal('URL', { createObjectURL: create, revokeObjectURL: revoke });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const ui = createHostUi({ pluginKey: 'example', actions: [] });
    expect(() => ui.downloadFile('../bad.json', '{}')).toThrow('Invalid download filename');
    expect(() => ui.downloadFile('example.bin', '!', { encoding: 'base64' })).toThrow('Invalid base64');
    ui.downloadFile('example.json', '{"enabled":true}', { mimeType: 'application/json' });
    expect(create).toHaveBeenCalledOnce();
    expect(create.mock.calls[0][0].type).toBe('application/json');
    expect(click).toHaveBeenCalledOnce();
    expect(click.mock.contexts[0].download).toBe('example.json');
    expect(click.mock.contexts[0].isConnected).toBe(false);
    vi.runAllTimers();
    expect(revoke).toHaveBeenCalledWith('blob:plugin');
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
