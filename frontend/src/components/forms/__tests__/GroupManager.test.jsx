import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import GroupManager from '../GroupManager';

// ── Store mocks ────────────────────────────────────────────────────────────────
vi.mock('../../../store/channels', () => ({ default: vi.fn() }));
vi.mock('../../../store/warnings', () => ({ default: vi.fn() }));

// ── Utility mocks ──────────────────────────────────────────────────────────────
vi.mock('../../../utils/notificationUtils.js', () => ({
  showNotification: vi.fn(),
}));

vi.mock('../../../utils/forms/ChannelGroupUtils.js', () => ({
  addChannelGroup: vi.fn(),
  claimChannelGroupAsCustom: vi.fn(),
  cleanupUnusedChannelGroups: vi.fn(),
  deleteChannelGroup: vi.fn(),
  reorderChannelGroups: vi.fn(),
  unclaimChannelGroup: vi.fn(),
  updateChannelGroup: vi.fn(),
}));

// ── ConfirmationDialog mock ────────────────────────────────────────────────────
vi.mock('../../ConfirmationDialog', () => ({
  default: ({
    opened,
    onClose,
    onConfirm,
    title,
    confirmLabel,
    cancelLabel,
    loading,
  }) =>
    opened ? (
      <div data-testid="confirmation-dialog">
        <div data-testid="confirm-title">{title}</div>
        <button
          data-testid="confirm-btn"
          onClick={onConfirm}
          disabled={loading}
        >
          {confirmLabel}
        </button>
        <button data-testid="cancel-btn" onClick={onClose}>
          {cancelLabel}
        </button>
      </div>
    ) : null,
}));

// ── lucide-react ───────────────────────────────────────────────────────────────
vi.mock('lucide-react', () => ({
  AlertCircle: () => <svg data-testid="icon-alert-circle" />,
  Check: () => <svg data-testid="icon-check" />,
  Database: () => <svg data-testid="icon-database" />,
  Filter: () => <svg data-testid="icon-filter" />,
  GripVertical: () => <svg data-testid="icon-grip-vertical" />,
  Minus: () => <svg data-testid="icon-minus" />,
  Plus: () => <svg data-testid="icon-plus" />,
  RotateCcw: () => <svg data-testid="icon-rotate-ccw" />,
  SquareMinus: () => <svg data-testid="icon-square-minus" />,
  SquarePen: () => <svg data-testid="icon-square-pen" />,
  SquarePlus: () => <svg data-testid="icon-square-plus" />,
  Trash: () => <svg data-testid="icon-trash" />,
  Tv: () => <svg data-testid="icon-tv" />,
  X: () => <svg data-testid="icon-x" />,
}));

