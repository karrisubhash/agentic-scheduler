// Starts the page and connects its parts: calendar, appointment panel, booking dialog, assistant.

import { api, hasKey } from "./api.js";
import { createAssistant } from "./assistant.js";
import { openBooking } from "./booking.js";
import { createCalendar, period, periodTitle } from "./calendar.js";
import { createDetails } from "./details.js";
import { $, copy, h, icon, segments, storage, toast } from "./dom.js";
import { createPicker, nameFromEmail } from "./people.js";
import { DAY, HOUR, dayStart, moment, now, setZone, toApi, wall, zoneLabel } from "./time.js";

const LIMIT = 100; // the most appointments the API returns at once
const EVERYONE = { email: "", name: "Everyone" };
const saved = storage("localStorage");
const narrow = matchMedia("(max-width: 640px)");

let hours; // { open, close }, the service's working hours
let me = saved.get("me") ?? { email: "demo@example.com", name: "Demo" };
let shown = EVERYONE; // whose calendar is on show
let view = narrow.matches ? "agenda" : "week";
let anchor; // a time inside the period on show
let appointments = [];
let ticket = 0;
let calendar, details, assistant;

// ------------------------------------------------------------ loading and drawing

function draw() {
  $("period").textContent = periodTitle(view, anchor);
  calendar.render({ view, anchor, appointments, hours, me: me.email, selected: details.id });
}

async function load() {
  const mine = ++ticket;
  const { from, days } = period(view, anchor);
  let notice = null;
  try {
    const found = await api.list({
      starts_from: toApi(view === "agenda" ? from : from - 8 * HOUR), // one may have started the evening before
      starts_before: toApi(from + days * DAY),
      member_email: shown.email || null,
      include_cancelled: $("cancelled").checked,
      limit: LIMIT,
    });
    if (mine !== ticket) return; // the user has moved on
    appointments = found;
    if (found.length === LIMIT) notice = [`Only the first ${LIMIT} appointments of this period are shown. Choose one person or a shorter period to see all of them.`];
    else if (!found.length && view !== "agenda") notice = ["Nothing is booked here. Click a time to book it, or ask the assistant."];
  } catch (error) {
    if (mine !== ticket) return;
    notice = [error.message, h("button", { type: "button", class: "button", onclick: load }, "Try again")];
    $("notice").classList.add("problem");
    $("notice").replaceChildren(...notice);
    $("notice").hidden = false;
    return;
  }
  $("notice").classList.remove("problem");
  $("notice").replaceChildren(...(notice ?? []));
  $("notice").hidden = !notice;
  draw();
}

function go(to = {}) {
  if (to.view) {
    if (to.view === "agenda" && view === "week") {
      // The agenda lists from one day on, so start where the week starts, or today if it is this week.
      const { from } = period("week", anchor);
      const today = dayStart(now());
      anchor = today >= from && today < from + 7 * DAY ? today : from;
    }
    setView(view = to.view);
  }
  if (to.anchor != null) anchor = to.anchor;
  appointments = []; // the old ones belong to another period
  draw();
  return load();
}

/** Show an appointment that has just changed. */
async function reveal(appointment) {
  const start = wall(appointment.starts_at);
  const { from, days } = period(view, anchor);
  await (start >= from && start < from + days * DAY ? load() : go({ anchor: start }));
  calendar.flash(appointment.id);
}

// ------------------------------------------------------------ actions

function book(options = {}) {
  openBooking({
    hours, me, ...options,
    onBooked: appointment => {
      toast(`Booked “${appointment.title}” for ${moment(wall(appointment.starts_at))}.`);
      reveal(appointment);
    },
  });
}

async function move(appointment, start) {
  const before = wall(appointment.starts_at);
  try {
    const moved = await api.move(appointment.id, toApi(start));
    toast(`Moved “${moved.title}” to ${moment(start)}.`, { label: "Undo", run: () => undo(appointment, before) });
    if (details.id === moved.id) details.open(moved.id);
    reveal(moved);
  } catch (error) {
    draw(); // puts it back where it was
    const conflict = error.code === "schedule_conflict";
    toast(error.message, conflict && { label: "See free times", run: () => open(appointment.id, { moveTo: start }) });
  }
}

async function undo(appointment, start) {
  try {
    reveal(await api.move(appointment.id, toApi(start)));
    if (details.id === appointment.id) details.open(appointment.id);
  } catch (error) {
    toast(`It could not be moved back. ${error.message}`);
  }
}

