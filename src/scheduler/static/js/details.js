// One appointment: its time, members and history, and the actions on it.

import { api } from "./api.js";
import { readable } from "./booking.js";
import { conflictChoices } from "./busy.js";
import { $, h, icon } from "./dom.js";
import { createPicker, nameList } from "./people.js";
import { length, longDay, moment, range, toApi, wall } from "./time.js";
import { resultOf, traceList } from "./trace.js";
import { createWhen } from "./when.js";

const SOURCES = { rest: "this page or the REST API", agent: "the assistant", mcp: "an MCP client", seed: "demo data" };
const TOOLS = {
  booked: "book_appointment", rescheduled: "reschedule_appointment", cancelled: "cancel_appointment",
  members_added: "add_members", members_removed: "remove_members",
};

export function createDetails({ hours, onChanged, onClose }) {
  const root = $("details");
  let current = null; // the appointment on show
  let ticket = 0;

  async function open(id, { moveTo } = {}) {
    const mine = ++ticket;
    root.hidden = false;
    $("assistant").hidden = true;
    if (current?.id !== id) {
      current = { id };
      root.replaceChildren(head("Loading…"));
    }
    try {
      const appointment = await api.get(id);
      if (mine === ticket) render(appointment, moveTo);
    } catch (error) {
      if (mine === ticket) root.replaceChildren(head("Appointment"), h("div", { class: "details-body" }, h("p", { class: "problem" }, error.message)));
    }
    if (mine === ticket) root.focus({ preventScroll: true });
  }

  function close() {
    if (root.hidden) return;
    ticket += 1;
    const id = current?.id;
    current = null;
    root.hidden = true;
    $("assistant").hidden = false;
    onClose(id);
  }

  const head = title => h("div", { class: "side-head" }, h("h2", {}, title),
    h("button", { type: "button", class: "button quiet square", "aria-label": "Close and return to the assistant", onclick: close }, icon("close")));

  function render(item, moveTo) {
    current = item;
    const scheduled = item.status === "scheduled";
    const from = wall(item.starts_at);
    const to = wall(item.ends_at);
    const form = h("div", { hidden: true }); // "Move" and "Cancel" open here
    const history = h("div", { class: "block" }, h("h3", {}, "History"), h("p", { class: "hint" }, "Loading…"));

    root.replaceChildren(head(item.title), h(
      "div", { class: "details-body" },
      h("div", {},
        h("p", { class: "when" }, longDay(from)),
        h("p", {}, `${range(from, to)} `, h("span", { class: "hint" }, length(item.duration_minutes))),
        item.location && h("p", {}, item.location),
        !scheduled && h("p", { class: "problem" }, item.cancel_reason ? `Cancelled: ${item.cancel_reason}` : "Cancelled")),
      item.description && h("p", { class: "note" }, item.description),
      scheduled && h("div", { class: "actions" },
        h("button", { type: "button", class: "button", onclick: () => showMove(item, form, from) }, "Move"),
        h("button", { type: "button", class: "button danger", onclick: () => showCancel(item, form) }, "Cancel appointment")),
      form,
      members(item, scheduled),
      history,
    ));
    loadHistory(item.id, history);
    if (moveTo && scheduled) showMove(item, form, moveTo);
  }

  /** Run a change. On success the whole panel is drawn again; on failure `problem` says why. */
  async function change(work, message, button, problem, onPick) {
    button.disabled = true;
    problem.hidden = true;
    try {
      const before = current;
      const after = await work();
      if (current?.id === after.id) render(after);
      onChanged(before, after, message(after));
      return true;
    } catch (error) {
      button.disabled = false;
      problem.replaceChildren(h("p", {}, readable(error)), ...[onPick && conflictChoices(error, onPick)].filter(Boolean));
      problem.hidden = false;
      return false;
    }
  }

  const alertBox = () => h("div", { class: "alert", role: "alert", hidden: true });

  // ------------------------------------------------------------ move and cancel

  function showPanel(form, ...content) {
    form.replaceChildren(h("form", { class: "panel" }, ...content));
    form.hidden = false;
    form.querySelector("input")?.focus();
    form.scrollIntoView({ block: "nearest" });
    return form.firstChild;
  }

  const dismiss = (form, label) => h("button", { type: "button", class: "button quiet", onclick: () => { form.hidden = true; } }, label);

  function showMove(item, form, start) {
    const when = createWhen({
      id: "move", hours, start, minutes: item.duration_minutes, people: () => item.members, ignore: item.id,
    });
    const submit = h("button", { class: "button primary" }, "Move appointment");
    const problem = alertBox();
    showPanel(form, when.element, problem, h("div", { class: "actions" }, submit, dismiss(form, "Keep the time"))).addEventListener("submit", async event => {
      event.preventDefault();
      const moved = await change(
        () => api.move(item.id, toApi(when.start), when.minutes),
        after => `Moved “${after.title}” to ${moment(wall(after.starts_at))}.`,
        submit, problem, time => { when.set(time); problem.hidden = true; },
      );
      if (!moved) when.reload();
    });
  }

  function showCancel(item, form) {
    const reason = h("input", { id: "cancel-reason", maxlength: 500, autocomplete: "off" });
    const submit = h("button", { class: "button danger" }, "Cancel appointment");
    const problem = alertBox();
    showPanel(
      form, h("p", {}, "This frees the time for everyone and cannot be undone."),
      h("label", { class: "field" }, "Reason (optional)", reason), problem,
      h("div", { class: "actions" }, submit, dismiss(form, "Keep it")),
    ).addEventListener("submit", event => {
      event.preventDefault();
      change(() => api.cancel(item.id, reason.value.trim()), after => `Cancelled “${after.title}”.`, submit, problem);
    });
  }

  // ------------------------------------------------------------ members

  function members(item, editable) {
    const problem = alertBox();
    const list = h("ul", { class: "members" }, item.members.map(member => h(
      "li", {},
      h("span", {}, member.name, h("small", {}, member.email)),
      member.role === "organizer"
        ? h("span", { class: "hint" }, "Organizer")
        : editable && h("button", {
          type: "button", class: "button quiet square", "aria-label": `Remove ${member.name}`,
          onclick: event => change(() => api.removeMember(item.id, member.email), () => `Removed ${member.name}.`, event.currentTarget, problem),
        }, icon("close")),
    )));
    const block = h("div", { class: "block" }, h("h3", {}, "Members"), list);
    if (!editable) return block;

    const picker = createPicker({ id: "add-member", multiple: true, placeholder: "Name or email address" });
    const submit = h("button", { class: "button" }, "Add");
    block.append(h("form", {
      class: "add-member",
      onsubmit: event => {
        event.preventDefault();
        if (picker.unfinished || !picker.people.length) return picker.input.focus();
        const added = picker.people;
        change(() => api.addMembers(item.id, added.map(person => person.email)), () => `Added ${nameList(added)}.`, submit, problem);
      },
    }, h("label", { class: "sr", for: "add-member" }, "Add members"), picker.element, submit), problem);
    return block;
  }

  // ------------------------------------------------------------ history

  async function loadHistory(id, block) {
    let content;
    try {
      const entries = await api.audit(id);
      content = h("ol", { class: "history" }, entries.reverse().map(entry => h(
        "li", {},
        h("p", {}, sentence(entry)),
        h("p", { class: "hint" }, `${moment(wall(entry.created_at))}, through ${SOURCES[entry.source] ?? entry.source}`),
        entry.conversation_id && TOOLS[entry.action] && reasons(entry, id),
      )));
    } catch (error) {
      content = h("p", { class: "problem" }, `The history could not be loaded. ${error.message}`);
    }
    block.replaceChildren(block.firstChild, content);
  }

  function sentence({ action, before, after }) {
    const emails = item => new Set(item.members.map(member => member.email));
    const missing = (from, item) => nameList(from.members.filter(member => !emails(item).has(member.email)));
    switch (action) {
      case "booked": return `Booked for ${moment(wall(after.starts_at))}`;
      case "rescheduled": return before.starts_at === after.starts_at
        ? `Length changed from ${length(before.duration_minutes)} to ${length(after.duration_minutes)}`
        : `Moved from ${moment(wall(before.starts_at))} to ${moment(wall(after.starts_at))}`;
      case "members_added": return `Added ${missing(after, before)}`;
      case "members_removed": return `Removed ${missing(before, after)}`;
      case "cancelled": return "Cancelled";
      default: return action;
    }
  }

  /** The steps the assistant took in the turn that made this change, loaded when they are opened. */
  function reasons(entry, id) {
    const element = h("details", { class: "trace" }, h("summary", {}, "Show the assistant's steps"));
    element.addEventListener("toggle", async () => {
      try {
        const steps = await api.steps(entry.conversation_id);
        const distance = step => Math.abs(Date.parse(step.created_at) - Date.parse(entry.created_at));
        const [cause] = steps
          .filter(step => step.tool_name === TOOLS[entry.action] && !step.is_error && resultOf(step)?.id === id)
          .sort((a, b) => distance(a) - distance(b));
        element.append(cause
          ? traceList(steps.filter(step => step.turn === cause.turn && step.tool_name))
          : h("p", { class: "hint" }, "The steps are no longer available."));
      } catch (error) {
        element.append(h("p", { class: "problem" }, error.message));
      }
    }, { once: true });
    return element;
  }

  return { open, close, get id() { return current?.id ?? null; } };
}
