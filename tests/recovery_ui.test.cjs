// Exercise the actual bank UI handlers with a minimal DOM and scripted HTTP replies.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../ui/app.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "../ui/index.html"), "utf8");
const id = "test-intent";
const result = {status: "completed", operation_id: "receipt-1"};
const receipt = {id, status: "completed", result};
const retry = {id, status: "no_receipt", type: "transfer", preview: {
  amount: "21", currency: "RUB", from_account: "source", to_account: "recipient",
  description: "Test transfer",
}};

function element() {
  const classes = new Set();
  return {
    classList: {
      add: name => classes.add(name), remove: name => classes.delete(name),
      toggle: (name, active) => active ? classes.add(name) : classes.delete(name),
      contains: name => classes.has(name),
    },
    addEventListener(event, fn) { this[event] = fn; },
    append() {}, remove() {}, replaceChildren() {},
  };
}

function start(responses, stored = new Map()) {
  const nodes = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(m => [m[1], element()]));
  const node = name => nodes.get(name);
  const calls = [], messages = [];
  const ctx = vm.createContext({
    URLSearchParams, AbortSignal, location: {search: ""}, crypto: {randomUUID: () => "chat"},
    sessionStorage: {
      getItem: key => stored.get(key), setItem: (key, value) => stored.set(key, value),
      removeItem: key => stored.delete(key),
    },
    document: {getElementById: node, createElement: element, querySelectorAll: () => []},
    notify: (_, text) => messages.push(text),
    async transport(url, options, kind) {
      calls.push({url, method: options.method || "GET", kind, body: options.body, cache: options.cache});
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return next;
    },
  });
  vm.runInContext(source + `
    api = transport;
    addMessage = notify;
    setAgentStatus = () => {};
    loadConversations = loadDashboard = async () => {};
    globalThis.ui = {state, restoreReminder, sendChat, startNewConversation};
  `, ctx);
  ctx.ui.restoreReminder();
  return {node, calls, messages, stored, ...ctx.ui,
    pay: () => ctx.ui.sendChat("Подтверждаю", {confirm_action_id: id})};
}

for (const status of [409, 503, undefined]) {
  test("recover by GET only after " + (status || "network failure"), async () => {
    const ui = start([Object.assign(new Error("offline"), {status}), receipt]);
    await ui.pay();
    assert.deepEqual(ui.calls.map(c => c.method), ["POST", "GET"]);
    const read = ui.calls[1];
    assert.equal(read.url, "/approval/intents/test-intent/recovery");
    assert.equal(read.kind, "approval");
    assert.equal(read.cache, "no-store");
    assert.match(ui.messages.at(-1), /receipt-1/);
    assert.equal(ui.state.recovery, null);
  });
}

test("an unavailable bank keeps only a reminder and survives reload", async () => {
  const ui = start([new Error(), new Error()]);
  await ui.pay();
  assert.equal(ui.stored.get("bank.recovery.chat"), id);
  assert.equal(ui.state.pendingConfirmation, null);
  assert.match(ui.node("recovery-status").textContent, /неизвестен/);
  await ui.sendChat("Снова", {action: {type: "transfer"}});
  assert.equal(ui.calls.length, 2);
  const next = start([receipt], ui.stored);
  assert.equal(next.calls.length, 0);
  await next.node("check-receipt").click();
  assert.deepEqual(next.calls.map(c => c.method), ["GET"]);
  assert.equal(next.stored.has("bank.recovery.chat"), false);
});

test("only an explicit retry posts the original ID", async () => {
  const ui = start([new Error(), retry, {id, status: "confirmed"},
    {message: "Готово", data: {result}, intent: "action"}]);
  await ui.pay();
  assert.equal(ui.calls.length, 2);
  assert.match(ui.node("approval-details").textContent, /recipient/);
  await ui.node("confirm-button").click();
  assert.equal(ui.calls[2].url, "/approval/intents/test-intent/confirm");
  assert.equal(JSON.parse(ui.calls[3].body).confirm_action_id, id);
  assert.equal(ui.state.recovery, null);
});

for (const bad of [{...receipt, id: "wrong"}, {id, status: "completed"}, {id, status: "unconfirmed"}]) {
  test("ambiguous response " + JSON.stringify(bad), async () => {
    const ui = start([{data: {}}, bad]);
    await ui.pay();
    assert.equal(ui.state.pendingConfirmation, null);
    assert.equal(ui.state.recovery.id, id);
    assert.equal(ui.messages.length, 1);
  });
}

test("a stale result cannot change a different conversation", async () => {
  let deliver;
  const ui = start([new Error(), new Promise(resolve => { deliver = resolve; })]);
  const work = ui.pay();
  await new Promise(resolve => setImmediate(resolve));
  ui.state.conversationId = "new";
  ui.restoreReminder();
  deliver(receipt);
  await work;
  assert.equal(ui.messages.length, 1);
  assert.equal(ui.stored.get("bank.recovery.chat"), id);
  assert.equal(ui.state.recovery, null);
});

test("expiry without receipt never dispatches again", async () => {
  const ui = start([new Error(), {id, status: "expired"}]);
  await ui.pay();
  assert.equal(ui.calls.length, 2);
  assert.equal(ui.state.pendingConfirmation, null);
  assert.equal(ui.state.recovery, null);
  assert.match(ui.messages.at(-1), /истёк/);
});
