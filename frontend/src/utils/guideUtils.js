import {
  convertToMs,
  initializeTime,
  startOfDay,
  isBefore,
  isAfter,
  isSame,
  add,
  diff,
  format,
  getNow,
  getNowMs,
  roundToNearest,
} from './dateTimeUtils.js';
import { hasGuideIndicator } from './guideRecordingFilter.js';
import API from '../api.js';

export const PROGRAM_HEIGHT = 90;
/** Layout constants */
export const CHANNEL_WIDTH = 120; // Width of the channel/logo column
export const HOUR_WIDTH = 450; // Increased from 300 to 450 to make each program wider
export const MINUTE_INCREMENT = 15; // For positioning programs every 15 min
export const MINUTE_BLOCK_WIDTH = HOUR_WIDTH / (60 / MINUTE_INCREMENT);
/** Pixels per millisecond on the guide timeline. */
export const PX_PER_MS = MINUTE_BLOCK_WIDTH / (MINUTE_INCREMENT * 60000);
/** Gap in pixels between adjacent program cards. */
export const PROGRAM_GAP_PX = 2;

export function buildChannelIdMap(channels, tvgsById, epgs = {}) {
  const map = new Map();
  channels.forEach((channel) => {
    const tvgRecord = channel.epg_data_id
      ? tvgsById[channel.epg_data_id]
      : null;

    // For dummy EPG sources, ALWAYS use channel UUID to ensure unique programs per channel
    // This prevents multiple channels with the same dummy EPG from showing identical data
    let tvgId;
    if (tvgRecord?.epg_source) {
      const epgSource = epgs[tvgRecord.epg_source];
      if (epgSource?.source_type === 'dummy') {
        // Dummy EPG: use channel UUID for uniqueness
        tvgId = channel.uuid;
      } else {
        // Regular EPG: use tvg_id from EPG data, or fall back to channel UUID
        tvgId = tvgRecord.tvg_id ?? channel.uuid;
      }
    } else {
      // No EPG data: use channel UUID
      tvgId = channel.uuid;
    }

    if (tvgId) {
      const tvgKey = String(tvgId);
      if (!map.has(tvgKey)) {
        map.set(tvgKey, []);
      }
      map.get(tvgKey).push(channel.id);
    }
  });
  return map;
}

const mapProgramTimes = (program, nowMs) => {
  const startMs = program.startMs ?? convertToMs(program.start_time);
  const endMs = program.endMs ?? convertToMs(program.end_time);

  return {
    ...program,
    startMs,
    endMs,
    programStart: initializeTime(startMs),
    programEnd: initializeTime(endMs),
    // Precompute live/past status
    isLive: nowMs >= startMs && nowMs < endMs,
    isPast: nowMs >= endMs,
  };
};

export const mapProgramsByChannel = (
  programs,
  channelIdByTvgId,
  nowMs = getNowMs()
) => {
  if (!programs?.length || !channelIdByTvgId?.size) {
    return new Map();
  }

  const map = new Map();

  programs.forEach((program) => {
    const channelIds = channelIdByTvgId.get(String(program.tvg_id));
    if (!channelIds || channelIds.length === 0) {
      return;
    }

    const programData = mapProgramTimes(program, nowMs);

    // Add this program to all channels that share the same TVG ID
    channelIds.forEach((channelId) => {
      if (!map.has(channelId)) {
        map.set(channelId, []);
      }
      map.get(channelId).push(programData);
    });
  });

  map.forEach((list) => {
    list.sort((a, b) => a.startMs - b.startMs);
  });

  return map;
};

export function computeRowHeights(
  filteredChannels,
  defaultHeight = PROGRAM_HEIGHT
) {
  if (!filteredChannels?.length) {
    return [];
  }

  return filteredChannels.map(() => defaultHeight);
}

export const fetchPrograms = async (params = new URLSearchParams()) => {
  console.log('Fetching program grid...');
  const fetched = await API.getGrid(params);
  console.log(`Received ${fetched.length} programs`);

  return fetched.map((program) => {
    return {
      ...program,
      startMs: convertToMs(program.start_time),
      endMs: convertToMs(program.end_time),
    };
  });
};

