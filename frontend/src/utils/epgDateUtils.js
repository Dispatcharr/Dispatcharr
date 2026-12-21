import dayjs from 'dayjs';

const DEFAULT_DATE_FORMAT = 'MMM D, YYYY';

// XMLTV dates are YYYYMMDDhhmmss or a leading part of it, optionally followed
// by a timezone, for example "2006", "20240111" or "20060112060000 +0000".
const XMLTV_DATE_RE = /^(\d{4})(?:(\d{2})(?:(\d{2})\d*)?)?(?:\s+\S+)?$/;

// Programmes stored before dates were kept in XMLTV form can still hold
// "2024-01-11" or "2024-01-11 00:00:00".
const DASHED_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})(?:[ T].*)?$/;

const toValidDate = (year, month, day) => {
  const date = new Date(year, month - 1, day);
  const isReal =
    date.getFullYear() === year &&
    date.getMonth() === month - 1 &&
    date.getDate() === day;
  return isReal ? date : null;
};

/**
 * Format a stored guide date for display using the user's date format.
 *
 * Only the calendar date is shown. The time of day and timezone of a stored
 * value are ignored on purpose, so a date is never shifted by a timezone
 * conversion. A bare year is shown as the year, and a year with a month as
 * "Mon YYYY". Anything that is not recognised is returned as received so
 * information is never hidden.
 *
 * @param {string|number|null|undefined} value Stored date from the guide.
 * @param {string} [dateYearFormat] dayjs format with a year, from useDateTimeFormat.
 * @returns {string|null} Display text, or null when there is no value.
 */
export const formatEpgDate = (value, dateYearFormat = DEFAULT_DATE_FORMAT) => {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  if (!text) return null;

  const dashed = DASHED_DATE_RE.exec(text);
  if (dashed) {
    const date = toValidDate(
      Number(dashed[1]),
      Number(dashed[2]),
      Number(dashed[3])
    );
    return date ? dayjs(date).format(dateYearFormat) : text;
  }

  const compact = XMLTV_DATE_RE.exec(text);
  if (!compact) return text;

  const year = Number(compact[1]);
  if (compact[2] === undefined) {
    return String(year).padStart(4, '0');
  }

  const month = Number(compact[2]);
  if (compact[3] === undefined) {
    const date = toValidDate(year, month, 1);
    return date ? dayjs(date).format('MMM YYYY') : text;
  }

  const date = toValidDate(year, month, Number(compact[3]));
  return date ? dayjs(date).format(dateYearFormat) : text;
};
