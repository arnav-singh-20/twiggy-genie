"use strict";
const $ = (id) => document.getElementById(id);
const rupees = (n) => "₹" + Number(n).toLocaleString("en-IN");
const STATUS = {
  PLACED: "Order placed", ACCEPTED: "Restaurant accepted it", PREPARING: "Being cooked",
  OUT_FOR_DELIVERY: "On the way", DELIVERED: "Delivered", CANCELLED: "Cancelled",
};
const LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const DEMO_PASSWORD = "Twiggy@2026"; // public demo accounts, also listed in the README

let sessionId = null, busy = false, cart = null, waiting = false, order = null, tracker = null, speakNext = false;

// --- Helpers ----------------------------------------------------------------
/** Build an element. Text always goes in as text, never as HTML, so menus cannot inject markup. */
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

async function api(path, options = {}) {
  const init = { method: options.method || (options.body ? "POST" : "GET"), headers: {} };
  if (options.body) { init.body = JSON.stringify(options.body); init.headers["Content-Type"] = "application/json"; }
  const reply = await fetch("/api" + path, init);
  if (reply.status === 401 && !path.startsWith("/auth")) { showAuth(); throw new Error("Please log in again."); }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join(". ") : data.detail;
    throw new Error(detail || "That did not work. Try again.");
  }
  return data;
}

/** Turn **bold** into <b> and split paragraphs; everything else stays plain text. */
function formatted(text) {
  return text.trim().split(/\n{2,}/).map((block) => {
    const p = el("p");
    block.split(/\*\*(.+?)\*\*/g).forEach((part, i) => p.append(i % 2 ? el("b", { textContent: part }) : part));
    if (/\(yes \/ no\)\s*$/.test(block)) p.className = "ask";
    return p;
  });
}

function formError(form, message) { form.querySelector(".form-error").textContent = message; }

// --- Log in and profile -----------------------------------------------------------
document.querySelectorAll("[data-profile-fields]").forEach((slot) => slot.append($("profile-fields").content.cloneNode(true)));

function readProfile(form) {
  const f = new FormData(form);
  return { name: f.get("name"), address: f.get("address"), city: f.get("city"), diet: f.get("diet"),
           allergens: f.getAll("allergens"), budget: f.get("budget") ? Number(f.get("budget")) : null };
}

function showAuth() { $("app").hidden = true; $("auth").hidden = false; tracker?.close(); }

async function showApp(user) {
  $("auth").hidden = true; $("app").hidden = false;
  sessionId = null; order = null; waiting = false; $("messages").replaceChildren();
  showProfile(user);
  addReply(`Hi${user.name ? " " + user.name : ""}! What would you like to eat?`);
  const [c, orders] = await Promise.all([api("/cart"), api("/orders")]);
  cart = c;
  if (orders[0] && !["DELIVERED", "CANCELLED"].includes(orders[0].status)) track(orders[0]);
  drawSlip(); loadChips(); $("input").focus();
}

function showProfile(user) {
  const diet = { nonveg: "Eats everything", eggetarian: "Vegetarian and eggs", veg: "Vegetarian", jain: "Jain" }[user.diet];
  const avoid = user.allergens.length ? ", no " + user.allergens.join(", ").replaceAll("_", " ") : "";
  $("open-profile").replaceChildren(`${diet}${avoid}, ${user.city} `, el("b", { textContent: "Edit" }));
  const form = $("profile-form");
  for (const key of ["name", "address", "city", "diet", "budget"]) form.elements[key].value = user[key] ?? "";
  form.querySelectorAll("[name=allergens]").forEach((box) => { box.checked = user.allergens.includes(box.value); });
  form.dataset.lat = form.dataset.lng = "";
}

document.querySelectorAll("[data-switch]").forEach((b) => b.addEventListener("click", () => {
  $("login-form").hidden = b.dataset.switch === "signup"; $("signup-form").hidden = b.dataset.switch !== "signup";
}));

