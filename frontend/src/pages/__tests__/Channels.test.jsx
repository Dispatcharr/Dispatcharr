import React, { useEffect } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import useAuthStore from '../../store/auth';
import useLogosStore from '../../store/logos';
import useChannelsTableStore from '../../store/channelsTable';
import ChannelsPage from '../Channels';

vi.mock('../../store/auth');
vi.mock('../../store/logos');
const mocks = vi.hoisted(() => ({
  resize: vi.fn(),
  channelsMount: vi.fn(),
  streamsMount: vi.fn(),
}));
vi.mock('../../components/tables/ChannelsTable', () => ({
  default: function ChannelsFixture({ onReady, onOpenStreams }) {
    useEffect(() => {
      mocks.channelsMount();
      onReady();
    }, [onReady]);
    return (
      <div data-testid="channels-table">
        <input aria-label="Channel draft" />
        <button onClick={onOpenStreams}>Link streams</button>
      </div>
    );
  },
}));
vi.mock('../../components/tables/StreamsTable', () => ({
  default: function StreamsFixture({ onReady }) {
    useEffect(() => {
      mocks.streamsMount();
      onReady();
    }, [onReady]);
    return (
      <div data-testid="streams-table">
        <input aria-label="Stream search" />
      </div>
    );
  },
}));
vi.mock('@mantine/core', () => {
  const Context = React.createContext({});
  const Tabs = ({ children, value, onChange }) => (
    <Context.Provider value={{ value, onChange }}>{children}</Context.Provider>
  );
  Tabs.List = ({ children }) => <div role="tablist">{children}</div>;
  Tabs.Tab = function TabFixture({ children, value }) {
    const tabs = React.useContext(Context);
    return (
      <button
        role="tab"
        aria-selected={tabs.value === value}
        onClick={() => tabs.onChange(value)}
      >
        {children}
      </button>
    );
  };
  return {
    Tabs,
    Tooltip: ({ children }) => children,
    ActionIcon: ({ children, ...props }) => (
      <button
        onClick={props.onClick}
        aria-label={props['aria-label']}
        aria-expanded={props['aria-expanded']}
      >
        {children}
      </button>
    ),
    Box: ({ children, ...props }) => <div {...props}>{children}</div>,
    Group: ({ children, ...props }) => (
      <div aria-label={props['aria-label']} className={props.className}>
        {children}
      </div>
    ),
    Text: ({ children, ...props }) => (
      <span title={props.title}>{children}</span>
    ),
    Button: ({ children, ...props }) => (
      <button
        onClick={props.onClick}
        aria-label={props['aria-label']}
        aria-pressed={props['aria-pressed']}
        aria-expanded={props['aria-expanded']}
      >
        {children}
      </button>
    ),
  };
});
vi.mock('allotment', () => {
  const Allotment = React.forwardRef(({ children, onDragEnd }, ref) => {
    React.useImperativeHandle(ref, () => ({ resize: mocks.resize }));
    return (
      <div data-testid="allotment">
        <button onClick={() => onDragEnd([70, 30])}>Resize split</button>
        {children}
      </div>
    );
  });
  Allotment.Pane = ({ children, visible }) => (
    <div hidden={!visible}>{children}</div>
  );
  return { Allotment };
});

describe('ChannelsPage', () => {
  let measure;
  let enableLogos;
  let fetchLogos;
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    useChannelsTableStore.setState({
      channels: [],
      selectedChannelIds: [],
      expandedChannelId: null,
    });
    enableLogos = vi.fn();
    fetchLogos = vi.fn();
    useLogosStore.mockImplementation((select) =>
      select({
        enableLogoRendering: enableLogos,
        fetchChannelAssignableLogos: fetchLogos,
      })
    );
    useAuthStore.mockReturnValue({ id: 1, user_level: 10 });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(callback) {
          measure = (width) => callback([{ contentRect: { width } }]);
        }
        observe() {}
        disconnect() {}
      }
    );
  });

  it('renders nothing when user is not authenticated', () => {
    useAuthStore.mockReturnValue({ id: null, user_level: 0 });
    const { container } = render(<ChannelsPage />);
    expect(container.firstChild).toBeNull();
  });

  it('loads logos without mounting Streams for standard users', async () => {
    useAuthStore.mockReturnValue({ id: 1, user_level: 1 });
    render(<ChannelsPage />);
    expect(screen.getByTestId('channels-table')).toBeInTheDocument();
    expect(screen.queryByTestId('streams-table')).not.toBeInTheDocument();
    await waitFor(() => expect(fetchLogos).toHaveBeenCalledTimes(1));
    expect(enableLogos).toHaveBeenCalledTimes(1);
  });

  it('keeps both tables and drafts mounted across pane switches and collapse', async () => {
    render(<ChannelsPage />);
    fireEvent.change(screen.getByLabelText('Channel draft'), {
      target: { value: 'Unsaved' },
    });
    fireEvent.change(screen.getByLabelText('Stream search'), {
      target: { value: 'News' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: 'Collapse Streams', exact: true })
    );
    expect(sessionStorage.getItem('channels-workspace-streams-collapsed')).toBe(
      'true'
    );
    act(() => measure(430));
    fireEvent.click(screen.getByRole('tab', { name: 'Streams', exact: true }));
    expect(screen.getByLabelText('Stream search')).toHaveValue('News');
    expect(screen.getByTestId('streams-table')).toBeVisible();
    fireEvent.click(screen.getByRole('tab', { name: 'Channels', exact: true }));
    expect(screen.getByLabelText('Channel draft')).toHaveValue('Unsaved');
    fireEvent.click(screen.getByText('Link streams'));
    expect(screen.getByTestId('streams-table')).toBeVisible();
    expect(sessionStorage.getItem('channels-workspace-streams-collapsed')).toBe(
      'true'
    );
    act(() => measure(1400));
    fireEvent.click(
      screen.getByRole('button', { name: 'Restore Streams', exact: true })
    );
    expect(mocks.channelsMount).toHaveBeenCalledTimes(1);
    expect(mocks.streamsMount).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(fetchLogos).toHaveBeenCalledTimes(1));
  });

  it('only stores desktop drag sizes, preserving them through narrow navigation', () => {
    render(<ChannelsPage />);
    fireEvent.click(screen.getByText('Resize split'));
    expect(localStorage.getItem('channels-splitter-sizes')).toBe('[70,30]');
    act(() => measure(430));
    fireEvent.click(screen.getByText('Resize split'));
    expect(localStorage.getItem('channels-splitter-sizes')).toBe('[70,30]');
  });
});
