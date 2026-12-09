// CineLock web UI: a thin client over the JSON API. All concurrency control lives on the server.
"use strict";

const $ = (id) => document.getElementById(id);
const money = (cents) => new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" }).format(cents / 100);
const when = (iso) =>
  new Date(iso).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

const state = {
  user: localStorage.getItem("cinelock-user") || `guest-${Math.random().toString(36).slice(2, 6)}`,
  shows: [],
  show: null, // currently selected show
  seats: [], // seat map of the current show
  selected: new Set(), // seat ids the user has clicked
  bookings: [],
};

// ------------------------------------------------------------------ API
async function api(method, path, { body, user = state.user, key } = {}) {
  const headers = { "X-User-Id": user };
  if (body) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  return { ok: res.ok, status: res.status, data };
}

function toast(message, isError = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isError ? " error" : "");
  el.textContent = message;
  $("toasts").appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

function errorMessage(res) {
  const d = res.data || {};
  if (res.status === 409 && d.error === "seats_unavailable") {
    return `Too late: ${labels(d.seat_ids).join(", ")} ${d.seat_ids.length > 1 ? "were" : "was"} just taken by someone else.`;
  }
  if (res.status === 409) return d.message || "Someone else is booking these seats right now, please retry.";
  if (res.status === 410) return "Your hold expired, please pick your seats again.";
  if (Array.isArray(d.detail)) return d.detail.map((e) => e.msg).join("; ");
  return d.message || d.detail || `Request failed (${res.status})`;
}

// ------------------------------------------------------------------ shows
async function loadShows() {
  const res = await api("GET", "/shows");
  if (!res.ok) return;
  state.shows = res.data;
  renderShows();
}

function renderShows() {
  const list = $("show-list");
  list.replaceChildren();
  if (!state.shows.length) {
    list.innerHTML = '<p class="muted">No upcoming shows.</p>';
    return;
  }
  for (const s of state.shows) {
    const card = document.createElement("button");
    card.className = "show-card" + (state.show?.id === s.id ? " active" : "");
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = s.movie_title;
    const meta1 = document.createElement("div");
    meta1.className = "meta";
    meta1.append(span(when(s.starts_at)), span(money(s.price_cents)));
    const meta2 = document.createElement("div");
    meta2.className = "meta";
    const ratio = s.seats_available / s.seats_total;
    const avail = span(s.seats_available ? `${s.seats_available} seats left` : "Sold out");
    avail.className = "avail" + (ratio === 0 ? " none" : ratio < 0.2 ? " low" : "");
    meta2.append(span(s.screen_name), avail);
    card.append(title, meta1, meta2);
    card.onclick = () => selectShow(s.id);
    list.appendChild(card);
  }
}

function span(text) {
  const el = document.createElement("span");
  el.textContent = text;
  return el;
}

async function selectShow(id) {
  state.show = state.shows.find((s) => s.id === id);
  state.selected.clear();
  $("empty-stage").hidden = true;
  $("show-view").hidden = false;
  $("show-title").textContent = state.show.movie_title;
  $("show-meta").textContent =
    `${when(state.show.starts_at)} · ${state.show.screen_name} · ${state.show.duration_minutes} min · ${money(state.show.price_cents)} per seat`;
  renderShows();
  await refreshSeats();
}

// ------------------------------------------------------------------ seats
async function refreshSeats() {
  if (!state.show) return;
  const res = await api("GET", `/shows/${state.show.id}/seats`);
  if (!res.ok) return;
  state.seats = res.data;

  // Someone else grabbed a seat we had selected (but not yet held)?
  const lost = [...state.selected].filter((id) => !state.seats.find((s) => s.seat_id === id)?.available);
  if (lost.length) {
    lost.forEach((id) => state.selected.delete(id));
    toast(`${labels(lost).join(", ")} just got taken by someone else.`, true);
  }
  renderSeats(lost);
  renderHold();
}

function myActiveBookings() {
  return state.bookings.filter(
    (b) => b.show_id === state.show?.id &&
      (b.status === "CONFIRMED" || (b.status === "PENDING" && new Date(b.expires_at) > new Date())),
  );
}

function labels(ids) {
  return ids.map((id) => {
    const s = state.seats.find((x) => x.seat_id === id);
    return s ? `${s.row}${s.number}` : `#${id}`;
  });
}

