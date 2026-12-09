// CineLock web UI: a thin client over the JSON API. All concurrency control lives on the server.
//
// Rendering rule: live polling must never destroy a button the user is about to click.
// So the seat grid is built once per show and then only patched in place, lists are only
// re-rendered when their data actually changed, and all clicks are handled by one
// delegated listener per container (data-* attributes), which survives any re-render.
"use strict";

const $ = (id) => document.getElementById(id);
const money = (cents) => new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" }).format(cents / 100);
const when = (iso) =>
  new Date(iso).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

const state = {
  user: localStorage.getItem("cinelock-user") || `guest-${Math.random().toString(36).slice(2, 6)}`,
  shows: [],
  show: null, // currently selected show
  seats: [], // seat map of the current show
  seatButtons: new Map(), // seat_id -> <button>, for in-place updates
  selected: new Set(), // seat ids the user has clicked
  bookings: [],
  renderedShows: "", // signatures of what is on screen, to skip no-op re-renders
  renderedBookings: "",
};

// ------------------------------------------------------------------ API
async function api(method, path, { body, user = state.user, key } = {}) {
  const headers = { "X-User-Id": user };
  if (body) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  try {
    const res = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
    let data = null;
    try { data = await res.json(); } catch { /* empty body */ }
    return { ok: res.ok, status: res.status, data };
  } catch {
    return { ok: false, status: 0, data: { message: "Can't reach the server. Is the app running?" } };
  }
}

function toast(message, isError = false) {
  const t = el("div", { className: "toast" + (isError ? " error" : ""), textContent: message });
  $("toasts").appendChild(t);
  setTimeout(() => t.remove(), 4500);
}

function errorMessage(res) {
  const d = res.data || {};
  if (res.status === 409 && d.error === "seats_unavailable") {
    const n = d.seat_ids.length;
    return `Sorry, ${seatLabels(d.seat_ids).join(", ")} ${n > 1 ? "were" : "was"} just booked by someone else. Please pick other seats.`;
  }
  if (res.status === 409) return d.message || "Someone else is booking these seats right now. Please try again.";
  if (res.status === 410) return "Your seat hold expired. Please pick your seats again.";
  if (Array.isArray(d.detail)) return d.detail.map((e) => e.msg).join("; ");
  return d.message || d.detail || `Something went wrong (${res.status}).`;
}

// Unique id for the Idempotency-Key header. crypto.randomUUID() only exists on "secure"
// origins (https, localhost), so it is missing on http://0.0.0.0:8000 or a LAN IP;
// crypto.getRandomValues() works everywhere.
function newRequestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

// Run an async action from a button: blocks double clicks and shows a spinner meanwhile.
async function busy(button, action) {
  if (button.dataset.busy) return;
  button.dataset.busy = "1";
  button.classList.add("busy");
  const wasDisabled = button.disabled;
  button.disabled = true;
  try {
    await action();
  } catch (err) {
    // Never fail silently: a click that breaks must tell the user.
    console.error(err);
    toast(`Something went wrong: ${err.message || err}. Please reload the page and try again.`, true);
  } finally {
    delete button.dataset.busy;
    button.classList.remove("busy");
    button.disabled = wasDisabled;
    renderSelection(); // recompute the Book button's real state
  }
}

// ------------------------------------------------------------------ shows
async function loadShows() {
  const res = await api("GET", "/shows");
  if (!res.ok) return;
  state.shows = res.data;
  if (state.show) state.show = state.shows.find((s) => s.id === state.show.id) || state.show;
  renderShows();
}

function renderShows() {
  const sig = JSON.stringify([state.show?.id, state.shows]);
  if (sig === state.renderedShows) return;
  state.renderedShows = sig;

  const list = $("show-list");
  if (!state.shows.length) {
    list.replaceChildren(el("p", { className: "muted", textContent: "No upcoming shows." }));
    return;
  }
  list.replaceChildren(
    ...state.shows.map((s) => {
      const ratio = s.seats_available / s.seats_total;
      const avail = el("span", {
        className: "avail" + (ratio === 0 ? " none" : ratio < 0.2 ? " low" : ""),
        textContent: s.seats_available ? `${s.seats_available} seats left` : "Sold out",
      });
      const card = el(
        "button",
        { type: "button", className: "show-card" + (state.show?.id === s.id ? " active" : "") },
        el("div", { className: "title", textContent: s.movie_title }),
        el("div", { className: "meta" }, el("span", { textContent: when(s.starts_at) }), el("span", { textContent: money(s.price_cents) })),
        el("div", { className: "meta" }, el("span", { textContent: s.screen_name }), avail),
      );
      card.dataset.showId = s.id;
      return card;
    }),
  );
}

