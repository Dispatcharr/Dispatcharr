import { describe, it, expect } from 'vitest';
import {
  DEFAULT_VALUE,
  INITIAL_BATCH_VALUES,
  NO_CHANGE,
  applyBatchValues,
  getBatchChangeLabels,
  hasBatchChanges,
} from '../GroupBatchConfigureUtils.js';

const makeGroup = (cp = {}) => ({
  channel_group: 1,
  name: 'Sports',
  auto_sync_channel_start: 100,
  custom_properties: cp,
});

const values = (patch) => ({ ...INITIAL_BATCH_VALUES, ...patch });

describe('groupBatchConfigureUtils', () => {
  describe('hasBatchChanges / getBatchChangeLabels', () => {
    it('reports no changes for the initial values', () => {
      expect(hasBatchChanges(INITIAL_BATCH_VALUES)).toBe(false);
      expect(getBatchChangeLabels(INITIAL_BATCH_VALUES)).toEqual([]);
    });

    it('lists each changed field in form order', () => {
      const labels = getBatchChangeLabels(
        values({
          streamProfile: '2',
          profileMode: 'none',
          numberingMode: 'fixed',
        })
      );
      expect(labels).toEqual([
        'Numbering mode',
        'Channel profiles',
        'Stream profile',
      ]);
    });

    it('ignores specific profiles with nothing selected', () => {
      expect(
        hasBatchChanges(values({ profileMode: 'specific', profileIds: [] }))
      ).toBe(false);
      expect(
        hasBatchChanges(values({ profileMode: 'specific', profileIds: ['1'] }))
      ).toBe(true);
    });

    it('treats resetting to default as a change', () => {
      expect(hasBatchChanges(values({ epg: DEFAULT_VALUE }))).toBe(true);
    });
  });

  describe('applyBatchValues', () => {
    it('returns an equivalent group when nothing changed', () => {
      const group = makeGroup({ stream_profile_id: 3 });
      const next = applyBatchValues(group, INITIAL_BATCH_VALUES);
      expect(next).toEqual(group);
      expect(next).not.toBe(group);
    });

    it('does not mutate the original custom_properties', () => {
      const group = makeGroup({ stream_profile_id: 3 });
      applyBatchValues(group, values({ streamProfile: DEFAULT_VALUE }));
      expect(group.custom_properties.stream_profile_id).toBe(3);
    });

    it('keeps top-level fields such as the numbering range', () => {
      const next = applyBatchValues(
        makeGroup(),
        values({ numberingMode: 'provider' })
      );
      expect(next.auto_sync_channel_start).toBe(100);
      expect(next.custom_properties.channel_numbering_mode).toBe('provider');
    });

    describe('epg', () => {
      it('sets a specific source and clears dummy flags', () => {
        const next = applyBatchValues(
          makeGroup({ force_dummy_epg: true, force_epg_selected: true }),
          values({ epg: '12' })
        );
        expect(next.custom_properties).toEqual({ custom_epg_id: 12 });
      });

      it('sets the no-EPG (dummy) option', () => {
        const next = applyBatchValues(
          makeGroup({ custom_epg_id: 5 }),
          values({ epg: '0' })
        );
        expect(next.custom_properties).toEqual({ force_dummy_epg: true });
      });

      it('clears back to auto-match', () => {
        const next = applyBatchValues(
          makeGroup({ custom_epg_id: 5 }),
          values({ epg: DEFAULT_VALUE })
        );
        expect(next.custom_properties).toEqual({});
      });
    });

    describe('channel profiles', () => {
      it('sets specific profile ids as integers', () => {
        const next = applyBatchValues(
          makeGroup({ skip_channel_profile_memberships: true }),
          values({ profileMode: 'specific', profileIds: ['1', '3'] })
        );
        expect(next.custom_properties).toEqual({ channel_profile_ids: [1, 3] });
      });

      it('sets no profiles', () => {
        const next = applyBatchValues(
          makeGroup({ channel_profile_ids: [1] }),
          values({ profileMode: 'none' })
        );
        expect(next.custom_properties).toEqual({
          skip_channel_profile_memberships: true,
        });
      });

      it('resets to all profiles', () => {
        const next = applyBatchValues(
          makeGroup({ channel_profile_ids: [1] }),
          values({ profileMode: 'all' })
        );
        expect(next.custom_properties).toEqual({});
      });

      it('leaves profiles alone for specific with none selected', () => {
        const next = applyBatchValues(
          makeGroup({ channel_profile_ids: [9] }),
          values({ profileMode: 'specific', profileIds: [] })
        );
        expect(next.custom_properties).toEqual({ channel_profile_ids: [9] });
      });
    });

    describe('single value fields', () => {
      it('sets and clears the logo', () => {
        const set = applyBatchValues(makeGroup(), values({ logo: '8' }));
        expect(set.custom_properties.custom_logo_id).toBe(8);
        const cleared = applyBatchValues(
          makeGroup({ custom_logo_id: 8 }),
          values({ logo: DEFAULT_VALUE })
        );
        expect(cleared.custom_properties).toEqual({});
      });

      it('sets and clears the override group', () => {
        const set = applyBatchValues(makeGroup(), values({ groupOverride: '4' }));
        expect(set.custom_properties.group_override).toBe(4);
        const cleared = applyBatchValues(
          makeGroup({ group_override: 4 }),
          values({ groupOverride: DEFAULT_VALUE })
        );
        expect(cleared.custom_properties).toEqual({});
      });

      it('sets and clears the stream profile', () => {
        const set = applyBatchValues(makeGroup(), values({ streamProfile: '2' }));
        expect(set.custom_properties.stream_profile_id).toBe(2);
        const cleared = applyBatchValues(
          makeGroup({ stream_profile_id: 2 }),
          values({ streamProfile: DEFAULT_VALUE })
        );
        expect(cleared.custom_properties).toEqual({});
      });
    });

    describe('sort order', () => {
      it('sets the order with the reverse flag', () => {
        const next = applyBatchValues(
          makeGroup(),
          values({ sortOrder: 'name', sortReverse: true })
        );
        expect(next.custom_properties).toEqual({
          channel_sort_order: 'name',
          channel_sort_reverse: true,
        });
      });

      it('clears both keys when reset to default', () => {
        const next = applyBatchValues(
          makeGroup({ channel_sort_order: 'name', channel_sort_reverse: true }),
          values({ sortOrder: DEFAULT_VALUE })
        );
        expect(next.custom_properties).toEqual({});
      });
    });

    describe('compact numbering', () => {
      it('turns on and off', () => {
        const on = applyBatchValues(
          makeGroup(),
          values({ compactNumbering: 'on' })
        );
        expect(on.custom_properties.compact_numbering).toBe(true);
        const off = applyBatchValues(
          makeGroup({ compact_numbering: true }),
          values({ compactNumbering: 'off' })
        );
        expect(off.custom_properties).toEqual({});
      });
    });

    it('only touches fields that changed', () => {
      const group = makeGroup({
        custom_epg_id: 5,
        channel_profile_ids: [1],
        name_regex_pattern: 'x',
      });
      const next = applyBatchValues(group, values({ streamProfile: '2' }));
      expect(next.custom_properties).toEqual({
        custom_epg_id: 5,
        channel_profile_ids: [1],
        name_regex_pattern: 'x',
        stream_profile_id: 2,
      });
      expect(NO_CHANGE).toBeTruthy();
    });
  });
});