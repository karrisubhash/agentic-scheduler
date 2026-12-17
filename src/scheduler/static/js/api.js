// Every request to the server goes through here: the API key, errors, and the list of endpoints.

import { $, storage } from "./dom.js";

const session = storage("sessionStorage");
let asking = null; // one dialog, even when several requests are refused at once

export const hasKey = () => Boolean(session.get("api-key"));

export class ApiError extends Error {
  constructor(status, code, message, details = {}) {
    super(message);
    Object.assign(this, { status, code, details });
  }
}

/** Ask for the API key. Only a server that has one configured answers 401. */
function askForKey(rejected) {
  asking ??= new Promise(resolve => {
    $("key-problem").hidden = !rejected;
    $("key-value").value = "";
    $("key").addEventListener("close", () => {
      session.set("api-key", $("key-value").value.trim());
      asking = null;
      resolve();
    }, { once: true });
    $("key").showModal();
  });
  return asking;
}

async function request(method, path, { query, body } = {}) {
  const url = new URL(path, location.origin);
  for (const [name, value] of Object.entries(query ?? {})) {
    for (const item of [value].flat()) if (item != null) url.searchParams.append(name, item);
  }
  const key = session.get("api-key");
  const headers = { ...(body && { "Content-Type": "application/json" }), ...(key && { "X-API-Key": key }) };

  let response;
  try {
    response = await fetch(url, { method, headers, body: body && JSON.stringify(body) });
  } catch {
    throw new ApiError(0, "offline", "The server cannot be reached. Check your connection and try again.");
  }
  if (response.status === 401) {
    await askForKey(Boolean(key));
    return request(method, path, { query, body });
  }
  // A proxy in front of the service may answer with HTML instead of our JSON.
  const answer = await response.json().catch(() => null);
  if (response.ok && answer !== null) return answer;
  const error = answer?.error;
  throw new ApiError(
    response.status,
    error?.code ?? "unexpected",
    error?.message ?? `The server could not answer this request (status ${response.status}). Try again in a moment.`,
    error?.details,
  );
}

const base = "/api/v1";
const one = id => `${base}/appointments/${id}`;

export const api = {
  info: () => request("GET", `${base}/info`),
  list: query => request("GET", `${base}/appointments`, { query }),
  get: id => request("GET", one(id)),
  book: body => request("POST", `${base}/appointments`, { body }),
  move: (id, starts_at, duration_minutes) => request("POST", `${one(id)}/reschedule`, { body: { starts_at, duration_minutes } }),
  cancel: (id, reason) => request("POST", `${one(id)}/cancel`, { body: { reason: reason || null } }),
  addMembers: (id, member_emails) => request("POST", `${one(id)}/members`, { body: { member_emails } }),
  removeMember: (id, email) => request("DELETE", `${one(id)}/members/${encodeURIComponent(email)}`),
  audit: id => request("GET", `${one(id)}/audit`),
  people: q => request("GET", `${base}/people`, { query: { q } }),
  freeTimes: query => request("GET", `${base}/availability`, { query }),
  chat: body => request("POST", `${base}/agent/chat`, { body }),
  conversation: id => request("GET", `${base}/agent/conversations/${id}`),
  steps: id => request("GET", `${base}/agent/conversations/${id}/steps`),
};
