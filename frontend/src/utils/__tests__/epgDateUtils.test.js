import { describe, it, expect } from 'vitest';
import { formatEpgDate } from '../epgDateUtils';

describe('formatEpgDate', () => {
  describe('XMLTV dates', () => {
    it('formats a compact date', () => {
      expect(formatEpgDate('20240111')).toBe('Jan 11, 2024');
    });

    it('formats a compact timestamp as its date', () => {
      expect(formatEpgDate('20260217000000')).toBe('Feb 17, 2026');
    });

    it('ignores the time and timezone so the date is never shifted', () => {
      expect(formatEpgDate('20060112060000 +0000')).toBe('Jan 12, 2006');
      expect(formatEpgDate('20260217235959 -0800')).toBe('Feb 17, 2026');
      expect(formatEpgDate('20260217000000 +1300')).toBe('Feb 17, 2026');
      expect(formatEpgDate('20251115 BST')).toBe('Nov 15, 2025');
    });

    it('shows a bare year as the year', () => {
      expect(formatEpgDate('2024')).toBe('2024');
      expect(formatEpgDate('2006 +0000')).toBe('2006');
    });

    it('shows a year and month as month and year', () => {
      expect(formatEpgDate('202511')).toBe('Nov 2025');
    });
  });

  describe('dashed dates written before dates were kept in XMLTV form', () => {
    it('formats a dashed date', () => {
      expect(formatEpgDate('2013-07-04')).toBe('Jul 4, 2013');
    });

    it('formats a dashed datetime as its date', () => {
      expect(formatEpgDate('2024-01-11 00:00:00')).toBe('Jan 11, 2024');
      expect(formatEpgDate('2024-01-11T20:30:00Z')).toBe('Jan 11, 2024');
    });
  });

  describe('format', () => {
    it('uses the supplied date format', () => {
      expect(formatEpgDate('20240111', 'D MMM YYYY')).toBe('11 Jan 2024');
      expect(formatEpgDate('20240111', 'YYYY-MM-DD')).toBe('2024-01-11');
      expect(formatEpgDate('2013-07-04', 'MMM D, YYYY')).toBe('Jul 4, 2013');
    });

    it('does not apply the date format to a bare year', () => {
      expect(formatEpgDate('2024', 'D MMM YYYY')).toBe('2024');
    });
  });

  describe('missing and unrecognised values', () => {
    it('returns null when there is no value', () => {
      expect(formatEpgDate(null)).toBeNull();
      expect(formatEpgDate(undefined)).toBeNull();
      expect(formatEpgDate('')).toBeNull();
      expect(formatEpgDate('   ')).toBeNull();
    });

    it('trims surrounding whitespace', () => {
      expect(formatEpgDate(' 20240111 ')).toBe('Jan 11, 2024');
    });

    it('accepts a numeric year', () => {
      expect(formatEpgDate(2024)).toBe('2024');
    });

    it('returns impossible dates as received', () => {
      expect(formatEpgDate('20241340')).toBe('20241340');
      expect(formatEpgDate('20230230')).toBe('20230230');
      expect(formatEpgDate('2024-13-45')).toBe('2024-13-45');
      expect(formatEpgDate('202513')).toBe('202513');
    });

    it('returns unrecognised values as received', () => {
      expect(formatEpgDate('TBA')).toBe('TBA');
      expect(formatEpgDate('sometime in 2024')).toBe('sometime in 2024');
      expect(formatEpgDate('2025111')).toBe('2025111');
    });
  });
});
