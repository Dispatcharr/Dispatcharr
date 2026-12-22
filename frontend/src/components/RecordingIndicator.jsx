import React from 'react';

// Limits for the drawn fill of a partial circle, so that at this size it cannot
// be mistaken for an empty or a full one.
const MIN_FILL_PERCENT = 15;
const MAX_FILL_PERCENT = 85;

// A red circle for a program that will be recorded. When only part of the
// program is covered, the circle is filled in proportion to that part.
export default function RecordingIndicator({
  coverage = 1,
  size = 10,
  labelSuffix = '',
}) {
  const partial = coverage < 1;
  const label = `${partial ? 'Partially set' : 'Set'} to record${labelSuffix}`;
  // Rounded down, so a partial recording never reads as 100%.
  const percent = Math.max(Math.floor(coverage * 100), 1);
  const fill = Math.min(Math.max(percent, MIN_FILL_PERCENT), MAX_FILL_PERCENT);

  return (
    <span
      role="img"
      aria-label={label}
      title={partial ? `${label} (${percent}%)` : label}
      style={{
        display: 'block',
        width: size,
        height: size,
        borderRadius: '50%',
        flexShrink: 0,
        boxSizing: 'border-box',
        backgroundColor: partial ? 'transparent' : 'red',
        border: partial ? '1px solid red' : undefined,
        backgroundImage: partial
          ? `conic-gradient(red ${fill}%, transparent 0)`
          : undefined,
      }}
    />
  );
}
