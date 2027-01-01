import React from 'react';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../../api.js', () => ({ default: {} }));
vi.mock('../../forms/AutoSyncBasic.jsx', () => ({
  default: ({ group }) => (
    <div data-testid="auto-sync-basic" data-group={group.channel_group} />
  ),
}));

vi.mock('../CustomTable', () => ({
  CustomTable: ({ table }) => (
    <div data-testid="custom-table">
      <input
        type="checkbox"
        data-testid="select-all"
        checked={table.selectedTableIds.length === table.allRowIds.length}
        onChange={table.selectAll}
      />
      {table.data.map((row) => (
        <div key={row.id} data-testid="row" data-row-id={row.id}>
          <input
            type="checkbox"
            data-testid={`select-${row.id}`}
            checked={table.selectedTableIdsSet.has(row.id)}
            onChange={() => table.toggleSelect(row.id)}
          />
          <button
            data-testid={`expand-${row.id}`}
            onClick={() => table.toggleExpand(row.id)}
          />
          {table.columns
            .filter((c) => c.cell)
            .map((c) => (
              <div key={c.id} data-col={c.id}>
                {c.cell({ row: { original: row } })}
              </div>
            ))}
          {table.expandedIds.includes(row.id) &&
            table.expandedRowRenderer({
              row: { id: String(row.id), original: row },
            })}
        </div>
      ))}
    </div>
  ),
}));

let capturedTableOptions = null;

vi.mock('../CustomTable/useTable', () => ({
  useTable: vi.fn(),
}));

// ── Mantine core ───────────────────────────────────────────────────────────────
vi.mock('@mantine/core', () => ({
  ActionIcon: ({ children, onClick, 'aria-label': ariaLabel }) => (
    <button aria-label={ariaLabel} onClick={onClick}>
      {children}
    </button>
  ),
  Box: ({ children, style }) => <div style={style}>{children}</div>,
  Button: ({ children, onClick }) => (
    <button onClick={onClick}>{children}</button>
  ),
  Flex: ({ children }) => <div>{children}</div>,
  Group: ({ children }) => <div>{children}</div>,
  SegmentedControl: ({ onChange, data }) => (
    <div>
      {data.map((item) => (
        <button
          key={item.value}
          data-testid={`seg-${item.value}`}
          onClick={() => onChange(item.value)}
        >
          {item.label}
        </button>
      ))}
    </div>
  ),
  Switch: ({ checked, onChange, disabled, 'aria-label': ariaLabel }) => (
    <input
      type="checkbox"
      role="switch"
      aria-label={ariaLabel}
      checked={checked}
      onChange={onChange}
      disabled={disabled}
    />
  ),
  Text: ({ children, title }) => <span title={title}>{children}</span>,
  Tooltip: ({ children }) => <>{children}</>,
}));

// ── lucide-react ───────────────────────────────────────────────────────────────
vi.mock('lucide-react', () => ({
  AlertTriangle: ({ 'aria-label': ariaLabel }) => (
    <svg aria-label={ariaLabel} />
  ),
  Settings: () => <svg data-testid="icon-cog" />,
}));

// ── Imports after mocks ────────────────────────────────────────────────────────
import { useTable } from '../CustomTable/useTable';
import LiveGroupsTable from '../LiveGroupsTable.jsx';

// ── Factories ──────────────────────────────────────────────────────────────────
const makeGroup = (overrides = {}) => ({
  channel_group: 1,
  name: 'Sports',
  enabled: true,
  auto_channel_sync: false,
  auto_sync_channel_start: 1,
  auto_sync_channel_end: null,
  custom_properties: {},
  is_stale: false,
  ...overrides,
});

const threeGroups = () => [
  makeGroup({ channel_group: 1, name: 'Arts' }),
  makeGroup({ channel_group: 2, name: 'News' }),
  makeGroup({ channel_group: 3, name: 'Sports' }),
];

