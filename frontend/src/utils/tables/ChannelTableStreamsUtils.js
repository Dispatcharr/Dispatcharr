import API from '../../api.js';
import { formatBytes } from '../networkUtils.js';
import { formatDuration } from '../dateTimeUtils.js';

const categoryMapping = {
  basic: [
    'resolution',
    'video_codec',
    'source_fps',
    'audio_codec',
    'audio_channels',
    'audio_language',
  ],
  video: [
    'video_bitrate',
    'pixel_format',
    'width',
    'height',
    'aspect_ratio',
    'frame_rate',
  ],
  audio: [
    'audio_bitrate',
    'sample_rate',
    'audio_format',
    'audio_channels_layout',
    'audio_streams',
  ],
  technical: [
    'stream_type',
    'container_format',
    'duration',
    'file_size',
    'ffmpeg_output_bitrate',
    'input_bitrate',
    'join_prebuffer_seconds',
  ],
  other: [],
};

export const categorizeStreamStats = (stats) => {
  if (!stats)
    return { basic: {}, video: {}, audio: {}, technical: {}, other: {} };

  const categories = {
    basic: {},
    video: {},
    audio: {},
    technical: {},
    other: {},
  };
  // Best-track bitrate/sample rate are shown on each audio_streams row.
  const hasAudioStreams =
    Array.isArray(stats.audio_streams) && stats.audio_streams.length > 0;
  const redundantWhenStreams = new Set(['audio_bitrate', 'sample_rate']);

  Object.entries(stats).forEach(([key, value]) => {
    if (hasAudioStreams && redundantWhenStreams.has(key)) {
      return;
    }
    let categorized = false;
    for (const [category, keys] of Object.entries(categoryMapping)) {
      if (keys.includes(key)) {
        categories[category][key] = value;
        categorized = true;
        break;
      }
    }
    if (!categorized) {
      categories.other[key] = value;
    }
  });

  return categories;
};

export const formatStatValue = (key, value) => {
  if (value === null || value === undefined) return 'N/A';

  switch (key) {
    case 'video_bitrate':
    case 'audio_bitrate':
    case 'ffmpeg_output_bitrate':
      return `${value} kbps`;
    case 'source_fps':
    case 'frame_rate':
      return `${value} fps`;
    case 'sample_rate':
      return `${value} Hz`;
    case 'file_size':
      return typeof value === 'number' ? formatBytes(value) : value;
    case 'duration':
      return typeof value === 'number'
        ? formatDuration(value, { alwaysShowHours: true })
        : value;
    case 'join_prebuffer_seconds':
      return typeof value === 'number' ? `${value} s` : value;
    default:
      return value.toString();
  }
};

export const formatStatKey = (key) => {
  // Keep the stored field name, but the UI label matches the summary badge.
  if (key === 'ffmpeg_output_bitrate') return 'Output Bitrate';
  if (key === 'join_prebuffer_seconds') return 'Join prebuffer';
  return key.replace(/_/g, ' ').replace(/\b\w/g, (l) => l.toUpperCase());
};

export const getChannelStreamStats = (channelId, since, ids) => {
  return API.getChannelStreamStats(channelId, since, ids);
};
export const refreshStreamStats = (streamId) => {
  return API.refreshStreamStats(streamId);
};
export const reorderChannelStreams = (channelId, streamIds) => {
  return API.reorderChannelStreams(channelId, streamIds);
};
