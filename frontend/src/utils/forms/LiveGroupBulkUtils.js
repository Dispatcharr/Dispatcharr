import { computeAutoSyncStart } from './LiveGroupFilterUtils.js';

export const setGroupAutoSync = (states, id, turningOn) =>
  states.map((state) => {
    if (state.channel_group != id) return state;
    const next = { ...state, auto_channel_sync: turningOn };
    if (!turningOn) return next;
    const currentStart = state.auto_sync_channel_start;
    if (currentStart && currentStart > 1) return next;
    next.auto_sync_channel_start = computeAutoSyncStart(states, id);
    return next;
  });

export const setGroupsEnabled = (states, ids, enabled) => {
  const idSet = new Set(ids);
  return states.map((state) =>
    idSet.has(state.channel_group) && state.enabled !== enabled
      ? { ...state, enabled }
      : state
  );
};

export const setGroupsAutoSync = (states, ids, turningOn) =>
  ids.reduce((current, id) => {
    const state = current.find((s) => s.channel_group === id);
    return state && state.enabled && !!state.auto_channel_sync !== turningOn
      ? setGroupAutoSync(current, id, turningOn)
      : current;
  }, states);

const NUMBERING_MODE_LABELS = {
  fixed: 'Fixed',
  provider: 'Provider',
  next_available: 'Next avail',
};

// One-line numbering summary for the table row, e.g. "Fixed 100-199".
export const summarizeNumbering = (group) => {
  if (!group.enabled || !group.auto_channel_sync) return '';
  const cp = group.custom_properties || {};
  const mode = cp.channel_numbering_mode || 'fixed';
  const label = NUMBERING_MODE_LABELS[mode] || mode;
  if (mode === 'next_available') return label;
  
  const start =
    mode === 'provider'
      ? (cp.channel_numbering_fallback ?? 1)
      : (group.auto_sync_channel_start ?? 1);
  const end = group.auto_sync_channel_end;
  const hasEnd = end !== null && end !== undefined && end !== '';
  return hasEnd ? `${label} ${start}-${end}` : `${label} ${start}+`;
};

// Short labels for the advanced options a group has set, so the table can
// show at a glance what was configured (individually or in bulk).
export const summarizeAdvancedOptions = (group) => {
  const cp = group.custom_properties || {};
  const labels = [];
  if (cp.name_regex_pattern) labels.push('Rename');
  if (cp.name_match_regex || cp.name_match_exclude_regex) {
    labels.push('Filter');
  }
  if (
    (cp.custom_epg_id !== undefined && cp.custom_epg_id !== null) ||
    cp.force_dummy_epg
  ) {
    labels.push('EPG');
  }
  if (cp.custom_logo_id) labels.push('Logo');
  if (cp.group_override) labels.push('Group');
  if (cp.skip_channel_profile_memberships) {
    labels.push('No profiles');
  } else if (cp.channel_profile_ids?.length > 0) {
    labels.push(
      `${cp.channel_profile_ids.length} profile${
        cp.channel_profile_ids.length === 1 ? '' : 's'
      }`
    );
  }
  if (cp.stream_profile_id) labels.push('Stream profile');
  if (cp.channel_sort_order) labels.push('Sort');
  if (cp.compact_numbering) labels.push('Compact');
  return labels;
};
