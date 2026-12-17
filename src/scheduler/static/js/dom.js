// Small helpers for building the page.

export const $ = id => document.getElementById(id);

/** Create an element. Text becomes a text node, so titles written by other people cannot inject markup. */
export function h(tag, attributes, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes ?? {})) {
    if (value == null || value === false) continue;
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else element.setAttribute(name, value === true ? "" : value);
  }
  element.append(...children.flat().filter(child => child != null && child !== false));
  return element;
}

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  svg.setAttribute("class", "icon");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

/** A row of buttons of which one is pressed. Returns a function that sets the value silently. */
export function segments(container, onPick) {
  const buttons = [...container.querySelectorAll("button")];
  const set = value => {
    for (const button of buttons) button.setAttribute("aria-pressed", button.dataset.value === value);
  };
  for (const button of buttons) button.addEventListener("click", () => onPick(button.dataset.value));
  return set;
}

/** A short message at the bottom of the page, with an optional { label, run } action. */
export function toast(message, action) {
  const close = () => element.remove();
  const element = h(
    "div", { class: "toast" },
    h("span", {}, message),
    action && h("button", { type: "button", onclick: () => { close(); action.run(); } }, action.label),
    h("button", { type: "button", class: "dismiss", "aria-label": "Dismiss", onclick: close }, icon("close")),
  );
  $("toasts").replaceChildren(element); // one at a time: the newest is the one that matters
  setTimeout(close, action ? 10_000 : 5_000);
}

export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Copied.");
  } catch {
    toast("The browser did not allow copying. Select the text and copy it yourself.");
  }
}

/** Browser storage that does nothing when it is blocked. */
export function storage(area) {
  const attempt = run => { try { return run(window[area]); } catch { return null; } };
  return {
    get: key => attempt(store => JSON.parse(store.getItem(key))),
    set: (key, value) => attempt(store => store.setItem(key, JSON.stringify(value))),
    remove: key => attempt(store => store.removeItem(key)),
  };
}