// ── Mantine core ───────────────────────────────────────────────────────────────
vi.mock('@mantine/core', async () => ({
  ActionIcon: ({ children, onClick, disabled, title, 'aria-label': ariaLabel }) => (
    <button
      data-testid="action-icon"
      onClick={onClick}
      disabled={disabled}
      title={title}
      aria-label={ariaLabel}
    >
      {children}
    </button>
  ),
  Alert: ({ children, title }) => (
    <div data-testid="alert">
      {title && <div>{title}</div>}
      {children}
    </div>
  ),
  Badge: ({ children, color }) => (
    <span data-testid="badge" data-color={color}>
      {children}
    </span>
  ),
  Box: ({ children, style }) => <div style={style}>{children}</div>,
  Button: ({ children, onClick, disabled, loading, leftSection }) => (
    <button
      onClick={onClick}
      disabled={disabled || loading}
      data-loading={loading}
    >
      {leftSection && (
        <span data-testid="button-left-section">{leftSection}</span>
      )}
      {children}
    </button>
  ),
  Checkbox: ({ checked, onChange, label }) => (
    <label>
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange({ currentTarget: event.target })}
      />
      {label}
    </label>
  ),
  Chip: ({ children, checked, onChange }) => (
    <label>
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
      />
      {children}
    </label>
  ),
  Divider: () => <hr />,
  Flex: ({ children }) => <div>{children}</div>,
  Group: ({ children }) => <div>{children}</div>,
  Modal: ({ children, opened, onClose, title }) =>
    opened ? (
      <div data-testid="modal">
        <div data-testid="modal-title">{title}</div>
        <button data-testid="modal-close" onClick={onClose}>
          ×
        </button>
        {children}
      </div>
    ) : null,
  ScrollArea: ({ children }) => <div data-testid="scroll-area">{children}</div>,
  Stack: ({ children }) => <div>{children}</div>,
  Text: ({ children }) => <span>{children}</span>,
  TextInput: ({ value, onChange, placeholder, label, onKeyDown }) => (
    <input
      data-testid={`text-input-${label ?? placeholder ?? 'field'}`}
      value={value}
      onChange={onChange}
      placeholder={placeholder}
      onKeyDown={onKeyDown}
    />
  ),
  useMantineTheme: () => ({
    tailwind: {
      blue: ['#bfdbfe', '#93c5fd', '#60a5fa', '#3b82f6'],
      yellow: ['#fefcbf'],
      red: ['#f56565'],
      green: ['#9ae6b4', '#68d391', '#48bb78', '#38a169', '#25855a'],
      orange: ['#feebc8', '#fbd38d', '#f6ad55', '#ed8936', '#dd6b20'],
    },
  }),
}));

// ── Imports after mocks ────────────────────────────────────────────────────────
import useChannelsStore from '../../../store/channels';
import useWarningsStore from '../../../store/warnings';
import { showNotification } from '../../../utils/notificationUtils.js';
import * as ChannelGroupUtils from '../../../utils/forms/ChannelGroupUtils.js';

// ── Helpers ────────────────────────────────────────────────────────────────────
const makeGroup = (overrides = {}) => ({
  id: 1,
  name: 'Group A',
  hasChannels: true,
  hasM3UAccounts: false,
  canEdit: true,
  canDelete: true,
  is_custom: true,
  ...overrides,
});

const setupMocks = ({ groups = {}, isWarningSuppressed = false } = {}) => {
  vi.mocked(useChannelsStore).mockImplementation((sel) =>
    sel({
      channelGroups: groups,
      canEditChannelGroup: vi.fn().mockReturnValue(true),
      canDeleteChannelGroup: vi.fn().mockReturnValue(true),
    })
  );

  const mockSuppressWarning = vi.fn();
  vi.mocked(useWarningsStore).mockImplementation((sel) =>
    sel({
      isWarningSuppressed: () => isWarningSuppressed,
      suppressWarning: mockSuppressWarning,
    })
  );

  return { mockSuppressWarning };
};

const renderGroupManager = (props = {}) =>
  render(<GroupManager isOpen={true} onClose={vi.fn()} {...props} />);

// ──────────────────────────────────────────────────────────────────────────────

