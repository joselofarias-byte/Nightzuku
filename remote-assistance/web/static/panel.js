"use strict";

const I18N = {
  es: {
    subtitle: "Control web", loginTitle: "Acceso al control remoto", loginCodeLabel: "Código que aparece en la terminal",
    loginSubmit: "Entrar", phoneLabel: "Teléfono", connect: "Conectar", disconnect: "Desconectar",
    navigation: "Navegación", back: "Atrás", home: "Inicio", recent: "Recientes", dpad: "Mando direccional",
    ok: "Aceptar", wake: "Activar pantalla", refresh: "Actualizar vista", connection: "Conexión",
    checkAdb: "Comprobar ADB", appsTitle: "Aplicaciones", showApps: "Ver aplicaciones", hideApps: "Ocultar aplicaciones",
    appType: "Tipo de aplicación", thirdParty: "De terceros", systemApps: "Del sistema",
    appFilter: "Buscar por paquete", prev: "Anterior", next: "Siguiente",
    helpCenterTitle: "Asistencia a un toque", helpCenterHint: "Solicitudes de ayuda de contactos de confianza (🔴 Urgente · 🟠 Importante · 🟡 Cuando puedas · 🟢 Sin apuro · 📅 Programar).",
    quickAttending: "Ya te atiendo", quick5m: "Dame 5 min",
  },
  en: {
    subtitle: "Web control", loginTitle: "Remote control access", loginCodeLabel: "Code shown in terminal",
    loginSubmit: "Sign in", phoneLabel: "Phone", connect: "Connect", disconnect: "Disconnect",
    navigation: "Navigation", back: "Back", home: "Home", recent: "Recents", dpad: "Directional pad",
    ok: "OK", wake: "Wake screen", refresh: "Refresh view", connection: "Connection",
    checkAdb: "Check ADB", appsTitle: "Applications", showApps: "Show applications", hideApps: "Hide applications",
    appType: "Application type", thirdParty: "Third-party", systemApps: "System",
    appFilter: "Filter by package", prev: "Previous", next: "Next",
    helpCenterTitle: "One-Tap Assistance", helpCenterHint: "Help requests from trusted contacts (🔴 Urgent · 🟠 Important · 🟡 When possible · 🟢 No rush · 📅 Schedule).",
    quickAttending: "On it now", quick5m: "Give me 5 min",
  },
};
let currentLang = (localStorage.getItem("jremote_lang") === "en") ? "en" : "es";
function applyPanelLanguage(lang) {
  currentLang = lang === "en" ? "en" : "es";
  localStorage.setItem("jremote_lang", currentLang);
  document.documentElement.lang = currentLang;
  const dict = I18N[currentLang];
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (dict[key]) el.textContent = dict[key];
  });
}
const langSelect = document.getElementById("lang-select");
if (langSelect) {
  langSelect.value = currentLang;
  langSelect.addEventListener("change", () => applyPanelLanguage(langSelect.value));
}
applyPanelLanguage(currentLang);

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
let selected = false;
let switching = false;
let generation = -1;
let directoryTimer = null;
const phone = $("phone");
const picker = $("picker");
const connect = $("connect");
const release = $("release");
const capture = $("capture-remote");
const diagnose = $("diagnose");
const apps = $("apps");
const appToggle = $("apps-toggle");
const appCategory = $("app-category");
const appFilter = $("app-filter");
const appList = $("apps-list");
const appStatus = $("apps-status");
const appPages = $("apps-pages");
const appPrev = $("apps-prev");
const appNext = $("apps-next");
const pageSize = 12;
let appPage = 0;
let packages = [];
let packageRequest = 0;

function closeApps() {
  packageRequest++;
  apps.hidden = true;
  appToggle.setAttribute("aria-expanded", "false");
  appToggle.textContent = "Ver aplicaciones";
  appFilter.value = "";
  appStatus.textContent = "";
  appList.replaceChildren();
  appPages.hidden = true;
  appPage = 0;
  packages = [];
}

