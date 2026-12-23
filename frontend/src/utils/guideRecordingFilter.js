// Kept free of imports so both the channels store and the guide utils can use it.

const HIDDEN_STATUSES = new Set([
  'stopped',
  'completed',
  'interrupted',
  'failed',
]);

// A recording gets a TV Guide indicator while it is scheduled or recording.
// The recordings API applies the same rule for its `for_guide` filter.
export const hasGuideIndicator = (recording) =>
  !HIDDEN_STATUSES.has(recording?.custom_properties?.status) &&
  Date.parse(recording?.end_time) > Date.now();
