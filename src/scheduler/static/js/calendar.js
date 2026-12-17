// The calendar: week and day as a time grid, and the agenda as a list.

import { h } from "./dom.js";
import { nameList } from "./people.js";
import {
  DAY, HOUR, MINUTE, clock, dayStart, format, length, longDay, now, range, shortDay, wall, weekStart, zoneLabel,
} from "./time.js";

const HOUR_HEIGHT = 52; // pixels; the same as --hour in app.css
const SNAP = 15 * MINUTE;
const SHORTEST = 24 * MINUTE; // shorter appointments are drawn this long, so they stay readable
const AGENDA_DAYS = 14;

const pixels = time => (time / HOUR) * HOUR_HEIGHT;
const others = item => item.members.filter(member => member.role === "attendee");

/** The first day and the number of days that a view shows. */
export function period(view, anchor) {
  if (view === "week") return { from: weekStart(anchor), days: 7 };
  return { from: dayStart(anchor), days: view === "day" ? 1 : AGENDA_DAYS };
}

export function periodTitle(view, anchor) {
  const { from, days } = period(view, anchor);
  if (view === "day") return `${longDay(from)} ${format(from, { year: "numeric" })}`;
  const to = from + (days - 1) * DAY;
  const same = part => format(from, part) === format(to, part);
  const start = format(from, {
    day: "numeric",
    ...(!same({ month: "long", year: "numeric" }) && { month: "long" }),
    ...(!same({ year: "numeric" }) && { year: "numeric" }),
  });
  return `${start} – ${format(to, { day: "numeric", month: "long", year: "numeric" })}`;
}

/** Whether the person we act for organizes an appointment, attends it, or neither. */
export function roleOf(item, email) {
  return item.members.find(member => member.email === email)?.role ?? "other";
}