export const PROGRAM_SEARCH_MIN_LENGTH = 2;
export const PROGRAM_SEARCH_PAGE_SIZE = 25;
export const PROGRAM_SEARCH_FIELDS = [
  { label: 'Title', value: 'title' },
  { label: 'Description', value: 'description' },
];
export const PROGRAM_SEARCH_WINDOWS = [
  { label: 'Airing now', value: 'now' },
  { label: 'Next 24 hours', value: '24h' },
  { label: 'Next 7 days', value: '7d' },
];
export const PROGRAM_SEARCH_EXAMPLES = [
  { label: 'Both words:', example: 'word1 AND word2' },
  { label: 'Either word:', example: 'word1 OR word2' },
  { label: 'Exact phrase:', example: '"word1 word2"' },
  { label: 'Grouped:', example: '(word1 OR word2) AND word3' },
];
export const PROGRAM_SEARCH_REGEX_EXAMPLES = [
  { label: 'Starts with:', example: '^word1' },
  { label: 'Ends with:', example: 'word1$' },
  { label: 'In order:', example: 'word1.*word2' },
  { label: 'Either word:', example: 'word1|word2' },
];
// Skips streams and epg_icon_url so the endpoint does not prefetch streams
const PROGRAM_SEARCH_RESPONSE_FIELDS =
  'id,title,sub_title,description,start_time,end_time,tvg_id,custom_properties,epg_source,epg_name,channels';

export const buildProgramSearchParams = ({
  query,
  field,
  mode,
  window,
  page,
  anchor,
}) => {
  const params = new URLSearchParams({ [field]: query });
  if (mode === 'regex') {
    params.set(`${field}_regex`, 'true');
  } else if (mode === 'search') {
    params.set(`${field}_whole_words`, 'true');
  }

  if (window === 'now') {
    params.set('airing_at', anchor);
  } else {
    params.set('end_after', anchor);
    params.set(
      'start_before',
      add(anchor, window === '7d' ? 168 : 24, 'hour').toISOString()
    );
  }

  params.set('page', String(page));
  params.set('page_size', String(PROGRAM_SEARCH_PAGE_SIZE));
  params.set('fields', PROGRAM_SEARCH_RESPONSE_FIELDS);
  return params;
};

export const mapSearchResultToGuideProgram = (result, nowMs) => {
  const customProperties = result.custom_properties || {};

  // Same flags the grid endpoint derives from custom_properties
  return mapProgramTimes(
    {
      ...result,
      season: customProperties.season ?? null,
      episode: customProperties.episode ?? null,
      is_new: Boolean(customProperties.new),
      is_live: Boolean(customProperties.live),
      is_premiere: Boolean(customProperties.premiere),
      is_finale: String(customProperties.premiere_text ?? '')
        .toLowerCase()
        .includes('finale'),
    },
    nowMs
  );
};

export const sortChannels = (channels) => {
  // Include ALL channels, sorted by channel number - don't filter by EPG data
  const sortedChannels = Object.values(channels).sort(
    (a, b) => (a.channel_number || Infinity) - (b.channel_number || Infinity)
  );

  console.log(`Using all ${sortedChannels.length} available channels`);
  return sortedChannels;
};

export const filterGuideChannels = (
  guideChannels,
  searchQuery,
  selectedGroupId,
  selectedProfileId,
  profiles
) => {
  return guideChannels.filter((channel) => {
    // Search filter
    if (searchQuery) {
      if (!channel.name.toLowerCase().includes(searchQuery.toLowerCase()))
        return false;
    }

    // Channel group filter
    if (selectedGroupId !== 'all') {
      if (channel.channel_group_id !== parseInt(selectedGroupId)) return false;
    }

    // Profile filter
    if (selectedProfileId !== 'all') {
      const profileChannels = profiles[selectedProfileId]?.channels || [];
      const enabledChannelIds = Array.isArray(profileChannels)
        ? profileChannels.filter((pc) => pc.enabled).map((pc) => pc.id)
        : profiles[selectedProfileId]?.channels instanceof Set
          ? Array.from(profiles[selectedProfileId].channels)
          : [];

      if (!enabledChannelIds.includes(channel.id)) return false;
    }

    return true;
  });
};

