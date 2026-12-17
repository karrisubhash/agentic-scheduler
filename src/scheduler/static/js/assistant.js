// The chat with the agent.

import { api } from "./api.js";
import { $, h, segments, storage } from "./dom.js";
import { nameFromEmail } from "./people.js";
import { clock, dayStart, shortDay, timeOf, wall } from "./time.js";
import { plannerName, resultOf, trace } from "./trace.js";

const WRITES = ["book_appointment", "reschedule_appointment", "cancel_appointment", "add_members", "remove_members"];
const EXAMPLES = [
  "What do I have coming up?",
  "When are Priya and Rahul free tomorrow for 45 minutes?",
  "Book a design review with Priya tomorrow at 12pm",
  "How many appointments do I have?",
];

export function createAssistant({ me, planners, onOpen, onBook, onChanged }) {
  const log = $("log");
  const field = $("message");
  const session = storage("sessionStorage"); // the conversation survives a reload, not the tab
  let conversation = null; // { id, email, mode }
  let mode = "read_write";
  let busy = false;

  const setMode = segments($("modes"), value => {
    if (value === mode || busy) return;
    mode = value;
    setMode(mode);
    startOver(mode === "read_only" ? "New conversation, read-only" : "New conversation, changes allowed");
  });
  setMode(mode);
  // The last planner is always the offline one, which answers when every model is unavailable.
  $("planner").textContent = planners[0] === "rules"
    ? "Offline planner: understands plainly worded requests"
    : `Runs on ${plannerName(planners[0])}${planners.length > 2 ? ", with fallback models" : ""}`;

  // ------------------------------------------------------------ conversation

  /** Forget the conversation. With a label, the old messages stay above a divider. */
  function startOver(label) {
    conversation = null;
    session.remove("conversation");
    for (const old of log.querySelectorAll(".follow")) old.remove();
    const onlyWelcome = !log.querySelector(".you");
    if (!label || onlyWelcome) log.replaceChildren(welcome());
    else log.append(h("p", { class: "divider" }, label));
    toEnd();
  }

  function welcome() {
    const examples = mode === "read_only" ? EXAMPLES.filter(text => !text.startsWith("Book")) : EXAMPLES;
    return h("div", { class: "welcome" },
      h("p", {}, "Ask for what you need, then follow up with “move it to 3pm”. The assistant remembers which appointment you mean."),
      h("ul", {}, examples.map(text => h("li", {}, chip(text, () => send(text))))));
  }

  async function restore() {
    const saved = session.get("conversation");
    log.replaceChildren(welcome());
    if (!saved || saved.email !== me().email) return;
    try {
      const [{ messages }, steps] = await Promise.all([api.conversation(saved.id), api.steps(saved.id)]);
      const turns = [];
      for (const message of messages) {
        if (message.role === "user") turns.push({ text: message.content });
        else if (message.role === "assistant" && message.content) turns.at(-1).reply = message.content;
      }
      const logged = [...Map.groupBy(steps, step => step.turn).values()];
      const complete = logged.length === turns.length; // otherwise we cannot tell which steps belong where
      if (!turns.length || busy || conversation) return;
      log.replaceChildren(...turns.flatMap(({ text, reply }, index) => [
        h("div", { class: "you" }, text),
        reply ? answer(reply, complete ? logged[index] : []) : h("p", { class: "hint" }, "This message was not answered."),
      ]));
      conversation = saved;
      mode = saved.mode;
      setMode(mode);
      toEnd();
    } catch {
      session.remove("conversation"); // it belongs to another database or is gone: start fresh
    }
  }

  async function send(text) {
    if (busy) return;
    setBusy(true);
    log.querySelector(".welcome")?.remove();
    for (const old of log.querySelectorAll(".follow")) old.remove();
    const working = h("p", { class: "working" }, "Working", h("i"), h("i"), h("i"));
    log.append(h("div", { class: "you" }, text), working);
    toEnd();
    const { email } = me();
    try {
      const result = await api.chat({
        message: text, user_email: email, conversation_id: conversation?.id ?? null, ...(!conversation && { mode }),
      });
      conversation = { id: result.conversation_id, email, mode };
      session.set("conversation", conversation);
      const element = answer(result.reply, result.steps);
      working.replaceWith(element);
      const follow = followUps(result.steps);
      if (follow) element.append(follow);
      const changes = result.steps.filter(step => WRITES.includes(step.tool_name) && !step.is_error && step.kind === "tool_call");
      if (changes.length) onChanged(resultOf(changes.at(-1)));
    } catch (error) {
      working.replaceWith(h("div", { class: "reply" },
        h("p", { class: "problem", role: "alert" }, error.message),
        h("div", { class: "chips follow" }, chip("Try again", () => send(text)))));
    }
    setBusy(false);
    toEnd();
  }

  function setBusy(value) {
    busy = value;
    $("send").disabled = busy;
    $("reset").disabled = busy;
  }

  const toEnd = () => { log.scrollTop = log.scrollHeight; };
  const chip = (text, onclick) => h("button", { type: "button", class: "chip", onclick }, text);

  // ------------------------------------------------------------ answers

  function answer(text, steps) {
    return h("div", { class: "reply" }, prose(text, mentioned(steps)), trace(steps));
  }

  /** Appointments in the results, by title, so that the answer can link to them. */
  function mentioned(steps) {
    const byTitle = new Map();
    for (const item of steps.filter(step => step.tool_name && !step.is_error).flatMap(step => resultOf(step) ?? [])) {
      if (!item.id || !item.title) continue;
      const ids = byTitle.get(item.title) ?? [];
      if (!ids.includes(item.id)) byTitle.set(item.title, [...ids, item.id]);
    }
    return byTitle;
  }

  /** Paragraphs, lists and **bold**, which is all the formatting that models use in short answers. */
  function prose(text, titles) {
    const left = new Map([...titles].map(([title, ids]) => [title, [...ids]]));
    const escaped = [...titles.keys()].sort((a, b) => b.length - a.length).map(title => title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    const pattern = new RegExp([String.raw`\*\*(.+?)\*\*`, ...escaped].join("|"), "g");

    function inline(line) {
      const nodes = [];
      let last = 0;
      for (const match of line.matchAll(pattern)) {
        nodes.push(line.slice(last, match.index));
        last = match.index + match[0].length;
        const title = match[1] ?? match[0];
        const ids = left.get(title);
        if (ids) {
          const id = ids.length > 1 ? ids.shift() : ids[0]; // the same title again means the next appointment
          nodes.push(h("button", { type: "button", class: "link", onclick: () => onOpen(id) }, title));
        } else nodes.push(h("b", {}, title));
      }
      return [...nodes, line.slice(last)];
    }

    const root = h("div", { class: "prose" });
    for (const line of text.split("\n").map(part => part.trim()).filter(Boolean)) {
      const item = /^[-*•]\s+(.*)/.exec(line);
      if (!item) root.append(h("p", {}, inline(line)));
      else {
        if (root.lastChild?.tagName !== "UL") root.append(h("ul"));
        root.lastChild.append(h("li", {}, inline(item[1])));
      }
    }
    return root;
  }

  /** What the user is likely to want next, from the last tool that ran. */
  function followUps(steps) {
    const last = steps.findLast(step => step.tool_name);
    const data = last && resultOf(last);
    if (!data) return null;
    let chips = [];
    if (last.is_error) {
      chips = (data.details?.suggested_starts ?? []).map(start => {
        const time = wall(start);
        return chip(`${shortDay(time)}, ${clock(time)}`, () => send(`${shortDay(time)}, ${clock(time)}`));
      });
    } else if (last.tool_name === "find_free_slots" && mode === "read_write") {
      const slots = data.slice(0, 4).map(slot => wall(slot.starts_at));
      const oneDay = new Set(slots.map(dayStart)).size === 1;
      const members = last.arguments.member_emails.map(email => ({ email, name: nameFromEmail(email) }));
      chips = slots.map(start => chip(
        `Book ${oneDay ? "" : `${shortDay(start)}, `}${clock(start)}`,
        () => onBook({ start, minutes: last.arguments.duration_minutes ?? 30, members }),
      ));
    } else if (WRITES.includes(last.tool_name) && data.status === "scheduled") {
      const move = timeOf(wall(data.starts_at)) === "16:00" ? "Move it to 11am" : "Move it to 4pm";
      chips = [move, "Cancel it"].map(text => chip(text, () => send(text)));
    }
    return chips.length ? h("div", { class: "chips follow" }, chips) : null;
  }

  // ------------------------------------------------------------ form

  $("composer").addEventListener("submit", event => {
    event.preventDefault();
    const text = field.value.trim();
    if (!text || busy) return;
    field.value = "";
    send(text);
  });
  field.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    $("composer").requestSubmit();
  });
  $("reset").addEventListener("click", () => { startOver(); field.focus(); });

  restore();
  return { startOver };
}
