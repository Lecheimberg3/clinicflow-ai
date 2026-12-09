// ClinicFlow AI staff view.
// Security note: everything is inserted with textContent, never as HTML, so
// nothing a patient typed (e.g. in an escalation summary) can run as code here.
// The session cookie is HttpOnly: this script never sees it.

const $ = (id) => document.getElementById(id);
const REFRESH_MS = 30_000;

let selectedEscalation = null;
let auditBeforeId = null;
let refreshTimer = null;

// --- Talking to the server --------------------------------------------------

async function api(method, path, body) {
  const options = { method, headers: {} };
  if (method === "POST") {
    options.headers["Content-Type"] = "application/json"; // the server requires JSON
    options.body = JSON.stringify(body ?? {});
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  // Signed out mid-use (expired, or signed in elsewhere): back to the sign-in form.
  // (Sign-in itself and the first "who am I?" check handle 401 on their own.)
  if (response.status === 401 && !["/api/staff/login", "/api/staff/me"].includes(path)) {
    showLogin("Your session ended. Please sign in again.");
  }
  return { ok: response.ok, status: response.status, data };
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function notice(text) {
  $("notice").textContent = text || "";
}

// --- Sign in / out ------------------------------------------------------------

function showLogin(message) {
  clearInterval(refreshTimer);
  $("main-view").hidden = true;
  $("who").hidden = true;
  $("login-view").hidden = false;
  $("login-error").textContent = message || "";
  $("password").value = "";
  $("username").focus();
}

async function showMain() {
  const { ok, data } = await api("GET", "/api/staff/me");
  if (!ok) return showLogin();
  $("login-view").hidden = true;
  $("main-view").hidden = false;
  $("who").hidden = false;
  $("staff-name").textContent = data.display_name;
  $("clinic-name").textContent = data.clinic_name;
  showTab("escalations");
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("login-error").textContent = "";
  const { ok, data } = await api("POST", "/api/staff/login", {
    username: $("username").value,
    password: $("password").value,
  });
  $("password").value = "";
  if (ok) showMain();
  else $("login-error").textContent =
    typeof data.detail === "string" ? data.detail : "Please fill in both fields.";
});

$("logout").addEventListener("click", async () => {
  await api("POST", "/api/staff/logout").catch(() => {});
  selectedEscalation = null;
  showLogin("Signed out.");
});

// --- Tabs -------------------------------------------------------------------------

function showTab(name) {
  notice("");
  document.querySelectorAll(".tab").forEach((tab) =>
    tab.classList.toggle("active", tab.dataset.tab === name));
  $("tab-escalations").hidden = name !== "escalations";
  $("tab-audit").hidden = name !== "audit";
  clearInterval(refreshTimer);
  if (name === "escalations") {
    loadEscalations();
    refreshTimer = setInterval(loadEscalations, REFRESH_MS);
  } else {
    loadAudit(true);
  }
}

document.querySelectorAll(".tab").forEach((tab) =>
  tab.addEventListener("click", () => showTab(tab.dataset.tab)));

// --- Escalations --------------------------------------------------------------------

async function loadEscalations() {
  const { ok, data } = await api("GET",
    `/api/staff/escalations?status=${encodeURIComponent($("esc-filter").value)}`);
  if (!ok) return notice("Couldn't load escalations.");
  const rows = data.map((e) => {
    const tr = el("tr");
    tr.className = e.category === "emergency" && e.status === "open" ? "urgent" : "";
    if (e.id === selectedEscalation) tr.classList.add("selected");
    tr.tabIndex = 0;
    tr.append(
      el("td", e.id),
      el("td", e.category.replace("_", " ")),
      el("td", e.created_at),
      el("td", e.verified_patient ? "verified" : "unverified"),
      el("td", e.status),
    );
    tr.addEventListener("click", () => openEscalation(e.id));
    tr.addEventListener("keydown", (ev) => { if (ev.key === "Enter") openEscalation(e.id); });
    return tr;
  });
  $("esc-rows").replaceChildren(...rows);
  $("esc-empty").hidden = rows.length > 0;
}

$("esc-filter").addEventListener("change", loadEscalations);

async function openEscalation(id) {
  const { ok, data } = await api("GET", `/api/staff/escalations/${id}`);
  if (!ok) return notice(data.detail || "Couldn't open that escalation.");
  selectedEscalation = id;
  $("esc-placeholder").hidden = true;
  $("esc-detail").hidden = false;
  $("esc-title").textContent = `Escalation #${data.id} · ${data.category.replace("_", " ")}`;

  const fields = [
    ["Status", data.status],
    ["Created", data.created_at],
    ["Name", data.name || "—"],
    ["Callback phone", data.callback_phone || "—"],
    ["Identity", data.verified_patient ? "Verified patient" : "Not verified"],
    ["Summary", data.summary],
  ];
  if (data.status === "resolved") {
    fields.push(["Resolved", `${data.resolved_at} by ${data.resolved_by}`]);
    fields.push(["Note", data.resolution_note || "—"]);
  }
  $("esc-fields").replaceChildren(...fields.flatMap(([k, v]) => [el("dt", k), el("dd", v)]));
  $("resolve-form").hidden = data.status !== "open";
  $("resolve-note").value = "";
  loadEscalations(); // highlight the selected row
}

$("resolve-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const { ok, data } = await api("POST",
    `/api/staff/escalations/${selectedEscalation}/resolve`,
    { note: $("resolve-note").value || null });
  if (!ok) return notice(data.detail || "Couldn't resolve it.");
  openEscalation(selectedEscalation);
});

// --- Audit log --------------------------------------------------------------------

async function loadAudit(reset) {
  if (reset) auditBeforeId = null;
  const params = new URLSearchParams();
  if (auditBeforeId) params.set("before_id", auditBeforeId);
  if ($("audit-filter").value) params.set("action", $("audit-filter").value);
  const { ok, data } = await api("GET", `/api/staff/audit?${params}`);
  if (!ok) return notice("Couldn't load the audit log.");

  const rows = data.entries.map((a) => {
    const tr = el("tr");
    tr.append(el("td", a.time), el("td", a.actor), el("td", a.action),
              el("td", a.entity), el("td", a.details));
    return tr;
  });
  if (reset) $("audit-rows").replaceChildren(...rows);
  else $("audit-rows").append(...rows);
  auditBeforeId = data.next_before_id;
  $("audit-older").hidden = !auditBeforeId;

  // Keep the action filter's choices up to date without losing the selection.
  const filter = $("audit-filter");
  const chosen = filter.value;
  filter.replaceChildren(el("option", "All actions"),
    ...data.actions.map((name) => el("option", name)));
  filter.options[0].value = "";
  filter.value = chosen;
}

$("audit-filter").addEventListener("change", () => loadAudit(true));
$("audit-older").addEventListener("click", () => loadAudit(false));

// --- Start ------------------------------------------------------------------------

showMain();
