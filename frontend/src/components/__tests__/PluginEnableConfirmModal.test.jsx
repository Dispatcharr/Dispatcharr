import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import PluginEnableConfirmModal from '../PluginEnableConfirmModal.jsx';
import { usePluginStore } from '../../store/plugins.jsx';

vi.mock('../../store/plugins.jsx', () => ({ usePluginStore: vi.fn() }));
vi.mock('../ConfirmationDialog.jsx', () => ({
  default: ({ message }) => <div>{message}</div>,
}));
vi.mock('@mantine/core', () => {
  const Component = ({ children }) => <div>{children}</div>;
  Component.Item = Component;
  return { Divider: Component, List: Component, Stack: Component, Text: Component, Tooltip: Component, Box: Component };
});

describe('PluginEnableConfirmModal', () => {
  const renderDialog = (capabilities, purpose = 'enable') => {
    const state = {
      enableConfirm: { opened: true, plugin: { name: 'Example', capabilities }, purpose },
      resolveEnableConfirmation: vi.fn(),
    };
    usePluginStore.mockImplementation((selector) => selector(state));
    render(<PluginEnableConfirmModal />);
  };

  it.each(['enable', 'update'])('warns about unknown capabilities on %s', (purpose) => {
    renderDialog([
      { id: 'future', label: 'Custom capability: future', known: false },
    ], purpose);
    expect(screen.getByText(/may not load correctly on this version of Dispatcharr/i)).toBeInTheDocument();
  });

  it('does not warn when capabilities are known', () => {
    renderDialog([{ id: 'network', label: 'Network', known: true }]);
    expect(screen.queryByText(/may not load correctly/i)).not.toBeInTheDocument();
  });

  it('does not warn when there are no capabilities', () => {
    renderDialog([]);
    expect(screen.queryByText(/may not load correctly/i)).not.toBeInTheDocument();
  });
});
