import React, { useEffect, useMemo, useRef } from 'react';
import {
  ActionIcon,
  Box,
  Button,
  Flex,
  Group,
  SegmentedControl,
  Switch,
  Text,
  Tooltip,
} from '@mantine/core';
import { AlertTriangle, Settings as Cog } from 'lucide-react';
import { CustomTable } from './CustomTable';
import { useTable } from './CustomTable/useTable';
import AutoSyncBasic from '../forms/AutoSyncBasic.jsx';
import {
  summarizeAdvancedOptions,
  summarizeNumbering,
} from '../../utils/forms/LiveGroupBulkUtils.js';

const EMPTY_OVERLAPS = Object.freeze([]);
const EMPTY_CONFLICTS = Object.freeze({});

const NUMBERING_MODE_OPTIONS = [
  { value: 'fixed', label: 'Fixed' },
  { value: 'provider', label: 'Provider' },
  { value: 'next_available', label: 'Next Avail' },
];

const NUMBERING_MODE_TOOLTIP = (
  <div>
    <div>
      <strong>Fixed:</strong> Start at a specific number and increment
    </div>
    <div>
      <strong>Provider:</strong> Use channel numbers from the M3U source
    </div>
    <div>
      <strong>Next Available:</strong> Auto-assign starting from 1, skipping
      used numbers
    </div>
  </div>
);

const ExpandedGroupRow = ({
  group,
  hasChannelConflict,
  overlaps,
  onNumberingModeChange,
  onApplyGroupChange,
}) => {
  const showAutoSyncControls = group.auto_channel_sync && group.enabled;
  const numberingMode =
    group.custom_properties?.channel_numbering_mode || 'fixed';

  return (
    <Box
      className="tr"
      style={{ display: 'flex', width: '100%' }}
      data-testid="group-expanded-row"
    >
      <Box style={{ padding: '8px 16px 12px 64px', width: '100%' }}>
        {!showAutoSyncControls ? (
          <Text size="xs" c="dimmed">
            {group.enabled
              ? 'Turn on auto sync for this group to set channel numbering.'
              : 'Enable this group to configure auto sync.'}
          </Text>
        ) : (
          <Flex gap="lg" align="flex-start" wrap="wrap">
            <Box style={{ width: 280, maxWidth: '100%' }}>
              <Tooltip
                label={NUMBERING_MODE_TOOLTIP}
                withArrow
                multiline
                w={280}
                openDelay={500}
              >
                <Box>
                  <Text size="xs" mb={6}>
                    Channel Numbering Mode
                  </Text>
                  <SegmentedControl
                    value={numberingMode}
                    onChange={(value) =>
                      onNumberingModeChange(group.channel_group, value)
                    }
                    data={NUMBERING_MODE_OPTIONS}
                    size="xs"
                    fullWidth
                  />
                </Box>
              </Tooltip>
              {numberingMode !== 'next_available' && (
                <Text size="xs" c="dimmed" mt={4}>
                  {numberingMode === 'provider'
                    ? 'Provider numbers; falls back to Start - End.'
                    : 'Channels number sequentially from Start - End.'}
                </Text>
              )}
            </Box>
            <Box style={{ width: 320, maxWidth: '100%' }}>
              <AutoSyncBasic
                group={group}
                overlaps={overlaps}
                groupConflicts={
                  hasChannelConflict
                    ? { [group.channel_group]: { hasChannelConflict: true } }
                    : EMPTY_CONFLICTS
                }
                onApplyGroupChange={onApplyGroupChange}
              />
            </Box>
          </Flex>
        )}
      </Box>
    </Box>
  );
};