describe('GroupManager', () => {
  beforeEach(() => vi.clearAllMocks());

  // ── Visibility ─────────────────────────────────────────────────────────────

  describe('visibility', () => {
    it('renders nothing when isOpen is false', () => {
      setupMocks();
      render(<GroupManager isOpen={false} onClose={vi.fn()} />);
      expect(screen.queryByTestId('modal')).not.toBeInTheDocument();
    });

    it('renders the modal when isOpen is true', () => {
      setupMocks();
      renderGroupManager();
      expect(screen.getByTestId('modal')).toBeInTheDocument();
    });

    it('calls onClose when modal close button is clicked', () => {
      setupMocks();
      const onClose = vi.fn();
      renderGroupManager({ onClose });
      fireEvent.click(screen.getByTestId('modal-close'));
      expect(onClose).toHaveBeenCalled();
    });
  });

  describe('Group ordering', () => {
    it('discards reorder mode when closed with the modal X', () => {
      setupMocks({ groups: { 1: makeGroup() } });
      const onClose = vi.fn();
      const { rerender } = renderGroupManager({ onClose });
      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      fireEvent.click(screen.getByTestId('modal-close'));
      expect(onClose).toHaveBeenCalledOnce();
      rerender(<GroupManager isOpen={false} onClose={onClose} />);
      rerender(<GroupManager isOpen={true} onClose={onClose} />);
      expect(screen.queryByText('Save Group Order')).not.toBeInTheDocument();
    });

    it('saves fractional channel minima in numeric order before name order', async () => {
      setupMocks({
        groups: {
          1: makeGroup({ name: 'Sports', min_channel_number: 1.9 }),
          2: makeGroup({ id: 2, name: 'World', min_channel_number: 1.1 }),
        },
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockResolvedValue();
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      expect(screen.queryByText('Filter Groups')).not.toBeInTheDocument();
      expect(screen.getByText(/Drag the groups into the order/)).toBeInTheDocument();
      expect(screen.getByText('Sports')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Save Group Order' }));

      await waitFor(() =>
        expect(ChannelGroupUtils.reorderChannelGroups).toHaveBeenCalledWith([2, 1])
      );
    });

    it('preserves saved ranks of omitted empty groups when saving order', async () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: 0, hasChannels: true }),
          2: makeGroup({
            id: 2,
            name: 'Temporarily Empty',
            sort_order: 1,
            hasChannels: false,
            channel_count: 0,
          }),
          3: makeGroup({ id: 3, name: 'News', sort_order: 2, hasChannels: true }),
          4: makeGroup({
            id: 4,
            name: 'Unused Unranked',
            sort_order: null,
            hasChannels: false,
            channel_count: 0,
          }),
        },
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockResolvedValue();
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      expect(screen.queryByText('Temporarily Empty')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Save Group Order' }));

      await waitFor(() =>
        expect(ChannelGroupUtils.reorderChannelGroups).toHaveBeenCalledWith([
          1, 2, 3,
        ])
      );
    });

    it('disables Reorder Groups when no groups have channels or custom order', () => {
      setupMocks({
        groups: {
          1: makeGroup({
            id: 1,
            name: 'Empty Group',
            sort_order: null,
            hasChannels: false,
            channel_count: 0,
          }),
        },
      });
      renderGroupManager();

      expect(
        screen.getByRole('button', { name: 'Reorder Groups' })
      ).toBeDisabled();
    });

    it('disables Reset to Auto when no custom group order is saved', () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: null }),
          2: makeGroup({ id: 2, name: 'News', sort_order: null }),
        },
      });
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      expect(
        screen.getByRole('button', { name: 'Reset to Auto' })
      ).toBeDisabled();
    });

    it('opens confirmation dialog before resetting custom group order and resets on confirm', async () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: 0 }),
          2: makeGroup({ id: 2, name: 'News', sort_order: 1 }),
        },
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockResolvedValue();
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      fireEvent.click(screen.getByRole('button', { name: 'Reset to Auto' }));

      expect(screen.getByTestId('confirmation-dialog')).toBeInTheDocument();
      expect(screen.getByTestId('confirm-title')).toHaveTextContent(
        'Reset Group Order'
      );
      expect(ChannelGroupUtils.reorderChannelGroups).not.toHaveBeenCalled();

      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() =>
        expect(ChannelGroupUtils.reorderChannelGroups).toHaveBeenCalledWith([])
      );
      expect(showNotification).toHaveBeenCalledWith(
        expect.objectContaining({
          title: 'Success',
          message: 'Group order reset to automatic.',
        })
      );
      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
      expect(screen.queryByText('Save Group Order')).not.toBeInTheDocument();
    });

    it('cancels reset confirmation dialog without clearing custom group order', () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: 0 }),
        },
      });
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      fireEvent.click(screen.getByRole('button', { name: 'Reset to Auto' }));
      expect(screen.getByTestId('confirmation-dialog')).toBeInTheDocument();

      fireEvent.click(screen.getByTestId('cancel-btn'));
      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
      expect(ChannelGroupUtils.reorderChannelGroups).not.toHaveBeenCalled();
    });

    it('skips reset confirmation dialog when warning is suppressed', async () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: 0 }),
        },
        isWarningSuppressed: true,
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockResolvedValue();
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      fireEvent.click(screen.getByRole('button', { name: 'Reset to Auto' }));

      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
      await waitFor(() =>
        expect(ChannelGroupUtils.reorderChannelGroups).toHaveBeenCalledWith([])
      );
    });

    it('shows error notification and stays in reorder mode when reset fails', async () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports', sort_order: 0 }),
        },
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockRejectedValue(
        new Error('Network error')
      );
      renderGroupManager();

      fireEvent.click(screen.getByRole('button', { name: 'Reorder Groups' }));
      fireEvent.click(screen.getByRole('button', { name: 'Reset to Auto' }));
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() =>
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({
            title: 'Error',
            message: 'Failed to reset group order.',
          })
        )
      );
      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole('button', { name: 'Save Group Order' })
      ).toBeInTheDocument();
    });

    it('allows resetting saved custom order even when all ranked groups are empty', async () => {
      setupMocks({
        groups: {
          1: makeGroup({
            id: 1,
            name: 'Empty Ranked',
            sort_order: 0,
            hasChannels: false,
            channel_count: 0,
          }),
        },
      });
      vi.mocked(ChannelGroupUtils.reorderChannelGroups).mockResolvedValue();
      renderGroupManager();

      const reorderButton = screen.getByRole('button', {
        name: 'Reorder Groups',
      });
      expect(reorderButton).toBeEnabled();
      fireEvent.click(reorderButton);

      expect(
        screen.getByRole('button', { name: 'Save Group Order' })
      ).toBeDisabled();
      fireEvent.click(screen.getByRole('button', { name: 'Reset to Auto' }));
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() =>
        expect(ChannelGroupUtils.reorderChannelGroups).toHaveBeenCalledWith([])
      );
    });
  });

  // ── Group rendering ────────────────────────────────────────────────────────

  describe('group list rendering', () => {
    it('renders a group name', () => {
      setupMocks({ groups: { 1: makeGroup({ is_custom: false }) } });
      renderGroupManager();
      expect(screen.getByText('Group A')).toBeInTheDocument();
    });

    it('renders multiple groups sorted alphabetically', () => {
      setupMocks({
        groups: {
          2: makeGroup({ id: 2, name: 'Zebra' }),
          1: makeGroup({ id: 1, name: 'Alpha' }),
        },
      });
      renderGroupManager();
      const names = screen
        .getAllByText(/Alpha|Zebra/)
        .map((el) => el.textContent);
      expect(names.indexOf('Alpha')).toBeLessThan(names.indexOf('Zebra'));
    });

    it('renders channel badge for groups with channels', () => {
      setupMocks({ groups: { 1: makeGroup({ hasChannels: true }) } });
      renderGroupManager();
      expect(screen.getByTestId('icon-tv')).toBeInTheDocument();
    });

    it('renders M3U badge for groups with M3U accounts', () => {
      setupMocks({
        groups: { 1: makeGroup({ hasChannels: false, hasM3UAccounts: true }) },
      });
      renderGroupManager();
      expect(screen.getByTestId('icon-database')).toBeInTheDocument();
    });

    it('renders unused before custom with an inverse custom color', () => {
      setupMocks({
        groups: {
          1: makeGroup({
            hasChannels: false,
            hasM3UAccounts: false,
            is_custom: true,
          }),
        },
      });
      renderGroupManager();

      const badges = screen.getAllByTestId('badge');
      expect(badges.map((badge) => badge.textContent)).toEqual([
        'Unused',
        'Custom',
      ]);
      expect(badges[1]).toHaveAttribute('data-color', 'dark');
    });

    it('claims a group as custom', async () => {
      setupMocks({ groups: { 1: makeGroup({ is_custom: false }) } });
      vi.mocked(ChannelGroupUtils.claimChannelGroupAsCustom).mockResolvedValue(
        {}
      );
      renderGroupManager();

      fireEvent.click(screen.getByLabelText('Upgrade to Custom'));

      await waitFor(() =>
        expect(ChannelGroupUtils.claimChannelGroupAsCustom).toHaveBeenCalledWith(
          expect.objectContaining({ id: 1 })
        )
      );
      expect(showNotification).toHaveBeenCalledWith(
        expect.objectContaining({ title: 'Success' })
      );
    });

    it('changes promotion to disabled demotion for a custom channel group', () => {
      setupMocks({
        groups: { 1: makeGroup({ hasChannels: true, is_custom: true }) },
      });
      renderGroupManager();

      expect(screen.getByText('Channels')).toBeInTheDocument();
      expect(screen.getByLabelText('Demote from Custom')).toBeDisabled();
    });

    it('disables demotion for an unused custom group', () => {
      setupMocks({
        groups: {
          1: makeGroup({
            hasChannels: false,
            hasM3UAccounts: false,
            is_custom: true,
          }),
        },
      });
      renderGroupManager();

      expect(screen.getByLabelText('Demote from Custom')).toBeDisabled();
    });

    it('allows upgrade for a provider-only M3U group', () => {
      setupMocks({
        groups: {
          1: makeGroup({
            hasChannels: false,
            hasM3UAccounts: true,
            is_custom: false,
          }),
        },
      });
      renderGroupManager();

      expect(screen.getByLabelText('Upgrade to Custom')).toBeEnabled();
    });

    it('shows empty state when no groups match filter', () => {
      setupMocks({ groups: {} });
      renderGroupManager();
      // No groups rendered in scroll area
      expect(screen.queryByText('Group A')).not.toBeInTheDocument();
    });
  });

  // ── Search filtering ───────────────────────────────────────────────────────

  describe('search filtering', () => {
    it('filters groups by search term', () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports' }),
          2: makeGroup({ id: 2, name: 'Movies' }),
        },
      });
      renderGroupManager();

      const searchInput = screen.getByPlaceholderText(/search/i);
      fireEvent.change(searchInput, { target: { value: 'Sports' } });

      expect(screen.getByText('Sports')).toBeInTheDocument();
      expect(screen.queryByText('Movies')).not.toBeInTheDocument();
    });

    it('shows all groups when search is cleared', () => {
      setupMocks({
        groups: {
          1: makeGroup({ id: 1, name: 'Sports' }),
          2: makeGroup({ id: 2, name: 'Movies' }),
        },
      });
      renderGroupManager();

      const searchInput = screen.getByPlaceholderText(/search/i);
      fireEvent.change(searchInput, { target: { value: 'Sports' } });
      fireEvent.change(searchInput, { target: { value: '' } });

      expect(screen.getByText('Sports')).toBeInTheDocument();
      expect(screen.getByText('Movies')).toBeInTheDocument();
    });

    it('is case-insensitive', () => {
      setupMocks({ groups: { 1: makeGroup({ name: 'Sports' }) } });
      renderGroupManager();

      const searchInput = screen.getByPlaceholderText(/search/i);
      fireEvent.change(searchInput, { target: { value: 'sports' } });

      expect(screen.getByText('Sports')).toBeInTheDocument();
    });
  });

  // ── Edit group ─────────────────────────────────────────────────────────────

  describe('edit group', () => {
    it('shows edit input when edit button is clicked', () => {
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      expect(screen.getByDisplayValue('Group A')).toBeInTheDocument();
    });

    it('calls updateChannelGroup with trimmed name on save', async () => {
      vi.mocked(ChannelGroupUtils.updateChannelGroup).mockResolvedValue(
        undefined
      );
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      const input = screen.getByDisplayValue('Group A');
      fireEvent.change(input, { target: { value: '  Updated Name  ' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(ChannelGroupUtils.updateChannelGroup).toHaveBeenCalledWith(
          makeGroup(),
          { name: 'Updated Name' }
        );
      });
    });

    it('shows success notification after save', async () => {
      vi.mocked(ChannelGroupUtils.updateChannelGroup).mockResolvedValue(
        undefined
      );
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'green', title: 'Success' })
        );
      });
    });

    it('shows error notification when name is empty on save', async () => {
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      const input = screen.getByDisplayValue('Group A');
      fireEvent.change(input, { target: { value: '' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red' })
        );
      });
      expect(ChannelGroupUtils.updateChannelGroup).not.toHaveBeenCalled();
    });

    it('shows error notification when updateChannelGroup throws', async () => {
      vi.mocked(ChannelGroupUtils.updateChannelGroup).mockRejectedValue(
        new Error('fail')
      );
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red', title: 'Error' })
        );
      });
    });

    it('cancels edit and restores group name', () => {
      setupMocks({ groups: { 1: makeGroup() } });
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-pen').closest('button'));
      const input = screen.getByDisplayValue('Group A');
      fireEvent.change(input, { target: { value: 'Changed' } });

      fireEvent.click(screen.getByTestId('icon-x').closest('button'));

      expect(screen.queryByDisplayValue('Changed')).not.toBeInTheDocument();
      expect(screen.getByText('Group A')).toBeInTheDocument();
    });
  });

  // ── Create group ───────────────────────────────────────────────────────────

  describe('create group', () => {
    it('calls addChannelGroup with trimmed name', async () => {
      vi.mocked(ChannelGroupUtils.addChannelGroup).mockResolvedValue(undefined);
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      const input = screen.getByPlaceholderText(/Enter group name/i);
      fireEvent.change(input, { target: { value: '  New Group  ' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(ChannelGroupUtils.addChannelGroup).toHaveBeenCalledWith({
          name: 'New Group',
        });
      });
    });

    it('shows success notification after create', async () => {
      vi.mocked(ChannelGroupUtils.addChannelGroup).mockResolvedValue(undefined);
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      const input = screen.getByPlaceholderText(/Enter group name/i);
      fireEvent.change(input, { target: { value: 'New Group' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'green', title: 'Success' })
        );
      });
    });

    it('shows error notification when name is empty', async () => {
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red' })
        );
      });
      expect(ChannelGroupUtils.addChannelGroup).not.toHaveBeenCalled();
    });

    it('shows error notification when addChannelGroup throws', async () => {
      vi.mocked(ChannelGroupUtils.addChannelGroup).mockRejectedValue(
        new Error('fail')
      );
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      const input = screen.getByPlaceholderText(/Enter group name/i);
      fireEvent.change(input, { target: { value: 'New Group' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red', title: 'Error' })
        );
      });
    });

    it('clears new group name and hides form after successful create', async () => {
      vi.mocked(ChannelGroupUtils.addChannelGroup).mockResolvedValue(undefined);
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      const input = screen.getByPlaceholderText(/Enter group name/i);
      fireEvent.change(input, { target: { value: 'New Group' } });
      fireEvent.click(screen.getByTestId('icon-check').closest('button'));

      await waitFor(() => {
        expect(
          screen.queryByPlaceholderText(/Enter group name/i)
        ).not.toBeInTheDocument();
      });
    });

    it('cancels creation form with X button', () => {
      setupMocks();
      renderGroupManager();

      fireEvent.click(screen.getByTestId('icon-square-plus').closest('button'));
      expect(
        screen.getByPlaceholderText(/Enter group name/i)
      ).toBeInTheDocument();

      fireEvent.click(screen.getByTestId('icon-x').closest('button'));
      expect(
        screen.queryByPlaceholderText(/Enter group name/i)
      ).not.toBeInTheDocument();
    });
  });

  // ── Delete group ───────────────────────────────────────────────────────────

  describe('delete group', () => {
    it('opens confirmation dialog when delete is clicked', async () => {
      setupMocks({
        groups: {
          1: { ...makeGroup(), hasChannels: false, hasM3UAccounts: true },
        },
      });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      await waitFor(() => {
        expect(screen.getByTestId('confirmation-dialog')).toBeInTheDocument();
        expect(screen.getByTestId('confirm-title')).toHaveTextContent(
          'Confirm Group Demotion'
        );
      });
    });

    it('disables demotion for a group with assigned channels', () => {
      setupMocks({
        groups: {
          1: {
            ...makeGroup(),
            hasChannels: true,
            hasM3UAccounts: true,
            canDelete: true,
            is_custom: true,
          },
        },
      });
      renderGroupManager();

      expect(screen.getByLabelText('Demote from Custom')).toBeDisabled();
    });

    it('calls unclaimChannelGroup when confirmed', async () => {
      vi.mocked(ChannelGroupUtils.unclaimChannelGroup).mockResolvedValue(
        undefined
      );
      const groupToDelete = {
        ...makeGroup(),
        hasChannels: false,
        hasM3UAccounts: true,
      };
      setupMocks({ groups: { 1: groupToDelete } });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() => {
        expect(ChannelGroupUtils.unclaimChannelGroup).toHaveBeenCalledWith(
          groupToDelete
        );
      });
    });

    it('shows success notification after delete', async () => {
      vi.mocked(ChannelGroupUtils.unclaimChannelGroup).mockResolvedValue(
        undefined
      );
      setupMocks({
        groups: {
          1: { ...makeGroup(), hasChannels: false, hasM3UAccounts: true },
        },
      });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'green', title: 'Success' })
        );
      });
    });

    it('shows error notification when unclaimChannelGroup throws', async () => {
      vi.mocked(ChannelGroupUtils.unclaimChannelGroup).mockRejectedValue(
        new Error('fail')
      );
      setupMocks({
        groups: {
          1: { ...makeGroup(), hasChannels: false, hasM3UAccounts: true },
        },
      });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red', title: 'Error' })
        );
      });
    });

    it('closes confirmation dialog on cancel', () => {
      setupMocks({
        groups: {
          1: { ...makeGroup(), hasChannels: false, hasM3UAccounts: true },
        },
      });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      fireEvent.click(screen.getByTestId('cancel-btn'));

      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
    });

    it('closes confirmation dialog after successful delete', async () => {
      vi.mocked(ChannelGroupUtils.unclaimChannelGroup).mockResolvedValue(
        undefined
      );
      setupMocks({
        groups: {
          1: { ...makeGroup(), hasChannels: false, hasM3UAccounts: true },
        },
      });
      renderGroupManager();

      fireEvent.click(
        screen.getByLabelText('Demote from Custom')
      );
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() => {
        expect(
          screen.queryByTestId('confirmation-dialog')
        ).not.toBeInTheDocument();
      });
    });
  });

  // ── Cleanup ────────────────────────────────────────────────────────────────

  describe('cleanup unused groups', () => {
    const successResponse = { deleted_count: 1 };

    it('opens cleanup confirmation dialog when warning not suppressed', () => {
      setupMocks({ isWarningSuppressed: false });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));
      expect(screen.getByTestId('confirmation-dialog')).toBeInTheDocument();
      expect(screen.getByTestId('confirm-title')).toHaveTextContent('Cleanup');
    });

    it('calls cleanupUnusedChannelGroups directly when warning is suppressed', async () => {
      vi.mocked(ChannelGroupUtils.cleanupUnusedChannelGroups).mockResolvedValue(
        successResponse
      );
      setupMocks({ isWarningSuppressed: true });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));

      await waitFor(() => {
        expect(ChannelGroupUtils.cleanupUnusedChannelGroups).toHaveBeenCalled();
      });
      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
    });

    it('calls cleanupUnusedChannelGroups when cleanup confirmed', async () => {
      vi.mocked(ChannelGroupUtils.cleanupUnusedChannelGroups).mockResolvedValue(
        successResponse
      );
      setupMocks({ isWarningSuppressed: false });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));
      fireEvent.click(screen.getByTestId('confirm-btn'));

      await waitFor(() => {
        expect(ChannelGroupUtils.cleanupUnusedChannelGroups).toHaveBeenCalled();
      });
    });

    it('shows success notification after cleanup', async () => {
      vi.mocked(ChannelGroupUtils.cleanupUnusedChannelGroups).mockResolvedValue(
        successResponse
      );
      setupMocks({ isWarningSuppressed: true });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'green' })
        );
      });
    });

    it('shows error notification when cleanup throws', async () => {
      vi.mocked(ChannelGroupUtils.cleanupUnusedChannelGroups).mockRejectedValue(
        new Error('fail')
      );
      setupMocks({ isWarningSuppressed: true });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));

      await waitFor(() => {
        expect(showNotification).toHaveBeenCalledWith(
          expect.objectContaining({ color: 'red' })
        );
      });
    });

    it('closes cleanup dialog on cancel', () => {
      setupMocks({ isWarningSuppressed: false });
      renderGroupManager();

      fireEvent.click(screen.getByText(/cleanup/i));
      fireEvent.click(screen.getByTestId('cancel-btn'));

      expect(
        screen.queryByTestId('confirmation-dialog')
      ).not.toBeInTheDocument();
    });
  });

  // ── Filter chips ───────────────────────────────────────────────────────────

  describe('filter chips', () => {
    const twoGroups = {
      1: makeGroup({
        id: 1,
        name: 'Channel Group',
        hasChannels: true,
        hasM3UAccounts: false,
      }),
      2: makeGroup({
        id: 2,
        name: 'M3U Group',
        hasChannels: false,
        hasM3UAccounts: true,
      }),
    };

    it('hides channel groups when Channels chip is unchecked', () => {
      setupMocks({ groups: twoGroups });
      renderGroupManager();

      const channelChip = screen.getByLabelText(/channel groups/i);
      fireEvent.click(channelChip);

      expect(screen.queryByText('Channel Group')).not.toBeInTheDocument();
      expect(screen.getByText('M3U Group')).toBeInTheDocument();
    });

    it('hides M3U groups when M3U chip is unchecked', () => {
      setupMocks({ groups: twoGroups });
      renderGroupManager();

      const m3uChip = screen.getByLabelText(/m3u groups/i);
      fireEvent.click(m3uChip);

      expect(screen.getByText('Channel Group')).toBeInTheDocument();
      expect(screen.queryByText('M3U Group')).not.toBeInTheDocument();
    });

    it('hides unused groups when Unused chip is unchecked', () => {
      setupMocks({
        groups: {
          1: makeGroup({
            id: 1,
            name: 'Unused Group',
            hasChannels: false,
            hasM3UAccounts: false,
          }),
          2: makeGroup({
            id: 2,
            name: 'Used Group',
            hasChannels: true,
            hasM3UAccounts: false,
          }),
        },
      });
      renderGroupManager();

      const unusedChip = screen.getByLabelText(/unused/i);
      fireEvent.click(unusedChip);

      expect(screen.queryByText('Unused Group')).not.toBeInTheDocument();
      expect(screen.getByText('Used Group')).toBeInTheDocument();
    });
  });

  // ── fetchGroupUsage ────────────────────────────────────────────────────────

  describe('fetchGroupUsage on open', () => {
    it('populates group usage from channelGroups flags when modal opens', () => {
      setupMocks({
        groups: {
          1: makeGroup({ hasChannels: true, hasM3UAccounts: false }),
        },
      });
      renderGroupManager();
      // Group is visible (usage was populated), badge is shown
      expect(screen.getByTestId('icon-tv')).toBeInTheDocument();
    });

    it('does not fetch when isOpen is false', () => {
      setupMocks({
        groups: { 1: makeGroup() },
      });
      render(<GroupManager isOpen={false} onClose={vi.fn()} />);
      // Nothing should render
      expect(screen.queryByTestId('modal')).not.toBeInTheDocument();
    });
  });
});