export const calculateEarliestProgramStart = (programs, defaultStart) => {
  if (!programs.length) return defaultStart;
  return programs.reduce((acc, p) => {
    const s = initializeTime(p.start_time);
    return isBefore(s, acc) ? s : acc;
  }, defaultStart);
};

export const calculateLatestProgramEnd = (programs, defaultEnd) => {
  if (!programs.length) return defaultEnd;
  return programs.reduce((acc, p) => {
    const e = initializeTime(p.end_time);
    return isAfter(e, acc) ? e : acc;
  }, defaultEnd);
};

export const calculateStart = (earliestProgramStart, defaultStart) => {
  return isBefore(earliestProgramStart, defaultStart)
    ? earliestProgramStart
    : defaultStart;
};

export const calculateEnd = (latestProgramEnd, defaultEnd) => {
  return isAfter(latestProgramEnd, defaultEnd) ? latestProgramEnd : defaultEnd;
};

export const mapChannelsById = (guideChannels) => {
  const map = new Map();
  guideChannels.forEach((channel) => {
    map.set(channel.id, channel);
  });
  return map;
};

// The end time is the one the user chose by extending the recording or by
// moving its end later. It stops applying once something else, such as a
// change to the padding settings, moves the end again.
const hasExtendedEnd = (recording, recordedEnd) => {
  const extendedEnd = recording.custom_properties?.extended_end_time;
  return (
    extendedEnd != null &&
    Math.abs(convertToMs(extendedEnd) - recordedEnd) < 1000
  );
};

// A recording's full window (recordedStart to recordedEnd), and the stretch of
// it that is there for its program (start to end). The second has pre and post
// recording padding trimmed off, unless the recording has been edited to a time
// that no longer includes that program. An extended end is kept, because that
// extra time is meant to be recorded.
const recordingSlot = (recording) => {
  const recordedStart = convertToMs(recording.start_time);
  const recordedEnd = convertToMs(recording.end_time);
  let start = recordedStart;
  let end = recordedEnd;
  const program = recording.custom_properties?.program;
  if (program?.start_time && program?.end_time) {
    const trimmedStart = Math.max(start, convertToMs(program.start_time));
    const trimmedEnd = hasExtendedEnd(recording, recordedEnd)
      ? end
      : Math.min(end, convertToMs(program.end_time));
    if (trimmedEnd > trimmedStart) {
      start = trimmedStart;
      end = trimmedEnd;
    }
  }
  return { recording, start, end, recordedStart, recordedEnd };
};

// Recordings that get an indicator, grouped by the channel that records them.
export const mapRecordingsByChannel = (recordings) => {
  const map = new Map();
  (recordings || []).forEach((recording) => {
    if (!hasGuideIndicator(recording)) return;
    const channelId = String(recording.channel);
    const slots = map.get(channelId);
    if (slots) slots.push(recordingSlot(recording));
    else map.set(channelId, [recordingSlot(recording)]);
  });
  // Shortest first, so on a tie a one-off recording wins over a longer block.
  map.forEach((slots) =>
    slots.sort((a, b) => a.end - a.start - (b.end - b.start))
  );
  return map;
};

// A partial overlap shorter than this gets no indicator.
const MIN_PARTIAL_OVERLAP_MS = 2 * 60 * 1000;
// Missing this much or less still counts as the whole program.
const FULL_COVERAGE_TOLERANCE_MS = 1000;

