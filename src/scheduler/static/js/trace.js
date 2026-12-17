// The agent's reasoning log: which tools it called, why, with what, and what came back.

import { h } from "./dom.js";

export const plannerName = name => (name === "rules" ? "offline planner" : name.split(":").slice(1).join(":") || name);

/** A step's result as data. Long results are shortened by the agent and are then not valid JSON. */
export function resultOf(step) {
  try {
    return JSON.parse(step.result);
  } catch {
    return null;
  }
}

const show = value => (typeof value === "string" ? value : JSON.stringify(value));

export function traceList(steps) {
  return h("ol", {}, steps.map(step => {
    const data = resultOf(step);
    const outcome = step.kind === "blocked" ? "blocked" : step.is_error ? data?.code?.replaceAll("_", " ") ?? "error" : null;
    return h(
      "li", {},
      h("div", { class: "step-head" },
        h("code", {}, step.tool_name),
        h("span", { class: outcome && "problem" }, outcome ?? `${step.duration_ms} ms`)),
      step.reasoning && h("p", {}, step.reasoning),
      step.arguments && Object.keys(step.arguments).length > 0 && h("dl", { class: "arguments" },
        Object.entries(step.arguments).flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, show(value))])),
      h("details", {}, h("summary", {}, "Result"), h("pre", {}, data ? JSON.stringify(data, null, 2) : step.result ?? "")),
    );
  }));
}

/** The log of one answer, folded. Null when the agent answered without using a tool. */
export function trace(steps) {
  const calls = steps.filter(step => step.tool_name);
  if (!calls.length) return null;
  const time = calls.reduce((sum, step) => sum + step.duration_ms, 0);
  return h(
    "details", { class: "trace" },
    h("summary", {}, `${calls.length} tool ${calls.length === 1 ? "call" : "calls"}, ${time} ms, ${plannerName(calls[0].planner)}`),
    traceList(calls),
  );
}
