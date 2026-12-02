// ClinicFlow AI demo chat.
// Security note: every message is inserted with textContent, never innerHTML,
// so nothing a patient or the agent writes can run as code in the page.

const messagesEl = document.getElementById("messages");
const form = document.getElementById("composer");
const input = document.getElementById("input");
const sendBtn = document.getElementById("send");
const newChatBtn = document.getElementById("new-chat");
const clinicNameEl = document.getElementById("clinic-name");

let conversationId = null;
let clinicPhone = "the clinic";
let busy = false;

function addMessage(role, text) {
  const bubble = document.createElement("div");
  bubble.className = `message ${role}`;
  bubble.textContent = text;
  messagesEl.appendChild(bubble);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return bubble;
}

function setBusy(value) {
  busy = value;
  sendBtn.disabled = value || !conversationId;
  input.disabled = !conversationId;
  if (!value) input.focus();
}

async function api(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  return { ok: response.ok, status: response.status, data };
}

async function startConversation() {
  conversationId = null;
  messagesEl.replaceChildren();
  setBusy(true);
  try {
    const { ok, data } = await api("/api/conversations");
    if (!ok) {
      addMessage("system", data.detail || "Couldn't start a conversation. Please refresh.");
      return;
    }
    conversationId = data.conversation_id;
    clinicPhone = data.clinic_phone;
    clinicNameEl.textContent = data.clinic_name;
    document.title = `${data.clinic_name} — chat`;
    addMessage("agent", data.greeting);
  } catch {
    addMessage("system", "Can't reach the server. Is it running?");
  } finally {
    setBusy(false);
  }
}

async function sendMessage(text) {
  addMessage("patient", text);
  const typing = addMessage("agent typing", "Typing…");
  setBusy(true);
  try {
    const { ok, status, data } = await api(
      `/api/conversations/${encodeURIComponent(conversationId)}/messages`, { text });
    typing.remove();
    if (ok) {
      addMessage("agent", data.reply);
    } else if (status === 404) {
      addMessage("system", "This conversation expired. Starting a new one…");
      setTimeout(startConversation, 1500);
    } else {
      addMessage("system", data.detail?.[0]?.msg || data.detail ||
        `Something went wrong. Please try again or call ${clinicPhone}.`);
    }
  } catch {
    typing.remove();
    addMessage("system", `Connection problem. Please try again or call ${clinicPhone}.`);
  } finally {
    setBusy(false);
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = input.value.trim();
  if (!text || busy || !conversationId) return;
  input.value = "";
  autoGrow();
  sendMessage(text);
});

// Enter sends; Shift+Enter makes a new line.
input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    form.requestSubmit();
  }
});

function autoGrow() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
}
input.addEventListener("input", autoGrow);

newChatBtn.addEventListener("click", () => {
  if (!busy) startConversation();
});

startConversation();