// Stands in for the real useTable: keeps selection and expansion state and
// hands the options it received back to the CustomTable stub.
const installUseTableMock = () => {
  vi.mocked(useTable).mockImplementation((opts) => {
    capturedTableOptions = opts;
    const [selectedTableIds, setSelectedTableIds] = React.useState([]);
    const [expandedIds, setExpandedIds] = React.useState([]);
    const selectedTableIdsSet = React.useMemo(
      () => new Set(selectedTableIds),
      [selectedTableIds]
    );
    return {
      ...opts,
      selectedTableIds,
      selectedTableIdsSet,
      setSelectedTableIds,
      expandedIds,
      toggleSelect: (id) =>
        setSelectedTableIds((prev) =>
          prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
        ),
      selectAll: (e) =>
        setSelectedTableIds(e.target.checked ? opts.allRowIds : []),
      toggleExpand: (id) =>
        setExpandedIds((prev) => (prev.includes(id) ? [] : [id])),
    };
  });
};

describe('LiveGroupsTable', () => {
  let handlers;

  beforeEach(() => {
    vi.clearAllMocks();
    capturedTableOptions = null;
    installUseTableMock();
    handlers = {
      onToggleEnabled: vi.fn(),
      onToggleAutoSync: vi.fn(),
      onNumberingModeChange: vi.fn(),
      onConfigure: vi.fn(),
      onApplyGroupChange: vi.fn(),
      onBulkSetEnabled: vi.fn(),
      onBulkSetAutoSync: vi.fn(),
      onBulkConfigure: vi.fn(),
    };
  });

  const tableElement = (groups, extra = {}) => (
    <LiveGroupsTable
      groups={groups}
      groupConflicts={{}}
      overlapsByGroup={new Map()}
      {...handlers}
      {...extra}
    />
  );

  const renderTable = (groups, extra = {}) =>
    render(tableElement(groups, extra));

  const select = (...ids) =>
    ids.forEach((id) => fireEvent.click(screen.getByTestId(`select-${id}`)));

  describe('table setup', () => {
    it('passes one row per group, keyed by channel group id', () => {
      renderTable(threeGroups());
      expect(capturedTableOptions.data.map((r) => r.id)).toEqual([1, 2, 3]);
      expect(capturedTableOptions.allRowIds).toEqual([1, 2, 3]);
    });

    it('keeps the original group object on each row', () => {
      const groups = threeGroups();
      renderTable(groups);
      expect(capturedTableOptions.data[1].group).toBe(groups[1]);
    });

    it('enables row selection', () => {
      renderTable(threeGroups());
      expect(capturedTableOptions.enableRowSelection).toBe(true);
    });

    it('reuses a row wrapper while its group is unchanged', () => {
      const groups = threeGroups();
      const { rerender } = renderTable(groups);
      const before = capturedTableOptions.data;
      rerender(
        tableElement([groups[0], groups[1], { ...groups[2], enabled: false }])
      );
      const after = capturedTableOptions.data;
      expect(after[0]).toBe(before[0]);
      expect(after[1]).toBe(before[1]);
      expect(after[2]).not.toBe(before[2]);
    });
  });

  describe('row content', () => {
    it('renders each group name', () => {
      renderTable(threeGroups());
      expect(screen.getByText('Arts')).toBeInTheDocument();
      expect(screen.getByText('News')).toBeInTheDocument();
      expect(screen.getByText('Sports')).toBeInTheDocument();
    });

    it('toggles a single group from its enabled switch', () => {
      renderTable(threeGroups());
      fireEvent.click(screen.getByLabelText('Enable News'));
      expect(handlers.onToggleEnabled).toHaveBeenCalledWith(2);
    });

    it('toggles auto sync from its row switch', () => {
      renderTable(threeGroups());
      fireEvent.click(screen.getByLabelText('Auto sync News'));
      expect(handlers.onToggleAutoSync).toHaveBeenCalledWith(2);
    });

    it('reflects the enabled and auto sync state in the switches', () => {
      renderTable([
        makeGroup({ enabled: true, auto_channel_sync: true }),
        makeGroup({ channel_group: 2, name: 'News', enabled: false }),
      ]);
      expect(screen.getByLabelText('Enable Sports')).toBeChecked();
      expect(screen.getByLabelText('Auto sync Sports')).toBeChecked();
      expect(screen.getByLabelText('Enable News')).not.toBeChecked();
    });

    it('disables the auto sync switch for a disabled group', () => {
      renderTable([makeGroup({ enabled: false })]);
      expect(screen.getByLabelText('Auto sync Sports')).toBeDisabled();
    });

    it('does not show auto sync as on for a disabled group', () => {
      renderTable([makeGroup({ enabled: false, auto_channel_sync: true })]);
      expect(screen.getByLabelText('Auto sync Sports')).not.toBeChecked();
    });

    it('only shows the configure cog for enabled groups with auto sync on', () => {
      renderTable([
        makeGroup({ channel_group: 1, name: 'Arts', auto_channel_sync: true }),
        makeGroup({ channel_group: 2, name: 'News', auto_channel_sync: false }),
        makeGroup({
          channel_group: 3,
          name: 'Sports',
          enabled: false,
          auto_channel_sync: true,
        }),
      ]);
      expect(screen.getAllByLabelText('Configure group')).toHaveLength(1);
    });

    it('opens the single-group configure from the cog', () => {
      const group = makeGroup({ auto_channel_sync: true });
      renderTable([group]);
      fireEvent.click(screen.getByLabelText('Configure group'));
      expect(handlers.onConfigure).toHaveBeenCalledWith(group);
    });

    it('summarizes numbering and configured options in the row', () => {
      renderTable([
        makeGroup({
          auto_channel_sync: true,
          auto_sync_channel_start: 100,
          auto_sync_channel_end: 199,
          custom_properties: {
            compact_numbering: true,
            channel_sort_order: 'name',
          },
        }),
      ]);
      expect(screen.getByText('Fixed 100-199')).toBeInTheDocument();
      expect(screen.getByText('Sort, Compact')).toBeInTheDocument();
    });

    it('shows dashes when a group has nothing to summarize', () => {
      renderTable([makeGroup()]);
      expect(screen.getAllByText('-')).toHaveLength(2);
    });

    it('shows a range conflict warning for a group with overlaps', () => {
      renderTable([makeGroup({ auto_channel_sync: true })], {
        overlapsByGroup: new Map([[1, [{ name: 'News', start: 1, end: 5 }]]]),
      });
      expect(
        screen.getByLabelText('Range conflict warning')
      ).toBeInTheDocument();
    });

    it('shows a range conflict warning for a channel conflict', () => {
      renderTable([makeGroup({ auto_channel_sync: true })], {
        groupConflicts: { 1: { hasChannelConflict: true } },
      });
      expect(
        screen.getByLabelText('Range conflict warning')
      ).toBeInTheDocument();
    });

    it('shows no warning without a conflict', () => {
      renderTable([makeGroup({ auto_channel_sync: true })]);
      expect(
        screen.queryByLabelText('Range conflict warning')
      ).not.toBeInTheDocument();
    });
  });

  describe('bulk bar', () => {
    it('shows a hint instead of the bulk actions when nothing is selected', () => {
      renderTable(threeGroups());
      expect(
        screen.getByText('Select groups to edit them together')
      ).toBeInTheDocument();
      expect(screen.queryByText('Configure...')).not.toBeInTheDocument();
    });

    it('shows the selection count and bulk actions once a row is selected', () => {
      renderTable(threeGroups());
      select(1);
      expect(screen.getByText('1 selected')).toBeInTheDocument();
      expect(screen.getByText('Enable')).toBeInTheDocument();
      expect(screen.getByText('Disable')).toBeInTheDocument();
      expect(screen.getByText('Auto sync on')).toBeInTheDocument();
      expect(screen.getByText('Auto sync off')).toBeInTheDocument();
      expect(screen.getByText('Configure...')).toBeInTheDocument();
    });

    it('counts every row when all are selected', () => {
      renderTable(threeGroups());
      fireEvent.click(screen.getByTestId('select-all'));
      expect(screen.getByText('3 selected')).toBeInTheDocument();
    });

    it('goes back to the hint when the selection is cleared', () => {
      renderTable(threeGroups());
      const all = screen.getByTestId('select-all');
      fireEvent.click(all);
      fireEvent.click(all);
      expect(
        screen.getByText('Select groups to edit them together')
      ).toBeInTheDocument();
    });

    it('passes the selected ids in visible order to bulk actions', () => {
      renderTable(threeGroups());
      // Select Sports first, then Arts; ids should come back in row order.
      select(3, 1);
      fireEvent.click(screen.getByText('Enable'));
      expect(handlers.onBulkSetEnabled).toHaveBeenCalledWith([1, 3], true);
      fireEvent.click(screen.getByText('Disable'));
      expect(handlers.onBulkSetEnabled).toHaveBeenCalledWith([1, 3], false);
      fireEvent.click(screen.getByText('Auto sync on'));
      expect(handlers.onBulkSetAutoSync).toHaveBeenCalledWith([1, 3], true);
      fireEvent.click(screen.getByText('Auto sync off'));
      expect(handlers.onBulkSetAutoSync).toHaveBeenCalledWith([1, 3], false);
      fireEvent.click(screen.getByText('Configure...'));
      expect(handlers.onBulkConfigure).toHaveBeenCalledWith([1, 3]);
    });

    it('drops selected rows that a filter hides', () => {
      const groups = threeGroups();
      const { rerender } = renderTable(groups);
      select(1, 2);
      expect(screen.getByText('2 selected')).toBeInTheDocument();
      rerender(tableElement([groups[1], groups[2]]));
      expect(screen.getByText('1 selected')).toBeInTheDocument();
      fireEvent.click(screen.getByText('Enable'));
      expect(handlers.onBulkSetEnabled).toHaveBeenCalledWith([2], true);
    });

    it('keeps the selection when the visible rows are unchanged', () => {
      const groups = threeGroups();
      const { rerender } = renderTable(groups);
      select(1, 2);
      rerender(tableElement(groups));
      expect(screen.getByText('2 selected')).toBeInTheDocument();
    });
  });

  describe('expanded row', () => {
    const expand = (id) => fireEvent.click(screen.getByTestId(`expand-${id}`));

    it('is collapsed by default', () => {
      renderTable([makeGroup({ auto_channel_sync: true })]);
      expect(
        screen.queryByTestId('group-expanded-row')
      ).not.toBeInTheDocument();
    });

    it('shows the numbering controls for an auto sync group', () => {
      renderTable([makeGroup({ auto_channel_sync: true })]);
      expand(1);
      expect(screen.getByText('Channel Numbering Mode')).toBeInTheDocument();
      expect(screen.getByTestId('auto-sync-basic')).toBeInTheDocument();
    });

    it('explains how to turn on auto sync when it is off', () => {
      renderTable([makeGroup({ auto_channel_sync: false })]);
      expand(1);
      expect(
        screen.getByText(/Turn on auto sync for this group/)
      ).toBeInTheDocument();
      expect(screen.queryByTestId('auto-sync-basic')).not.toBeInTheDocument();
    });

    it('explains that a disabled group must be enabled first', () => {
      renderTable([makeGroup({ enabled: false, auto_channel_sync: true })]);
      expand(1);
      expect(
        screen.getByText('Enable this group to configure auto sync.')
      ).toBeInTheDocument();
    });

    it('reports a numbering mode change for the group', () => {
      renderTable([makeGroup({ auto_channel_sync: true })]);
      expand(1);
      fireEvent.click(screen.getByTestId('seg-provider'));
      expect(handlers.onNumberingModeChange).toHaveBeenCalledWith(
        1,
        'provider'
      );
    });

    it('explains the range for fixed and provider modes but not next available', () => {
      const { rerender } = renderTable([
        makeGroup({ auto_channel_sync: true }),
      ]);
      expand(1);
      expect(
        screen.getByText('Channels number sequentially from Start - End.')
      ).toBeInTheDocument();
      rerender(
        tableElement([
          makeGroup({
            auto_channel_sync: true,
            custom_properties: { channel_numbering_mode: 'provider' },
          }),
        ])
      );
      expect(
        screen.getByText('Provider numbers; falls back to Start - End.')
      ).toBeInTheDocument();
      rerender(
        tableElement([
          makeGroup({
            auto_channel_sync: true,
            custom_properties: { channel_numbering_mode: 'next_available' },
          }),
        ])
      );
      expect(screen.queryByText(/Start - End/)).not.toBeInTheDocument();
    });

    it('updates the expanded content when the group changes', () => {
      const group = makeGroup({ auto_channel_sync: false });
      const { rerender } = renderTable([group]);
      expand(1);
      expect(
        screen.getByText(/Turn on auto sync for this group/)
      ).toBeInTheDocument();
      act(() => {
        rerender(tableElement([{ ...group, auto_channel_sync: true }]));
      });
      expect(screen.getByTestId('auto-sync-basic')).toBeInTheDocument();
    });
  });
});