function renderApps() {
  const query = appFilter.value.trim().toLowerCase();
  const matches = packages.filter((name) => name.toLowerCase().includes(query));
  const start = appPage * pageSize;
  const items = matches.slice(start, start + pageSize);
  appList.replaceChildren(...items.map((name) => {
    const row = document.createElement("li");
    row.textContent = name;
    return row;
  }));
  const paginated = matches.length > pageSize;
  appPages.hidden = !paginated;
  appPrev.disabled = appPage === 0;
  appNext.disabled = start + pageSize >= matches.length;
  if (!matches.length) appStatus.textContent = "No hay paquetes para mostrar.";
  else if (paginated) {
    appStatus.textContent = `Paquetes ${start + 1} a ${start + items.length} de ${matches.length}`;
  } else appStatus.textContent = matches.length === 1 ? "1 paquete" : matches.length + " paquetes";
}

async function loadApps() {
  const revision = generation;
  const pending = ++packageRequest;
  packages = [];
  appPage = 0;
  appList.replaceChildren();
  appPages.hidden = true;
  appStatus.textContent = "Consultando aplicaciones…";
  try {
    const response = await request("/api/packages", { generation: revision, category: appCategory.value });
    const result = await response.json();
    if (pending !== packageRequest || revision !== generation || switching) return;
    packages = result.packages;
    renderApps();
  } catch (error) {
    if (pending !== packageRequest || revision !== generation || switching) return;
    appStatus.textContent = error.message;
    if (error.status === 401) showLogin(error.message);
    else if (error.status === 409) await refreshStatus();
  }
}

appToggle.addEventListener("click", () => {
  if (!apps.hidden) {
    closeApps();
    return;
  }
  apps.hidden = false;
  appToggle.setAttribute("aria-expanded", "true");
  appToggle.textContent = "Ocultar aplicaciones";
  loadApps();
});
appCategory.addEventListener("change", loadApps);
appFilter.addEventListener("input", () => {
  appPage = 0;
  if (packages.length) renderApps();
});
for (const [button, step, other] of [[appPrev, -1, appNext], [appNext, 1, appPrev]]) {
  button.addEventListener("click", () => {
    appPage += step;
    renderApps();
    if (button.disabled) other.focus();
  });
}
let remoteKeys = false;
let acceptHold = null;
let checking = false;

function setRemoteKeys(value, restoreFocus = false) {
  clearTimeout(acceptHold);
  acceptHold = null;
  remoteKeys = value;
  capture.setAttribute("aria-pressed", String(value));
  $("screen-help").textContent = value
    ? "Flechas y Aceptar controlan Android. Atrás, Esc o mantener Aceptar devuelve el mando al panel."
    : "El mando navega por el panel.";
  if (value) screen.focus();
  else if (restoreFocus && !capture.disabled) capture.focus();
}
const controls = [...document.querySelectorAll("[data-key]")];
const presenceLabels = {
  ready: "Disponible para asistencia", session: "Sesión activa", connecting: "Conectando",
  unstable: "Conexión inestable", adb: "Falta autorización ADB", consent: "Requiere autorización local",
  network: "Sin conexión de red", notification: "Falta permiso de notificaciones",
  paused: "Servicio detenido", stopped: "Servicio detenido", error: "Error del servicio",
  offline: "Sin conexión", controller: "Controlador", unknown: "Sin reporte del servicio",
};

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
  closeApps();
  setRemoteKeys(false);
  clearTimeout(timer);
  clearTimeout(directoryTimer);
  workspace.hidden = true;
  login.hidden = false;
  $("login-feedback").textContent = message || "";
  $("code").focus();
}

function clearScreen(message) {
  pointer = null;
  frame.hidden = true;
  frame.removeAttribute("src");
  if (currentImage) URL.revokeObjectURL(currentImage);
  currentImage = null;
  $("screen-message").hidden = false;
  $("screen-message").textContent = message;
}