export function createCalendar({ view: container, onOpen, onBook, onMove, onDay }) {
  let state;
  let justDragged = false; // a drag ends with a click event, which must not open anything
  let pressed = false; // between mouse down and up, replacing the elements would lose the click
  let waiting = null;
  container.addEventListener("pointerdown", () => { pressed = true; });
  for (const name of ["pointerup", "pointercancel"]) {
    window.addEventListener(name, () => setTimeout(() => {
      pressed = false;
      if (waiting) render(waiting);
    }));
  }

  function render(next) {
    waiting = pressed ? next : null;
    if (pressed) return;
    const keepScroll = state && state.view === next.view && container.scrollTop;
    const focused = container.contains(document.activeElement) && document.activeElement.dataset.id;
    state = next;
    container.replaceChildren(state.view === "agenda" ? agenda() : grid());
    if (state.view === "agenda") container.scrollTop = keepScroll || 0;
    else container.scrollTop = keepScroll === false || keepScroll == null ? pixels((state.hours.open - 0.5) * HOUR) : keepScroll;
    if (focused) find(focused)?.focus({ preventScroll: true });
  }

  const find = id => container.querySelector(`[data-id="${id}"]`);

  // ------------------------------------------------------------ day and week

  function grid() {
    const { from, days } = period(state.view, state.anchor);
    const today = dayStart(now());
    const starts = Array.from({ length: days }, (_, index) => from + index * DAY);
    const element = h(
      "div", { class: "grid" },
      h("div", { class: "grid-head" }, h("div", { class: "zone", title: "All times are in the service's timezone" }, zoneLabel()), starts.map(day =>
        h("button", {
          type: "button", class: `day-name${day === today ? " today" : ""}`, onclick: () => onDay(day),
        }, format(day, { weekday: "short" }), h("b", {}, format(day, { day: "numeric" })),
        h("i", { class: "sr" }, ` ${format(day, { month: "long" })}${day === today ? ", today" : ""}`)))),
      h("div", { class: "hours", "aria-hidden": "true" }, Array.from({ length: 23 }, (_, index) => {
        const label = h("span", {}, clock((index + 1) * HOUR).replace(":00", ""));
        label.style.top = `${pixels((index + 1) * HOUR)}px`;
        return label;
      })),
      starts.map(column),
    );
    element.style.setProperty("--days", days);
    element.style.setProperty("--open", `${pixels(state.hours.open * HOUR)}px`);
    element.style.setProperty("--close", `${pixels(state.hours.close * HOUR)}px`);
    drawNow(element);
    return element;
  }

  function column(day) {
    const hint = h("div", { class: "slot-hint", "aria-hidden": "true" });
    hint.style.height = `${pixels(30 * MINUTE)}px`;
    const slotAt = event => {
      const y = event.clientY - element.getBoundingClientRect().top;
      return day + Math.min(Math.floor(((y / HOUR_HEIGHT) * HOUR) / (2 * SNAP)), 47) * 2 * SNAP;
    };
    const element = h("section", {
      class: "day", "aria-label": longDay(day), "data-day": day,
      onmousemove: event => {
        const slot = slotAt(event);
        hint.textContent = slot > now() ? `+ ${clock(slot)}` : "";
        hint.style.visibility = slot > now() ? "" : "hidden";
        hint.style.top = `${pixels(slot - day)}px`;
      },
      onclick: event => {
        if (justDragged || event.target !== element) return;
        const slot = slotAt(event);
        if (slot > now()) onBook(slot);
      },
    }, hint, place(day).map(box => eventButton(box, day)));
    return element;
  }

  /** Boxes for one day. Appointments that overlap share the width, side by side. */
  function place(day) {
    const boxes = state.appointments
      .map(item => ({ item, from: wall(item.starts_at), to: wall(item.ends_at) }))
      .filter(box => box.from < day + DAY && box.to > day)
      .map(box => ({ ...box, top: Math.max(box.from - day, 0), end: Math.min(box.to - day, DAY) }));
    let group = [];
    let columns = []; // for each column, when its last box ends
    let groupEnd = 0;
    const closeGroup = () => {
      for (const box of group) box.columns = columns.length;
      [group, columns, groupEnd] = [[], [], 0];
    };
    for (const box of boxes) {
      box.end = Math.max(box.end, box.top + SHORTEST);
      if (box.top >= groupEnd) closeGroup();
      const free = columns.findIndex(end => end <= box.top);
      box.column = free === -1 ? columns.length : free;
      columns[box.column] = box.end;
      groupEnd = Math.max(groupEnd, box.end);
      group.push(box);
    }
    closeGroup();
    return boxes;
  }

  function eventButton({ item, from, to, top, end, column: index, columns }, day) {
    const people = others(item);
    const time = h("span", {}, end - top > 40 * MINUTE ? range(from, to) : clock(from));
    // What the box leaves out. Screen readers say it after the visible text, and it is the hover text.
    const more = [
      item.status === "cancelled" && "cancelled", `${longDay(from)}, ${range(from, to)}`,
      people.length && `with ${nameList(people)}`,
    ].filter(Boolean).join(", ");
    const element = h(
      "button",
      {
        type: "button", "data-id": item.id, "aria-current": item.id === state.selected,
        class: ["event", roleOf(item, state.me), item.status, end - top < 40 * MINUTE && "short"].filter(Boolean).join(" "),
        onclick: () => justDragged || onOpen(item.id),
        onpointerdown: event => item.status === "scheduled" && from >= day && startDrag(event, element, time, item, from),
      },
      h("strong", {}, item.title), time,
      end - top >= 70 * MINUTE && people.length > 0 && h("span", {}, nameList(people)),
      h("i", { class: "sr" }, `, ${more}`),
      h("i", { class: "tip", "aria-hidden": "true", title: `${item.title}, ${more}` }),
    );
    element.style.top = `${pixels(top) + 1}px`;
    element.style.height = `${pixels(end - top) - 2}px`;
    element.style.left = `calc(${(index / columns) * 100}% + 2px)`;
    element.style.width = `calc(${100 / columns}% - 5px)`;
    return element;
  }

  // ------------------------------------------------------------ dragging, with a mouse only

  function startDrag(down, element, time, item, from) {
    if (down.button !== 0 || down.pointerType !== "mouse") return;
    const grabbed = down.clientY - element.getBoundingClientRect().top;
    const duration = item.duration_minutes * MINUTE;
    let target = null;

    const move = event => {
      if (target === null && Math.hypot(event.clientX - down.clientX, event.clientY - down.clientY) < 5) return;
      const days = [...container.querySelectorAll(".day")];
      const over = days.find(day => event.clientX < day.getBoundingClientRect().right) ?? days.at(-1);
      const raw = ((event.clientY - grabbed - over.getBoundingClientRect().top) / HOUR_HEIGHT) * HOUR;
      const start = Math.min(Math.max(Math.round(raw / SNAP) * SNAP, 0), DAY - SNAP);
      target = Number(over.dataset.day) + start;
      element.classList.add("dragging");
      container.classList.add("is-dragging");
      over.append(element);
      element.style.top = `${pixels(start) + 1}px`;
      element.style.left = "2px";
      element.style.width = "calc(100% - 5px)";
      time.textContent = range(target, target + duration);
      scrollNearEdges(event.clientY);
    };
    const stop = cancelled => {
      for (const [name, listener] of listeners) window.removeEventListener(name, listener);
      if (target === null) return;
      container.classList.remove("is-dragging");
      justDragged = true;
      setTimeout(() => { justDragged = false; });
      if (cancelled || target === from) render(state);
      else onMove(item, target);
    };
    const listeners = [
      ["pointermove", move],
      ["pointerup", () => stop(false)],
      ["pointercancel", () => stop(true)],
      ["keydown", event => event.key === "Escape" && stop(true)],
    ];
    for (const [name, listener] of listeners) window.addEventListener(name, listener);
  }

  function scrollNearEdges(y) {
    const { top, bottom } = container.getBoundingClientRect();
    if (y > bottom - 40) container.scrollTop += 12;
    else if (y < top + 80) container.scrollTop -= 12;
  }

  // ------------------------------------------------------------ the present moment

  function drawNow(root = container) {
    root.querySelector(".now")?.remove();
    const time = now();
    const today = root.querySelector(`[data-day="${dayStart(time)}"]`);
    if (!today) return;
    const line = h("div", { class: "now", "aria-hidden": "true" });
    line.style.top = `${pixels(time - dayStart(time))}px`;
    today.append(line);
  }
  setInterval(() => state && state.view !== "agenda" && drawNow(), MINUTE);

  // ------------------------------------------------------------ agenda

  function agenda() {
    const days = Map.groupBy(state.appointments, item => dayStart(wall(item.starts_at)));
    if (!days.size) {
      return h("div", { class: "empty" },
        h("h2", {}, "Nothing booked in these two weeks"),
        h("p", { class: "hint" }, "Book an appointment here, or ask the assistant to do it."),
        h("button", { type: "button", class: "button", onclick: () => onBook() }, "New appointment"));
    }
    return h("div", { class: "agenda" }, [...days].map(([day, items]) => h(
      "section", {},
      h("h2", { class: day === dayStart(now()) && "today" }, shortDay(day)),
      h("ul", {}, items.map(item => {
        const role = roleOf(item, state.me);
        return h("li", {}, h(
          "button",
          { type: "button", class: `agenda-item ${item.status}`, "data-id": item.id, "aria-current": item.id === state.selected, onclick: () => onOpen(item.id) },
          h("i", { class: `swatch ${role}` }),
          h("span", { class: "time" }, range(wall(item.starts_at), wall(item.ends_at))),
          h("span", { class: "what" },
            h("strong", {}, item.title),
            h("span", { class: "hint" }, [
              item.status === "cancelled" && "Cancelled", length(item.duration_minutes), others(item).length && `with ${nameList(others(item))}`, item.location,
            ].filter(Boolean).join(", "))),
        ));
      })),
    )));
  }

  // ------------------------------------------------------------ used by the rest of the page

  /** Scroll to an appointment and make it flash, after the assistant or the user changed it. */
  function flash(id) {
    const element = find(id);
    if (!element) return;
    element.scrollIntoView({ block: "nearest", inline: "nearest" });
    element.classList.add("changed");
    setTimeout(() => element.classList.remove("changed"), 2000);
  }

  function select(id) {
    if (!state) return;
    state.selected = id;
    for (const element of container.querySelectorAll("[data-id]")) element.setAttribute("aria-current", element.dataset.id === id);
  }

  return { render, flash, select };
}