async function submitAuth(form, path, body) {
  const button = form.querySelector("button.button");
  button.disabled = true; formError(form, "");
  try { await showApp((await api(path, { body })).user); }
  catch (err) { formError(form, err.message); }
  finally { button.disabled = false; }
}
$("login-form").addEventListener("submit", (e) => { e.preventDefault(); submitAuth(e.target, "/auth/login", Object.fromEntries(new FormData(e.target))); });
$("signup-form").addEventListener("submit", (e) => {
  e.preventDefault(); const f = new FormData(e.target);
  submitAuth(e.target, "/auth/signup", { email: f.get("email"), password: f.get("password"), ...readProfile(e.target) });
});
document.querySelectorAll("[data-demo]").forEach((b) => b.addEventListener("click", () =>
  submitAuth($("login-form"), "/auth/login", { email: b.dataset.demo, password: DEMO_PASSWORD })));
$("logout").addEventListener("click", async () => { await api("/auth/logout", { method: "POST" }); showAuth(); });

document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
$("open-profile").addEventListener("click", () => $("profile-dialog").showModal());
$("use-location").addEventListener("click", () => {
  const form = $("profile-form");
  navigator.geolocation?.getCurrentPosition(
    (p) => { form.dataset.lat = p.coords.latitude; form.dataset.lng = p.coords.longitude; formError(form, ""); $("use-location").textContent = "Location added. Save your profile to use it."; },
    () => formError(form, "Your browser did not share a location. Delivery times will use the city centre."));
});
$("profile-form").addEventListener("submit", async (e) => {
  e.preventDefault(); const form = e.target, body = readProfile(form);
  if (form.dataset.lat) Object.assign(body, { lat: Number(form.dataset.lat), lng: Number(form.dataset.lng) });
  try { showProfile(await api("/me", { method: "PUT", body })); formError(form, ""); $("profile-dialog").close(); cart = await api("/cart"); waiting = false; drawSlip(); }
  catch (err) { formError(form, err.message); }
});

$("open-connect").addEventListener("click", () => $("connect-dialog").showModal());
$("make-token").addEventListener("click", async () => {
  try {
    const { token } = await api("/me/mcp-token", { method: "POST" });
    $("connect-config").textContent = JSON.stringify({ mcpServers: { twiggy: { url: location.origin + "/mcp", headers: { Authorization: "Bearer " + token } } } }, null, 2);
    $("copy-config").hidden = false; $("make-token").textContent = "Create a new token";
  } catch (err) { formError($("connect-dialog"), err.message); }
});
$("copy-config").addEventListener("click", async () => {
  await navigator.clipboard.writeText($("connect-config").textContent);
  $("copy-config").textContent = "Copied"; setTimeout(() => { $("copy-config").textContent = "Copy setup"; }, 1500);
});

// --- Chat -------------------------------------------------------------------------
const scrollDown = () => { $("messages").scrollTop = $("messages").scrollHeight; };

function addReply(text) {
  const node = el("div", { className: "reply" }, ...formatted(text));
  $("messages").append(node); scrollDown(); return node;
}
function addLine(text, className) { $("messages").append(el("p", { className, textContent: text })); scrollDown(); }

