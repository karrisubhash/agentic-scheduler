// The person picker: a text field that suggests people and also accepts a new email address.
// Used for "Acting as" and "Calendar of" (one person) and for the members of an appointment (several).

import { api } from "./api.js";
import { h, icon } from "./dom.js";

const EMAIL = /^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$/;

/** The name the service gives to an address it has not seen before. */
export function nameFromEmail(email) {
  const words = email.split("@")[0].split(/[._]/).filter(Boolean);
  return words.map(word => word[0].toUpperCase() + word.slice(1)).join(" ");
}

/** "Priya and Rahul", "Priya, Rahul and 2 others" */
export function nameList(people, most = 3) {
  const names = people.map(person => person.name);
  if (names.length > most) names.splice(most - 1, Infinity, `${names.length - most + 1} others`);
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

export function createPicker({ id, multiple = false, placeholder = "", options = () => [], onChange = () => {} }) {
  const input = h("input", {
    id, type: "text", role: "combobox", autocomplete: "off", spellcheck: "false", placeholder,
    "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": `${id}-list`,
  });
  const box = h("div", { class: "picker-box" }, input, !multiple && icon("down"));
  const list = h("ul", { class: "picker-list", id: `${id}-list`, role: "listbox", hidden: true });
  const element = h("div", { class: "picker" }, box, list);
  let chosen = [];
  let shown = [];
  let active = 0;
  let latest = 0;
  let current = true; // false while the list does not yet match what was typed
  let timer;

  function set(people) {
    chosen = people;
    for (const old of box.querySelectorAll(".picker-person")) old.remove();
    if (multiple) {
      input.value = "";
      input.placeholder = chosen.length ? "" : placeholder;
      for (const person of chosen) {
        input.before(h("span", { class: "picker-person", title: person.email }, person.name, h("button", {
          type: "button", "aria-label": `Remove ${person.name}`, onclick: () => remove(person),
        }, icon("close"))));
      }
    } else {
      input.value = chosen[0]?.name ?? "";
      input.title = chosen[0]?.email ?? "";
    }
  }

  function choose(person) {
    set(multiple ? [...chosen, person] : [person]);
    close();
    if (!multiple) input.blur();
    onChange(chosen);
  }

  function remove(person) {
    set(chosen.filter(other => other !== person));
    input.focus();
    onChange(chosen);
  }

  function close() {
    latest += 1; // an answer still on its way must not open the list again
    clearTimeout(timer);
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function show(people, message) {
    shown = people;
    current = true;
    list.replaceChildren(
      ...people.map((person, index) => h("li", {
        id: `${id}-${index}`, role: "option",
        onmousedown: event => event.preventDefault(), // keep the focus in the field
        onclick: () => choose(person),
        onmousemove: () => mark(index),
      }, person.name, person.email && h("small", {}, person.email))),
      ...(message ? [h("li", { class: "none", role: "presentation" }, message)] : []),
    );
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
    mark(0);
  }

  function mark(index) {
    active = index;
    shown.forEach((_, i) => list.children[i].setAttribute("aria-selected", i === index));
    if (!shown.length) return input.removeAttribute("aria-activedescendant");
    input.setAttribute("aria-activedescendant", `${id}-${index}`);
    list.children[index].scrollIntoView({ block: "nearest" });
  }

  async function suggest() {
    const text = input.value.trim().toLowerCase();
    const ticket = ++latest;
    if (!text) return multiple ? close() : show(options(), "Type a name or an email address.");
    let people;
    try {
      people = await api.people(text);
    } catch (error) {
      if (ticket === latest) show([], error.message);
      return;
    }
    if (ticket !== latest) return;
    const taken = new Set(multiple ? chosen.map(person => person.email) : []);
    const known = people.some(person => person.email === text);
    people = people.filter(person => !taken.has(person.email));
    if (EMAIL.test(text) && !known && !taken.has(text)) people.push({ email: text, name: nameFromEmail(text) });
    show(people, people.length ? "" : "No match. Type a full email address to add someone new.");
  }

  /** Accept an address that was typed in full without picking it from the list. */
  function accept() {
    const text = input.value.trim().replace(/,$/, "").toLowerCase();
    if (!EMAIL.test(text) || chosen.some(person => person.email === text)) return false;
    choose(shown.find(person => person.email === text) ?? { email: text, name: nameFromEmail(text) });
    return true;
  }

  input.addEventListener("input", () => {
    current = false;
    clearTimeout(timer);
    timer = setTimeout(suggest, 150);
  });
  input.addEventListener("focus", () => {
    if (multiple) return;
    input.select();
    show(options(), "Type a name or an email address.");
  });
  input.addEventListener("blur", () => {
    if (multiple) accept();
    else set(chosen); // an unfinished search does not change the choice
    close();
  });
  input.addEventListener("keydown", async event => {
    const open = !list.hidden;
    if (event.key === "Escape" && open) {
      event.preventDefault(); // closes the list, not the dialog around it
      close();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) suggest();
      else if (shown.length) mark((active + (event.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length);
    } else if (event.key === "Enter" && input.value.trim()) {
      event.preventDefault(); // never submits the form with half a name in the field
      if (!current) {
        clearTimeout(timer);
        await suggest();
      }
      if (!list.hidden && shown[active]) choose(shown[active]);
    } else if (event.key === "," && multiple) {
      event.preventDefault();
      accept();
    } else if (event.key === "Backspace" && multiple && !input.value && chosen.length) {
      remove(chosen.at(-1));
    }
  });
  box.addEventListener("click", event => event.target === box && input.focus());

  return {
    element,
    input,
    set,
    get people() { return chosen; },
    /** Text that is neither a chosen person nor a complete address. */
    get unfinished() { return multiple ? input.value.trim() : ""; },
  };
}
