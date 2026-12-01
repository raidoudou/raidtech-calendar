"use strict";

const $ = (id) => document.getElementById(id);
const MAX_PER_DAY = 3;
const REFRESH_MS = 5 * 60 * 1000;

const state = {
  events: [],
  links: {},
  month: startOfMonth(new Date()),
  filter: store("filter") || "all",
  view: store("view") || (window.matchMedia("(max-width: 700px)").matches ? "agenda" : "month"),
  showPast: false,
};

// ---------------------------------------------------------------- helpers

function store(key, value) {
  try {
    if (value === undefined) return localStorage.getItem("rc-" + key);
    localStorage.setItem("rc-" + key, value);
  } catch (_) { /* storage unavailable */ }
  return null;
}

function startOfMonth(d) { return new Date(d.getFullYear(), d.getMonth(), 1); }

function dateKey(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function todayKey() { return dateKey(new Date()); }

function parseKey(key) {
  const [y, m, d] = key.split("-").map(Number);
  return new Date(y, m - 1, d);
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function visible() {
  if (state.filter === "missing") return state.events.filter((e) => e.missing);
  return state.events.filter((e) => state.filter === "all" || e.kind === state.filter);
}

function marker(e) {
  if (e.available) return ' <span class="check">✓</span>';
  if (e.missing) return ' <span class="warn">⚠</span>';
  return "";
}

function byDate(events) {
  const map = new Map();
  for (const e of events) {
    if (!map.has(e.date)) map.set(e.date, []);
    map.get(e.date).push(e);
  }
  return map;
}

function longDate(key) {
  const text = parseKey(key).toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long", year: "numeric" });
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function relativeLabel(key) {
  const diff = Math.round((parseKey(key) - parseKey(todayKey())) / 86400000);
  if (diff === 0) return "Aujourd'hui";
  if (diff === 1) return "Demain";
  if (diff === -1) return "Hier";
  return diff > 0 ? `Dans ${diff} jours` : `Il y a ${-diff} jours`;
}

function icon(e) { return e.kind === "movie" ? "🎬" : "📺"; }

function chip(e, extraClass = "") {
  const past = e.date < todayKey() ? " past" : "";
  const avail = e.available ? " available" : "";
  const missing = e.missing ? " missing" : "";
  return `<button type="button" class="event ${e.kind}${past}${avail}${missing} ${extraClass}" data-id="${esc(e.id)}" title="${esc(e.title + " · " + e.subtitle)}">`
    + `<span class="event-title">${icon(e)} ${esc(e.title)}</span>`
    + `<span class="event-meta">${esc(e.short)}${marker(e)}</span>`
    + `</button>`;
}

// ---------------------------------------------------------------- views

function renderMonth() {
  const y = state.month.getFullYear();
  const m = state.month.getMonth();
  $("month").textContent = new Intl.DateTimeFormat("fr-FR", { month: "long", year: "numeric" }).format(state.month);
  const first = new Date(y, m, 1);
  const offset = (first.getDay() + 6) % 7;
  const grouped = byDate(visible());
  const today = todayKey();
  let html = "";
  for (let i = 0; i < 42; i++) {
    const d = new Date(y, m, 1 - offset + i);
    const key = dateKey(d);
    const items = grouped.get(key) || [];
    const classes = ["day"];
    if (d.getMonth() !== m) classes.push("muted");
    if (key === today) classes.push("today");
    if (key < today) classes.push("past");
    html += `<div class="${classes.join(" ")}"><div class="num">${d.getDate()}</div>`
      + items.slice(0, MAX_PER_DAY).map((e) => chip(e)).join("")
      + (items.length > MAX_PER_DAY
        ? `<button type="button" class="more" data-day="${key}">+${items.length - MAX_PER_DAY} autre${items.length - MAX_PER_DAY > 1 ? "s" : ""}</button>`
        : "")
      + `</div>`;
  }
  $("days").innerHTML = html;
}

function renderAgenda() {
  const today = todayKey();
  const all = visible();
  const showPast = state.showPast || state.filter === "missing";
  const hidden = showPast ? 0 : all.filter((e) => e.date < today).length;
  const events = showPast ? all : all.filter((e) => e.date >= today);
  const grouped = byDate(events);
  let html = "";
  if (hidden) {
    html += `<button type="button" class="ghost show-past" id="show-past">Afficher les ${hidden} sortie${hidden > 1 ? "s" : ""} passée${hidden > 1 ? "s" : ""}</button>`;
  }
  if (!grouped.size) {
    html += `<p class="empty">${state.filter === "missing" ? "Tout est dans Jellyfin 👌" : "Rien de prévu pour l'instant."}</p>`;
  }
  for (const [key, items] of grouped) {
    const dim = key < today && state.filter !== "missing";
    html += `<div class="agenda-day${key === today ? " today" : ""}${dim ? " past" : ""}">`
      + `<div class="agenda-date"><span class="rel">${relativeLabel(key)}</span><span>${longDate(key)}</span></div>`
      + `<div class="agenda-items">`
      + items.map((e) => `<button type="button" class="agenda-item ${e.kind}${e.available ? " available" : ""}${e.missing ? " missing" : ""}" data-id="${esc(e.id)}">`
        + (e.poster ? `<img src="${esc(e.poster)}" alt="" loading="lazy">` : `<span class="noposter">${icon(e)}</span>`)
        + `<span class="agenda-text"><b>${esc(e.title)}</b><span>${esc(e.subtitle)}</span></span>`
        + (e.available ? `<span class="badge">✓ Dispo</span>` : "")
        + (e.missing ? `<span class="badge bad">⚠ Manquant</span>` : "")
        + `</button>`).join("")
      + `</div></div>`;
  }
  $("agenda").innerHTML = html;
  const btn = $("show-past");
  if (btn) btn.onclick = () => { state.showPast = true; renderAgenda(); };
}

function render() {
  const month = state.view === "month";
  $("calendar").hidden = !month;
  $("agenda").hidden = month;
  $("month-nav").classList.toggle("hidden", !month);
  document.querySelectorAll(".view").forEach((b) => b.classList.toggle("active", b.dataset.view === state.view));
  document.querySelectorAll(".filter").forEach((b) => b.classList.toggle("active", b.dataset.filter === state.filter));
  if (month) renderMonth(); else renderAgenda();
}

// ---------------------------------------------------------------- details

function links(e) {
  const out = [];
  if (e.jellyfin_id && state.links.jellyfin) {
    out.push(`<a class="button accent" href="${esc(state.links.jellyfin)}/web/#/details?id=${encodeURIComponent(e.jellyfin_id)}" target="_blank" rel="noopener">▶ Jellyfin</a>`);
  }
  if (state.links.seerr) {
    out.push(`<a class="button" href="${esc(state.links.seerr)}/${e.media_type}/${encodeURIComponent(e.tmdb_id)}" target="_blank" rel="noopener">Seerr</a>`);
  }
  out.push(`<a class="button" href="https://www.themoviedb.org/${e.media_type}/${encodeURIComponent(e.tmdb_id)}" target="_blank" rel="noopener">TMDB</a>`);
  return `<div class="links">${out.join("")}</div>`;
}

function showEvent(id) {
  const e = state.events.find((x) => x.id === id);
  if (!e) return;
  $("details").innerHTML = `<div class="detail">`
    + (e.poster ? `<img class="poster" src="${esc(e.poster)}" alt="">` : "")
    + `<div><h3>${icon(e)} ${esc(e.title)}</h3>`
    + `<p class="sub"><b>${esc(e.subtitle)}</b></p>`
    + `<p class="when">${esc(longDate(e.date))} · ${relativeLabel(e.date)}`
    + (e.available ? ` · <span class="badge">✓ Disponible dans Jellyfin</span>` : "")
    + (e.missing ? ` · <span class="badge bad">⚠ Sorti mais absent de Jellyfin</span>` : "") + `</p>`
    + `<p>${esc(e.overview || "Aucun synopsis disponible.")}</p>`
    + links(e) + `</div></div>`;
  focusDetails();
}

function showDay(key) {
  const items = visible().filter((e) => e.date === key);
  $("details").innerHTML = `<h3>${esc(longDate(key))}</h3><div class="day-list">${items.map((e) => chip(e)).join("")}</div>`;
  focusDetails();
}

function focusDetails() {
  if (window.matchMedia("(max-width: 700px)").matches || state.view === "agenda") {
    $("details").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

// ---------------------------------------------------------------- data

function setStatus(stateName, text, title = "") {
  const el = $("status");
  el.dataset.state = stateName;
  el.textContent = text;
  el.title = title;
}

async function load() {
  try {
    const response = await fetch("/api/events", { cache: "no-store" });
    if (!response.ok) throw new Error(response.status);
    const data = await response.json();
    state.events = data.events || [];
    state.links = data.links || {};
    const warnings = data.warnings || [];
    if (data.error) setStatus("error", "Erreur de synchronisation", data.error);
    else if (!data.last_sync) setStatus("loading", "Première synchro en cours…");
    else if (warnings.length) setStatus("warn", `Synchro partielle (${warnings.length})`, "En erreur : " + warnings.join(", "));
    else setStatus("ok", "Synchronisé");
    renderDiscord();
    const missing = state.events.filter((e) => e.missing).length;
    $("missing-pill").hidden = !missing;
    $("missing-pill").textContent = `⚠ ${missing} manquant${missing > 1 ? "s" : ""}`;
    $("updated").textContent = data.last_sync
      ? "Dernière synchro : " + new Date(data.last_sync).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" })
      : "";
    render();
  } catch (_) {
    setStatus("error", "Service indisponible");
  }
}

function renderDiscord() {
  const { discord_link: link, discord_invite: invite } = state.links;
  $("discord-link").hidden = !link;
  $("discord-invite").hidden = !invite;
  if (link) $("discord-link").href = link;
  if (invite) $("discord-invite").href = invite;
  $("discord-banner").hidden = !(link || invite) || store("discord-hidden") === "1";
}

// ---------------------------------------------------------------- wiring

$("discord-close").onclick = () => { store("discord-hidden", "1"); $("discord-banner").hidden = true; };

function shiftMonth(delta) {
  state.month = new Date(state.month.getFullYear(), state.month.getMonth() + delta, 1);
  render();
}

$("prev").onclick = () => shiftMonth(-1);
$("next").onclick = () => shiftMonth(1);
$("today").onclick = () => { state.month = startOfMonth(new Date()); render(); };

document.querySelectorAll(".filter").forEach((b) => b.onclick = () => {
  state.filter = b.dataset.filter; store("filter", state.filter); render();
});
$("missing-pill").onclick = () => {
  state.filter = "missing";
  state.view = "agenda";
  render();
  $("agenda").scrollIntoView({ behavior: "smooth", block: "start" });
};

document.querySelectorAll(".view").forEach((b) => b.onclick = () => {
  state.view = b.dataset.view; store("view", state.view); render();
});

document.addEventListener("click", (ev) => {
  const target = ev.target.closest("[data-id], .more");
  if (!target) return;
  if (target.dataset.day) showDay(target.dataset.day);
  else showEvent(target.dataset.id);
});

document.addEventListener("keydown", (ev) => {
  if (state.view !== "month" || ev.target.closest("input, textarea")) return;
  if (ev.key === "ArrowLeft") shiftMonth(-1);
  if (ev.key === "ArrowRight") shiftMonth(1);
});

const icsUrl = new URL("/calendar.ics", window.location.href).href;
$("ics-url").value = icsUrl;
$("webcal").href = icsUrl.replace(/^https?:/, "webcal:");
$("subscribe").onclick = () => { $("subscribe-panel").hidden = !$("subscribe-panel").hidden; };
$("copy-ics").onclick = async () => {
  try {
    await navigator.clipboard.writeText(icsUrl);
  } catch (_) {
    $("ics-url").select();
    document.execCommand("copy");
  }
  $("copy-ics").textContent = "Copié ✓";
  setTimeout(() => { $("copy-ics").textContent = "Copier"; }, 2000);
};

document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
setInterval(() => { if (!document.hidden) load(); }, REFRESH_MS);
render();
load();