async function selectShow(id) {
  const show = state.shows.find((s) => s.id === id);
  if (!show) return;
  const changed = state.show?.id !== id;
  state.show = show;
  if (changed) {
    state.selected.clear();
    state.seats = [];
    state.seatButtons.clear();
    $("seat-grid").replaceChildren();
  }
  $("empty-stage").hidden = true;
  $("show-view").hidden = false;
  $("show-title").textContent = show.movie_title;
  $("show-meta").textContent =
    `${when(show.starts_at)} · ${show.screen_name} · ${show.duration_minutes} min · ${money(show.price_cents)} per seat`;
  renderShows();
  renderSelection();
  await refreshSeats();
}

// ------------------------------------------------------------------ seats
async function refreshSeats() {
  if (!state.show) return;
  const showId = state.show.id;
  const res = await api("GET", `/shows/${showId}/seats`);
  if (!res.ok || state.show?.id !== showId) return; // user switched show meanwhile
  state.seats = res.data;

  // Someone else grabbed a seat we had selected?
  const lost = [...state.selected].filter((id) => !state.seats.find((s) => s.seat_id === id)?.available);
  if (lost.length) {
    lost.forEach((id) => state.selected.delete(id));
    toast(`${seatLabels(lost).join(", ")} just got booked by someone else.`, true);
  }
  renderSeats(lost);
}

function myActiveBookings() {
  return state.bookings.filter((b) => b.show_id === state.show?.id && isActive(b));
}

function isActive(b) {
  return b.status === "CONFIRMED" || (b.status === "PENDING" && new Date(b.expires_at) > new Date());
}

function seatLabels(ids) {
  return ids.map((id) => {
    const s = state.seats.find((x) => x.seat_id === id);
    return s ? `${s.row}${s.number}` : `#${id}`;
  });
}

function buildSeatGrid() {
  const rows = new Map();
  for (const s of state.seats) {
    if (!rows.has(s.row)) rows.set(s.row, []);
    rows.get(s.row).push(s);
  }
  state.seatButtons.clear();
  const lines = [];
  for (const [row, seats] of rows) {
    const line = el("div", { className: "seat-row" }, el("span", { className: "row-label", textContent: row }));
    const mid = Math.ceil(seats.length / 2);
    seats.forEach((s, i) => {
      if (i === mid) line.appendChild(el("span", { className: "aisle" }));
      const btn = el("button", { type: "button", className: "seat", textContent: s.number });
      btn.dataset.seatId = s.seat_id;
      state.seatButtons.set(s.seat_id, btn);
      line.appendChild(btn);
    });
    line.appendChild(el("span", { className: "row-label", textContent: row }));
    lines.push(line);
  }
  $("seat-grid").replaceChildren(...lines);
}

function renderSeats(flashIds = []) {
  const sameLayout =
    state.seatButtons.size === state.seats.length && state.seats.every((s) => state.seatButtons.has(s.seat_id));
  if (!sameLayout) buildSeatGrid();

  const mine = new Set(myActiveBookings().flatMap((b) => b.seat_ids));
  for (const s of state.seats) {
    const btn = state.seatButtons.get(s.seat_id);
    let cls = "seat";
    let title = `Seat ${s.row}${s.number}`;
    if (mine.has(s.seat_id) && !s.available) {
      cls += " mine";
      title += " (yours)";
    } else if (!s.available) {
      cls += s.status === "BOOKED" ? " booked" : " held";
      title += s.status === "BOOKED" ? " (booked)" : " (being booked)";
    } else if (state.selected.has(s.seat_id)) {
      cls += " selected";
    }
    if (flashIds.includes(s.seat_id)) cls += " flash";
    if (btn.className !== cls) btn.className = cls;
    btn.title = title;
    btn.disabled = !s.available;
  }
  renderSelection();
}

function toggleSeat(id) {
  const seat = state.seats.find((s) => s.seat_id === id);
  if (!seat?.available) return;
  if (state.selected.has(id)) state.selected.delete(id);
  else if (state.selected.size >= 10) return toast("You can book at most 10 seats at once.", true);
  else state.selected.add(id);
  renderSeats();
}

