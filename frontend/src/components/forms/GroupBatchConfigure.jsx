// Bulk version of the per-group Configure modal. Every field starts at
// "(no change)" so only what the user touches is written to the selected
// groups. Fields that only make sense for a single group (name transforms,
// numbering ranges) are left to the per-group form.
import React, { useEffect, useMemo, useState } from 'react';
import {
  Button,
  Checkbox,
  Divider,
  Flex,
  Group,
  Modal,
  MultiSelect,
  Select,
  Stack,
  Text,
} from '@mantine/core';
import useChannelsStore from '../../store/channels';
import { getEpgSourceData } from '../../utils/forms/AutoSyncAdvancedUtils.js';
import {
  DEFAULT_VALUE,
  INITIAL_BATCH_VALUES,
  NO_CHANGE,
  getBatchChangeLabels,
} from '../../utils/forms/GroupBatchConfigureUtils.js';

const NO_CHANGE_OPTION = { value: NO_CHANGE, label: '(no change)' };

const SectionDivider = ({ label }) => (
  <Divider
    label={
      <Text size="sm" fw={600} c="gray.3">
        {label}
      </Text>
    }
    labelPosition="left"
    size="sm"
    color="gray.6"
  />
);

const GroupBatchConfigure = ({
  opened,
  groupCount,
  onClose,
  onApply,
  epgSources,
  channelGroups,
  streamProfiles,
  channelLogos,
  logosLoading,
  ensureLogosLoaded,
}) => {
  const profiles = useChannelsStore((s) => s.profiles);
  const [values, setValues] = useState(INITIAL_BATCH_VALUES);

  // Start clean each time the form opens.
  useEffect(() => {
    if (opened) {
      setValues(INITIAL_BATCH_VALUES);
      ensureLogosLoaded?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [opened]);

  const set = (patch) => setValues((prev) => ({ ...prev, ...patch }));

  const epgOptions = useMemo(
    () => [
      NO_CHANGE_OPTION,
      { value: DEFAULT_VALUE, label: 'Auto-match (default)' },
      ...getEpgSourceData(epgSources || []),
    ],
    [epgSources]
  );

  const groupOptions = useMemo(
    () => [
      NO_CHANGE_OPTION,
      { value: DEFAULT_VALUE, label: 'Source group (default)' },
      ...Object.values(channelGroups || {}).map((g) => ({
        value: g.id.toString(),
        label: g.name,
      })),
    ],
    [channelGroups]
  );

  const streamProfileOptions = useMemo(
    () => [
      NO_CHANGE_OPTION,
      { value: DEFAULT_VALUE, label: 'Account default' },
      ...(streamProfiles || []).map((p) => ({
        value: p.id.toString(),
        label: p.name,
      })),
    ],
    [streamProfiles]
  );

  const logoOptions = useMemo(
    () => [
      NO_CHANGE_OPTION,
      { value: DEFAULT_VALUE, label: 'Stream logo (default)' },
      ...Object.values(channelLogos || {}).map((l) => ({
        value: l.id.toString(),
        label: l.name || `Logo ${l.id}`,
      })),
    ],
    [channelLogos]
  );

  const profileOptions = useMemo(
    () =>
      Object.values(profiles || {}).map((p) => ({
        value: p.id.toString(),
        label: p.name,
      })),
    [profiles]
  );

  const changeLabels = getBatchChangeLabels(values);
  const hasChanges = changeLabels.length > 0;
  const sortChanged =
    values.sortOrder !== NO_CHANGE && values.sortOrder !== DEFAULT_VALUE;

  return (
    <Modal
      opened={opened}
      onClose={onClose}
      withCloseButton={false}
      size="lg"
      title={
        <Group gap="xs">
          <Text fw={600}>
            Configure {groupCount} {groupCount === 1 ? 'group' : 'groups'}
          </Text>
        </Group>
      }
      styles={{ content: { '--mantine-color-body': '#27272A' } }}
    >
      <Stack gap="md">
        <Text size="sm" c="dimmed">
          Only the fields you change are applied. Everything else stays as it is
          on each group. Name transforms and numbering ranges are set per group.
        </Text>

        <Stack gap="sm">
          <SectionDivider label="Numbering" />
          <Select
            label="Channel numbering mode"
            value={values.numberingMode}
            onChange={(v) => set({ numberingMode: v ?? NO_CHANGE })}
            data={[
              NO_CHANGE_OPTION,
              { value: 'fixed', label: 'Fixed' },
              { value: 'provider', label: 'Provider' },
              { value: 'next_available', label: 'Next available' },
            ]}
            allowDeselect={false}
            size="xs"
          />
          <Select
            label="Compact numbering"
            description="Numbers shift on hide/unhide. Pin a number with a channel number override."
            value={values.compactNumbering}
            onChange={(v) => set({ compactNumbering: v ?? NO_CHANGE })}
            data={[
              NO_CHANGE_OPTION,
              { value: 'on', label: 'On' },
              { value: 'off', label: 'Off (default)' },
            ]}
            allowDeselect={false}
            size="xs"
          />
        </Stack>

        <Stack gap="sm">
          <SectionDivider label="EPG & Logo" />
          <Flex gap="xs">
            <Select
              label="EPG source"
              value={values.epg}
              onChange={(v) => set({ epg: v ?? NO_CHANGE })}
              data={epgOptions}
              allowDeselect={false}
              searchable
              size="xs"
              style={{ flex: 1 }}
            />
            <Select
              label="Custom logo"
              value={values.logo}
              onChange={(v) => set({ logo: v ?? NO_CHANGE })}
              data={logoOptions}
              allowDeselect={false}
              searchable
              limit={100}
              nothingFoundMessage={logosLoading ? 'Loading...' : 'No logos'}
              size="xs"
              style={{ flex: 1 }}
            />
          </Flex>
        </Stack>

        <Stack gap="sm">
          <SectionDivider label="Channel Assignment" />
          <Flex gap="xs" align="flex-start">
            <Select
              label="Override channel group"
              value={values.groupOverride}
              onChange={(v) => set({ groupOverride: v ?? NO_CHANGE })}
              data={groupOptions}
              allowDeselect={false}
              searchable
              size="xs"
              style={{ flex: 1 }}
            />
            <Select
              label="Stream profile"
              value={values.streamProfile}
              onChange={(v) => set({ streamProfile: v ?? NO_CHANGE })}
              data={streamProfileOptions}
              allowDeselect={false}
              searchable
              size="xs"
              style={{ flex: 1 }}
            />
          </Flex>
          <Flex gap="xs" align="flex-start">
            <Stack gap={6} style={{ flex: 1 }}>
              <Select
                label="Channel profiles"
                value={values.profileMode}
                onChange={(v) =>
                  set({ profileMode: v ?? NO_CHANGE, profileIds: [] })
                }
                data={[
                  NO_CHANGE_OPTION,
                  { value: 'all', label: 'All profiles (default)' },
                  { value: 'none', label: 'No profiles' },
                  { value: 'specific', label: 'Specific profiles...' },
                ]}
                allowDeselect={false}
                size="xs"
              />
              {values.profileMode === 'specific' && (
                <MultiSelect
                  placeholder="Select profiles"
                  value={values.profileIds}
                  onChange={(ids) => set({ profileIds: ids })}
                  data={profileOptions}
                  searchable
                  clearable
                  size="xs"
                  aria-label="Channel profiles"
                />
              )}
            </Stack>
            <Stack gap={6} style={{ flex: 1 }}>
              <Select
                label="Channel sort order"
                value={values.sortOrder}
                onChange={(v) => set({ sortOrder: v ?? NO_CHANGE })}
                data={[
                  NO_CHANGE_OPTION,
                  { value: DEFAULT_VALUE, label: 'Provider order (default)' },
                  { value: 'name', label: 'Name' },
                  { value: 'tvg_id', label: 'TVG ID' },
                  { value: 'updated_at', label: 'Updated at' },
                ]}
                allowDeselect={false}
                size="xs"
              />
              {sortChanged && (
                <Checkbox
                  label="Reverse sort order"
                  checked={values.sortReverse}
                  onChange={(e) =>
                    set({ sortReverse: e.currentTarget.checked })
                  }
                  size="xs"
                />
              )}
            </Stack>
          </Flex>
        </Stack>

        <Group justify="space-between" mt="xs" align="center">
          <Text size="xs" c="dimmed" style={{ flex: 1 }}>
            {hasChanges
              ? `Changing: ${changeLabels.join(', ')}`
              : 'No changes selected'}
          </Text>
          <Group gap="xs">
            <Button variant="default" size="xs" onClick={onClose}>
              Cancel
            </Button>
            <Button
              variant="filled"
              color="blue"
              size="xs"
              disabled={!hasChanges}
              onClick={() => onApply(values)}
            >
              Apply to {groupCount} {groupCount === 1 ? 'group' : 'groups'}
            </Button>
          </Group>
        </Group>
      </Stack>
    </Modal>
  );
};

export default GroupBatchConfigure;
