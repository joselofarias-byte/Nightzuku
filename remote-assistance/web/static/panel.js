"use strict";

const $ = (id) => document.getElementById(id);
const login = $("login");
const workspace = $("workspace");
const frame = $("frame");
const screen = $("screen");
const feedback = $("control-feedback");
let currentImage = null;
let timer = null;
let active = false;
let pulling = false;
let pointer = null;
let controllerBusy = false;

async function request(path, payload) {
  const response = await fetch(path, {
    cache: "no-store",
    ...(payload === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const error = new Error(body.error || "No se pudo comunicar con el panel.");
    error.status = response.status;
    throw error;
  }
  return response;
}

function showLogin(message) {
  active = false;
  clearTimeout(timer);
  workspace.hidden = true;
  login.hidden = false;
  $("login-feedback").textContent = message || "";
  $("code").focus();
}

function showWorkspace(data) {
  login.hidden = true;
  workspace.hidden = false;
  $("device").textContent = data.device;
  active = true;
  screen.focus();
  pull();
}

function status(text, state) {
  $("status").textContent = text;
  $("status").dataset.state = state;
}

async function pull() {
  if (!active || pulling) return;
  clearTimeout(timer);
  pulling = true;
  let delay = 680;
  try {
    const packet = await request("/api/frame");
    const blob = await packet.blob();
    const next = URL.createObjectURL(blob);
    const previous = currentImage;
    frame.src = next;
    currentImage = next;
    if (previous) URL.revokeObjectURL(previous);
    frame.hidden = false;
    $("screen-message").hidden = true;
    status("En línea", "ready");
  } catch (error) {
    if (error.status === 401) showLogin(error.message);
    else {
      frame.hidden = true;
      $("screen-message").hidden = false;
      $("screen-message").textContent = error.message;
      status("Sin imagen", "error");
      delay = 2600;
    }
  } finally {
    pulling = false;
    if (active) timer = setTimeout(pull, delay);
  }
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  try {
    const result = await request("/api/login", { code: $("code").value.trim() });
    $("code").value = "";
    showWorkspace(await result.json());
  } catch (error) {
    $("login-feedback").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

async function send(payload) {
  if (!active || controllerBusy) return;
  controllerBusy = true;
  feedback.textContent = "";
  try {
    await request("/api/input", payload);
    pull();
  } catch (error) {
    feedback.textContent = error.message;
    if (error.status === 401) showLogin(error.message);
  } finally {
    controllerBusy = false;
  }
}

function point(event, clamp = false) {
  const rect = frame.getBoundingClientRect();
  if (!frame.naturalWidth || !frame.naturalHeight) return null;
  const scale = Math.min(rect.width / frame.naturalWidth, rect.height / frame.naturalHeight);
  const width = frame.naturalWidth * scale;
  const height = frame.naturalHeight * scale;
  const x = (event.clientX - rect.left - (rect.width - width) / 2) / width;
  const y = (event.clientY - rect.top - (rect.height - height) / 2) / height;
  if (!clamp && (x < 0 || x > 1 || y < 0 || y > 1)) return null;
  return { x: Math.max(0, Math.min(1, x)), y: Math.max(0, Math.min(1, y)) };
}

frame.addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  const start = point(event);
  if (!start) return;
  frame.setPointerCapture(event.pointerId);
  pointer = { ...start, id: event.pointerId };
});

frame.addEventListener("pointerup", (event) => {
  if (!pointer || event.pointerId !== pointer.id) return;
  const end = point(event, true);
  const { x, y } = pointer;
  pointer = null;
  if (!end) return;
  const distance = Math.hypot(end.x - x, end.y - y);
  if (distance < 0.025) send({ kind: "tap", x, y });
  else send({ kind: "swipe", x, y, endX: end.x, endY: end.y });
});

frame.addEventListener("pointercancel", () => { pointer = null; });
$("refresh").addEventListener("click", pull);
document.querySelectorAll("[data-key]").forEach((button) => {
  button.addEventListener("click", () => send({ kind: "key", key: button.dataset.key }));
});

const AndroidKey = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right", Enter: "enter", Escape: "back", Backspace: "back" };
screen.addEventListener("keydown", (event) => {
  const key = AndroidKey[event.key];
  if (!key) return;
  event.preventDefault();
  event.stopPropagation();
  send({ kind: "key", key });
});

document.addEventListener("keydown", (event) => {
  if (!active || !event.key.startsWith("Arrow") || event.target === screen ||
      event.target.matches("input, textarea, select")) return;
  const origin = event.target.getBoundingClientRect();
  const vector = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
  if (!vector) return;
  let best = null;
  let score = Infinity;
  for (const item of workspace.querySelectorAll("button:not(:disabled), [tabindex='0']")) {
    if (item === event.target) continue;
    const area = item.getBoundingClientRect();
    const dx = (area.left + area.width / 2) - (origin.left + origin.width / 2);
    const dy = (area.top + area.height / 2) - (origin.top + origin.height / 2);
    const along = dx * vector[0] + dy * vector[1];
    if (along <= 1) continue;
    const across = Math.abs(dx * vector[1] + dy * vector[0]);
    const cost = along + across * 2;
    if (cost < score) { best = item; score = cost; }
  }
  if (best) { event.preventDefault(); best.focus(); }
});

request("/api/status").then((response) => response.json()).then(showWorkspace).catch(() => showLogin());