function renderSelection() {
  const btn = $("book-btn");
  if (btn.dataset.busy) return;
  const n = state.selected.size;
  btn.disabled = n === 0;
  btn.textContent = n ? `Book now · ${money(n * (state.show?.price_cents || 0))}` : "Book now";
  const picked = seatLabels([...state.selected].sort((a, b) => a - b));
  $("selection-text").textContent = n ? `Selected: ${picked.join(", ")}` : "Select seats to continue";
}

// ------------------------------------------------------------------ booking
async function bookNow() {
  const seatIds = [...state.selected];
  if (!seatIds.length || !state.show) return;
  const show = state.show;
  // Idempotency key: a retried request (double click, flaky network) can never create a second booking.
  const res = await api("POST", `/shows/${show.id}/bookings`, { body: { seat_ids: seatIds }, key: newRequestId() });
  if (res.ok) {
    state.selected.clear();
    showTicket(res.data, show);
  } else {
    toast(errorMessage(res), true);
    (res.data?.seat_ids || []).forEach((id) => state.selected.delete(id));
  }
  await refreshAll();
}

function showTicket(booking, show) {
  $("ticket-movie").textContent = show.movie_title;
  $("ticket-when").textContent = when(show.starts_at);
  $("ticket-screen").textContent = show.screen_name;
  $("ticket-seats").textContent = booking.seat_labels.join(", ");
  $("ticket-total").textContent = money(booking.total_cents);
  $("ticket-ref").textContent = booking.id.slice(0, 8).toUpperCase();
  $("ticket-dialog").showModal();
}

async function confirmBooking(id) {
  const res = await api("POST", `/bookings/${id}/confirm`);
  if (res.ok) {
    const show = state.shows.find((s) => s.id === res.data.show_id);
    if (show) showTicket(res.data, show);
    else toast("Booking confirmed!");
  } else {
    toast(errorMessage(res), true);
  }
  await refreshAll();
}

async function cancelBooking(id) {
  const b = state.bookings.find((x) => x.id === id);
  const what = b ? `${b.seat_labels.join(", ")}` : "this booking";
  if (!window.confirm(`Cancel your booking for seat(s) ${what}?`)) return;
  const res = await api("POST", `/bookings/${id}/cancel`);
  if (res.ok) toast("Booking cancelled. Your seats have been released.");
  else toast(errorMessage(res), true);
  await refreshAll();
}

async function loadBookings() {
  const res = await api("GET", "/bookings");
  if (res.ok) state.bookings = res.data;
  renderBookings();
}

function renderBookings() {
  // Hide cancelled/expired clutter after an hour.
  const visible = state.bookings.filter((b) => isActive(b) || Date.now() - new Date(b.expires_at) < 3600e3);
  const sig = JSON.stringify([visible.map((b) => [b.id, b.status, isActive(b)]), state.shows.length]);
  if (sig === state.renderedBookings) return;
  state.renderedBookings = sig;

  const list = $("booking-list");
  if (!visible.length) {
    list.replaceChildren(el("p", { className: "muted", textContent: "No bookings yet." }));
    return;
  }
  list.replaceChildren(
    ...visible.map((b) => {
      const show = state.shows.find((s) => s.id === b.show_id);
      const held = b.status === "PENDING" && isActive(b);
      const status = b.status === "CONFIRMED" ? "BOOKED" : held ? "HELD" : b.status === "PENDING" ? "EXPIRED" : b.status;

      const card = el(
        "div",
        { className: "booking" },
        el(
          "div",
          { className: "top" },
          el("span", { className: "title", textContent: show ? show.movie_title : `Show #${b.show_id}` }),
          el("span", { className: `status ${status}`, textContent: status }),
        ),
      );
      if (show) card.appendChild(el("div", { className: "muted", textContent: `${when(show.starts_at)} · ${show.screen_name}` }));
      card.appendChild(el("div", { className: "seats", textContent: `Seats: ${b.seat_labels.join(", ")}` }));

      const row = el("div", { className: "row" }, el("span", { textContent: money(b.total_cents) }));
      if (isActive(b)) {
        const actions = el("div");
        if (held) {
          const confirmBtn = el("button", { type: "button", className: "btn primary small", textContent: "Confirm" });
          confirmBtn.dataset.action = "confirm";
          confirmBtn.dataset.id = b.id;
          actions.append(confirmBtn, " ");
        }
        const cancelBtn = el("button", { type: "button", className: "btn ghost small", textContent: "Cancel" });
        cancelBtn.dataset.action = "cancel";
        cancelBtn.dataset.id = b.id;
        actions.append(cancelBtn);
        row.appendChild(actions);
      }
      card.appendChild(row);
      if (show) {
        card.dataset.showId = show.id;
        card.title = "Open this show";
        card.style.cursor = "pointer";
      }
      return card;
    }),
  );
}

