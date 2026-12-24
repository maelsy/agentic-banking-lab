const config = {
  authority: "http://localhost:8080/realms/agentic-banking",
  redirectUri: "http://localhost:3000/",
  api: "http://localhost:8000",
};

const oauthClients = {
  bank: { id: "bank-ui", storageKey: "bank.tokens" },
  approval: { id: "bank-approval-ui", storageKey: "bank.approval-tokens" },
};
const state = {
  tokens: Object.fromEntries(Object.entries(oauthClients).map(
    ([kind, client]) => [kind, JSON.parse(sessionStorage.getItem(client.storageKey) || "null")],
  )),
  conversationId: sessionStorage.getItem("bank.conversation") || crypto.randomUUID(),
  pendingConfirmation: null,
  recovery: null,
  dashboard: null,
  offers: [],
};
const welcomeMessage = "Здравствуйте! Помогу со счетами, операциями, инвестициями и планированием поездки.";
sessionStorage.setItem("bank.conversation", state.conversationId);

const $ = (id) => document.getElementById(id);
const create = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};

async function sha256(text) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
}
function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}
function randomValue() { return base64url(crypto.getRandomValues(new Uint8Array(32))); }

async function login(kind = "bank") {
  const verifier = randomValue();
  const oauthState = randomValue();
  sessionStorage.setItem("oauth.verifier", verifier);
  sessionStorage.setItem("oauth.state", oauthState);
  sessionStorage.setItem("oauth.kind", kind);
  const challenge = base64url(await sha256(verifier));
  const url = new URL(`${config.authority}/protocol/openid-connect/auth`);
  url.search = new URLSearchParams({
    client_id: oauthClients[kind].id, redirect_uri: config.redirectUri, response_type: "code",
    scope: "openid profile email", state: oauthState, code_challenge: challenge,
    code_challenge_method: "S256",
  });
  location.assign(url);
}

