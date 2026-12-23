import { describe, it, expect, vi, beforeEach } from 'vitest';
import * as StreamSettingsFormUtils from '../StreamSettingsFormUtils';
import { isNotEmpty } from '@mantine/form';

vi.mock('@mantine/form', () => ({
  isNotEmpty: vi.fn((message) => message),
}));

describe('StreamSettingsFormUtils', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  describe('getStreamSettingsFormInitialValues', () => {
    it('should return initial values with correct defaults', () => {
      const result =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();

      expect(result).toEqual({
        default_user_agent: '',
        default_stream_profile: '',
        m3u_hash_key: [],
        default_output_format: 'mpegts',
        hdhr_output_profile_id: null,
        hdhr_output_format: 'mpegts',
        hdhr_tuner_count: 0,
      });
    });

    it('should return null for hdhr_output_profile_id', () => {
      const result =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();

      expect(result['hdhr_output_profile_id']).toBeNull();
    });

    it('should return empty array for m3u-hash-key', () => {
      const result =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();

      expect(result['m3u_hash_key']).toEqual([]);
      expect(Array.isArray(result['m3u_hash_key'])).toBe(true);
    });

    it('should return a new object each time', () => {
      const result1 =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();
      const result2 =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();

      expect(result1).toEqual(result2);
      expect(result1).not.toBe(result2);
    });

    it('should return a new array instance for m3u-hash-key each time', () => {
      const result1 =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();
      const result2 =
        StreamSettingsFormUtils.getStreamSettingsFormInitialValues();

      expect(result1['m3u_hash_key']).not.toBe(result2['m3u_hash_key']);
    });
  });

  describe('getStreamSettingsFormValidation', () => {
    it('should return validation functions for required fields', () => {
      const result = StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(Object.keys(result)).toEqual([
        'default_user_agent',
        'default_stream_profile',
        'm3u_hash_key',
      ]);
    });

    it('should use isNotEmpty validator for default_user_agent', () => {
      StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(isNotEmpty).toHaveBeenCalledWith('Select a user agent');
    });

    it('should use isNotEmpty validator for default_stream_profile', () => {
      StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(isNotEmpty).toHaveBeenCalledWith('Select a stream profile');
    });

    it('should not include validation for preferred_region', () => {
      const result = StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(result).not.toHaveProperty('preferred_region');
    });

    it('should not include validation for auto-import-mapped-files', () => {
      const result = StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(result).not.toHaveProperty('auto_import_mapped_files');
    });

    it('requires at least one m3u hash key field', () => {
      const result = StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(result.m3u_hash_key(['name'])).toBeNull();
      expect(result.m3u_hash_key([])).toBe(
        'Select at least one hash key field'
      );
    });

    it('should return correct validation error messages', () => {
      const result = StreamSettingsFormUtils.getStreamSettingsFormValidation();

      expect(result['default_user_agent']).toBe('Select a user agent');
      expect(result['default_stream_profile']).toBe('Select a stream profile');
      expect(result).not.toHaveProperty('preferred_region');
    });
  });
});
