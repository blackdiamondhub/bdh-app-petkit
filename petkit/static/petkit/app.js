(() => {
  "use strict";
  // Baseline: the Connect display's WebView (Chromium 134). Newer DOM/fetch APIs
  // are feature-tested so an older WebView degrades instead of throwing.
  //
  // This page never sends anything to the feeder. Feeding is one 3 s hold on Feed (bdh/hold.js): the
  // shell mints a page ticket for exactly that feed, this app's backend hands it to the hub as
  // petkit_feed, and the hub sends it through the connector once. Schedule changes go to the hub's
  // own hold-to-confirm sheet (bdh.confirm). The page follows the hub's answer either way.
  const $ = (id) => document.getElementById(id);
  const message = (id, text) => { $(id).textContent = text; $(id).hidden = !text; };
  const portionsText = (count) => `${count} portion${count === 1 ? "" : "s"}`;
  const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const WARN_ICON = '<svg class="pk-warn" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3z" fill="currentColor"/><path d="M12 10v5M12 18v.01" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>';
  // Within ten minutes a retry time counts down; past that it says when.
  const COUNTDOWN = 600;
  function clear(element) { while (element.firstChild) element.removeChild(element.firstChild); }
  // The hub's sheet and page tickets are there only inside the hub (not on the app's own port).
  const hasSheet = () => Boolean(window.bdh && window.bdh.embedded && typeof window.bdh.confirm === "function");
  const hasTicket = () => Boolean(window.bdh && window.bdh.embedded && typeof window.bdh.ticket === "function");
  const holds = () => (window.bdh && typeof window.bdh.hold === "function" ? window.bdh.hold : null);
  const csrf = (document.querySelector("#petkit-app [name=csrfmiddlewaretoken]") || {}).value || "";

  // One id per tap, so a repeated message can't become a second feed at the hub.
  function newId() {
    const bytes = new Uint8Array(16);
    if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(bytes);
    else for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    return Array.prototype.map.call(bytes, (b) => (b + 0x100).toString(16).slice(1)).join("");
  }

  async function request(url) {
    const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
    if (!(response.headers.get("content-type") || "").includes("application/json")) {
      throw new Error("The hub did not return a result.");
    }
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Request failed.");
    return result;
  }
  async function post(url, body) {
    const response = await fetch(url, { method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "Content-Type": "application/json", "Accept": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(body) });
    if (!(response.headers.get("content-type") || "").includes("application/json")) {
      throw new Error("The hub did not return a result.");
    }
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Request failed.");
    return result;
  }

  const app = $("petkit-app");
  if (!app) return;
  let latest = null;
  let selected = null;
  // The Schedule day was picked by hand: render() stops moving it to today.
  let dayPicked = false;
  let loading = false;
  let again = false;
  let requested = 0;
  let shown = 0;
  let chosen = 1;
  let picked = false;
  let asking = false;
  let noSheet = false;
  let clockOffset = 0;
  let originalSeconds = null;
  // Requests made from this page, newest first:
  // {command_id, key, kind, slot, portions, ctx, row, day, at, text, final}.
  const mine = [];
  // A result shows under the control that sent it, on that tab: feeding on Today, schedule
  // changes and pauses at the top of the Schedule list.
  const SLOTS = { today: "result", schedule: "schedule-result" };
  // good: the feeder's own reading (solid check); conf: PetKit's word for a change nothing reads back
  // (outlined check, views.CONFIRMED_BY); sent: a final Sent (grey ⓘ).
  const ICONS = { good: "fa-solid fa-circle-check", conf: "fa-regular fa-circle-check",
    warn: "fa-solid fa-triangle-exclamation", bad: "fa-solid fa-circle-xmark", neutral: "fa-solid fa-circle-info",
    sent: "fa-solid fa-circle-info" };
  const CONFIRMED_BY = "Confirmed by PetKit";
  // Phones leave the confirmation time off (UX B4); the wall and desktops show it.
  const PHONE = window.matchMedia("(max-width: 600px)");
  // A confirmed pause or resume shows on the page at once (UX B4): key -> {day: {paused, at}}. A read
  // from PetKit newer than the confirmation replaces it.
  const confirmedDays = {};
  // The hub's not-confirmed lines per command (views.UNCONFIRMED), for when the page words a
  // result itself: the sheet timed out, or the page stopped asking before a final answer.
  const UNCONFIRMED = JSON.parse(document.getElementById("pk-unconfirmed").textContent);
  // views.SENT_LINE: what a command PetKit took says when nothing more will be known.
  const SENT_LINES = JSON.parse(document.getElementById("pk-sent-lines").textContent);
  const notConfirmed = (kind, ctx = {}) => ({ tone: "warn", words: "Not confirmed",
    detail: (UNCONFIRMED[kind] || UNCONFIRMED[""]).replace("{day}", ctx.day || "That day") });
  // How many times a command's status is asked for before the page stops and says Not confirmed.
  const POLL_TRIES = 120;
  // Appliance control paused on the hub (P1): the sheet refused with code "paused". The line is the
  // one the hub gives this person (views.PAUSED_GUEST / PAUSED_ADMIN). Feed then waits PAUSE_WAIT
  // before it can be tried again; no hub read says when the pause ends.
  const PAUSED = JSON.parse(document.getElementById("pk-paused").textContent);
  // A refusal this person can't act on here (not allowed, a held update): an admin is told where to look.
  const NOT_ALLOWED_TEXT = JSON.parse(document.getElementById("pk-not-allowed").textContent);
  const NOT_ALLOWED = ["not_granted", "guest_not_allowed", "not_shared", "needs_ticket", "bad_ticket",
    "needs_screen", "writes_disabled", "not_admitted", "unknown_control"];
  // The feeder has no Allow control (control_not_approved): this viewer's words (views.not_approved).
  const NOT_APPROVED = JSON.parse(document.getElementById("pk-not-approved").textContent);
  const notApproved = (device, kind = "feed") => {
    const text = NOT_APPROVED[kind === "feed" ? "feed" : "other"];
    if (kind === "feed" && device && device.key) refusedHere[device.key] = true;
    return { ...text, detail: text.detail.replace("{feeder}", (device && device.name) || "the feeder"),
      cause: kind === "feed" ? "not_approved" : undefined };
  };
  // Feeders the hub turned a feed away from for want of Allow control: Feed stays off and the chips dim,
  // and the "Not available" line stays, until the page reloads (nothing on the page learns it changed).
  const refusedHere = {};
  const PAUSE_WAIT = 60000;
  let pausedUntil = 0;
  function pauseFeed() { pausedUntil = Date.now() + PAUSE_WAIT; setTimeout(rerender, PAUSE_WAIT + 50); }
  // The reason a result line already gives, per slot (offline, busy, too_soon, limit): the amber
  // line above the button doesn't say it again while that result shows.
  const shownCause = {};
  // An amber or red result stays until the next action or this long.
  const CLEAR_AFTER = 10000;
  const clearTimers = {};
  const DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  // The first words, until the hub's own answer comes back (views.PENDING has the same).
  const SENDING = { feed: () => "Sending", meal_save: () => "Saving…", meal_remove: () => "Removing…",
    pause: (ctx) => `Pausing ${ctx.day}…`, resume: (ctx) => `Resuming ${ctx.day}…` };
  const latestIn = (slot) => mine.find((entry) => entry.slot === slot);
  const pending = (slot) => mine.some((entry) => entry.slot === slot && !entry.final);
  // While a request is open, what it would change keeps what the feeder last reported.
  const held = {};
  // A feed the hub turned away because the feeder is offline: the badge says Offline until a
  // newer status comes in. key -> the status time it was seen against.
  const offlineAt = {};
  const go = $("feed-go");
  const chips = Array.from(document.querySelectorAll(".pk-chip"));
  const day = () => Number($("schedule-day").value);
  const node = (tag, text, className = "") => {
    const result = document.createElement(tag);
    result.textContent = text;
    result.className = className;
    return result;
  };
  const button = (text, handler) => {
    const result = node("button", text, "pk-button pk-secondary");
    result.type = "button";
    result.addEventListener("click", handler);
    return result;
  };
  const withCups = (amount, cups) => (cups ? `${amount} · ${cups}` : amount);
  // A feeder wall-clock time ("07:30"), shown as written: it is already in the feeder's zone.
  const hour12 = () => !(latest && latest.clock_24h);
  const timeText = (hhmm) => {
    const [hours, minutes] = hhmm.split(":").map(Number);
    if (!hour12()) return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
    return `${hours % 12 || 12}:${String(minutes).padStart(2, "0")} ${hours < 12 ? "AM" : "PM"}`;
  };
  // A moment, shown in the hub's zone (not the browser's).
  const hubTime = (date, options) => {
    const opts = { ...options, hour12: hour12() };
    try { return date.toLocaleString([], { ...opts, timeZone: latest && latest.hub_zone }); }
    catch (error) { return date.toLocaleString([], opts); }
  };
  const now = () => Date.now() / 1000 + clockOffset;

  function feeder() {
    if (!latest || !latest.feeders.length) return null;
    const find = (id) => latest.feeders.find((entry) => entry.id === id);
    return find(selected) || find(latest.default) || latest.feeders[0];
  }
  // The feeder as the page shows it: while a request is open, as it was when it was sent.
  function stable(device) {
    for (const slot of ["schedule", "today"]) {
      if (device && pending(slot) && held[slot] && held[slot].id === device.id) return held[slot];
    }
    return withConfirmed(device);
  }
  // ``device`` with any confirmed pause or resume newer than its last read applied to its days.
  function withConfirmed(device) {
    const marks = device && confirmedDays[device.key];
    const read = (latest && latest.updated_at) || 0;
    const live = marks ? Object.keys(marks).filter((d) => marks[d].at >= read) : [];
    if (!live.length) return device;
    const out = JSON.parse(JSON.stringify(device));
    live.forEach((d) => {
      const paused = marks[d].paused;
      out.plan_days.forEach((entry) => { if (entry.day === Number(d)) entry.paused = paused; });
      out.schedule.forEach((meal) => { if (meal.day === Number(d)) meal.paused = paused; });
    });
    return out;
  }
  const connected = (device) => Boolean(device && device.hub === "connected" && device.key);
  const offline = (device) => Boolean(device && (device.online === false ||
    (device.key in offlineAt && ((latest && latest.updated_at) || 0) <= offlineAt[device.key])));
  const atText = (left) => hubTime(new Date((now() + left) * 1000), { hour: "numeric", minute: "2-digit" });
  const cupsFor = (device, count) => {
    const choice = device && device.feed.choices.find((entry) => entry.portions === count);
    return choice ? choice.cups : null;
  };
  // Why the feed button can't feed right now: null when it can, else {line, cause}, the amber line
  // above the button ("" when the reason shows elsewhere, e.g. the notice at the top, or needs no words).
  // The button itself never says why: it keeps "Feed N portions", dimmed. There's no countdown: one
  // feed in flight is the only limit, and the button is ready again as soon as it settles.
  function blocked() {
    if (!latest || latest.error) return { line: "" };
    const device = feeder();
    if (!device) return { line: "" };
    if (!connected(device)) {
      return { line: latest.is_admin ? "Connect this feeder in Settings → Connectors to feed from here." :
        "Feeding isn't available here right now." };
    }
    if (noSheet || !hasTicket() || !holds()) return { line: "Open on the hub to feed", cause: "shell" };
    if (asking) return { line: "" };
    // The result line under the button already says it (and stays): no amber line above too.
    if (refusedHere[device.key]) return { line: "", cause: "not_approved" };
    if (Date.now() < pausedUntil) return { line: PAUSED, cause: "paused" };
    if (offline(device)) return { line: "The feeder is offline.", cause: "offline" };
    if (device.in_flight === true) return { line: "Waiting for the feeder", cause: "in_flight" };
    if (latest.stale) return { line: "" };
    if (!device.supported) return { line: "This feeder can't be fed from here." };
    if (device.feeding === true) return { line: "The feeder is feeding now.", cause: "busy" };
    if (!device.can_feed) return { line: "The feeder isn't ready to feed." };
    return null;
  }
  // The feed a hold was started for: the feeder and amount on screen when the finger went down. A
  // hold whose feeder or amount changes before it fills (a refresh, a switch) is cancelled, and a
  // hold that fills sends exactly this, never what the page shows by then.
  let holdFor = null;
  let goLabel = null;
  let flightShown = false;
  function cancelHold() {
    holdFor = null;
    const hold = holds();
    if (hold && typeof hold.cancel === "function") hold.cancel(go);
  }
  function renderFeed() {
    const device = feeder();
    // Feeding is an admin's: guests don't see Feed now at all.
    const hidden = !(latest && latest.is_admin);
    $("feed-section").hidden = hidden;
    // With Feed now hidden the card ends after the facts: no divider, no space under it.
    app.querySelector(".pk-facts").classList.toggle("pk-facts-last", hidden);
    const usable = Boolean(device && connected(device) && device.supported);
    // While this page's feed is open, the button and chips keep what was asked for, held.
    const open = pending("today");
    if (device && !picked && !open && !asking) chosen = device.feed.last_portions;
    // A feed already in flight when the page loads (another screen, a reload) looks exactly like
    // this page's own sent-and-waiting state: spinner on the locked button, chips locked, and
    // "Sent · Waiting for the feeder" under it. Never an amber line.
    const first = blocked();
    const flight = !open && Boolean(first && first.cause === "in_flight");
    const busy = open || flight;
    const box = $(SLOTS.today);
    if (flight && (box.hidden || flightShown)) {
      showResult("today", { tone: "pending", words: "Sent", detail: "Waiting for the feeder", cause: "in_flight" });
      flightShown = true;
    } else if (!flight && flightShown) {
      flightShown = false;
      if (!open) showResult("today", null);
    }
    if (holdFor && (!device || device.key !== holdFor.key || chosen !== holdFor.portions)) cancelHold();
    chips.forEach((chip) => {
      const count = Number(chip.dataset.portions);
      chip.setAttribute("aria-checked", String(count === chosen));
      chip.tabIndex = count === chosen ? 0 : -1;
      chip.disabled = !usable || asking || busy || Boolean(device && refusedHere[device.key]);
      chip.querySelector("small").textContent = cupsFor(device, count) || "";
    });
    $("portion-cups").textContent = device && device.feed.portion_cups ? `1 portion = ${device.feed.portion_cups}` : "";
    const why = busy ? null : blocked();
    // Said once: not on this line while the result under the button gives the same reason.
    const line = why && !(why.cause && why.cause === shownCause.today) ? why.line : "";
    $("feed-why-text").textContent = line;
    $("feed-why").hidden = !line;
    // A pause is waiting, not a fault: the pause icon, the same amber.
    $("feed-why").querySelector("i").className =
      `fa-solid ${why && why.cause === "paused" ? "fa-circle-pause" : "fa-triangle-exclamation"}`;
    // The idle label goes through the hold, which keeps it across its own states (and a change
    // cancels a hold in progress). Only when it changes.
    const label = `Feed ${portionsText(chosen)}`;
    const sub = cupsFor(device, chosen) || "";
    if (!goLabel || goLabel.label !== label || goLabel.sub !== sub) {
      const hold = holds();
      if (hold && typeof hold.label === "function") hold.label(go, label, sub);
      else {
        go.querySelector(".pk-go-label").textContent = label;
        go.querySelector(".pk-go-sub").textContent = sub;
      }
      goLabel = { label, sub };
    }
    // Outside the hub there's nothing to hold: the line says where to feed instead.
    go.hidden = Boolean(why && why.cause === "shell");
    go.disabled = Boolean(why) || busy || asking;
    go.classList.toggle("pk-busy", busy);
    if (!asking) go.setAttribute("aria-busy", String(busy));
  }
  function choose(count, focus) {
    if (asking || pending("today")) return;
    chosen = count;
    picked = true;
    renderFeed();
    if (focus) chips[count - 1].focus();
  }
  chips.forEach((chip, index) => {
    chip.addEventListener("click", () => choose(Number(chip.dataset.portions)));
    chip.addEventListener("keydown", (event) => {
      const keys = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 };
      if (!(event.key in keys)) return;
      event.preventDefault();
      choose((index + keys[event.key] + chips.length) % chips.length + 1, true);
    });
  });

  // A result line under the control that sent the request: an icon in its colour (a spinner while
  // pending), the state word in bold, then the detail. Amber and red clear after CLEAR_AFTER.
  function showResult(slot, text) {
    const box = $(SLOTS[slot]);
    clearTimeout(clearTimers[slot]);
    clear(box);
    shownCause[slot] = (text && text.cause) || null;
    if (!text) { box.hidden = true; delete box.dataset.tone; return; }
    box.dataset.tone = text.tone;
    if (text.tone === "pending") box.appendChild(node("span", "", "pk-spinner"));
    else if (ICONS[text.tone]) {
      const icon = node("i", "", `${ICONS[text.tone]} pk-ricon`);
      icon.setAttribute("aria-hidden", "true");
      box.appendChild(icon);
    }
    box.appendChild(node("strong", text.words));
    let detail = text.detail;
    if (text.tone === "conf" && text.at && !PHONE.matches && detail && detail.includes(CONFIRMED_BY)) {
      const when = hubTime(new Date(text.at * 1000), { hour: "numeric", minute: "2-digit" });
      detail = detail.replace(CONFIRMED_BY, `${CONFIRMED_BY} · ${when}`);
    }
    if (detail) box.appendChild(node("span", ` ${detail}`, "pk-detail"));
    box.hidden = false;
    if ((text.tone === "warn" || text.tone === "bad") && text.cause !== "not_approved") {
      clearTimers[slot] = setTimeout(() => { showResult(slot, null); renderFeed(); }, CLEAR_AFTER);
    }
  }
  function showAll(text) { Object.keys(SLOTS).forEach((slot) => showResult(slot, text)); }
  function rerender() { if (latest) render(); else renderFeed(); }
  // The command's status, worded for what it was (kind) and what to call it (ctx).
  function statusUrl(entry) {
    const query = new URLSearchParams({ kind: entry.kind });
    if (entry.portions) query.set("portions", String(entry.portions));
    if (entry.sent) query.set("sent", "1");
    Object.keys(entry.ctx || {}).forEach((key) => { if (entry.ctx[key]) query.set(key, entry.ctx[key]); });
    return `${app.dataset.commandUrl.replace("ID", encodeURIComponent(entry.command_id))}?${query}`;
  }
  // Follow one command until the hub says it's final; "Fed" only when the feeder's own
  // record shows it (the connector reports it against this command).
  async function follow(entry) {
    for (let tries = 0; tries < POLL_TRIES && !entry.final; tries += 1) {
      try {
        const res = await request(statusUrl(entry));
        // PetKit took it: from here a timeout is "Sent · Check the bowl", never "Not confirmed".
        if (res.state === "dispatched") entry.sent = true;
        const was = JSON.stringify(entry.text);
        const text = { ...res.text, cause: causeOf(entry, res), at: res.at };
        entry.text = text;
        entry.final = res.final;
        entry.at = res.at || entry.at;
        if (res.state === "refused" && res.reason === "offline") offlineAt[entry.key] = (latest && latest.updated_at) || 0;
        if (res.state === "refused" && res.reason === "paused") pauseFeed();
        if (res.final && res.state === "confirmed" && (entry.kind === "pause" || entry.kind === "resume") && entry.day) {
          confirmedDays[entry.key] = { ...confirmedDays[entry.key],
            [entry.day]: { paused: entry.kind === "pause", at: res.at || now() } };
        }
        if (latestIn(entry.slot) === entry && (entry.final || JSON.stringify(text) !== was)) showResult(entry.slot, text);
        if (entry.final) rerender();
        else renderRequests();
      } catch (error) {
        // Keep the last answer; the hub still has the request.
      }
      if (!entry.final) await new Promise((resolve) => { setTimeout(resolve, tries < 10 ? 1500 : 5000); });
    }
    if (!entry.final) {
      // The page stopped asking without a final answer: say so, give the controls back, and send
      // nothing again (the hub may still carry it out).
      entry.final = true;
      entry.text = entry.sent ? { tone: "sent", words: "Sent", detail: SENT_LINES[entry.kind] || SENT_LINES[""] }
        : notConfirmed(entry.kind, entry.ctx);
      if (latestIn(entry.slot) === entry) showResult(entry.slot, entry.text);
      rerender();
    }
    refresh();
  }
  // Which blocked reason a refusal gives (so the amber line doesn't repeat it).
  function causeOf(entry, res) {
    if (res.state !== "refused") return null;
    if (res.reason === "offline" || res.reason === "busy" || res.reason === "paused") return res.reason;
    if (entry.kind !== "feed") return null;
    if (res.reason === "control_not_approved") {
      refusedHere[entry.key] = true;
      return "not_approved";
    }
    return { rate_limited: "too_soon", cap_reached: "limit" }[res.reason] || null;
  }
  function retryText(kind, left) {
    const limit = left > COUNTDOWN;
    if (kind !== "feed") return { detail: limit ? `Try again at ${atText(left)}.` : `Try again in ${clock(left)}.` };
    return limit ? { detail: `Feeding limit reached. Try again at ${atText(left)}.`, cause: "limit" } :
      { detail: `Too soon after the last feed. Try again in ${clock(left)}.`, cause: "too_soon" };
  }
  // Sheet errors the page explains; "cancelled" (the person let go) says nothing.
  function sheetError(error, kind, slot, ctx) {
    const code = error && error.code;
    if (code === "cancelled") return;
    if (code === "no_shell") { noSheet = true; return; }
    if (code === "timeout") {
      showResult(slot, notConfirmed(kind, ctx));
      return;
    }
    if (code === "rate_limited" && typeof error.retry_after === "number") {
      showResult(slot, { tone: "bad", words: "Not sent", ...retryText(kind, Math.ceil(error.retry_after)) });
      return;
    }
    if (code === "paused") {
      // Nothing was sent. Feed dims for a while (the amber line says why once this clears), then
      // can be tried again.
      pauseFeed();
      showResult(slot, { tone: "bad", words: "Not sent", detail: PAUSED, cause: "paused" });
      return;
    }
    if (code === "control_not_approved") {
      showResult(slot, notApproved(feeder(), kind));
      return;
    }
    // Never the hub's own message: it can name reasons a guest shouldn't see.
    showResult(slot, { tone: "bad", words: "Not sent", detail: "Try again." });
  }
  // kind: feed, meal_save, meal_remove, pause or resume (the words its result is shown in);
  // slot: the tab it came from. extra: {portions, ctx, row, day}.
  async function ask(device, control, value, kind, slot, extra = {}) {
    if (asking || pending(slot)) return;
    asking = true;
    showResult(slot, null);
    const before = JSON.parse(JSON.stringify(device));
    rerender();
    try {
      const res = await window.bdh.confirm({ key: device.key, control, value, request_id: newId() });
      held[slot] = before;
      const entry = { command_id: res.command_id, key: device.key, kind, slot, at: now(), final: false,
        ctx: {}, ...extra };
      entry.ctx = { ...(entry.ctx || {}), feeder: device.name || "" };
      entry.text = { tone: "pending", words: SENDING[kind](entry.ctx), detail: "" };
      mine.unshift(entry);
      showResult(slot, entry.text);
      follow(entry);
    } catch (error) {
      sheetError(error, kind, slot, extra.ctx);
    } finally {
      asking = false;
      rerender();
    }
  }
  // A feed is one 3 s hold. The hold is bound to the feeder and amount on screen when it started
  // (holdFor); when it fills, the shell mints a page ticket for exactly that feed and this app's
  // backend sends it as petkit_feed. Then the page follows the hub's answer like any command.
  go.addEventListener("bdh:holdstart", () => {
    const device = feeder();
    holdFor = device ? { key: device.key, portions: chosen } : null;
  });
  go.addEventListener("bdh:holdcancel", () => { holdFor = null; });
  async function onHold() {
    const want = holdFor;
    holdFor = null;
    const device = feeder();
    if (!want || !device || device.key !== want.key || chosen !== want.portions) return "idle";
    if (blocked() || pending("today") || asking) return "idle";
    asking = true;
    showResult("today", null);
    const before = JSON.parse(JSON.stringify(device));
    const ctx = { amount: cupsFor(device, want.portions) || "", feeder: device.name || "" };
    try {
      const rid = newId();
      const minted = await window.bdh.ticket({ key: want.key, control: "petkit_feed", value: want.portions, request_id: rid });
      const res = await post(app.dataset.feedUrl, { key: want.key, portions: want.portions,
        request_id: minted.request_id || rid, bdh_ticket: minted.ticket });
      held.today = before;
      const entry = { command_id: res.command_id, key: want.key, kind: "feed", slot: "today", at: now(),
        final: Boolean(res.final), portions: want.portions, ctx };
      entry.text = res.text || { tone: "pending", words: SENDING.feed(ctx), detail: "" };
      if (res.state === "refused" && res.reason === "control_not_approved") {
        refusedHere[want.key] = true;
        entry.text = { ...entry.text, cause: "not_approved" };
      }
      if (res.state === "refused" && res.reason === "paused") pauseFeed();
      mine.unshift(entry);
      showResult("today", entry.text);
      if (entry.command_id && !entry.final) follow(entry);
      else refresh();
    } catch (error) {
      const code = error && error.code;
      if (code === "control_not_approved") showResult("today", notApproved(device));
      else if (NOT_ALLOWED.includes(code)) showResult("today", { tone: "bad", words: "Not sent", detail: NOT_ALLOWED_TEXT });
      else if (error && !code) showResult("today", notConfirmed("feed", ctx));
      else sheetError(error, "feed", "today", ctx);
    } finally {
      asking = false;
      rerender();
      // The hold marks itself idle once this returns (dropping its aria-busy): put the page's back.
      setTimeout(rerender, 0);
    }
    return "idle";
  }

  function canEdit() {
    const device = feeder();
    return Boolean(latest && latest.is_admin && !latest.stale && !latest.error && connected(device) &&
      device.online === true && device.plan_editable && hasSheet() && !noSheet);
  }
  function renderSchedule() {
    const live = feeder();
    const device = stable(live);
    ((live && live.amount_choices) || []).forEach((choice) => {
      const option = $("meal-portions").querySelector(`option[value="${choice.portions}"]`);
      if (option) option.textContent = choice.label;
    });
    const editable = canEdit();
    // Hidden, not greyed, when they can't be used here; held while a change is open.
    const busy = pending("schedule");
    const open = busy ? latestIn("schedule") : null;
    $("schedule-actions").hidden = !editable;
    $("schedule-actions").setAttribute("aria-busy", String(busy));
    const dayState = device && device.plan_days.find((entry) => entry.day === day());
    const paused = Boolean(dayState && dayState.paused);
    const pause = $("pause-day");
    pause.textContent = paused ? "Resume day" : "Pause day";
    pause.disabled = busy;
    pause.classList.toggle("pk-busy", Boolean(open && open.day === day() && (open.kind === "pause" || open.kind === "resume")));
    $("add-meal").disabled = busy;
    $("day-paused").hidden = !paused;
    $("schedule-note").textContent = !device ? "No schedule from PetKit yet." : `Times are ${device.zone_label}`;
    const list = $("meal-list");
    clear(list);
    const rows = device ? device.schedule.filter((meal) => meal.day === day()) : [];
    if (!rows.length) list.appendChild(node("p", "No meals this day.", "pk-note"));
    rows.forEach((meal) => {
      const row = node("div", "", `pk-meal-row${meal.paused ? " pk-paused" : ""}`);
      row.appendChild(node("span", timeText(meal.time), "pk-meal-clock"));
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", meal.name), node("p", withCups(meal.amount, meal.cups), "pk-muted"));
      row.appendChild(detail);
      if (meal.paused) row.appendChild(node("span", "Paused", "pk-day-chip"));
      // The row being changed keeps its old values, with a spinner, until the hub's answer.
      if (open && open.row && open.row.day === meal.day && open.row.seconds === meal.seconds) {
        row.appendChild(node("span", "", "pk-spinner"));
      }
      if (editable) {
        const actions = node("div", "", "pk-actions");
        actions.append(button("Edit", () => openMeal(meal)),
          button("Remove", () => change({ operation: "remove", day: day(), original_seconds: meal.seconds },
            "meal_remove", { ctx: { name: meal.name }, row: { day: meal.day, seconds: meal.seconds } })));
        actions.querySelectorAll("button").forEach((entry) => { entry.disabled = busy; });
        row.appendChild(actions);
      }
      list.appendChild(row);
    });
  }
  function change(edit, kind, extra) {
    if (!canEdit() || pending("schedule")) return;
    const device = feeder();
    ask(device, "petkit_schedule_edit", { change: edit, revision: device.plan_revision }, kind, "schedule", extra);
  }
  function renderRecords() {
    const device = feeder();
    const list = $("record-list");
    clear(list);
    const records = device ? device.history : [];
    if (!records.length) list.appendChild(node("p", "No feeds in the last 7 days.", "pk-note"));
    records.forEach((record) => {
      const row = node("div", "", "pk-record-row");
      row.appendChild(node("span", record.when || `${record.date} ${record.time}`, "pk-muted pk-when"));
      const detail = node("div", "", "pk-grow");
      const line = node("p", `${record.source} · `, "pk-muted");
      line.appendChild(node("span", withCups(record.amount, record.cups), "pk-record-amount"));
      detail.append(node("strong", record.name), line);
      row.append(detail, node("span", record.outcome, "pk-muted"));
      list.appendChild(row);
    });
    renderRequests();
  }
  // "Requested here": what this page asked for, and anything the hub still has open.
  function renderRequests() {
    const device = feeder();
    const requests = $("request-list");
    clear(requests);
    const seen = new Set(mine.map((entry) => entry.command_id));
    const open = ((device && device.open) || []).filter((entry) => !seen.has(entry.command_id))
      .map((entry) => ({ command_id: entry.command_id, at: entry.at, text: entry.text }));
    const rows = mine.concat(open);
    if (!rows.length) requests.appendChild(node("p", "None yet.", "pk-note"));
    rows.forEach((entry) => {
      const row = node("div", "", "pk-record-row");
      const detail = node("div", "", "pk-grow");
      const title = entry.kind === "feed" ? `Feed ${portionsText(entry.portions)}` :
        entry.kind ? "Schedule change" : "Request";
      detail.append(node("strong", title));
      if (entry.text && entry.text.detail) detail.appendChild(node("p", entry.text.detail, "pk-muted"));
      if (entry.at) detail.appendChild(node("p", hubTime(new Date(entry.at * 1000), { dateStyle: "medium", timeStyle: "short" }), "pk-muted"));
      row.append(detail, node("span", entry.text ? entry.text.words : "", "pk-tag"));
      requests.appendChild(row);
    });
  }
  function renderFood(device) {
    const food = $("food-status");
    const live = Boolean(device && !latest.stale && device.online === true);
    const level = !device ? null : device.food_low;
    const warn = level === true || (level === null && live);
    food.classList.toggle("pk-low", warn);
    const text = level === true ? "Low" : level === false ? "Plenty left" : "Unknown";
    if (warn) food.innerHTML = `${WARN_ICON}${text}`;
    else food.textContent = text;
  }
  function renderSwitcher() {
    const pick = $("feeder-pick");
    const many = latest.feeders.length > 1;
    $("feeder-switch").hidden = !many;
    if (!many) return;
    const current = feeder();
    clear(pick);
    latest.feeders.forEach((entry) => {
      const option = node("option", entry.name);
      option.value = entry.id;
      option.selected = entry === current;
      pick.appendChild(option);
    });
  }
  function renderDevice() {
    const device = feeder();
    $("device-name").textContent = device ? device.model : "Feeder";
    const name = device ? String(device.name || "").trim() : "";
    const sub = device && name.toLowerCase() !== String(device.model || "").trim().toLowerCase() ? name : "";
    $("device-sub").textContent = sub;
    $("device-sub").hidden = !sub;
    // A feed just turned away as offline says Offline at once, until a newer status comes in.
    const hinted = Boolean(device && device.key in offlineAt && (latest.updated_at || 0) <= offlineAt[device.key]);
    const online = !device ? "unknown" : hinted ? "no" : latest.stale ? "unknown" :
      device.online === true ? "yes" : device.online === false ? "no" : "unknown";
    $("online").dataset.online = online;
    $("online-text").textContent = { yes: "Online", no: "Offline", unknown: "Unknown" }[online];
    renderFood(device);
    $("desiccant").textContent = device && device.desiccant_days !== null ? `${device.desiccant_days} days left` : "Unknown";
    // Today's count and the next meal keep what the feeder last reported while a request is open.
    const view = stable(device);
    const today = view && view.today;
    $("today-fact").hidden = !today;
    $("today-meals").textContent = today ? `${today.done} of ${today.planned} meal${today.planned === 1 ? "" : "s"}` : "";
    const pausedToday = Boolean(view && view.plan_days.some((entry) => entry.day === view.weekday && entry.paused));
    $("next-paused").hidden = !pausedToday;
    const next = view && view.next_meal;
    $("next-time").textContent = next ? timeText(next.time) : "--:--";
    $("next-name").textContent = next ? next.name : "No meal scheduled";
    $("next-detail").textContent = next ?
      `${next.is_today ? "" : `${next.day_name} · `}${withCups(next.amount, next.cups)}` : "";
  }
  function render() {
    document.body.classList.toggle("theme-night", Boolean(latest.night));
    message("notice", latest.error || (latest.stale ? "Showing an out-of-date status." : ""));
    $("sync-label").textContent = latest.updated_at ?
      `Updated ${hubTime(new Date(latest.updated_at * 1000), { hour: "numeric", minute: "2-digit" })}` :
      "Not synced yet";
    renderSwitcher();
    renderDevice();
    renderFeed();
    // The Schedule tab opens on today's day in the feeder's zone, until a day is picked.
    const shownDevice = feeder();
    if (!dayPicked && shownDevice && shownDevice.weekday) $("schedule-day").value = String(shownDevice.weekday);
    renderSchedule();
    renderRecords();
  }
  async function refresh() {
    // One request at a time; a refresh asked for meanwhile runs once it's done.
    if (loading) { again = true; return; }
    loading = true;
    const mineSeq = ++requested;
    $("refresh").disabled = true;
    try {
      const body = await request(app.dataset.stateUrl);
      if (mineSeq > shown) {
        shown = mineSeq;
        clockOffset = typeof body.now === "number" ? body.now - Date.now() / 1000 : 0;
        latest = body;
        render();
      }
    } catch (error) {
      if (mineSeq > shown) {
        shown = mineSeq;
        latest = null;
        $("schedule-actions").hidden = true;
        clear($("meal-list"));
        $("meal-list").appendChild(node("p", "Schedule unavailable.", "pk-note"));
        $("online").dataset.online = "unknown";
        $("online-text").textContent = "Unknown";
        message("notice", `Status unavailable: ${error.message}`);
      }
    } finally {
      loading = false;
      $("refresh").disabled = false;
      renderFeed();
      if (again) { again = false; refresh(); }
    }
  }
  function openMeal(meal = null) {
    originalSeconds = meal ? meal.seconds : null;
    const device = feeder();
    $("meal-title").textContent = meal ? "Edit meal" : "Add a meal";
    $("meal-day-label").textContent = `${$("schedule-day").selectedOptions[0].textContent} · ${device.zone_label}`;
    $("meal-name").value = meal ? meal.name : "Meal";
    $("meal-clock").value = meal ? meal.time : "08:00";
    $("meal-portions").value = String(meal ? meal.portions : 1);
    $("meal-dialog").showModal();
  }
  document.querySelectorAll("[data-close]").forEach((entry) =>
    entry.addEventListener("click", () => entry.closest("dialog").close()));
  const tabs = Array.from(document.querySelectorAll("[data-tab]"));
  function selectTab(tab) {
    tabs.forEach((entry) => {
      const isSelected = entry === tab;
      entry.setAttribute("aria-selected", String(isSelected));
      entry.tabIndex = isSelected ? 0 : -1;
      $(entry.dataset.tab).hidden = !isSelected;
    });
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
        (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      selectTab(tabs[next]); tabs[next].focus();
    });
  });
  $("meal-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const edit = { operation: originalSeconds === null ? "add" : "edit", day: day(),
      time: $("meal-clock").value, name: $("meal-name").value, portions: Number($("meal-portions").value) };
    if (originalSeconds !== null) edit.original_seconds = originalSeconds;
    $("meal-dialog").close();
    const name = edit.name.trim() || "Meal";
    const extra = { ctx: { name, when: `${DAY_NAMES[edit.day - 1].slice(0, 3)} ${timeText(edit.time)}` } };
    if (originalSeconds !== null) extra.row = { day: edit.day, seconds: originalSeconds };
    change(edit, "meal_save", extra);
  });
  $("add-meal").addEventListener("click", () => openMeal());
  $("pause-day").addEventListener("click", () => {
    const current = stable(feeder()).plan_days.find((entry) => entry.day === day());
    const paused = Boolean(current && current.paused);
    change({ operation: "pause", day: day(), paused: !paused }, paused ? "resume" : "pause",
      { day: day(), ctx: { day: DAY_NAMES[day() - 1] } });
  });
  $("feeder-pick").addEventListener("change", (event) => {
    selected = event.target.value;
    picked = false;
    showAll(null);
    render();
  });
  $("schedule-day").addEventListener("change", () => { dayPicked = true; renderSchedule(); });
  $("refresh").addEventListener("click", refresh);
  // The SDK's scripts load after this one (end of <body>).
  document.addEventListener("DOMContentLoaded", () => {
    const hold = holds();
    if (hold) hold(go, onHold);
    goLabel = null;
    renderFeed();
  });
  refresh();
  setInterval(renderFeed, 1000);
  setInterval(() => { if (!document.hidden) refresh(); }, 15000);
})();
