// The day, start and length fields with the "who is free" chart below them.
// Shared by the booking dialog and the "Move" panel.

import { createBusyChart } from "./busy.js";
import { h } from "./dom.js";
import { dateOf, fromInputs, length, now, timeOf } from "./time.js";

const LENGTHS = [15, 30, 45, 60, 90, 120, 180, 240, 480];

export function createWhen({ id, hours, start, minutes, people, ignore }) {
  const date = h("input", { id: `${id}-date`, type: "date", required: true, min: dateOf(now()), value: dateOf(start) });
  const time = h("input", { id: `${id}-time`, type: "time", required: true, step: 300, value: timeOf(start) });
  const lengths = LENGTHS.includes(minutes) ? LENGTHS : [...LENGTHS, minutes].sort((a, b) => a - b);
  const select = h("select", { id: `${id}-length` }, lengths.map(value =>
    h("option", { value, selected: value === minutes }, length(value))));
  const chart = createBusyChart({ hours, onPick: set });

  const when = {
    element: h(
      "div", { class: "block" },
      h("div", { class: "row" },
        h("label", { class: "field" }, "Day", date),
        h("label", { class: "field" }, "Starts", time),
        h("label", { class: "field" }, "Length", select)),
      chart.element,
    ),
    get start() { return fromInputs(date.value, time.value); },
    get minutes() { return Number(select.value); },
    set,
    update,
    reload: chart.reload,
  };

  function set(value) {
    date.value = dateOf(value);
    time.value = timeOf(value);
    update();
  }

  /** Redraw the chart, for example because the people changed. */
  function update() {
    if (date.value && time.value) chart.update({ people: people(), start: when.start, minutes: when.minutes, ignore });
  }

  for (const field of [date, time, select]) field.addEventListener("change", update);
  update();
  return when;
}
