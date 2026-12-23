// Deduplicate in-progress and upcoming by program id or channel+slot.
// The channel is part of the program id key, so a backup recording of the
// same program on another channel stays visible. Duplicate rows for the
// same program on the same channel still collapse into one.
const dedupeByProgramOrSlot = (arr) => {
  const out = [];
  const sigs = new Set();

  for (const r of arr) {
    const cp = r.custom_properties || {};
    const pr = cp.program || {};
    const sig =
      pr?.id != null
        ? `id:${pr.id}|channel:${r.channel}`
        : `slot:${r.channel}|${r.start_time}|${r.end_time}|${pr.title || ''}`;

    if (sigs.has(sig)) continue;
    sigs.add(sig);
    out.push(r);
  }
  return out;
};

const channelKey = (recording) => String(recording?.channel ?? '');

// Whether two recordings run on different channels for most of the same time,
// as a backup recording does. A small overlap, such as padding between
// neighboring episodes, does not count.
export const isParallelOnAnotherChannel = (a, b) => {
  if (channelKey(a) === channelKey(b)) return false;
  const aStart = Date.parse(a.start_time);
  const aEnd = Date.parse(a.end_time);
  const bStart = Date.parse(b.start_time);
  const bEnd = Date.parse(b.end_time);
  const overlap = Math.min(aEnd, bEnd) - Math.max(aStart, bStart);
  return overlap > 0 && overlap > Math.min(aEnd - aStart, bEnd - bStart) / 2;
};

const byStartThenChannel = (a, b) =>
  Date.parse(a.start_time) - Date.parse(b.start_time) ||
  a.channel - b.channel ||
  a.id - b.id;

// One card per series, showing its next recording. Each channel's recordings
// stay together, and channels share a card unless they record in parallel.
// The result does not depend on the order the recordings arrive in.
const groupBySeries = (recordings) => {
  const series = new Map();
  for (const rec of [...recordings].sort(byStartThenChannel)) {
    const prog = rec.custom_properties?.program || {};
    const key = `${prog.tvg_id || ''}|${(prog.title || '').toLowerCase()}`;
    if (!series.has(key)) series.set(key, new Map());
    const channels = series.get(key);
    const channel = channelKey(rec);
    if (!channels.has(channel)) channels.set(channel, []);
    channels.get(channel).push(rec);
  }

  const cards = [];
  for (const channels of series.values()) {
    const seriesCards = [];
    // The channel with the most recordings goes first, so it holds the series
    // card and a backup on another channel gets its own.
    const byCount = [...channels.values()].sort((a, b) => b.length - a.length);
    for (const onChannel of byCount) {
      const card = seriesCards.find(
        (members) =>
          !members.some((member) =>
            onChannel.some((rec) => isParallelOnAnotherChannel(member, rec))
          )
      );
      if (card) card.push(...onChannel);
      else seriesCards.push([...onChannel]);
    }
    cards.push(...seriesCards);
  }

  return cards
    .map((members) => ({
      ...members.sort(byStartThenChannel)[0],
      _group_count: members.length,
    }))
    .sort(byStartThenChannel);
};

// `now` is in milliseconds. Times are compared as instants, so the user's time
// zone does not matter here. `nextChange` is the next time a recording starts
// or ends, which is when the result can change without new data.
export const categorizeRecordings = (recordings, now) => {
  const inProgress = [];
  const upcoming = [];
  const completed = [];
  let nextChange = Infinity;
  const list = Array.isArray(recordings)
    ? recordings
    : Object.values(recordings || {});

  // ID-based dedupe guard in case store returns duplicates
  const seenIds = new Set();
  for (const rec of list) {
    if (rec && rec.id != null) {
      const k = String(rec.id);
      if (seenIds.has(k)) continue;
      seenIds.add(k);
    }

    const start = Date.parse(rec.start_time);
    const end = Date.parse(rec.end_time);
    const status = rec.custom_properties?.status;

    if (start > now) nextChange = Math.min(nextChange, start);
    if (end > now) nextChange = Math.min(nextChange, end);

    if (
      status === 'interrupted' ||
      status === 'completed' ||
      status === 'stopped'
    ) {
      completed.push(rec);
    } else if (now < start) {
      upcoming.push(rec);
    } else if (now < end) {
      inProgress.push(rec);
    } else {
      completed.push(rec);
    }
  }

  const inProgressDedup = dedupeByProgramOrSlot(inProgress).sort(
    (a, b) => Date.parse(b.start_time) - Date.parse(a.start_time)
  );

  const upcomingGrouped = groupBySeries(dedupeByProgramOrSlot(upcoming));

  completed.sort((a, b) => Date.parse(b.end_time) - Date.parse(a.end_time));

  return {
    inProgress: inProgressDedup,
    upcoming: upcomingGrouped,
    completed,
    nextChange,
  };
};

export const filterRecordings = (recordings, searchQuery, selectedChannelId) => {
  return recordings.filter((rec) => {
    if (searchQuery) {
      const q = searchQuery.toLowerCase();
      const cp = rec.custom_properties || {};
      const program = cp.program || {};
      const title = (program.title || '').toLowerCase();
      const subTitle = (program.sub_title || '').toLowerCase();
      const description = (program.description || cp.description || '').toLowerCase();

      if (!title.includes(q) && !subTitle.includes(q) && !description.includes(q)) {
        return false;
      }
    }

    if (selectedChannelId) {
      if (String(rec.channel) !== String(selectedChannelId)) return false;
    }

    return true;
  });
};

export const buildChannelOptions = (channelsById, ...buckets) => {
  const channelIds = new Set();
  for (const bucket of buckets) {
    for (const rec of bucket) {
      if (rec.channel != null) channelIds.add(rec.channel);
    }
  }

  const options = [];
  for (const id of channelIds) {
    const ch = channelsById[id];
    if (ch) {
      options.push({
        value: String(ch.id),
        label: ch.channel_number ? `${ch.channel_number} - ${ch.name}` : ch.name,
      });
    }
  }

  options.sort((a, b) => {
    const aNum = parseInt(a.label, 10);
    const bNum = parseInt(b.label, 10);
    if (!isNaN(aNum) && !isNaN(bNum)) return aNum - bNum;
    return a.label.localeCompare(b.label);
  });

  return options;
};