function renderSeats(flashIds = []) {
  const mine = new Set(myActiveBookings().flatMap((b) => b.seat_ids));
  const rows = new Map();
  for (const s of state.seats) {
    if (!rows.has(s.row)) rows.set(s.row, []);
    rows.get(s.row).push(s);
  }
  const grid = $("seat-grid");
  grid.replaceChildren();
  for (const [row, seats] of rows) {
    const line = document.createElement("div");
    line.className = "seat-row";
    line.appendChild(Object.assign(document.createElement("span"), { className: "row-label", textContent: row }));
    const mid = Math.ceil(seats.length / 2);
    seats.forEach((s, i) => {
      if (i === mid) line.appendChild(Object.assign(document.createElement("span"), { className: "aisle" }));
      const btn = document.createElement("button");
      btn.className = "seat";
      btn.textContent = s.number;
      btn.title = `${s.row}${s.number}`;
      if (mine.has(s.seat_id) && !s.available) {
        btn.classList.add("mine");
        btn.title += " (yours)";
        btn.disabled = true;
      } else if (!s.available) {
        btn.classList.add(s.status === "BOOKED" ? "booked" : "held");
        btn.disabled = true;
      } else if (state.selected.has(s.seat_id)) {
        btn.classList.add("selected");
      }
      if (flashIds.includes(s.seat_id)) btn.classList.add("flash");
      btn.onclick = () => toggleSeat(s.seat_id);
      line.appendChild(btn);
    });
    line.appendChild(Object.assign(document.createElement("span"), { className: "row-label", textContent: row }));
    grid.appendChild(line);
  }
  renderSelection();
}

function toggleSeat(id) {
  if (state.selected.has(id)) state.selected.delete(id);
  else if (state.selected.size >= 10) return toast("You can book at most 10 seats at once.", true);
  else state.selected.add(id);
  renderSeats();
}

function renderSelection() {
  const n = state.selected.size;
  const hasHold = !!pendingHold();
  $("hold-btn").disabled = n === 0 || hasHold;
  $("hold-btn").textContent = n ? `Hold ${n} seat${n > 1 ? "s" : ""} · ${money(n * state.show.price_cents)}` : "Hold seats";
  $("selection-text").textContent = hasHold
    ? "Finish or release your current hold first."
    : n ? `Selected: ${labels([...state.selected].sort((a, b) => a - b)).join(", ")}` : "Select seats to continue";
}

async function holdSeats() {
  const seatIds = [...state.selected];
  $("hold-btn").disabled = true;
  // Idempotency key: if the request is retried (double click, flaky network), the server won't double-book.
  const res = await api("POST", `/shows/${state.show.id}/holds`, { body: { seat_ids: seatIds }, key: crypto.randomUUID() });
  if (res.ok) {
    state.selected.clear();
    toast(`Held ${labels(res.data.seat_ids).join(", ")}. Confirm before the timer runs out!`);
  } else {
    toast(errorMessage(res), true);
    if (res.data?.seat_ids) res.data.seat_ids.forEach((id) => state.selected.delete(id));
  }
  await refreshAll();
}

// ------------------------------------------------------------------ hold / bookings
function pendingHold() {
  return myActiveBookings().find((b) => b.status === "PENDING");
}

function renderHold() {
  const hold = state.show && pendingHold();
  $("hold-panel").hidden = !hold;
  if (!hold) return;
  $("hold-seats").textContent = labels(hold.seat_ids).join(", ");
  $("hold-total").textContent = money(hold.total_cents);
  $("hold-panel").dataset.id = hold.id;
  $("hold-panel").dataset.expires = hold.expires_at;
  tickCountdown();
}

function tickCountdown() {
  const panel = $("hold-panel");
  if (panel.hidden) return;
  const left = Math.max(0, Math.round((new Date(panel.dataset.expires) - new Date()) / 1000));
  $("countdown").textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  if (left === 0) refreshAll();
}

async function confirmBooking(id) {
  const res = await api("POST", `/bookings/${id}/confirm`);
  if (res.ok) toast("🎉 Booking confirmed! Enjoy the movie.");
  else toast(errorMessage(res), true);
  await refreshAll();
}

async function cancelBooking(id) {
  const res = await api("POST", `/bookings/${id}/cancel`);
  if (res.ok) toast("Seats released.");
  else toast(errorMessage(res), true);
  await refreshAll();
}

async function loadBookings() {
  const res = await api("GET", "/bookings");
  if (res.ok) state.bookings = res.data;
  renderBookings();
}