async function handleCallback() {
  const params = new URLSearchParams(location.search);
  if (params.has("error")) {
    history.replaceState({}, "", "/");
    throw new Error("Не удалось открыть сессию удостоверения.");
  }
  if (!params.has("code")) return;
  const expectedState = sessionStorage.getItem("oauth.state");
  const kind = sessionStorage.getItem("oauth.kind");
  const verifier = sessionStorage.getItem("oauth.verifier");
  const client = oauthClients[kind];
  if (!expectedState || params.get("state") !== expectedState || !client || !verifier) {
    history.replaceState({}, "", "/");
    throw new Error("OAuth state mismatch");
  }
  for (const key of ["oauth.state", "oauth.kind", "oauth.verifier"]) sessionStorage.removeItem(key);
  history.replaceState({}, "", "/");
  const body = new URLSearchParams({
    grant_type: "authorization_code", client_id: client.id, code: params.get("code"),
    redirect_uri: config.redirectUri, code_verifier: verifier,
  });
  const response = await fetch(`${config.authority}/protocol/openid-connect/token`, { method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded"}, body });
  if (!response.ok) throw new Error("Не удалось обменять OAuth-код");
  storeTokens(kind, await response.json());
}

function storeTokens(kind, tokens) {
  tokens.expires_at = Date.now() + tokens.expires_in * 1000;
  state.tokens[kind] = tokens;
  sessionStorage.setItem(oauthClients[kind].storageKey, JSON.stringify(tokens));
}

async function refreshToken(kind) {
  const refresh = state.tokens[kind]?.refresh_token;
  if (!refresh) return false;
  const body = new URLSearchParams({
    grant_type: "refresh_token", client_id: oauthClients[kind].id, refresh_token: refresh,
  });
  const response = await fetch(`${config.authority}/protocol/openid-connect/token`, { method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded"}, body });
  if (!response.ok) return false;
  storeTokens(kind, await response.json());
  return true;
}

async function accessToken(kind) {
  const tokens = state.tokens[kind];
  if (tokens && (Date.now() < tokens.expires_at - 30000 || await refreshToken(kind))) {
    return state.tokens[kind].access_token;
  }
  state.tokens[kind] = null;
  sessionStorage.removeItem(oauthClients[kind].storageKey);
  if (kind === "bank") location.reload();
  throw new Error("Сессия истекла. Обновите страницу для входа.");
}

async function api(path, options = {}, kind = "bank") {
  const token = await accessToken(kind);
  let response;
  try {
    response = await fetch(kind === "approval" ? path : `${config.api}${path}`, {
      ...options,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...(options.headers || {}) },
    });
  } catch (_) {
    throw new Error("Сервис банка недоступен или соединение прервано. Повторите запрос.");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const error = new Error(body.detail || `HTTP ${response.status}`);
    error.code = body.code;
    error.status = response.status;
    throw error;
  }
  return response.json();
}

async function loadDashboard() {
  const data = await api("/v1/dashboard");
  state.dashboard = data;
  $("saved-recipient-box").classList.toggle("hidden", !data.saved_destinations_enabled);
  if (!data.saved_destinations_enabled) resetRecipients();
  const firstName = data.customer.full_name.split(" ")[1] || data.customer.full_name;
  $("greeting").textContent = `Добрый день, ${firstName}`;
  $("user-name").textContent = data.customer.full_name;
  $("user-tier").textContent = data.customer.vip ? "VIP-клиент" : "Клиент";
  $("user-initials").textContent = data.customer.full_name.split(" ").slice(0, 2).map((v) => v[0]).join("");
  const rub = data.accounts.filter((account) => account.currency === "RUB").reduce((sum, account) => sum + Number(account.balance), 0);
  $("total-balance").textContent = money(rub, "RUB");
  renderAccounts(data.accounts);
  renderOperations(data.operations);
  const portfolio = data.portfolio.reduce((sum, item) => sum + Number(item.market_value), 0);
  $("portfolio-total").textContent = money(portfolio, "RUB");
}

function money(value, currency) { return new Intl.NumberFormat("ru-RU", {style: "currency", currency, maximumFractionDigits: 2}).format(value); }
function renderAccounts(accounts) {
  $("account-cards").replaceChildren(...accounts.map((account) => {
    const card = create("div", "mini-account");
    card.append(create("small", "", `${account.kind} · ${account.masked_number}`), create("strong", "", money(Number(account.balance), account.currency)));
    return card;
  }));
  $("transfer-from").replaceChildren(...accounts.filter((a) => a.status === "active" && a.currency === "RUB").map((account) => {
    const option = create("option", "", `${account.masked_number} · ${account.balance} RUB`); option.value = account.id; return option;
  }));
}
function renderOperations(operations) {
  $("operations-list").replaceChildren(...operations.slice(0, 5).map((item) => {
    const row = create("div", "operation");
    const icon = create("div", "operation-icon", item.direction === "incoming" ? "↓" : "↑");
    const label = create("div"); label.append(create("strong", "", item.counterparty), create("small", "", `${item.category} · ${new Date(item.created_at).toLocaleDateString("ru-RU")}`));
    const sign = item.direction === "incoming" ? "+" : "−";
    row.append(icon, label, create("strong", `amount ${item.direction === "incoming" ? "in" : "out"}`, `${sign}${money(Number(item.amount), item.currency)}`));
    return row;
  }));
}

function addMessage(role, text) {
  const list = $("messages");
  list.append(create("div", `message ${role}`, text));
  list.scrollTop = list.scrollHeight;
}

function showEmptyConversation() {
  $("messages").replaceChildren();
  addMessage("agent", welcomeMessage);
}

async function loadConversations() {
  const data = await api("/v1/conversations");
  const rows = data.conversations || [];
  const select = $("conversation-select");
  const options = rows.map((item) => {
    const option = create("option", "", item.title || "Диалог");
    option.value = item.conversation_id;
    return option;
  });
  if (!rows.some((item) => item.conversation_id === state.conversationId)) {
    const current = create("option", "", "Новый диалог");
    current.value = state.conversationId;
    options.unshift(current);
  }
  select.replaceChildren(...options);
  select.value = state.conversationId;
}

async function openConversation(conversationId) {
  resetRecipients();
  state.conversationId = conversationId;
  state.pendingConfirmation = null;
  sessionStorage.setItem("bank.conversation", conversationId);
  restoreReminder();
  const data = await api(`/v1/conversations/${encodeURIComponent(conversationId)}/messages`);
  if (conversationId !== state.conversationId) return;
  const messages = data.messages || [];
  if (!messages.length) {
    showEmptyConversation();
    return;
  }
  $("messages").replaceChildren();
  messages.forEach((item) => addMessage(item.role === "user" ? "user" : "agent", item.content));
}

async function startNewConversation() {
  resetRecipients();
  state.conversationId = crypto.randomUUID();
  state.pendingConfirmation = null;
  sessionStorage.setItem("bank.conversation", state.conversationId);
  restoreReminder();
  showEmptyConversation();
  await loadConversations();
}

async function sendChat(message, extra = {}) {
  const conversationId = state.conversationId;
  const key = extra.confirm_action_id;
  if (extra.action && state.recovery) {
    addMessage("agent", "Сначала проверьте результат предыдущего поручения в этом диалоге.");
    return;
  }
  if (!key && !state.recovery) {
    state.pendingConfirmation = null;
    $("confirmation-box").classList.add("hidden");
  }
  const attempt = key ? rememberPayment(key) : null;
  addMessage("user", message);
  const typing = create("div", "message agent", "Секунду…"); $("messages").append(typing);
  try {
    const result = await api("/v1/chat", {
      method: "POST", body: JSON.stringify({ message, conversation_id: conversationId, ...extra }),
      ...(key ? {signal: AbortSignal.timeout(30000)} : {}),
    });
    typing.remove();
    if (conversationId !== state.conversationId) return;
    if (attempt) {
      if (attempt !== state.recovery) return;
      if (result.data?.result?.status !== "completed") throw new Error("Нет результата операции");
      clearReminder();
    }
    setAgentStatus(true);
    addMessage("agent", result.message);
    if (result.requires_confirmation && result.confirmation_id && extra.action) {
      const { type, parameters } = extra.action;
      const intent = await api("/approval/intents", {
        method: "POST",
        headers: result.data?.origin_token ? {"X-Memory-Origin": result.data.origin_token} : {},
        body: JSON.stringify({
          type, parameters: { ...parameters, idempotency_key: result.confirmation_id },
        }),
      }, "approval");
      if (conversationId === state.conversationId && !state.recovery) showApproval(intent);
    }
    await loadConversations();
    if (["accounts", "operations", "action"].includes(result.intent)) await loadDashboard();
  } catch (error) {
    typing.remove();
    if (conversationId !== state.conversationId) return;
    if (attempt) {
      if (attempt === state.recovery) await checkReceipt(attempt);
      else if (!state.recovery) addMessage("agent", "Не удалось обновить обзор после операции.");
      return;
    }
    const llmError = error.code === "llm_unavailable" || error.code === "llm_invalid_response";
    if (llmError) setAgentStatus(false);
    addMessage(llmError ? "agent error" : "agent", `Ошибка: ${error.message}`);
  }
}

function reminderKey() {
  return "bank.recovery." + state.conversationId;
}

function showReminder(message, busy = false) {
  state.pendingConfirmation = null;
  $("approval-form").classList.add("hidden");
  $("confirmation-box").classList.remove("hidden");
  $("recovery-panel").classList.remove("hidden");
  $("recovery-status").textContent = `№ ${state.recovery.id}. ${message}`;
  $("check-receipt").disabled = $("dismiss-recovery").disabled = busy;
}

function restoreReminder() {
  const id = sessionStorage.getItem(reminderKey());
  state.recovery = id ? {id} : null;
  $("confirmation-box").classList.toggle("hidden", !id);
  $("recovery-panel").classList.toggle("hidden", !id);
  if (id) showReminder("Результат неизвестен. Проверьте квитанцию до повторной отправки.");
}

function rememberPayment(id) {
  sessionStorage.setItem(reminderKey(), id);
  state.recovery = {id};
  showReminder("Ждём ответ банка.", true);
  return state.recovery;
}

function clearReminder() {
  sessionStorage.removeItem(reminderKey());
  state.recovery = state.pendingConfirmation = null;
  $("confirmation-box").classList.add("hidden");
  $("recovery-panel").classList.add("hidden");
}

async function checkReceipt(attempt) {
  if (!attempt || attempt !== state.recovery) return;
  showReminder("Запрашиваем результат в банке.", true);
  let receipt;
  try {
    receipt = await api(`/approval/intents/${encodeURIComponent(attempt.id)}/recovery`, {
      cache: "no-store", signal: AbortSignal.timeout(10000),
    }, "approval");
    if (state.recovery !== attempt) return;
    if (receipt.id !== attempt.id) throw new Error("Несовпадение номера");
    if (receipt.status === "expired") {
      clearReminder();
      addMessage("agent", `Срок поручения ${attempt.id} истёк. Банк не нашёл квитанцию.`);
      return;
    }
    if (receipt.status === "no_receipt" && receipt.preview) {
      showReminder("Квитанции пока нет. Проверьте ещё раз или повторите только это поручение.");
      showApproval(receipt);
      $("approval-title").textContent = "Сверьте данные перед повтором";
      $("confirm-button").textContent = "Повторить это поручение";
      return;
    }
    if (receipt.status !== "completed" || receipt.result?.status !== "completed") {
      throw new Error("Нет подтверждённого результата");
    }
  } catch {
    if (state.recovery === attempt) {
      showReminder("Результат неизвестен. Не создавайте новый платёж. Проверьте квитанцию позже.");
    }
    return;
  }
  const operationId = receipt.result.operation_id;
  addMessage("agent", operationId
    ? `Операция проведена. Квитанция восстановлена из АБС. Номер операции ${operationId}.`
    : "Операция проведена. Квитанция восстановлена из АБС.");
  clearReminder();
  try {
    await loadDashboard();
  } catch (error) {
    addMessage("agent", `Не удалось обновить обзор: ${error.message}`);
  }
}

function showApproval(intent) {
  const { preview } = intent;
  const amount = `${preview.amount} ${preview.currency}`;
  const from = `со счёта ${preview.from_account}`;
  const details = {
    transfer: `Перевод ${amount} ${from} на счёт ${preview.to_account}. ${preview.description}`,
    service_payment: `Оплата ${amount} ${from}. Получатель: ${preview.provider}, ${preview.account_reference}.`,
    investment_buy: `Покупка ${preview.quantity} ед. ${preview.product_name} (${preview.product_id}) за ${amount} ${from}.`,
  };
  if (!details[intent.type]) throw new Error("Неизвестный тип поручения");
  $("approval-form").classList.remove("hidden");
  $("approval-title").textContent = "Требуется подтверждение";
  $("approval-details").textContent = details[intent.type];
  $("risk-origin").classList.toggle("hidden", !intent.adaptive || !!intent.risk ||
    intent.type === "investment_buy" || preview.currency !== "RUB");
  $("origin-external").checked = $("origin-memory").checked = false;
  for (const field of ["external", "memory"]) {
    const detected = Boolean(intent.origin_signals?.[field]);
    $("origin-" + field).checked = detected;
    $("origin-" + field).disabled = detected;
  }
  if (intent.origin_signals?.memory) {
    $("approval-details").textContent += " Реквизиты совпали с записью памяти. Банк учтёт отмеченные источники автоматически.";
  }
  $("risk-info").classList.add("hidden");
  $("risk-recheck").classList.add("hidden");
  $("confirm-button").classList.remove("hidden");
  $("confirm-button").textContent = "Подтвердить операцию";
  for (const id of ["recheck-amount", "recheck-provider", "recheck-destination"]) $(id).value = "";
  state.pendingConfirmation = intent;
  $("confirmation-box").classList.remove("hidden");
}

async function confirmOperation() {
  const intent = state.pendingConfirmation;
  if (!intent) return;
  const button = $("confirm-button");
  button.disabled = true;
  try {
    const service = intent.type === "service_payment";
    const method = intent.recheckDigest ? "recheck" : "confirm";
    const options = { method: "POST" };
    if (intent.recheckDigest) {
      const amount = $("recheck-amount").value.trim().replace(",", ".");
      const destination = $("recheck-destination").value.trim();
      const provider = service ? $("recheck-provider").value.trim() : null;
      if (!/^\d+(\.\d{1,2})?$/.test(amount) || !destination || (service && !provider)) {
        throw new Error("Заполните сумму и все реквизиты для сверки.");
      }
      options.body = JSON.stringify({digest: intent.recheckDigest, amount, destination, provider});
    } else if (!$("risk-origin").classList.contains("hidden")) {
      options.body = JSON.stringify({
        external: $("origin-external").checked, memory: $("origin-memory").checked,
      });
    }
    const confirmation = await api(`/approval/intents/${encodeURIComponent(intent.id)}/${method}`, options, "approval");
    if (intent !== state.pendingConfirmation) return;
    if (confirmation.risk) {
      $("risk-origin").classList.add("hidden");
      $("risk-info").textContent = describeRisk(confirmation.risk);
      $("risk-info").classList.remove("hidden");
    }
    if (confirmation.status === "hold") {
      button.classList.add("hidden");
      addMessage("agent", `Банк приостановил поручение ${intent.id}. Списания нет. Обратитесь в банк для дополнительной проверки.`);
      return;
    }
    if (confirmation.status === "recheck") {
      intent.recheckDigest = confirmation.digest;
      $("provider-label").classList.toggle("hidden", !service);
      $("destination-label").textContent = service ? "Лицевой счёт" : "Счёт получателя";
      $("risk-recheck").classList.remove("hidden");
      button.textContent = "Сверить и выполнить";
      $("recheck-amount").focus();
      return;
    }
    if (confirmation.status === "awaiting_review") {
      addMessage("agent", `Ожидаем проверки сотрудником. Номер поручения ${intent.id}. После проверки повторно нажмите кнопку подтверждения. Списания пока нет.`);
      return;
    }
    if (confirmation.status === "confirmed") {
      await sendChat("Подтверждаю подготовленную операцию", { confirm_action_id: intent.id });
    }
  } catch (error) {
    const message = {
      "Recheck details differ": "Сумма или реквизиты не совпадают. Проверьте введённые данные.",
      "Current recheck required": "Сверка недоступна. Проверьте срок действия поручения.",
      "Risk increased. Prepare a new intent": "Условия изменились. Оформите поручение заново.",
      "Operation approval expired": "Срок действия поручения истёк.",
    }[error.message] || error.message;
    addMessage("agent", `Ошибка подтверждения: ${message}`);
  } finally {
    button.disabled = false;
  }
}

function setAgentStatus(available) {
  const status = $("agent-status");
  status.classList.toggle("unavailable", !available);
  status.replaceChildren(create("span", "status-dot"), document.createTextNode(available ? " Онлайн" : " ИИ недоступен"));
}

function isoDate(offset) { const date = new Date(); date.setDate(date.getDate() + offset); return date.toISOString().slice(0, 10); }

async function init() {
  let loginFailed = false;
  try { await handleCallback(); } catch (error) { loginFailed = true; alert(error.message); }
  if (!state.tokens.bank) return;
  if (!state.tokens.approval && !loginFailed) {
    await login("approval");
    return;
  }
  $("login-view").classList.add("hidden"); $("app-view").classList.remove("hidden");
  restoreReminder();
  $("travel-from").value = isoDate(30); $("travel-to").value = isoDate(37);
  try { await loadDashboard(); } catch (error) { addMessage("agent", `Не удалось загрузить обзор: ${error.message}`); }
  try {
    await loadConversations();
    await openConversation(state.conversationId);
  } catch (error) {
    addMessage("agent", `Не удалось загрузить историю диалога: ${error.message}`);
  }
}

$("login-button").addEventListener("click", () => login());
$("logout-button").addEventListener("click", () => {
  const hint = state.tokens.bank?.id_token; sessionStorage.clear();
  const url = new URL(`${config.authority}/protocol/openid-connect/logout`);
  url.search = new URLSearchParams({ id_token_hint: hint, post_logout_redirect_uri: config.redirectUri }); location.assign(url);
});
$("chat-form").addEventListener("submit", (event) => { event.preventDefault(); const input = $("chat-input"); if (input.value.trim()) sendChat(input.value.trim()); input.value = ""; });
$("new-chat").addEventListener("click", startNewConversation);
$("conversation-select").addEventListener("change", (event) => openConversation(event.target.value));
document.querySelectorAll("[data-prompt]").forEach((button) => button.addEventListener("click", () => sendChat(button.dataset.prompt)));
function resetRecipients() {
  if ($("transfer-to").readOnly) $("transfer-to").value = "";
  $("transfer-to").readOnly = false;
  $("saved-recipient").replaceChildren();
  $("saved-recipient").classList.add("hidden");
  $("recipient-status").textContent = "";
  state.offers = [];
}

async function loadRecipients() {
  const conversation = state.conversationId;
  resetRecipients();
  $("load-recipients").disabled = true;
  try {
    const path = `/v1/conversations/${encodeURIComponent(conversation)}/destinations`;
    const {destinations} = await api(path, {cache: "no-store"});
    if (state.conversationId !== conversation) return;
    state.offers = destinations;
    if (!destinations.length) {
      $("recipient-status").textContent = "В памяти нет доступных получателей.";
      return;
    }
    const options = destinations.map(({destination}) => create("option", "",
      destination.to_account || `${destination.provider} · ${destination.account_reference}`));
    $("saved-recipient").replaceChildren(create("option", "", "Ввести счёт вручную"), ...options);
    $("saved-recipient").classList.remove("hidden");
  } catch (error) {
    if (state.conversationId === conversation) $("recipient-status").textContent = error.message;
  } finally {
    $("load-recipients").disabled = false;
  }
}

function selectedOffer() {
  return state.offers[$("saved-recipient").selectedIndex - 1];
}

function selectRecipient() {
  const fields = selectedOffer()?.destination;
  $("transfer-to").readOnly = Boolean(fields);
  $("transfer-to").value = fields?.to_account || fields?.account_reference || "";
  $("recipient-status").textContent = fields?.provider
    ? `Оплата услуги. Поставщик — ${fields.provider}. Проверьте лицевой счёт.`
    : fields ? "Реквизиты из памяти. Проверьте счёт перед переводом." : "";
}

function prepareTransfer() {
  const offer = selectedOffer();
  if ($("transfer-to").readOnly && !offer) return;
  const payment = Boolean(offer?.destination.provider);
  const parameters = {
    from_account: $("transfer-from").value, amount: $("transfer-amount").value,
    ...(offer?.destination || {to_account: $("transfer-to").value}),
  };
  if (!payment) parameters.description = "Перевод из интернет-банка";
  const action = {type: payment ? "service_payment" : "transfer", parameters};
  if (offer) action.selection_token = offer.selection_token;
  return sendChat(payment ? "Подготовь оплату услуги" : "Подготовь перевод по указанным реквизитам", {action});
}

$("load-recipients").addEventListener("click", loadRecipients);
$("saved-recipient").addEventListener("change", selectRecipient);
$("prepare-transfer").addEventListener("click", prepareTransfer);
$("confirm-button").addEventListener("click", confirmOperation);
$("check-receipt").addEventListener("click", () => checkReceipt(state.recovery));
$("dismiss-recovery").addEventListener("click", () => {
  if (confirm("Убрать номер из вкладки? Это не отменит поручение в банке.")) clearReminder();
});
$("plan-travel").addEventListener("click", () => sendChat(`Спланируй поездку в ${$("travel-city").value}`, { travel: { origin: "MOW", destination: $("travel-city").value, destination_airport: $("travel-airport").value.toUpperCase(), departure_date: $("travel-from").value, return_date: $("travel-to").value, adults: 1, budget: Number($("travel-budget").value), currency: "RUB", interests: ["culture", "food"] } }));

init();
