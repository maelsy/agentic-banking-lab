// Exercise the browser controller without a browser, network or customer data.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { webcrypto } = require("node:crypto");
const read = name => fs.readFileSync(path.join(__dirname, "../../ui", name), "utf8");
const nodes = new Map();
for (const [, id] of read("index.html").matchAll(/id="([^"]+)"/g)) {
  const classes = new Set();
  nodes.set(id, {
    addEventListener() {}, focus() {},
    classList: {
      add: key => classes.add(key), remove: key => classes.delete(key),
      contains: key => classes.has(key),
      toggle: (key, enabled) => enabled ? classes.add(key) : classes.delete(key),
    },
  });
}
const get = id => {
  assert.ok(nodes.has(id), id);
  return nodes.get(id);
};
const errors = [];
const requests = [];
const replies = [];
let executions = 0;
const context = vm.createContext({
  crypto: webcrypto, URLSearchParams, location: { search: "" },
  sessionStorage: {getItem() {}, setItem() {}},
  document: {getElementById: get, querySelectorAll: () => []},
});
for (const name of ["risk.js", "app.js"]) vm.runInContext(read(name), context);
const sendDraft = context.sendChat;
context.addMessage = (_, message) => errors.push(message);
context.sendChat = async () => { executions++; };
context.api = async (url, options, client) => {
  assert.equal(client, "approval");
  requests.push({url, body: options.body && JSON.parse(options.body)});
  return replies.shift();
};
const intent = () => ({
  id: "sample", adaptive: true, type: "service_payment",
  preview: { currency: "RUB", amount: "20", provider: "utility", account_reference: "123" },
});

async function run() {
  context.showApproval({...intent(), origin_signals: {memory: true, external: true}});
  for (const id of ["origin-memory", "origin-external"]) {
    assert.equal(get(id).checked, true);
    assert.equal(get(id).disabled, true);
  }
  assert.match(get("approval-details").textContent, /совпали/);
  context.showApproval(intent());
  assert.equal(get("origin-memory").disabled, false);
  assert.equal(get("origin-external").disabled, false);
  assert.equal(get("origin-external").checked, false);
  get("origin-memory").checked = true;
  replies.push({status: "recheck", digest: "snapshot", risk: {score: 40, factors: {memory: 15}}});
  await context.confirmOperation();
  assert.deepEqual(requests[0].body, {external: false, memory: true});
  await context.confirmOperation();
  assert.equal(requests.length, 1);
  assert.equal(executions, 0);
  assert.equal(errors.length, 1);
  get("recheck-amount").value = "20,00";
  get("recheck-provider").value = "utility";
  get("recheck-destination").value = "123";
  replies.push({status: "confirmed"});
  await context.confirmOperation();
  assert.equal(requests[1].url, "/approval/intents/sample/recheck");
  assert.deepEqual(requests[1].body, {
    digest: "snapshot", amount: "20.00", destination: "123", provider: "utility",
  });
  assert.equal(executions, 1);

  context.showApproval(intent());
  assert.equal(get("recheck-amount").value, "");
  assert.equal(get("origin-memory").checked, false);
  replies.push({status: "hold", risk: {score: 80, factors: {}}});
  await context.confirmOperation();
  assert.ok(get("confirm-button").classList.contains("hidden"));
  context.showApproval(intent());
  assert.ok(!get("confirm-button").classList.contains("hidden"));
  replies.push({status: "awaiting_review"});
  await context.confirmOperation();
  assert.equal(executions, 1);
  replies.push({status: "confirmed"});
  await context.confirmOperation();
  assert.equal(executions, 2);
  const sent = [];
  get("messages").append = () => {};
  context.document.createElement = () => ({remove() {}});
  context.setAgentStatus = () => {};
  context.loadConversations = context.loadDashboard = async () => {};
  context.api = async (url, options, kind) => {
    sent.push({url, options, kind});
    if (url === "/v1/chat") {
      return {requires_confirmation: true, confirmation_id: "sample", data: {origin_token: "test-token"}};
    }
    return {...intent(), origin_signals: {memory: true, external: false}};
  };
  await sendDraft("Подготовить", {action: {type: "service_payment", parameters: intent().preview}});
  assert.equal(sent.length, 2);
  assert.equal(sent[1].url, "/approval/intents");
  assert.equal(sent[1].kind, "approval");
  assert.equal(sent[1].options.headers["X-Memory-Origin"], "test-token");
  assert.equal(JSON.parse(sent[1].options.body).parameters.idempotency_key, "sample");
  assert.ok(!sent[1].options.body.includes("test-token"));
  assert.equal(get("origin-memory").disabled, true);
  assert.equal(get("origin-external").disabled, false);

  const select = get("saved-recipient");
  select.replaceChildren = (...items) => {
    select.options = items;
    select.selectedIndex = items.length ? 0 : -1;
  };
  const destinations = [
    {destination: {to_account: "10002"}, selection_token: "transfer-offer"},
    {destination: {provider: "utility", account_reference: "123"}, selection_token: "bill-offer"},
  ];
  const approvalApi = context.api;
  context.api = async (path, ...args) => path.endsWith("/destinations")
    ? {destinations} : approvalApi(path, ...args);
  context.sendChat = sendDraft;
  get("transfer-from").value = "10001";
  get("transfer-amount").value = "10";
  await context.loadRecipients();
  assert.equal(select.options.length, 3);
  assert.equal(select.selectedIndex, 0);
  for (const [index, item] of destinations.entries()) {
    select.selectedIndex = index + 1;
    context.selectRecipient();
    assert.equal(get("transfer-to").readOnly, true);
    await context.prepareTransfer();
    const action = JSON.parse(sent.at(-2).options.body).action;
    assert.equal(action.type, index ? "service_payment" : "transfer");
    assert.equal(action.selection_token, item.selection_token);
    for (const [field, value] of Object.entries(item.destination)) {
      assert.equal(action.parameters[field], value);
    }
    assert.ok(!sent.at(-1).options.body.includes(item.selection_token));
    assert.equal(sent.at(-1).options.headers["X-Memory-Origin"], "test-token");
  }
  select.selectedIndex = 0;
  context.selectRecipient();
  assert.equal(get("transfer-to").readOnly, false);
  assert.equal(get("transfer-to").value, "");
  get("transfer-to").value = "10002";
  await context.prepareTransfer();
  assert.ok(!("selection_token" in JSON.parse(sent.at(-2).options.body).action));
  select.selectedIndex = 1;
  context.selectRecipient();
  context.resetRecipients();
  assert.equal(get("transfer-to").value, "");
  assert.equal(context.selectedOffer(), undefined);
  console.log("Adaptive UI checks passed");
}
run().catch(error => { console.error(error); process.exitCode = 1; });