function renderBookings() {
  const list = $("booking-list");
  list.replaceChildren();
  const visible = state.bookings.filter((b) => b.status !== "EXPIRED" || Date.now() - new Date(b.expires_at) < 3600e3);
  if (!visible.length) {
    list.innerHTML = '<p class="muted">No bookings yet.</p>';
    return;
  }
  for (const b of visible) {
    const show = state.shows.find((s) => s.id === b.show_id);
    const pendingLive = b.status === "PENDING" && new Date(b.expires_at) > new Date();
    const status = b.status === "PENDING" && !pendingLive ? "EXPIRED" : b.status;

    const card = document.createElement("div");
    card.className = "booking";
    const top = document.createElement("div");
    top.className = "top";
    const title = span(show ? show.movie_title : `Show #${b.show_id}`);
    title.className = "title";
    const badge = span(status === "PENDING" ? "HELD" : status);
    badge.className = `status ${status}`;
    top.append(title, badge);
    card.appendChild(top);
    if (show) card.appendChild(Object.assign(span(`${when(show.starts_at)} · ${show.screen_name}`), { className: "muted" }));

    const row = document.createElement("div");
    row.className = "row";
    row.appendChild(span(`${b.seat_ids.length} seat${b.seat_ids.length > 1 ? "s" : ""} · ${money(b.total_cents)}`));
    if (pendingLive || b.status === "CONFIRMED") {
      const btns = document.createElement("div");
      if (pendingLive) {
        const c = Object.assign(document.createElement("button"), { className: "btn primary small", textContent: "Confirm" });
        c.onclick = () => confirmBooking(b.id);
        btns.appendChild(c);
        btns.append(" ");
      }
      const x = Object.assign(document.createElement("button"), { className: "btn ghost small", textContent: "Cancel" });
      x.onclick = () => cancelBooking(b.id);
      btns.appendChild(x);
      row.appendChild(btns);
    }
    card.appendChild(row);
    if (show) {
      card.style.cursor = "pointer";
      card.title = "Open this show";
      card.addEventListener("click", (e) => { if (e.target.tagName !== "BUTTON") selectShow(show.id); });
    }
    list.appendChild(card);
  }
}

// ------------------------------------------------------------------ race test
async function runRace() {
  const target = state.selected.size === 1 ? [...state.selected][0] : state.seats.find((s) => s.available)?.seat_id;
  if (!target) return toast("No available seat to race for.", true);
  const n = Math.min(200, Math.max(2, parseInt($("race-users").value, 10) || 50));
  const out = $("race-result");
  out.textContent = `Firing ${n} simultaneous requests at seat ${labels([target])[0]}…`;
  $("race-run").disabled = true;

  // Runs server-side so the attempts are truly simultaneous (a browser only sends ~6 requests at a time).
  const res = await api("POST", `/shows/${state.show.id}/race`, { body: { seat_id: target, users: n } });
  $("race-run").disabled = false;
  if (!res.ok) { out.textContent = errorMessage(res); return; }

  const { outcomes, winners, elapsed_ms } = res.data;
  out.replaceChildren();
  const big = document.createElement("div");
  big.className = "big " + (winners.length === 1 ? "ok" : "bad");
  big.textContent = winners.length === 1 ? "✅ Exactly 1 winner" : `❌ ${winners.length} winners`;
  const rejected = outcomes.rejected || 0;
  out.append(
    big,
    Object.assign(document.createElement("div"), {
      textContent: `${n} users → ${winners.length} got the seat, ${rejected} rejected · ${elapsed_ms} ms`,
    }),
  );
  if (winners.length) {
    out.appendChild(Object.assign(document.createElement("div"), {
      className: "muted", textContent: `Winner: ${winners[0]}. The seat was released again so you can re-run.`,
    }));
  }
  await refreshAll();
}

// ------------------------------------------------------------------ boot
async function refreshAll() {
  await Promise.all([loadShows(), loadBookings()]);
  await refreshSeats();
}

function setUser(name) {
  state.user = name.trim().slice(0, 64) || state.user;
  $("user").value = state.user;
  localStorage.setItem("cinelock-user", state.user);
  state.selected.clear();
  refreshAll();
}

async function boot() {
  $("user").value = state.user;
  localStorage.setItem("cinelock-user", state.user);
  $("user").addEventListener("change", (e) => setUser(e.target.value));
  $("hold-btn").onclick = holdSeats;
  $("confirm-btn").onclick = () => confirmBooking($("hold-panel").dataset.id);
  $("cancel-hold-btn").onclick = () => cancelBooking($("hold-panel").dataset.id);
  $("race-btn").onclick = () => { $("race-result").textContent = ""; $("race-dialog").showModal(); };
  $("race-run").onclick = runRace;

  const health = await api("GET", "/health");
  if (health.ok) $("strategy").textContent = `🔒 ${health.data.lock_strategy === "redis" ? "Redis locks" : "SELECT FOR UPDATE"}`;

  await refreshAll();
  if (state.shows.length) await selectShow(state.shows[0].id);

  setInterval(refreshSeats, 2000); // live seat map: see other users' holds appear
  setInterval(() => Promise.all([loadShows(), loadBookings()]), 5000);
  setInterval(tickCountdown, 1000);
}

boot();