const LiveGroupsTable = ({
  groups,
  groupConflicts,
  overlapsByGroup,
  onToggleEnabled,
  onToggleAutoSync,
  onNumberingModeChange,
  onConfigure,
  onApplyGroupChange,
  onBulkSetEnabled,
  onBulkSetAutoSync,
  onBulkConfigure,
}) => {
  // Wrapper rows keep the original group state objects untouched (the
  // table needs an `id`, and the group's own `id` is a different thing).
  // Wrappers are reused while their inputs are identical so the table's
  // memoized rows only re-render when something about them changed.
  const wrapperCacheRef = useRef(new Map());
  const data = useMemo(() => {
    const cache = wrapperCacheRef.current;
    const next = new Map();
    const rows = groups.map((group) => {
      const hasChannelConflict =
        !!groupConflicts[group.channel_group]?.hasChannelConflict;
      const overlaps =
        overlapsByGroup.get(group.channel_group) || EMPTY_OVERLAPS;
      const cached = cache.get(group.channel_group);
      const wrapper =
        cached &&
        cached.group === group &&
        cached.hasChannelConflict === hasChannelConflict &&
        cached.overlaps === overlaps
          ? cached
          : {
              id: group.channel_group,
              group,
              hasChannelConflict,
              overlaps,
            };
      next.set(group.channel_group, wrapper);
      return wrapper;
    });
    wrapperCacheRef.current = next;
    return rows;
  }, [groups, groupConflicts, overlapsByGroup]);

  const allRowIds = useMemo(() => data.map((row) => row.id), [data]);

  const columns = useMemo(
    () => [
      { id: 'expand', size: 28, enableResizing: false },
      { id: 'select', size: 30, enableResizing: false },
      {
        id: 'enabled',
        header: 'Enabled',
        size: 76,
        enableResizing: false,
        cell: ({ row }) => {
          const { group } = row.original;
          return (
            <Switch
              size="xs"
              checked={!!group.enabled}
              onChange={() => onToggleEnabled(group.channel_group)}
              aria-label={`Enable ${group.name}`}
            />
          );
        },
      },
      {
        id: 'name',
        header: 'Group',
        size: 200,
        minSize: 120,
        grow: true,
        enableResizing: false,
        cell: ({ row }) => {
          const { group } = row.original;
          const stale = group.enabled && group.is_stale;
          return (
            <Tooltip
              label="This group was not seen in the last M3U refresh and will be deleted after the retention period expires"
              disabled={!stale}
              multiline
              w={240}
              withArrow
            >
              <Text
                size="sm"
                truncate
                c={stale ? 'orange' : group.enabled ? undefined : 'dimmed'}
              >
                {group.name}
              </Text>
            </Tooltip>
          );
        },
      },
      {
        id: 'auto_sync',
        header: 'Auto sync',
        size: 96,
        enableResizing: false,
        cell: ({ row }) => {
          const { group } = row.original;
          return (
            <Switch
              size="xs"
              checked={!!group.auto_channel_sync && !!group.enabled}
              disabled={!group.enabled}
              onChange={() => onToggleAutoSync(group.channel_group)}
              aria-label={`Auto sync ${group.name}`}
            />
          );
        },
      },
      {
        id: 'numbering',
        header: 'Numbering',
        size: 150,
        enableResizing: false,
        cell: ({ row }) => {
          const { group, hasChannelConflict, overlaps } = row.original;
          const summary = summarizeNumbering(group);
          const warn =
            group.enabled && (hasChannelConflict || overlaps.length > 0);
          return (
            <Group gap={6} wrap="nowrap">
              <Text size="xs" c={summary ? undefined : 'dimmed'} truncate>
                {summary || '-'}
              </Text>
              {warn && (
                <Tooltip
                  label="Range conflict. Expand the row for details."
                  withArrow
                >
                  <AlertTriangle
                    size={14}
                    color="var(--mantine-color-yellow-6)"
                    aria-label="Range conflict warning"
                  />
                </Tooltip>
              )}
            </Group>
          );
        },
      },
      {
        id: 'options',
        header: 'Options',
        size: 160,
        minSize: 80,
        grow: true,
        enableResizing: false,
        cell: ({ row }) => {
          const labels = summarizeAdvancedOptions(row.original.group);
          return (
            <Text size="xs" c="dimmed" truncate title={labels.join(', ')}>
              {labels.length ? labels.join(', ') : '-'}
            </Text>
          );
        },
      },
      {
        id: 'actions',
        size: 40,
        enableResizing: false,
        cell: ({ row }) => {
          const { group } = row.original;
          if (!(group.auto_channel_sync && group.enabled)) return null;
          return (
            <Tooltip
              label="Configure advanced options for this group"
              withArrow
            >
              <ActionIcon
                variant="subtle"
                size="sm"
                onClick={() => onConfigure(group)}
                aria-label="Configure group"
              >
                <Cog size={14} />
              </ActionIcon>
            </Tooltip>
          );
        },
      },
    ],
    [onToggleEnabled, onToggleAutoSync, onConfigure]
  );

  const table = useTable({
    data,
    columns,
    allRowIds,
    tableId: 'live-groups-table',
    enableRowSelection: true,
    expandedRowRenderer: ({ row }) => {
      const { group, hasChannelConflict, overlaps } = row.original;
      return (
        <ExpandedGroupRow
          key={row.id}
          group={group}
          hasChannelConflict={hasChannelConflict}
          overlaps={overlaps}
          onNumberingModeChange={onNumberingModeChange}
          onApplyGroupChange={onApplyGroupChange}
        />
      );
    },
  });

  // A filter change can hide rows that were selected; drop them so the bulk
  // bar never acts on groups the user can't see.
  const { setSelectedTableIds } = table;
  useEffect(() => {
    const visible = new Set(allRowIds);
    setSelectedTableIds((prev) =>
      prev.every((id) => visible.has(id))
        ? prev
        : prev.filter((id) => visible.has(id))
    );
  }, [allRowIds, setSelectedTableIds]);

  // Bulk actions run in the order the rows are shown, not click order, so
  // auto sync starts follow the visible list.
  const selectedSet = table.selectedTableIdsSet;
  const selectedIds = useMemo(
    () => allRowIds.filter((id) => selectedSet.has(id)),
    [allRowIds, selectedSet]
  );
  const selectedCount = selectedIds.length;

  return (
    <>
      <Flex
        align="center"
        gap="xs"
        wrap="wrap"
        style={{ minHeight: 34 }}
        data-testid="group-bulk-bar"
      >
        {selectedCount === 0 ? (
          <Text size="xs" c="dimmed">
            Select groups to edit them together
          </Text>
        ) : (
          <>
            <Text size="sm" fw={500} mr={4}>
              {selectedCount} selected
            </Text>
            <Button
              variant="default"
              size="xs"
              onClick={() => onBulkSetEnabled(selectedIds, true)}
            >
              Enable
            </Button>
            <Button
              variant="default"
              size="xs"
              onClick={() => onBulkSetEnabled(selectedIds, false)}
            >
              Disable
            </Button>
            <Tooltip
              label="Applies to the selected groups that are enabled"
              withArrow
            >
              <Button
                variant="default"
                size="xs"
                onClick={() => onBulkSetAutoSync(selectedIds, true)}
              >
                Auto sync on
              </Button>
            </Tooltip>
            <Button
              variant="default"
              size="xs"
              onClick={() => onBulkSetAutoSync(selectedIds, false)}
            >
              Auto sync off
            </Button>
            <Button
              variant="filled"
              color="blue"
              size="xs"
              onClick={() => onBulkConfigure(selectedIds)}
            >
              Configure...
            </Button>
          </>
        )}
      </Flex>
      <Box style={{ maxHeight: 'calc(50vh - 80px)', overflowY: 'auto' }}>
        <CustomTable table={table} />
      </Box>
    </>
  );
};

export default LiveGroupsTable;