// ------------------------------------------------------------------ race test
async function runRace() {
  if (!state.show) return;
  const target = state.selected.size === 1 ? [...state.selected][0] : state.seats.find((s) => s.available)?.seat_id;
  const out = $("race-result");
  if (!target) { out.textContent = "No available seat to race for."; return; }
  const n = Math.min(200, Math.max(2, parseInt($("race-users").value, 10) || 100));
  out.textContent = `Firing ${n} simultaneous requests at seat ${seatLabels([target])[0]}…`;

  // Runs server-side so the attempts are truly simultaneous (a browser only sends ~6 requests at a time).
  const res = await api("POST", `/shows/${state.show.id}/race`, { body: { seat_id: target, users: n } });
  if (!res.ok) { out.textContent = errorMessage(res); return; }

  const { outcomes, winners, elapsed_ms } = res.data;
  out.replaceChildren(
    el("div", {
      className: "big " + (winners.length === 1 ? "ok" : "bad"),
      textContent: winners.length === 1 ? "✅ Exactly 1 winner" : `❌ ${winners.length} winners`,
    }),
    el("div", { textContent: `${n} users → ${winners.length} got the seat, ${outcomes.rejected || 0} rejected · ${elapsed_ms} ms` }),
  );
  if (winners.length) {
    out.appendChild(el("div", { className: "muted", textContent: `Winner: ${winners[0]}. The seat was released again so you can re-run.` }));
  }
  await refreshAll();
}

// ------------------------------------------------------------------ boot
async function refreshAll() {
  await Promise.all([loadShows(), loadBookings()]);
  await refreshSeats();
}

function setUser(name) {
  const clean = name.trim().slice(0, 64);
  if (!clean || clean === state.user) { $("user").value = state.user; return; }
  state.user = clean;
  localStorage.setItem("cinelock-user", state.user);
  state.selected.clear();
  state.renderedBookings = "";
  toast(`Signed in as ${state.user}`);
  refreshAll();
}

function wireEvents() {
  // One delegated listener per container: keeps working no matter how often the contents re-render.
  $("seat-grid").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-seat-id]");
    if (btn) toggleSeat(Number(btn.dataset.seatId));
  });
  $("show-list").addEventListener("click", (e) => {
    const card = e.target.closest("[data-show-id]");
    if (card) selectShow(Number(card.dataset.showId));
  });
  $("booking-list").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (btn) {
      const action = btn.dataset.action === "confirm" ? confirmBooking : cancelBooking;
      busy(btn, () => action(btn.dataset.id));
      return;
    }
    const card = e.target.closest("[data-show-id]");
    if (card) selectShow(Number(card.dataset.showId));
  });

  $("book-btn").addEventListener("click", (e) => busy(e.currentTarget, bookNow));
  $("ticket-close").addEventListener("click", () => $("ticket-dialog").close());
  $("race-btn").addEventListener("click", () => { $("race-result").textContent = ""; $("race-dialog").showModal(); });
  $("race-run").addEventListener("click", (e) => busy(e.currentTarget, runRace));

  const userInput = $("user");
  userInput.addEventListener("change", () => setUser(userInput.value));
  userInput.addEventListener("keydown", (e) => { if (e.key === "Enter") userInput.blur(); });
}

async function boot() {
  $("user").value = state.user;
  localStorage.setItem("cinelock-user", state.user);
  wireEvents();

  const health = await api("GET", "/health");
  if (health.ok) $("strategy").textContent = `🔒 ${health.data.lock_strategy === "redis" ? "Redis locks" : "SELECT FOR UPDATE"}`;

  await refreshAll();
  if (state.shows.length) await selectShow(state.shows[0].id);

  setInterval(refreshSeats, 2000); // live seat map: see other users' bookings appear
  setInterval(() => Promise.all([loadShows(), loadBookings()]), 5000);
}

boot();