// How much of this program the recordings on this channel will record.
// Returns null when nothing worth marking overlaps it. Otherwise returns the
// recording that covers the most of it, the covered fraction of the program,
// and whether that coverage is partial. Padding alone never marks a program,
// but it counts towards covering one that is marked, so a listing that moves a
// few minutes can still be covered in full. Several recordings are combined.
export const getProgramRecordingCoverage = (
  recordingsByChannel,
  channelId,
  program
) => {
  const slots = recordingsByChannel.get(String(channelId));
  if (!slots) return null;
  const startMs = program.startMs ?? convertToMs(program.start_time);
  const endMs = program.endMs ?? convertToMs(program.end_time);
  const duration = endMs - startMs;
  if (!(duration > 0)) return null;

  // A program shorter than the minimum has to be covered in full.
  const minOverlap = Math.min(
    MIN_PARTIAL_OVERLAP_MS,
    duration - FULL_COVERAGE_TOLERANCE_MS
  );
  const overlaps = [];
  let recording = null;
  let bestOverlap = 0;
  for (const slot of slots) {
    const overlap = Math.min(slot.end, endMs) - Math.max(slot.start, startMs);
    if (overlap <= 0 || overlap < minOverlap) continue;
    overlaps.push([
      Math.max(slot.recordedStart, startMs),
      Math.min(slot.recordedEnd, endMs),
    ]);
    if (overlap > bestOverlap) {
      bestOverlap = overlap;
      recording = slot.recording;
    }
  }
  if (!overlaps.length) return null;

  let covered = 0;
  if (overlaps.length === 1) {
    covered = overlaps[0][1] - overlaps[0][0];
  } else {
    overlaps.sort((a, b) => a[0] - b[0]);
    let [from, to] = overlaps[0];
    for (let i = 1; i < overlaps.length; i++) {
      const [nextFrom, nextTo] = overlaps[i];
      if (nextFrom > to) {
        covered += to - from;
        from = nextFrom;
        to = nextTo;
      } else if (nextTo > to) {
        to = nextTo;
      }
    }
    covered += to - from;
  }

  const partial = covered < duration - FULL_COVERAGE_TOLERANCE_MS;
  return { recording, coverage: partial ? covered / duration : 1, partial };
};

// The recording on this channel that will record this program, in full or in
// part, or null.
export const getProgramRecording = (recordingsByChannel, channelId, program) =>
  getProgramRecordingCoverage(recordingsByChannel, channelId, program)
    ?.recording ?? null;

export const formatTime = (time, dateFormat) => {
  const today = startOfDay(getNow());
  const tomorrow = add(today, 1, 'day');
  const weekLater = add(today, 7, 'day');
  const day = startOfDay(time);

  if (isSame(day, today, 'day')) {
    return 'Today';
  } else if (isSame(day, tomorrow, 'day')) {
    return 'Tomorrow';
  } else if (isBefore(day, weekLater)) {
    // Within a week, show day name
    return format(time, 'dddd');
  } else {
    // Beyond a week, show month and day
    return format(time, dateFormat);
  }
};

export const calculateHourTimeline = (start, end, formatDayLabel) => {
  const hours = [];
  let current = start;
  let currentDay = null;

  while (isBefore(current, end)) {
    // Check if we're entering a new day
    const day = startOfDay(current);
    const isNewDay = !currentDay || !isSame(day, currentDay, 'day');

    if (isNewDay) {
      currentDay = day;
    }

    // Add day information to our hour object
    hours.push({
      time: current,
      isNewDay,
      dayLabel: formatDayLabel(current),
    });

    current = add(current, 1, 'hour');
  }
  return hours;
};

export const calculateNowPosition = (now, start, end) => {
  if (isBefore(now, start) || isAfter(now, end)) return -1;
  const minutesSinceStart = diff(now, start, 'minute');
  return (minutesSinceStart / MINUTE_INCREMENT) * MINUTE_BLOCK_WIDTH;
};

export const calculateScrollPosition = (now, start) => {
  const roundedNow = roundToNearest(now, 30);
  const nowOffset = diff(roundedNow, start, 'minute');
  const scrollPosition =
    (nowOffset / MINUTE_INCREMENT) * MINUTE_BLOCK_WIDTH - MINUTE_BLOCK_WIDTH;

  return Math.max(scrollPosition, 0);
};

export const matchChannelByTvgId = (channelIdByTvgId, channelById, tvgId) => {
  const channelIds = channelIdByTvgId.get(String(tvgId));
  if (!channelIds || channelIds.length === 0) {
    return null;
  }
  // Return the first channel that matches this TVG ID
  return channelById.get(channelIds[0]) || null;
};

export const fetchRules = async () => {
  return await API.listSeriesRules();
};

