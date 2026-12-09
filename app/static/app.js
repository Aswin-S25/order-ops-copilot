// The demo page (ADR-0013): vanilla JavaScript, no build step, no business logic. It only
// calls the API; every rule lives on the server.
//
// Everything the server sends is shown with textContent, never as HTML: answers, tool names
// and error messages can carry text from the model, buyers or the carrier.
// The token lives in memory only (not localStorage), and goes in the Authorization header,
// never in a URL (OD-4): that is why the event stream is read with fetch(), not EventSource.

const TERMINAL = new Set(["run.completed", "run.failed"]);
const RECONNECTS = 5;

const state = { token: null, conversationId: null };
const $ = (id) => document.getElementById(id);

class ApiError extends Error {}

async function api(method, path, { body, headers = {} } = {}) {
  const sent = { ...headers };
  if (state.token) sent.Authorization = `Bearer ${state.token}`;
  if (body !== undefined) sent["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method,
    headers: sent,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401 && state.token) {
    logOut();
    throw new ApiError("Your session has ended. Please log in again.");
  }
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new ApiError(failure?.error?.message ?? `The server answered ${response.status}.`);
  }
  return response.json();
}

function showError(error) {
  $("error").textContent = error ? error.message : "";
}

function addMessage(role, text) {
  const item = document.createElement("li");
  item.className = role;
  item.textContent = text;
  $("messages").append(item);
}

// --- Logging in and out --------------------------------------------------------------------

async function logIn(form) {
  const fields = new FormData(form);
  const { access_token: token } = await api("POST", "/auth/login", {
    body: {
      tenant_slug: fields.get("tenant_slug"),
      email: fields.get("email"),
      password: fields.get("password"),
    },
  });
  form.reset();
  state.token = token;
  const me = await api("GET", "/auth/me");
  $("who").textContent = `Signed in as a ${me.role}`;
  $("login").hidden = true;
  $("chat").hidden = false;
  $("logout").hidden = false;
}

function logOut() {
  state.token = null;
  state.conversationId = null;
  $("who").textContent = "";
  $("messages").replaceChildren();
  $("events").replaceChildren();
  $("ttfe").textContent = "";
  $("login").hidden = false;
  $("chat").hidden = true;
  $("timeline").hidden = true;
  $("logout").hidden = true;
}

// --- Asking, and following the run --------------------------------------------------------

async function ask(content) {
  if (!state.conversationId) {
    state.conversationId = (await api("POST", "/conversations")).id;
  }
  addMessage("user", content);
  $("events").replaceChildren();
  $("ttfe").textContent = "";
  $("timeline").hidden = false;

  const asked = performance.now();
  // A retried request with the same key returns the same run: a double click starts one run.
  const { run_id: runId } = await api(
    "POST",
    `/conversations/${state.conversationId}/messages`,
    { body: { content }, headers: { "Idempotency-Key": crypto.randomUUID() } },
  );
  await follow(runId, asked);

  // Events carry progress only; the answer is read from the conversation.
  const { messages } = await api("GET", `/conversations/${state.conversationId}/messages`);
  const answer = messages.findLast((m) => m.run_id === runId && m.role === "assistant");
  if (answer) addMessage("assistant", answer.content);
}

async function follow(runId, asked) {
  let lastId = null;
  for (let attempt = 0; attempt <= RECONNECTS; attempt += 1) {
    const headers = { Authorization: `Bearer ${state.token}` };
    if (lastId) headers["Last-Event-ID"] = lastId; // only what this page has not seen yet
    const response = await fetch(`/runs/${runId}/events`, { headers });
    if (!response.ok) throw new ApiError(`Could not follow the run (${response.status}).`);

    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      let end;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const event = parse(buffer.slice(0, end));
        buffer = buffer.slice(end + 2);
        if (!event) continue; // a keep-alive comment
        if (!$("ttfe").textContent) {
          $("ttfe").textContent = `First event after ${Math.round(performance.now() - asked)} ms`;
        }
        if (event.id) lastId = event.id;
        show(event, performance.now() - asked);
        if (TERMINAL.has(event.name)) return;
      }
    }
    // The stream ended before the run did (the server's 10-minute limit, or the network):
    // reconnect, and the server sends only what came after lastId.
  }
  throw new ApiError("Lost track of the run. Its answer will still appear in the chat.");
}

function parse(block) {
  const fields = {};
  for (const line of block.split("\n")) {
    if (line.startsWith(":")) continue;
    const colon = line.indexOf(": ");
    if (colon > 0) fields[line.slice(0, colon)] = line.slice(colon + 2);
  }
  if (!fields.event) return null;
  return { id: fields.id ?? null, name: fields.event, data: JSON.parse(fields.data ?? "{}") };
}

function show(event, atMs) {
  const item = document.createElement("li");
  item.className = event.name.replace(".", "-");
  const time = document.createElement("time");
  time.textContent = `${(atMs / 1000).toFixed(1)} s`;
  const text = document.createElement("span");
  text.textContent = describe(event.name, event.data);
  item.append(time, text);
  $("events").append(item);
}

function describe(name, data) {
  switch (name) {
    case "run.started":
      return "A worker picked up the run";
    case "llm.started":
      return "Asking the model…";
    case "llm.completed":
      return data.ok
        ? `The model answered (${data.input_tokens} in, ${data.output_tokens} out, ${data.latency_ms} ms)`
        : `The model request failed: ${data.error_code}`;
    case "tool.started":
      return `Calling ${data.tool}`;
    case "tool.completed":
      return data.ok
        ? `${data.tool} done (${data.latency_ms} ms)`
        : `${data.tool} failed: ${data.error_code}`;
    case "run.completed":
      return `Done: ${data.stop_reason}`;
    case "run.failed":
      return `The run failed: ${data.error_code}`;
    default:
      return name;
  }
}

// --- Wiring ------------------------------------------------------------------------------

function onSubmit(id, handler) {
  $(id).addEventListener("submit", async (submitted) => {
    submitted.preventDefault();
    const form = submitted.currentTarget;
    const button = form.querySelector("button");
    button.disabled = true;
    showError(null);
    try {
      await handler(form);
    } catch (error) {
      showError(error instanceof ApiError ? error : new Error("Something went wrong."));
    } finally {
      button.disabled = false;
    }
  });
}

onSubmit("login-form", logIn);
onSubmit("ask-form", async (form) => {
  const content = form.elements.content.value.trim();
  if (!content) return;
  form.reset();
  await ask(content);
});
$("logout").addEventListener("click", logOut);
