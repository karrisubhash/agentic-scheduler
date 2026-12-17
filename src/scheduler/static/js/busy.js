// "Who is free": one row per person for one day, with the proposed time drawn across all rows.
// It is a preview. The database decides when the form is sent, and may still report a conflict.

import { api } from "./api.js";
import { h } from "./dom.js";
import { nameList } from "./people.js";
import { DAY, HOUR, MINUTE, clock, dateOf, dayStart, fromInputs, moment, now, range, toApi, wall } from "./time.js";

const STEP = 15 * MINUTE;
const LONGEST = 8 * HOUR; // the longest appointment the service accepts

export function createBusyChart({ hours, onPick }) {
  const chart = h("div", { class: "busy-chart" });
  const status = h("p", { class: "hint", "aria-live": "polite" });
  const choices = h("div", { class: "chips" });
  const element = h("div", { class: "busy" }, chart, status, choices);
  let wanted; // { people, start, minutes, ignore }
  let loaded = { day: null, appointments: [] };

  async function update(next) {
    wanted = next;
    const day = dayStart(wanted.start);
    if (loaded.day !== day) {
      try {
        const appointments = await api.list({ starts_from: toApi(day - LONGEST), starts_before: toApi(day + DAY), limit: 100 });
        if (dayStart(wanted.start) !== day) return; // another day was chosen meanwhile
        loaded = { day, appointments };
      } catch (error) {
        chart.replaceChildren();
        choices.replaceChildren();
        status.textContent = `Free times could not be loaded. ${error.message}`;
        return;
      }
    }
    draw();
  }

  function blocksOf(person) {
    return loaded.appointments
      .filter(item => item.id !== wanted.ignore && item.members.some(member => member.email === person.email))
      .map(item => ({ from: wall(item.starts_at), to: wall(item.ends_at) }))
      .filter(block => block.from < loaded.day + DAY && block.to > loaded.day);
  }

  function draw() {
    const { people, start } = wanted;
    const duration = wanted.minutes * MINUTE;
    const rows = people.map(person => ({ person, blocks: blocksOf(person) }));
    const clashes = (from, blocks) => blocks.some(block => block.from < from + duration && block.to > from);

    // Working hours, widened when the chosen time is outside them.
    const first = Math.min(loaded.day + hours.open * HOUR, Math.floor(start / HOUR) * HOUR);
    const last = Math.max(loaded.day + hours.close * HOUR, Math.min(Math.ceil((start + duration) / HOUR) * HOUR, loaded.day + DAY));
    const percent = time => ((Math.min(Math.max(time, first), last) - first) / (last - first)) * 100;
    const span = (node, from, to) => {
      node.style.left = `${percent(from)}%`;
      node.style.width = `${percent(to) - percent(from)}%`;
      return node;
    };
    const pickAt = event => {
      const box = event.currentTarget.getBoundingClientRect();
      const time = first + ((event.clientX - box.left) / box.width) * (last - first);
      onPick(Math.floor(time / STEP) * STEP);
    };

    const ticks = [];
    const every = Math.ceil((last - first) / HOUR / 5) * HOUR;
    for (let time = first; time <= last; time += every) ticks.push(time);
    const busy = rows.filter(row => clashes(start, row.blocks));
    chart.replaceChildren(
      h("div", { class: "busy-hours", "aria-hidden": "true" }, ticks.map(time => {
        const tick = h("span", {}, clock(time).replace(":00", ""));
        tick.style.left = `${percent(time)}%`;
        return tick;
      })),
      ...rows.flatMap(({ person, blocks }) => [
        h("div", { class: "busy-name", title: person.email }, person.name),
        h("div", {
          class: "busy-track", role: "img", onclick: pickAt,
          "aria-label": `${person.name}: ${blocks.length ? `busy ${blocks.map(block => range(block.from, block.to)).join(", ")}` : "free all day"}`,
        }, blocks.map(block => span(h("i", { class: block.from < start + duration && block.to > start && "clash" }), block.from, block.to))),
      ]),
      h("div", { class: "busy-layer" }, span(h("div", { class: `busy-pick${busy.length ? " clash" : ""}` }), start, start + duration)),
    );

    status.classList.toggle("problem", busy.length > 0);
    if (!busy.length) {
      status.textContent = people.length > 1 ? `Everyone is free ${range(start, start + duration)}.` : `Free ${range(start, start + duration)}.`;
      choices.replaceChildren();
      return;
    }
    status.textContent = `${nameList(busy.map(row => row.person))} ${busy.length > 1 ? "are" : "is"} busy at ${clock(start)}.`;
    suggest(rows.flatMap(row => row.blocks), clashes, duration);
  }

  /** Up to three free times closest to the chosen one, or a way to look at later days. */
  function suggest(blocks, clashes, duration) {
    const free = [];
    for (let time = loaded.day + hours.open * HOUR; time + duration <= loaded.day + hours.close * HOUR; time += STEP) {
      if (time > now() && !clashes(time, blocks)) free.push(time);
    }
    const nearest = free.sort((a, b) => Math.abs(a - wanted.start) - Math.abs(b - wanted.start)).slice(0, 3).sort((a, b) => a - b);
    choices.replaceChildren(...(nearest.length
      ? nearest.map(time => h("button", { type: "button", class: "chip", onclick: () => onPick(time) }, `Use ${clock(time)}`))
      : [h("button", { type: "button", class: "chip", onclick: searchAhead }, "Find the next free day")]));
  }

  async function searchAhead(event) {
    event.currentTarget.disabled = true;
    const tomorrow = fromInputs(dateOf(loaded.day + DAY));
    try {
      const [slot] = await api.freeTimes({
        email: wanted.people.map(person => person.email),
        date_from: dateOf(tomorrow), date_to: dateOf(tomorrow + 13 * DAY), duration_minutes: wanted.minutes,
      });
      if (slot) onPick(wall(slot.starts_at));
      else status.textContent = "There is no time in the next two weeks when everyone is free.";
    } catch (error) {
      status.textContent = error.message;
    }
  }

  return { element, update, reload: () => { loaded.day = null; return update(wanted); } };
}

/** What a conflict answer from the server offers: buttons for its suggested times. */
export function conflictChoices(error, onPick) {
  const starts = error.details?.suggested_starts ?? [];
  if (!starts.length) return null;
  return h("div", { class: "chips" }, starts.map(start =>
    h("button", { type: "button", class: "chip", onclick: () => onPick(wall(start)) }, `Use ${moment(wall(start))}`)));
}
