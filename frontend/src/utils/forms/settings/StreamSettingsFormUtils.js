import { isNotEmpty } from '@mantine/form';

export const getStreamSettingsFormInitialValues = () => {
  return {
    default_user_agent: '',
    default_stream_profile: '',
    m3u_hash_key: [],
    default_output_format: 'mpegts',
    hdhr_output_profile_id: null,
    hdhr_output_format: 'mpegts',
    hdhr_tuner_count: 0,
  };
};

export const getStreamSettingsFormValidation = () => {
  return {
    default_user_agent: isNotEmpty('Select a user agent'),
    default_stream_profile: isNotEmpty('Select a stream profile'),
    m3u_hash_key: (value) =>
      Array.isArray(value) && value.length > 0
        ? null
        : 'Select at least one hash key field',
  };
};