export const getRuleByProgram = (rules, program, epgSourceId = null) => {
  const matches = (rules || []).filter(
    (r) =>
      String(r.tvg_id) === String(program.tvg_id) &&
      (!r.title || r.title === program.title)
  );
  if (matches.length === 0) return undefined;
  if (epgSourceId != null && epgSourceId !== '') {
    const sourced = matches.find(
      (r) => String(r.epg_source_id) === String(epgSourceId)
    );
    if (sourced) return sourced;
    const unsourced = matches.find(
      (r) => r.epg_source_id == null || r.epg_source_id === ''
    );
    if (unsourced) return unsourced;
  }
  return matches[0];
};

export const createRecording = async (values) => {
  await API.createRecording(values);
};

export const createSeriesRule = async (values) => {
  await API.createSeriesRule(values);
};

export const calculateLeftScrollPosition = (program, start) => {
  const programStartMs = program.startMs ?? convertToMs(program.start_time);
  const startOffsetMinutes = (programStartMs - convertToMs(start)) / 60000;

  return (startOffsetMinutes / MINUTE_INCREMENT) * MINUTE_BLOCK_WIDTH;
};

export const calculateDesiredScrollPosition = (leftPx) => {
  return Math.max(0, leftPx - 20);
};

export const calculateScrollPositionByTimeClick = (
  event,
  clickedTime,
  start
) => {
  const rect = event.currentTarget.getBoundingClientRect();
  const clickPositionX = event.clientX - rect.left;
  const percentageAcross = clickPositionX / rect.width;
  const minuteWithinHour = percentageAcross * 60;

  const snappedMinute = Math.round(minuteWithinHour / 15) * 15;

  const adjustedTime =
    snappedMinute === 60
      ? add(clickedTime, 1, 'hour').minute(0)
      : clickedTime.minute(snappedMinute);

  const snappedOffset = diff(adjustedTime, start, 'minute');
  return (snappedOffset / MINUTE_INCREMENT) * MINUTE_BLOCK_WIDTH;
};

export const getGroupOptions = (channelGroups, guideChannels) => {
  const options = [{ value: 'all', label: 'All Channel Groups' }];

  if (channelGroups && guideChannels.length > 0) {
    // Get unique channel group IDs from the channels that have program data
    const usedGroupIds = new Set();
    guideChannels.forEach((channel) => {
      if (channel.channel_group_id) {
        usedGroupIds.add(channel.channel_group_id);
      }
    });
    // Only add groups that are actually used by channels in the guide
    Object.values(channelGroups)
      .filter((group) => usedGroupIds.has(group.id))
      .sort((a, b) => a.name.localeCompare(b.name)) // Sort alphabetically
      .forEach((group) => {
        options.push({
          value: group.id.toString(),
          label: group.name,
        });
      });
  }
  return options;
};

export const getProfileOptions = (profiles) => {
  const options = [{ value: 'all', label: 'All Profiles' }];

  if (profiles) {
    Object.values(profiles).forEach((profile) => {
      if (profile.id !== '0') {
        // Skip the 'All' default profile
        options.push({
          value: profile.id.toString(),
          label: profile.name,
        });
      }
    });
  }

  return options;
};

export const calcProgressPct = (nowMs, startMs, durationMs) => {
  const elapsedPx = (nowMs - startMs) * PX_PER_MS;
  const durationPx = durationMs * PX_PER_MS;
  const cardWidth = durationPx - PROGRAM_GAP_PX * 2;
  return Math.min(1, Math.max(0, (elapsedPx - PROGRAM_GAP_PX) / cardWidth));
};

export const formatSeasonEpisode = (season, episode) => {
  if (season != null && episode != null)
    return `S${String(season).padStart(2, '0')}E${String(episode).padStart(2, '0')}`;
  if (season != null) return `S${String(season).padStart(2, '0')}`;
  if (episode != null) return `E${String(episode).padStart(2, '0')}`;
  return null;
};

export const deleteSeriesRuleByTvgId = async (tvg_id, title, epg_source_id) => {
  await API.deleteSeriesRule(tvg_id, title, epg_source_id);
};

export const evaluateSeriesRulesByTvgId = async (tvg_id) => {
  await API.evaluateSeriesRules(tvg_id);
};
