const endpoint = "http://localhost:8080/realms/agentic-banking/protocol/openid-connect";
const client_id = "bank-review-ui";
const redirect_uri = "http://localhost:3000/review.html";
const element = id => document.getElementById(id);
const form = document.querySelector("form");
const fields = document.querySelector("dl");
const approve = element("approve");
const display = text => { element("status").textContent = text; };
const encode = bytes => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
let token, current;
element("login").onclick = async () => {
  const verifier = encode(crypto.getRandomValues(new Uint8Array(32)));
  const state = crypto.randomUUID();
  sessionStorage.setItem("review.login", JSON.stringify({state, verifier}));
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  const params = new URLSearchParams({client_id, redirect_uri, state, scope:"openid", prompt:"login",
    response_type:"code", code_challenge_method:"S256", code_challenge:encode(new Uint8Array(hash))});
  location.assign(endpoint + "/auth?" + params);
};

async function callback() {
  const params = new URLSearchParams(location.search);
  if (!params.has("code")) return;
  history.replaceState({}, "", "/review.html");
  const saved = JSON.parse(sessionStorage.getItem("review.login") || "null");
  sessionStorage.removeItem("review.login");
  if (!saved || saved.state !== params.get("state")) throw Error();
  const body = new URLSearchParams({client_id, redirect_uri, grant_type:"authorization_code",
    code:params.get("code"), code_verifier:saved.verifier});
  const response = await fetch(endpoint + "/token", {method:"POST", body});
  if (!response.ok) throw Error();
  token = (await response.json()).access_token;
  element("login").hidden = true;
  form.hidden = false;
}
callback().catch(() => display("Не удалось войти. Повторите вход."));

function clearPreview() {
  current = null;
  approve.hidden = true;
  fields.replaceChildren();
}
element("intent").oninput = clearPreview;
async function request(id, digest) {
  const url = "/approval/intents/" + encodeURIComponent(id) + "/review";
  const response = await fetch(url + (digest ? "?expected_digest=" + encodeURIComponent(digest) : ""), {
    method:digest ? "POST" : "GET", cache:"no-store", headers:{Authorization:"Bearer " + token}
  });
  if (!response.ok) throw Error();
  return response.json();
}
form.onsubmit = async event => {
  event.preventDefault();
  clearPreview();
  display("");
  const id = element("intent").value.trim();
  try {
    const data = await request(id);
    if (data.id !== id || id !== element("intent").value.trim()) return;
    clearPreview();
    for (const [key,value] of Object.entries({id,type:data.type,...data.preview,
        ...(data.risk ? {"Основание проверки": describeRisk(data.risk)} : {}),
        expires:new Date(data.expires_at * 1000).toLocaleString("ru-RU")})) {
      const label = document.createElement("dt");
      label.textContent = key;
      const detail = document.createElement("dd");
      detail.textContent = value;
      fields.append(label,detail);
    }
    current = data;
    approve.hidden = false;
  } catch { display("Проверьте номер, права доступа и подтверждение клиента."); }
};
approve.onclick = async () => {
  if (!current) return;
  const {id,digest} = current;
  clearPreview();
  try {
    await request(id,digest);
    display("Поручение " + id + " одобрено. Клиент может завершить операцию.");
  } catch { display("Одобрение не получено. Откройте поручение заново."); }
};