function updateControls() {
  for (const button of controls) button.disabled = !selected || switching;
  capture.disabled = !selected || switching;
  release.disabled = !selected || switching;
  diagnose.disabled = !selected || switching;
  appToggle.disabled = !selected || switching;
  if (appToggle.disabled && !apps.hidden) closeApps();
  if (capture.disabled) setRemoteKeys(false);
  connect.disabled = switching || !phone.value;
}

function applyStatus(data) {
  if (data.generation < generation) return;
  if (data.generation !== generation || selected !== data.selected) {
    setRemoteKeys(false, document.activeElement === screen && data.selected);
    $("diagnosis").textContent = "";
    if (!apps.hidden) {
      const hadAppFocus = apps.contains(document.activeElement);
      closeApps();
      if (hadAppFocus && !appToggle.disabled) appToggle.focus();
    }
    clearScreen(data.selected ? "Cargando pantalla…" : "Selecciona un teléfono para iniciar el control.");
    status(data.selected ? "Conectando…" : "Sin sesión", "");
  }
  generation = data.generation;
  selected = data.selected;
  $("device").textContent = data.device;
  picker.hidden = !data.relay;
  const devices = data.devices;
  const item = devices.find((device) => device.id === data.deviceId);
  const present = $("presence");
  present.hidden = !item;
  if (item) {
    const details = [presenceLabels[item.status] || presenceLabels.unknown];
    if (item.protected) details.push("Interfaz protegida");
    if (item.version) details.push("Versión " + item.version);
    if (item.lastSeen) {
      const age = Math.max(0, Math.floor(Date.now() / 1000) - item.lastSeen);
      const ago = age < 60 ? `hace ${age} s` : age < 3600 ? `hace ${Math.floor(age / 60)} min` : new Date(item.lastSeen * 1000).toLocaleString("es-UY");
      details.push("Último latido " + ago);
    }
    present.textContent = details.join(" · ");
  }
  if (data.relay) {
    const options = devices.map((device) => [device.id,
      device.name + " · " + (presenceLabels[device.status] || presenceLabels.unknown)]);
    if (JSON.stringify(options) !== phone.dataset.options) {
      const choice = phone.value || data.deviceId || (devices.length === 1 ? devices[0].id : "");
      phone.replaceChildren(new Option("Selecciona un teléfono", ""), ...options.map(([id, label]) => new Option(label, id)));
      phone.value = options.some(([id]) => id === choice) ? choice : "";
      phone.dataset.options = JSON.stringify(options);
    }
    $("directory").textContent = data.directoryError || (devices.length ? "" : "Esta cuenta no tiene teléfonos disponibles.");
  }
  updateControls();
}

async function refreshStatus(initial = false) {
  clearTimeout(directoryTimer);
  try {
    const response = await request("/api/status");
    const data = await response.json();
    if (initial) {
      login.hidden = true;
      workspace.hidden = false;
      active = true;
    }
    applyStatus(data);
    if (initial) (data.relay ? phone : capture).focus();
    pull();
  } catch (error) {
    if (initial || error.status === 401) showLogin(initial ? "" : error.message);
    else $("directory").textContent = error.message;
  } finally {
    refreshHelpRequests();
    clearTimeout(directoryTimer);
    if (active) directoryTimer = setTimeout(refreshStatus, 8000);
  }
}

