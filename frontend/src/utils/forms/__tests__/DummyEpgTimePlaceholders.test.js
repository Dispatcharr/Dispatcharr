import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';

import { buildTimePlaceholders } from '../DummyEpgUtils.js';

// Real time zone data on purpose: these cover clock changes and browser zones.
const EASTERN = 'US/Eastern';

const build = (time, date = {}, output = '', duration = 180) =>
  buildTimePlaceholders(time, date, EASTERN, output, duration);

describe('buildTimePlaceholders', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-30T18:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  describe.each(['UTC', 'America/New_York', 'Europe/Berlin'])(
    'with the browser in %s',
    (browserZone) => {
      beforeEach(() => {
        vi.stubEnv('TZ', browserZone);
        // Fails loudly if the runner ever ignores the zone change.
        expect(Intl.DateTimeFormat().resolvedOptions().timeZone).toBe(
          browserZone
        );
      });

      it('keeps the date from the name', () => {
        expect(
          build({ hour: '8', ampm: 'PM' }, { month: 'June', day: '10' })
        ).toMatchObject({ date: '2027-06-10', starttime: '8 PM' });
      });

      it.each([
        ['spring forward', { month: '3', day: '14' }, '12 AM'],
        ['fall back', { month: '11', day: '1', year: '2026' }, '1 AM'],
      ])('converts correctly on the %s day', (_label, date, expected) => {
        expect(
          build({ hour: '8', ampm: 'PM' }, date, 'Europe/London').starttime
        ).toBe(expected);
      });
    }
  );

  it.each([
    ['11', '1', '12', '12 AM', '2 AM'],
    ['3', '14', '1', '1 AM', '5 AM'],
    ['3', '14', '2', '3 AM', '6 AM'],
  ])(
    'ends at the real clock time across a change (%s/%s %s AM)',
    (month, day, hour, starttime, endtime) => {
      const year = month === '11' ? '2026' : '2027';
      expect(build({ hour, ampm: 'AM' }, { month, day, year })).toMatchObject({
        starttime,
        endtime,
      });
    }
  );

  it.each([
    ['the next year for a January date in December', {}, 2027],
    ['a two-digit year as 20xx', { year: '26' }, 2026],
    ['the year given in the name', { year: '2031' }, 2031],
  ])('uses %s', (_label, extra, year) => {
    expect(build({ hour: '9' }, { month: '1', day: '2', ...extra }).year).toBe(
      year
    );
  });

  it('uses a year that has the leap day', () => {
    vi.setSystemTime(new Date('2027-12-28T18:00:00Z'));

    expect(build({ hour: '9' }, { month: '2', day: '29' }).date).toBe(
      '2028-02-29'
    );
  });

  it('falls back to today for a date that does not exist', () => {
    expect(build({ hour: '9' }, { month: '2', day: '30' }).date).toBe(
      '2026-12-30'
    );
  });

  it('reads a 24-hour time with a redundant PM suffix', () => {
    expect(build({ hour: '19', ampm: 'PM' }).starttime).toBe('7 PM');
  });

  it('returns nothing for a time that does not exist', () => {
    expect(build({ hour: '7', minute: '75' })).toEqual({});
  });

  it('uses the default length for a duration of zero', () => {
    expect(build({ hour: '9' }, {}, '', 0).endtime).toBe('12 PM');
  });
});