async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true; waiting = false; $("send").disabled = true; $("input").value = ""; resizeInput();
  document.querySelectorAll(".answers").forEach((n) => n.remove());
  $("chips").replaceChildren();
  $("messages").append(el("div", { className: "said" }, el("p", { textContent: text })));

  const list = el("ol"), summary = el("summary", { textContent: "Thinking…" });
  const trace = el("details", { className: "trace", open: true }, summary, list);
  const body = el("div"), node = el("div", { className: "reply" }, trace, body);
  $("messages").append(node); scrollDown();
  let answer = "", steps = 0;

  const handle = {
    session: (e) => { sessionId = e.session_id; },
    token: (e) => { answer += e.text; body.replaceChildren(...formatted(answer)); },
    tool: (e) => {
      steps++; summary.textContent = "Working…";
      const args = Object.entries(e.args).filter(([k]) => k !== "exclude_allergens" && k !== "limit" && k !== "sort_by")
        .map(([k, v]) => `${k.replaceAll("_", " ")} ${v}`).join(", ");
      const row = el("li", {}, el("code", { textContent: e.name.replaceAll("_", " ") }), args ? ` (${args})` : "", el("span"));
      row.dataset.id = e.id; list.append(row);
    },
    tool_result: (e) => {
      const span = list.querySelector(`[data-id="${e.id}"] span`);
      span.textContent = `: ${e.summary}`; if (!e.ok) span.className = "refused";
    },
    cart: (e) => { cart = e.cart; order = null; tracker?.close(); drawSlip(true); },
    preview: () => { waiting = true; drawSlip(); },
    order: (e) => { cart = null; track(e.order); },
    notice: (e) => { node.before(el("p", { className: "notice", textContent: e.text })); },
    error: (e) => { answer = e.text; body.replaceChildren(...formatted(answer)); },
    done: (e) => {
      if (!steps) return trace.remove();
      const planner = { rules: "simple mode", code: "" }[e.planner] ?? e.planner;
      summary.textContent = `${steps} step${steps > 1 ? "s" : ""}, ${(e.latency_ms / 1000).toFixed(1)} s${planner ? ", " + planner : ""}`;
    },
  };

  try {
    const reply = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: text, session_id: sessionId }) });
    if (reply.status === 401) { showAuth(); return; }
    if (!reply.ok) throw new Error((await reply.json()).detail);
    const reader = reply.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let buffer = "", part; !(part = await reader.read()).done;) {
      buffer += part.value;
      const events = buffer.split("\n\n"); buffer = events.pop();
      for (const raw of events) { const e = JSON.parse(raw.slice(6)); handle[e.type]?.(e); }
      scrollDown();
    }
  } catch (err) {
    trace.remove(); body.replaceChildren(...formatted(typeof err.message === "string" ? err.message : "The connection dropped. Send your message again."));
  } finally { busy = false; $("send").disabled = false; }

  if (/\(yes \/ no\)\s*$/.test(answer)) {
    waiting = true;
    body.append(el("div", { className: "answers" },
      el("button", { type: "button", className: "button go", textContent: "Yes, place it", onclick: () => send("yes") }),
      el("button", { type: "button", className: "button quiet", textContent: "No, not yet", onclick: () => send("no") })));
  }
  drawSlip(); scrollDown();
  if (speakNext) { speakNext = false; speak(answer); }
}

$("composer").addEventListener("submit", (e) => { e.preventDefault(); send($("input").value); });
$("input").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send($("input").value); } });
function resizeInput() { const t = $("input"); t.style.height = "auto"; t.style.height = t.scrollHeight + "px"; }
$("input").addEventListener("input", resizeInput);

async function loadChips() {
  const { ideas } = await api("/suggestions");
  $("chips").replaceChildren(...ideas.map((t) => el("button", { type: "button", textContent: t, onclick: () => send(t) })));
}

// --- The order slip ------------------------------------------------------------------
function mark(type) { return el("span", { className: `mark ${type}`, role: "img", ariaLabel: { veg: "Vegetarian", nonveg: "Non-vegetarian", egg: "Contains egg" }[type] }); }

async function setQuantity(item, quantity) {
  if (busy) return;
  try { cart = await api("/cart/items", { body: { dish_id: item.dish_id, quantity, mode: "set" } }); waiting = false; document.querySelectorAll(".answers").forEach((n) => n.remove()); drawSlip(); }
  catch (err) { addLine(err.message, "notice"); }
}