let activeHelpRequestId = "";
async function refreshHelpRequests() {
  if (!active) return;
  const list = $("help-requests-list");
  const att = $("help-quick-attending");
  const q5 = $("help-quick-5m");
  if (!list || !att || !q5) return;
  try {
    const resp = await request("/api/help-requests");
    const payload = await resp.json();
    const rows = Array.isArray(payload.requests) ? payload.requests : [];
    const latest = rows.slice().reverse().find((r) => !["resolved", "cancelled", "expired"].includes(r.status)) || rows[rows.length - 1];
    activeHelpRequestId = latest ? latest.id : "";
    att.disabled = !activeHelpRequestId;
    q5.disabled = !activeHelpRequestId;
    list.replaceChildren(...rows.slice(-5).reverse().map((r) => {
      const li = document.createElement("li");
      li.textContent = `${r.fromName || r.fromAccount} · [${r.priority}] · ${r.status} · ${r.message || r.problemCode || ""}`;
      return li;
    }));
    if (!rows.length && $("help-feedback")) {
      $("help-feedback").textContent = currentLang === "en" ? "No help requests yet." : "Sin solicitudes de ayuda activas.";
    }
  } catch {
    att.disabled = true;
    q5.disabled = true;
  }
}

async function sendQuickHelpReply(textEs, textEn) {
  if (!activeHelpRequestId) return;
  const msg = currentLang === "en" ? textEn : textEs;
  try {
    await request("/api/help-reply", { id: activeHelpRequestId, text: msg, status: "accepted" });
    if ($("help-feedback")) $("help-feedback").textContent = msg;
    await refreshHelpRequests();
  } catch (error) {
    if ($("help-feedback")) $("help-feedback").textContent = error.message;
  }
}
if ($("help-quick-attending")) {
  $("help-quick-attending").addEventListener("click", () => sendQuickHelpReply("Ya te atiendo.", "On it right now."));
}
if ($("help-quick-5m")) {
  $("help-quick-5m").addEventListener("click", () => sendQuickHelpReply("Dame cinco minutos.", "Give me five minutes."));
}

phone.addEventListener("change", updateControls);
picker.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (switching || !phone.value) return;
  switching = true;
  clearTimeout(timer);
  clearScreen("Abriendo la conexión…");
  status("Conectando…", "");
  feedback.textContent = "";
  updateControls();
  try {
    const response = await request("/api/device", { id: phone.value });
    applyStatus(await response.json());
  } catch (error) {
    feedback.dataset.state = "";
    feedback.textContent = error.message;
    if (error.status === 401) showLogin(error.message);
    else await refreshStatus();
  } finally {
    switching = false;
    updateControls();
    if (active) {
      if (selected) capture.focus();
      else connect.focus();
    }
    pull();
  }
});

capture.addEventListener("click", () => setRemoteKeys(!remoteKeys, true));
capture.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.repeat) event.preventDefault();
});
screen.addEventListener("blur", () => {
  if (remoteKeys) setRemoteKeys(false);
});

release.addEventListener("click", async () => {
  if (switching || !selected) return;
  switching = true;
  updateControls();
  try {
    const response = await request("/api/release", { generation });
    applyStatus(await response.json());
    feedback.textContent = "";
  } catch (error) {
    if (error.status === 401) showLogin(error.message);
    else {
      feedback.dataset.state = "";
      feedback.textContent = error.message;
      await refreshStatus();
    }
  } finally {
    switching = false;
    updateControls();
    if (active) {
      if (selected) release.focus();
      else phone.focus();
      pull();
    }
  }
});

diagnose.addEventListener("click", async () => {
  if (!selected || switching || checking) return;
  const revision = generation;
  checking = true;
  const report = $("diagnosis");
  diagnose.setAttribute("aria-busy", "true");
  report.textContent = "Comprobando…";
  try {
    const response = await request("/api/diagnostics", { generation: revision });
    const result = await response.json();
    if (revision !== generation || switching) return;
    const details = ["ADB autorizado"];
    if (result.android) details.push("Android " + result.android);
    if (Number.isInteger(result.battery)) details.push("Batería " + result.battery + " %");
    report.textContent = details.join(" · ");
  } catch (error) {
    if (revision === generation && !switching) report.textContent = error.message;
    if (error.status === 401) showLogin(error.message);
    else if (error.status === 409) await refreshStatus();
  } finally {
    checking = false;
    diagnose.removeAttribute("aria-busy");
    updateControls();
  }
});

