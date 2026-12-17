// The "New appointment" dialog.

import { api } from "./api.js";
import { conflictChoices } from "./busy.js";
import { $, h, icon } from "./dom.js";
import { createPicker } from "./people.js";
import { DAY, HOUR, MINUTE, dayStart, now, toApi } from "./time.js";
import { createWhen } from "./when.js";

/** The next half hour inside working hours. */
function nextSlot(hours) {
  const time = Math.ceil((now() + MINUTE) / (30 * MINUTE)) * 30 * MINUTE;
  const day = dayStart(time);
  if (time < day + hours.open * HOUR) return day + hours.open * HOUR;
  return time < day + hours.close * HOUR ? time : day + DAY + hours.open * HOUR;
}

export function openBooking({ hours, me, start = nextSlot(hours), minutes = 30, members = [], onBooked }) {
  const dialog = $("booking");
  const title = h("input", { id: "booking-name", required: true, maxlength: 200, autocomplete: "off" });
  const place = h("input", { id: "booking-place", maxlength: 200, autocomplete: "off" });
  const notes = h("textarea", { id: "booking-notes", rows: 2, maxlength: 2000 });
  const members_ = createPicker({
    id: "booking-members", multiple: true, placeholder: "Name or email address", onChange: () => when.update(),
  });
  members_.set(members.filter(person => person.email !== me.email));
  const everyone = () => [me, ...members_.people.filter(person => person.email !== me.email)];
  const when = createWhen({ id: "booking", hours, start, minutes, people: everyone });
  const problem = h("div", { class: "alert", role: "alert", hidden: true });
  const submit = h("button", { class: "button primary" }, "Book appointment");

  function fail(message, extra) {
    problem.replaceChildren(h("p", {}, message), ...(extra ? [extra] : []));
    problem.hidden = false;
    problem.scrollIntoView({ block: "nearest" });
  }

  async function book(event) {
    event.preventDefault();
    problem.hidden = true;
    if (members_.unfinished) {
      fail(`“${members_.unfinished}” is not a member yet. Pick a person from the list or type a full email address.`);
      members_.input.focus();
      return;
    }
    submit.disabled = true;
    submit.textContent = "Booking…";
    try {
      const appointment = await api.book({
        title: title.value,
        starts_at: toApi(when.start),
        duration_minutes: when.minutes,
        organizer_email: me.email,
        member_emails: members_.people.map(person => person.email),
        location: place.value.trim() || null,
        description: notes.value.trim() || null,
      });
      dialog.close();
      onBooked(appointment);
    } catch (error) {
      fail(readable(error), conflictChoices(error, time => { when.set(time); problem.hidden = true; }));
      when.reload(); // someone else may have booked meanwhile
    } finally {
      submit.disabled = false;
      submit.textContent = "Book appointment";
    }
  }

  dialog.replaceChildren(h(
    "form", { onsubmit: book },
    h("div", { class: "dialog-head" },
      h("h2", { id: "booking-title" }, "New appointment"),
      h("button", { type: "button", class: "button quiet square", "aria-label": "Close", onclick: () => dialog.close() }, icon("close"))),
    h("label", { class: "field" }, "Title", title),
    h("div", { class: "field" },
      h("label", { for: "booking-members" }, "Members"), members_.element,
      h("span", { class: "hint" }, `${me.name} (${me.email}) organizes it.`)),
    when.element,
    h("div", { class: "row" }, h("label", { class: "field" }, "Location (optional)", place)),
    h("label", { class: "field" }, "Notes (optional)", notes),
    problem,
    h("div", { class: "dialog-foot" },
      h("button", { type: "button", class: "button", onclick: () => dialog.close() }, "Cancel"), submit),
  ));
  dialog.showModal();
  title.focus();
}

/** The server's message, with the details of a validation error. */
export function readable(error) {
  const problems = error.details?.problems;
  if (!problems?.length) return error.message;
  return problems.map(({ field, problem }) => `${field.split(".").slice(1).join(" ").replaceAll("_", " ")}: ${problem}`).join(". ");
}
