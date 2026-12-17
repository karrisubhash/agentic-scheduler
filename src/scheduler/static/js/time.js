// Times on this page are the service's times, wherever the browser is.
//
// A "wall" time is a number of milliseconds whose UTC reading is what a clock in the service's
// timezone shows. With it, a day is always 24 rows high and dates are plain arithmetic. The API
// reads a time without an offset in the same timezone, so wall times can be sent back as they are.

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

let zoneParts;
let zoneName = "";

export function setZone(name) {
  zoneName = name;
  zoneParts = new Intl.DateTimeFormat("en-GB", {
    timeZone: name, hourCycle: "h23",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

/** The zone's short name, such as GMT+5:30. */
export function zoneLabel() {
  const parts = new Intl.DateTimeFormat("en-GB", { timeZone: zoneName, timeZoneName: "shortOffset" }).formatToParts();
  return parts.find(part => part.type === "timeZoneName").value;
}

/** An ISO time from the API, or a timestamp, as a wall time. */
export function wall(instant) {
  const part = Object.fromEntries(zoneParts.formatToParts(new Date(instant)).map(p => [p.type, p.value]));
  return Date.UTC(part.year, part.month - 1, part.day, part.hour, part.minute, part.second);
}

export const now = () => wall(Date.now());
export const dateOf = time => new Date(time).toISOString().slice(0, 10); // 2026-12-18
export const timeOf = time => new Date(time).toISOString().slice(11, 16); // 15:30
export const toApi = time => `${dateOf(time)}T${timeOf(time)}`;
export const fromInputs = (date, time) => Date.parse(`${date}T${time || "00:00"}Z`);
export const dayStart = time => Math.floor(time / DAY) * DAY;
export const weekStart = time => dayStart(time) - ((new Date(time).getUTCDay() + 6) % 7) * DAY;

const formats = {};
export function format(time, options) {
  const key = JSON.stringify(options);
  formats[key] ??= new Intl.DateTimeFormat("en-GB", { ...options, timeZone: "UTC" });
  return formats[key].format(time);
}

export const shortDay = time => format(time, { weekday: "short", day: "numeric", month: "short" }).replace(",", "");
export const longDay = time => format(time, { weekday: "long", day: "numeric", month: "long" }).replace(",", "");

export function clock(time) {
  const [hour, minute] = timeOf(time).split(":");
  return `${hour % 12 || 12}:${minute} ${hour < 12 ? "AM" : "PM"}`;
}

/** "10:00 – 11:30 AM", naming the half of the day once when both ends share it. */
export function range(start, end) {
  const from = clock(start);
  const to = clock(end);
  const sameHalf = from.slice(-2) === to.slice(-2) && dayStart(start) === dayStart(end);
  return `${sameHalf ? from.slice(0, -3) : from} – ${to}`;
}

export const moment = time => `${shortDay(time)}, ${clock(time)}`;

export function length(minutes) {
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return [hours && `${hours} h`, rest && `${rest} min`].filter(Boolean).join(" ");
}
