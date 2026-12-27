export const NO_CHANGE = '__no_change__';
export const DEFAULT_VALUE = '__default__';

export const INITIAL_BATCH_VALUES = {
  numberingMode: NO_CHANGE,
  epg: NO_CHANGE,
  logo: NO_CHANGE,
  groupOverride: NO_CHANGE,
  // NO_CHANGE | 'all' | 'none' | 'specific'
  profileMode: NO_CHANGE,
  profileIds: [],
  streamProfile: NO_CHANGE,
  sortOrder: NO_CHANGE,
  sortReverse: false,
  // NO_CHANGE | 'on' | 'off'
  compactNumbering: NO_CHANGE,
};

const FIELD_LABELS = {
  numberingMode: 'Numbering mode',
  epg: 'EPG source',
  logo: 'Custom logo',
  groupOverride: 'Override channel group',
  profile: 'Channel profiles',
  streamProfile: 'Stream profile',
  sortOrder: 'Channel sort order',
  compactNumbering: 'Compact numbering',
};

// Labels of the fields the user has changed, in form order.
export const getBatchChangeLabels = (values) => {
  const labels = [];
  if (values.numberingMode !== NO_CHANGE) {
    labels.push(FIELD_LABELS.numberingMode);
  }
  if (values.epg !== NO_CHANGE) labels.push(FIELD_LABELS.epg);
  if (values.logo !== NO_CHANGE) labels.push(FIELD_LABELS.logo);
  if (values.groupOverride !== NO_CHANGE) {
    labels.push(FIELD_LABELS.groupOverride);
  }
  const profilesChanged =
    values.profileMode === 'all' ||
    values.profileMode === 'none' ||
    (values.profileMode === 'specific' && values.profileIds.length > 0);
  if (profilesChanged) labels.push(FIELD_LABELS.profile);
  if (values.streamProfile !== NO_CHANGE) {
    labels.push(FIELD_LABELS.streamProfile);
  }
  if (values.sortOrder !== NO_CHANGE) labels.push(FIELD_LABELS.sortOrder);
  if (values.compactNumbering !== NO_CHANGE) {
    labels.push(FIELD_LABELS.compactNumbering);
  }
  return labels;
};

export const hasBatchChanges = (values) =>
  getBatchChangeLabels(values).length > 0;

// Returns a copy of `group` with the changed fields written to
// custom_properties, mirroring what the single-group form writes.
export const applyBatchValues = (group, values) => {
  const cp = { ...(group.custom_properties || {}) };

  if (values.numberingMode !== NO_CHANGE) {
    cp.channel_numbering_mode = values.numberingMode;
  }

  if (values.epg !== NO_CHANGE) {
    delete cp.custom_epg_id;
    delete cp.force_dummy_epg;
    delete cp.force_epg_selected;
    if (values.epg === '0') {
      cp.force_dummy_epg = true;
    } else if (values.epg !== DEFAULT_VALUE) {
      cp.custom_epg_id = parseInt(values.epg, 10);
    }
  }

  if (values.logo !== NO_CHANGE) {
    if (values.logo === DEFAULT_VALUE) {
      delete cp.custom_logo_id;
    } else {
      cp.custom_logo_id = parseInt(values.logo, 10);
    }
  }

  if (values.groupOverride !== NO_CHANGE) {
    if (values.groupOverride === DEFAULT_VALUE) {
      delete cp.group_override;
    } else {
      cp.group_override = parseInt(values.groupOverride, 10);
    }
  }

  if (values.profileMode === 'all') {
    delete cp.channel_profile_ids;
    delete cp.skip_channel_profile_memberships;
  } else if (values.profileMode === 'none') {
    delete cp.channel_profile_ids;
    cp.skip_channel_profile_memberships = true;
  } else if (
    values.profileMode === 'specific' &&
    values.profileIds.length > 0
  ) {
    delete cp.skip_channel_profile_memberships;
    cp.channel_profile_ids = values.profileIds.map((id) => parseInt(id, 10));
  }

  if (values.streamProfile !== NO_CHANGE) {
    if (values.streamProfile === DEFAULT_VALUE) {
      delete cp.stream_profile_id;
    } else {
      cp.stream_profile_id = parseInt(values.streamProfile, 10);
    }
  }

  if (values.sortOrder !== NO_CHANGE) {
    if (values.sortOrder === DEFAULT_VALUE) {
      delete cp.channel_sort_order;
      delete cp.channel_sort_reverse;
    } else {
      cp.channel_sort_order = values.sortOrder;
      cp.channel_sort_reverse = !!values.sortReverse;
    }
  }

  if (values.compactNumbering === 'on') {
    cp.compact_numbering = true;
  } else if (values.compactNumbering === 'off') {
    delete cp.compact_numbering;
  }

  return { ...group, custom_properties: cp };
};
