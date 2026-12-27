import { describe, it, expect, vi } from 'vitest';
import {
  setGroupAutoSync,
  setGroupsAutoSync,
  setGroupsEnabled,
  summarizeAdvancedOptions,
  summarizeNumbering,
} from '../LiveGroupBulkUtils.js';

vi.mock('../../../api.js', () => ({ default: {} }));

const makeGroup = (overrides = {}) => ({
  channel_group: 1,
  name: 'Sports',
  enabled: true,
  auto_channel_sync: false,
  auto_sync_channel_start: 1,
  auto_sync_channel_end: null,
  custom_properties: {},
  ...overrides,
});

describe('liveGroupBulkUtils', () => {
  describe('setGroupAutoSync', () => {
    it('turns auto sync on for the target group only', () => {
      const states = [
        makeGroup({ channel_group: 1 }),
        makeGroup({ channel_group: 2 }),
      ];
      const next = setGroupAutoSync(states, 1, true);
      expect(next[0].auto_channel_sync).toBe(true);
      expect(next[1]).toBe(states[1]);
    });

    it('starts after the other groups ranges when turning on', () => {
      const states = [
        makeGroup({
          channel_group: 1,
          auto_channel_sync: true,
          auto_sync_channel_start: 100,
          auto_sync_channel_end: 199,
        }),
        makeGroup({ channel_group: 2 }),
      ];
      expect(setGroupAutoSync(states, 2, true)[1].auto_sync_channel_start).toBe(
        200
      );
    });

    it('keeps a start the user already raised above 1', () => {
      const states = [makeGroup({ auto_sync_channel_start: 500 })];
      expect(setGroupAutoSync(states, 1, true)[0].auto_sync_channel_start).toBe(
        500
      );
    });

    it('leaves the start untouched when turning off', () => {
      const states = [
        makeGroup({ auto_channel_sync: true, auto_sync_channel_start: 7 }),
      ];
      const next = setGroupAutoSync(states, 1, false);
      expect(next[0].auto_channel_sync).toBe(false);
      expect(next[0].auto_sync_channel_start).toBe(7);
    });
  });

  describe('setGroupsEnabled', () => {
    it('updates only the listed groups', () => {
      const states = [
        makeGroup({ channel_group: 1, enabled: false }),
        makeGroup({ channel_group: 2, enabled: false }),
      ];
      const next = setGroupsEnabled(states, [1], true);
      expect(next[0].enabled).toBe(true);
      expect(next[1]).toBe(states[1]);
    });

    it('keeps object identity for groups that already match', () => {
      const states = [makeGroup({ enabled: true })];
      expect(setGroupsEnabled(states, [1], true)[0]).toBe(states[0]);
    });
  });

  describe('setGroupsAutoSync', () => {
    it('skips disabled groups when turning on', () => {
      const states = [
        makeGroup({ channel_group: 1, enabled: false }),
        makeGroup({ channel_group: 2, enabled: true }),
      ];
      const next = setGroupsAutoSync(states, [1, 2], true);
      expect(next[0].auto_channel_sync).toBe(false);
      expect(next[1].auto_channel_sync).toBe(true);
    });

    it('gives each group a start after the previous one', () => {
      const states = [
        makeGroup({ channel_group: 1 }),
        makeGroup({ channel_group: 2 }),
        makeGroup({ channel_group: 3 }),
      ];
      const next = setGroupsAutoSync(states, [1, 2, 3], true);
      const starts = next.map((g) => g.auto_sync_channel_start);
      expect(new Set(starts).size).toBe(3);
      expect(starts).toEqual([...starts].sort((a, b) => a - b));
    });

    it('turns auto sync off for the selected groups', () => {
      const states = [
        makeGroup({ channel_group: 1, auto_channel_sync: true }),
        makeGroup({ channel_group: 2, auto_channel_sync: true }),
      ];
      const next = setGroupsAutoSync(states, [1], false);
      expect(next[0].auto_channel_sync).toBe(false);
      expect(next[1].auto_channel_sync).toBe(true);
    });
  });

  describe('summarizeNumbering', () => {
    it('is empty when auto sync is off or the group is disabled', () => {
      expect(summarizeNumbering(makeGroup())).toBe('');
      expect(
        summarizeNumbering(makeGroup({ enabled: false, auto_channel_sync: true }))
      ).toBe('');
    });

    it('shows a fixed range', () => {
      expect(
        summarizeNumbering(
          makeGroup({
            auto_channel_sync: true,
            auto_sync_channel_start: 100,
            auto_sync_channel_end: 199,
          })
        )
      ).toBe('Fixed 100-199');
    });

    it('shows an open-ended fixed range', () => {
      expect(
        summarizeNumbering(
          makeGroup({ auto_channel_sync: true, auto_sync_channel_start: 100 })
        )
      ).toBe('Fixed 100+');
    });

    it('shows the provider fallback start', () => {
      expect(
        summarizeNumbering(
          makeGroup({
            auto_channel_sync: true,
            custom_properties: {
              channel_numbering_mode: 'provider',
              channel_numbering_fallback: 900,
            },
          })
        )
      ).toBe('Provider 900+');
    });

    it('shows next available without a range', () => {
      expect(
        summarizeNumbering(
          makeGroup({
            auto_channel_sync: true,
            custom_properties: { channel_numbering_mode: 'next_available' },
          })
        )
      ).toBe('Next avail');
    });
  });

  describe('summarizeAdvancedOptions', () => {
    it('is empty with no options', () => {
      expect(summarizeAdvancedOptions(makeGroup())).toEqual([]);
    });

    it('lists the configured options in a stable order', () => {
      const group = makeGroup({
        custom_properties: {
          name_regex_pattern: 'x',
          custom_epg_id: 3,
          channel_profile_ids: [1, 2],
          channel_sort_order: 'name',
          compact_numbering: true,
        },
      });
      expect(summarizeAdvancedOptions(group)).toEqual([
        'Rename',
        'EPG',
        '2 profiles',
        'Sort',
        'Compact',
      ]);
    });

    it('labels the no-profiles setting and a single profile', () => {
      expect(
        summarizeAdvancedOptions(
          makeGroup({
            custom_properties: { skip_channel_profile_memberships: true },
          })
        )
      ).toEqual(['No profiles']);
      expect(
        summarizeAdvancedOptions(
          makeGroup({ custom_properties: { channel_profile_ids: [4] } })
        )
      ).toEqual(['1 profile']);
    });

    it('counts a dummy EPG and filters', () => {
      expect(
        summarizeAdvancedOptions(
          makeGroup({
            custom_properties: {
              force_dummy_epg: true,
              name_match_exclude_regex: 'TEST',
            },
          })
        )
      ).toEqual(['Filter', 'EPG']);
    });
  });
});