function status(text, state) {
  const label = $("status");
  if (label.textContent !== text) label.textContent = text;
  label.dataset.state = state;
}

async function pull() {
  if (!active || !selected || switching || pulling) return;
  const revision = generation;
  clearTimeout(timer);
  pulling = true;
  let delay = 680;
  try {
    const packet = await request("/api/frame?generation=" + revision);
    const blob = await packet.blob();
    if (!active || switching || revision !== generation) return;
    const next = URL.createObjectURL(blob);
    const previous = currentImage;
    frame.src = next;
    currentImage = next;
    if (previous) URL.revokeObjectURL(previous);
    frame.hidden = false;
    $("screen-message").hidden = true;
    status("En línea", "ready");
  } catch (error) {
    if (!active || switching || revision !== generation) return;
    if (error.status === 401) showLogin(error.message);
    else if (error.status === 409) await refreshStatus();
    else {
      frame.hidden = true;
      $("screen-message").hidden = false;
      $("screen-message").textContent = error.message;
      status("Sin imagen", "error");
      delay = 2600;
    }
  } finally {
    pulling = false;
    if (active && selected && !switching) timer = setTimeout(pull, delay);
  }
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  try {
    await request("/api/login", { code: $("code").value.trim() });
    $("code").value = "";
    await refreshStatus(true);
  } catch (error) {
    $("login-feedback").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

async function send(payload) {
  if (!active || !selected || switching || controllerBusy) return;
  const revision = generation;
  controllerBusy = true;
  feedback.dataset.state = "";
  feedback.textContent = "Enviando…";
  try {
    await request("/api/input", { ...payload, generation: revision });
    if (switching || generation !== revision) return;
    feedback.dataset.state = "ok";
    feedback.textContent = "ADB aceptó el comando.";
    pull();
  } catch (error) {
    feedback.textContent = error.message;
    if (error.status === 401) showLogin(error.message);
    else if (error.status === 409) await refreshStatus();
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
$("refresh").addEventListener("click", () => refreshStatus());
document.querySelectorAll("[data-key]").forEach((button) => {
  button.addEventListener("click", () => send({ kind: "key", key: button.dataset.key }));
});

const AndroidKey = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right" };
screen.addEventListener("keydown", (event) => {
  if (!remoteKeys) return;
  if (["Escape", "Backspace", "BrowserBack", "GoBack"].includes(event.key) || event.keyCode === 4) {
    event.preventDefault();
    event.stopPropagation();
    setRemoteKeys(false, true);
    return;
  }
  if (event.key === "Enter") {
    event.preventDefault();
    event.stopPropagation();
    if (acceptHold === null && !event.repeat) {
      acceptHold = setTimeout(() => setRemoteKeys(false, true), 950);
    }
    return;
  }
  const key = AndroidKey[event.key];
  if (!key) return;
  event.preventDefault();
  event.stopPropagation();
  send({ kind: "key", key });
});

screen.addEventListener("keyup", (event) => {
  if (!remoteKeys || event.key !== "Enter" || acceptHold === null) return;
  event.preventDefault();
  clearTimeout(acceptHold);
  acceptHold = null;
  send({ kind: "key", key: "enter" });
});

document.addEventListener("keydown", (event) => {
  if (!active || !event.key.startsWith("Arrow") || event.target === screen ||
      event.target.matches("input, textarea, select")) return;
  const origin = event.target.getBoundingClientRect();
  const vector = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
  if (!vector) return;
  let best = null;
  let score = Infinity;
  for (const item of workspace.querySelectorAll("button:not(:disabled), select:not(:disabled), input:not(:disabled), [tabindex='0']")) {
    if (item === event.target) continue;
    const area = item.getBoundingClientRect();
    if (!area.width || !area.height) continue;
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

refreshStatus(true);