function open(id, options) {
  showTab("assistant"); // on a small screen the panel is on this tab
  const opened = details.open(id, options);
  calendar.select(id);
  return opened;
}

function showTab(tab) {
  $("work").dataset.tab = tab;
  setTab(tab);
}

// ------------------------------------------------------------ toolbar

const setView = segments($("views"), value => go({ view: value }));
const setTab = segments($("tabs"), tab => {
  if (tab === "assistant") details.close();
  showTab(tab);
});

function step(direction) {
  go({ anchor: dayStart(anchor) + direction * period(view, anchor).days * DAY });
}

function connectTheToolbar() {
  $("previous").addEventListener("click", () => step(-1));
  $("next").addEventListener("click", () => step(1));
  $("today").addEventListener("click", () => go({ anchor: now() }));
  $("new").addEventListener("click", () => {
    const { from } = period(view, anchor);
    book(from > now() ? { start: from + hours.open * HOUR } : {});
  });
  $("cancelled").addEventListener("change", load);
  $("theme").addEventListener("click", () => {
    const root = document.documentElement;
    const dark = getComputedStyle(root).colorScheme === "dark"
      || (!root.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("theme", root.dataset.theme); } catch { /* not remembered */ }
  });

  const whose = createPicker({
    id: "show",
    options: () => [EVERYONE, { ...me, name: `${me.name} (you)` }],
    onChange: ([person]) => { shown = person; load(); },
  });
  whose.set([shown]);
  $("show-picker").append(whose.element);

  const acting = createPicker({
    id: "me",
    onChange: ([person]) => {
      if (person.email === me.email) return;
      me = person;
      saved.set("me", me);
      assistant.startOver(`New conversation, acting as ${me.name}`);
      draw();
    },
  });
  acting.set([me]);
  $("me-picker").append(acting.element);

  // Other clients change the same calendar, so look again when the user comes back to this page.
  document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && load());
  window.addEventListener("focus", load);
  narrow.addEventListener("change", () => narrow.matches && view === "week" && go({ view: "agenda" }));
}

function describeConnections(info) {
  const command = text => h("div", { class: "command" }, h("code", {}, text),
    h("button", { type: "button", class: "button quiet square", "aria-label": "Copy", onclick: () => copy(text) }, icon("copy")));
  const key = hasKey() ? ' --header "X-API-Key: YOUR_KEY"' : "";
  const mcp = info.mcp_url && new URL(info.mcp_url, location.origin).href;
  $("connect-body").append(
    h("h3", {}, "REST API"),
    h("p", {}, "Every endpoint, ready to try: ", h("a", { href: "/docs", target: "_blank" }, "API documentation")),
    command(`curl ${location.origin}/api/v1/appointments${key.replace("--header", "-H")}`),
    ...(mcp ? [
      h("h3", {}, "MCP server"),
      h("p", {}, "For Claude, Cursor and other MCP clients, over Streamable HTTP:"),
      command(mcp),
      h("p", {}, "In Claude Code:"),
      command(`claude mcp add --transport http scheduler ${mcp}${key}`),
    ] : []),
  );
  $("connect-open").addEventListener("click", () => $("connect").showModal());
}

// ------------------------------------------------------------ start

async function start() {
  let info;
  try {
    info = await api.info();
  } catch (error) {
    $("notice").classList.add("problem");
    $("notice").replaceChildren(error.message, h("button", { type: "button", class: "button", onclick: () => location.reload() }, "Reload"));
    $("notice").hidden = false;
    return;
  }
  setZone(info.timezone);
  hours = { open: info.workday_start_hour, close: info.workday_end_hour };
  anchor = now();

  calendar = createCalendar({
    view: $("view"),
    onOpen: open,
    onBook: start => book(start && { start }),
    onMove: move,
    onDay: day => go({ view: "day", anchor: day }),
  });
  details = createDetails({
    hours,
    onChanged: (before, after, message) => { toast(message); reveal(after); },
    onClose: id => {
      calendar.select(null);
      if (narrow.matches || $("work").clientWidth <= 960) showTab("calendar");
      $("view").querySelector(`[data-id="${id}"]`)?.focus({ preventScroll: true });
    },
  });
  assistant = createAssistant({
    me: () => me,
    planners: info.planners,
    onOpen: open,
    onBook: book,
    onChanged: reveal,
  });
  connectTheToolbar();
  describeConnections(info);
  setView(view);
  setTab("calendar");
  await go();
}

start();