function drawSlip(changed = false) {
  const paper = $("paper"), toggle = $("slip-toggle"), current = order || cart;
  const items = current?.items || [];
  $("slip").classList.remove("changed");
  if (changed) { void $("slip").offsetWidth; $("slip").classList.add("changed"); }
  if (!items.length) {
    toggle.textContent = "Your order is empty";
    paper.replaceChildren(el("h2", { textContent: "Your order" }), el("p", { textContent: "Nothing here yet. Tell Genie what you feel like, and it will fill this in." }));
    return;
  }
  toggle.replaceChildren(el("span", { textContent: order ? STATUS[order.status] : `${items.reduce((n, i) => n + i.quantity, 0)} in your order` }), el("span", { textContent: rupees(current.total) }));
  const lines = items.map((i) => el("li", {}, mark(i.veg_type),
    el("span", { textContent: order ? `${i.quantity} × ${i.name}` : i.name }), el("span", { className: "price", textContent: rupees(i.line_total) }),
    order ? null : el("div", { className: "stepper" },
      el("button", { type: "button", textContent: "−", ariaLabel: `One less ${i.name}`, onclick: () => setQuantity(i, i.quantity - 1) }),
      el("span", { textContent: i.quantity }),
      el("button", { type: "button", textContent: "+", ariaLabel: `One more ${i.name}`, onclick: () => setQuantity(i, i.quantity + 1) }))));
  const parts = [
    el("h2", { textContent: order ? `Order ${order.order_id}` : "Your order" }), el("p", { className: "from", textContent: `From ${current.restaurant_name}` }),
    el("ul", { className: "lines" }, ...lines), el("p", { className: "total" }, el("span", { textContent: "Total" }), el("span", { textContent: rupees(current.total) })),
  ];
  if (order) {
    parts.push(el("p", { className: "facts", textContent: `To ${order.delivery_address}, in about ${order.eta_minutes} minutes` }));
    if (order.status === "CANCELLED") parts.push(el("p", { className: "warn", textContent: "This order was cancelled." }));
    else parts.push(el("ol", { className: "progress" }, ...LIFECYCLE.map((s, i) => {
      const at = LIFECYCLE.indexOf(order.status);
      return el("li", { textContent: STATUS[s], className: (i <= at ? "past" : "") + (i === at ? " now" : "") });
    })));
    if (order.can_cancel) parts.push(el("button", { type: "button", className: "button quiet", textContent: "Cancel order", onclick: cancelOrder }));
  } else {
    parts.push(el("p", { className: "facts", textContent: `Arrives in about ${cart.eta_minutes} minutes` }), ...(cart.warnings || []).map((w) => el("p", { className: "warn", textContent: w.replaceAll("Rs ", "₹").replace("the user's", "your").replace("the user must", "you will be asked to") })));
    parts.push(waiting ? el("p", { className: "facts", textContent: "Genie is waiting for your yes in the chat." })
      : el("button", { type: "button", className: "button", textContent: "Check out", onclick: () => send("checkout") }));
  }
  paper.replaceChildren(...parts);
}
$("slip-toggle").addEventListener("click", () => $("slip-toggle").setAttribute("aria-expanded", $("slip").classList.toggle("open")));

async function cancelOrder() {
  try { order = await api(`/orders/${order.order_id}/cancel`, { method: "POST" }); tracker?.close(); addLine("Your order is cancelled.", "update"); drawSlip(); }
  catch (err) { addLine(err.message, "notice"); }
}

/** Live tracking: the server pushes each status change, and we post it in the chat. */
function track(newOrder) {
  tracker?.close(); order = newOrder; drawSlip();
  if (["DELIVERED", "CANCELLED"].includes(order.status)) return;
  const source = tracker = new EventSource(`/api/orders/${order.order_id}/stream`);
  source.onmessage = (e) => {
    const next = JSON.parse(e.data), before = order?.status;
    if (source !== tracker) return source.close();
    order = next; drawSlip();
    if (next.status !== before) addLine(`${STATUS[next.status]}: ${next.restaurant_name}, order ${next.order_id}`, "update");
    if (["DELIVERED", "CANCELLED"].includes(next.status)) source.close();
  };
}

// --- Voice ---------------------------------------------------------------------------------
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (Recognition) {
  const mic = $("mic"), ears = new Recognition();
  ears.lang = "en-IN"; ears.interimResults = true; // en-IN also copes well with Hinglish
  let on = false;
  mic.hidden = false;
  mic.addEventListener("click", () => { if (on) ears.stop(); else { speechSynthesis?.cancel(); ears.start(); } });
  ears.onstart = () => { on = true; mic.setAttribute("aria-pressed", "true"); };
  ears.onend = () => { on = false; mic.setAttribute("aria-pressed", "false"); };
  ears.onerror = (e) => { if (e.error === "not-allowed") addLine("Allow the microphone in your browser to speak your order.", "notice"); };
  ears.onresult = (e) => {
    const result = e.results[e.results.length - 1];
    $("input").value = result[0].transcript;
    if (result.isFinal) { speakNext = true; send(result[0].transcript); }
  };
}
/** Read a reply aloud, but only when the user spoke first. */
function speak(text) {
  if (!window.speechSynthesis) return;
  const words = new SpeechSynthesisUtterance(text.replace(/\*\*|\(yes \/ no\)/g, "").replaceAll("₹", "rupees "));
  words.lang = "en-IN"; speechSynthesis.speak(words);
}

// --- Start ------------------------------------------------------------------------------------
fetch("/api/me").then((r) => (r.ok ? r.json().then(showApp) : showAuth())).catch(showAuth);
