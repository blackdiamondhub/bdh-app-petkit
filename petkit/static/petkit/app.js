(() => {
  "use strict";
  // Baseline: the Connect display's WebView (Chromium 134). Newer DOM/fetch APIs
  // are feature-tested so an older WebView degrades instead of throwing.
  const $ = (id) => document.getElementById(id);
  const csrf = () => document.querySelector("[name=csrfmiddlewaretoken]").value;
  // The amber notice leads with the warning icon, like every amber note; the result line doesn't.
  const message = (id, text) => {
    const box = $(id);
    clear(box);
    if (text && id === "notice") {
      const icon = document.createElement("i");
      icon.className = "fa-solid fa-triangle-exclamation pk-note-icon";
      icon.setAttribute("aria-hidden", "true");
      const words = document.createElement("span");
      words.textContent = text;
      box.append(icon, words);
    } else box.textContent = text;
    box.hidden = !text;
  };
  const portionsText = (count) => `${count} portion${count === 1 ? "" : "s"}`;
  const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const RESULTS = ["ok", "maybe", "err"];
  const hasHold = () => Boolean(window.bdh && window.bdh.hold);
  const WARN_ICON = '<svg class="pk-warn" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3z" fill="currentColor"/><path d="M12 10v5M12 18v.01" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>';
  function clear(element) { while (element.firstChild) element.removeChild(element.firstChild); }
  // 0.2.1 renders no write controls at all (no Feed now block, no Pause day / Add meal, no editors):
  // feeding moved to the hub. Everything below that wires them up only runs when they exist.
  const on = (id, type, handler) => { const el = $(id); if (el) el.addEventListener(type, handler); };
  function cancelHold(element) { if (hasHold() && window.bdh.hold.cancel) window.bdh.hold.cancel(element); }

  // A fresh id for each completed hold; the server sends at most once per id.
  function newIntent() {
    const bytes = new Uint8Array(16);
    if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(bytes);
    else for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.prototype.map.call(bytes, (b) => (b + 0x100).toString(16).slice(1)).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  async function request(url, data) {
    const response = await fetch(url, {
      method: data === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store",
      headers: data === undefined ? {} : { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (!(response.headers.get("content-type") || "").includes("application/json")) {
      throw new Error("The hub did not return a result. Check PETKIT before retrying any action.");
    }
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Request failed. Check PETKIT before retrying.");
    return result;
  }

  const maybe = () => ({ state: "maybe", sub: "Check the bowl", toast: "PETKIT didn't confirm. Check the bowl." });
  // One hold = one POST. "Not sent" only when this app said so ({app: "petkit", sent: false});
  // "Sent" only for an accepted reply. Anything else (a proxy error page, a timeout, a
  // dropped connection, an unknown reply) may have dispensed: "maybe".
  async function send(url, payload, onFeed) {
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => ctl.abort(), 20000) : 0;
    try {
      const response = await fetch(url, {
        method: "POST", credentials: "same-origin", cache: "no-store", signal: ctl ? ctl.signal : undefined,
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify(payload),
      });
      let body = null;
      try { body = await response.json(); } catch (error) { body = null; }
      const ours = Boolean(body && typeof body === "object" && body.app === "petkit");
      if (!ours) return maybe();
      if (body.feed && onFeed) onFeed(body.feed);
      if (body.sent === false) {
        const why = body.reason || "Feeder not ready";
        return { state: "err", label: "Not sent", sub: why, reset: 6000, toast: `Not sent: ${why}` };
      }
      if (response.ok && body.sent === true && body.state === "accepted") return { state: "ok", label: "Sent" };
      return maybe();
    } catch (error) {
      return maybe();
    } finally {
      clearTimeout(timer);
    }
  }

  // Keep a hold button's idle text in step without cancelling a hold for nothing:
  // bdh.hold.label cancels a hold in progress, so only call it on a real change.
  function setLabel(button, label, sub) {
    const key = `${label}\u0000${sub}`;
    if (button.dataset.pkLabel === key) return;
    button.dataset.pkLabel = key;
    if (hasHold()) { window.bdh.hold.label(button, label, sub); return; }
    button.querySelector(".lbl").textContent = label;
    let node = button.querySelector(".sub");
    if (sub === null) { if (node) node.remove(); return; }
    if (!node) { node = document.createElement("span"); node.className = "sub"; button.appendChild(node); }
    node.textContent = sub;
  }

  // Voice assistant page: the amount is fixed; one hold sends this single-use request.
  const voice = $("voice-hold");
  if (voice) {
    const label = voice.querySelector(".lbl").textContent;
    const subNode = voice.querySelector(".sub");
    const sub = subNode ? subNode.textContent : null;
    let cooldownEnd = Number(voice.dataset.cooldown || 0) > 0 ?
      performance.now() + Number(voice.dataset.cooldown) * 1000 : 0;
    let finished = false;
    let notReady = null;
    let statusAsOf = 0;
    const render = () => {
      const state = voice.dataset.hold;
      if (state === "pending" || RESULTS.includes(state)) return;
      const left = cooldownEnd ? Math.ceil((cooldownEnd - performance.now()) / 1000) : 0;
      const why = !hasHold() ? "Not ready" : finished ? "Sent" : left > 0 ? `Next feed ${clock(left)}` : notReady;
      // Feeding became unavailable under a finger: stop the hold, then show why.
      if (state === "holding") { if (!why) return; cancelHold(voice); }
      setLabel(voice, why || label, why ? null : sub);
      voice.disabled = Boolean(why);
    };
    // The feeder, a cooldown started on another screen, or permissions can change while this shows.
    const poll = async () => {
      if (finished || !voice.dataset.statusUrl || document.hidden) return;
      try {
        const body = await request(voice.dataset.statusUrl);
        if (body.app !== "petkit" || !body.feed || body.feed.as_of < statusAsOf) return;
        statusAsOf = body.feed.as_of;
        cooldownEnd = body.feed.cooldown_seconds > 0 ? performance.now() + body.feed.cooldown_seconds * 1000 : 0;
        notReady = body.ready ? null : (body.reason || "Not ready");
      } catch (error) {
        // Keep the last answer; the server re-checks everything when the hold completes.
      }
      render();
    };
    // Each hold asks again at once, so it can stop well before its three seconds are up.
    voice.addEventListener("bdh:holdstart", (event) => { if (finished) event.preventDefault(); else poll(); });
    document.addEventListener("DOMContentLoaded", () => {
      if (hasHold()) {
        window.bdh.hold(voice, async () => {
          const result = await send(voice.dataset.url, {});
          // Only a refusal before sending leaves the request usable.
          if (result.state !== "err") { finished = true; result.reset = 0; }
          if (result.state === "ok") result.toast = label.replace(/^Feed/, "Fed");
          $("voice-cancel").textContent = "Back";
          return result;
        });
      }
      render();
      poll();
    });
    setInterval(render, 250);
    setInterval(poll, 5000);
    return;
  }

  const app = $("petkit-app");
  if (!app) return;
  let latest = null;
  let feedNow = null;
  let draft = null;
  let originalSeconds = null;
  let loading = false;
  let again = false;
  let preparing = false;
  let chosen = 1;
  let picked = false;
  let cooldownEnd = 0;
  let requested = 0;
  let shown = 0;
  const hold = $("feed-hold");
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
  // 12-hour like the hub clock (the server sends clock_24h; it is false at every site today).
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
  const cupsFor = (count) => {
    const choice = feedNow && feedNow.choices.find((entry) => entry.portions === count);
    return choice ? choice.cups : null;
  };

  // Feed state comes from /state/ and from every /feed/ reply; the newest wins, so a
  // slow reply can't undo a cooldown that a later one reported.
  function applyFeed(feed) {
    if (!feed || (feedNow && feed.as_of < feedNow.as_of)) return;
    if (feedNow && feed.device_id !== feedNow.device_id) picked = false;
    feedNow = feed;
    cooldownEnd = feed.cooldown_seconds > 0 ? performance.now() + feed.cooldown_seconds * 1000 : 0;
    if (!picked) chosen = feed.last_portions;
  }
  function cooldownLeft() {
    return cooldownEnd ? Math.max(0, Math.ceil((cooldownEnd - performance.now()) / 1000)) : 0;
  }
  // Why the button can't feed right now, as its label; null when it can.
  function blocked() {
    if (!hasHold()) return "Not ready";
    if (!latest) return loading ? "Loading" : "Not ready";
    if (!latest.can_control) return "Admins only";
    const left = cooldownLeft();
    if (left > 0) return `Next feed ${clock(left)}`;
    const device = latest.device;
    if (device && device.online === false) return "Feeder offline";
    if (!device || latest.stale || latest.error || !feedNow || !feedNow.scope) return "Not ready";
    if (!device.supported) return "Not supported";
    if (device.feeding === true) return "Feeding now";
    if (!device.can_feed) return "Not ready";
    return null;
  }
  function renderFeed() {
    if (!hold) return;
    let state = hold.dataset.hold || "idle";
    const device = latest && latest.device;
    const usable = Boolean(latest && !latest.writes_moved && latest.can_control && device && device.supported);
    const why = blocked();
    // Feeding became unavailable under a finger: stop the hold before it can complete.
    if (state === "holding" && why) { cancelHold(hold); state = hold.dataset.hold || "idle"; }
    chips.forEach((chip) => {
      const count = Number(chip.dataset.portions);
      chip.setAttribute("aria-checked", String(count === chosen));
      chip.tabIndex = count === chosen ? 0 : -1;
      chip.disabled = !usable || state === "pending";
      chip.querySelector("small").textContent = cupsFor(count) || "";
    });
    $("portion-cups").textContent = feedNow && feedNow.portion_cups ? `1 portion = ${feedNow.portion_cups}` : "";
    // Never change the text under a finger or while sending.
    if (state === "holding" || state === "pending") return;
    setLabel(hold, why || `Feed ${portionsText(chosen)}`, why ? null : cupsFor(chosen));
    // A result keeps its colour until it resets; disable only an idle button.
    if (!RESULTS.includes(state)) hold.disabled = Boolean(why);
  }
  function choose(count, focus) {
    if (["holding", "pending"].includes(hold.dataset.hold)) return;
    chosen = count;
    picked = true;
    if (RESULTS.includes(hold.dataset.hold) && hasHold()) window.bdh.hold.state(hold, "idle");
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
  // A press while a result shows but feeding isn't possible yet: show why instead.
  if (hold) {
    hold.addEventListener("bdh:holdstart", (event) => {
      if (!blocked()) return;
      event.preventDefault();
      if (RESULTS.includes(hold.dataset.hold)) { window.bdh.hold.state(hold, "idle"); renderFeed(); }
    });
    hold.addEventListener("bdh:holdcancel", renderFeed);
  }

  function canEdit() {
    return Boolean(latest && !latest.writes_moved && latest.is_admin && !latest.stale && !latest.error &&
      latest.device && latest.device.online === true && latest.device.plan_editable);
  }
  function renderSchedule() {
    const device = latest && latest.device;
    // Each editor amount in the same words as the feed chips ("2 portions · 0.2 cup").
    ((device && device.amount_choices) || []).forEach((choice) => {
      const option = $("meal-portions") && $("meal-portions").querySelector(`option[value="${choice.portions}"]`);
      if (option) option.textContent = choice.label;
    });
    const editable = canEdit() && Boolean($("add-meal"));
    if ($("add-meal")) $("add-meal").disabled = !editable;
    const dayState = device && device.plan_days.find((entry) => entry.day === day());
    if ($("pause-day")) {
      $("pause-day").disabled = !editable;
      $("pause-day").textContent = dayState && dayState.paused ? "Resume day" : "Pause day";
    }
    $("schedule-note").textContent = !device ? "No schedule from PETKIT yet." :
      `Times are ${device.zone_label}${dayState && dayState.paused ? " · Paused" : ""}`;
    const list = $("meal-list");
    clear(list);
    const rows = device ? device.schedule.filter((meal) => meal.day === day()) : [];
    if (!rows.length) list.appendChild(node("p", "No meals this day.", "pk-note"));
    rows.forEach((meal) => {
      const row = node("div", "", "pk-meal-row");
      row.appendChild(node("span", timeText(meal.time), "pk-meal-clock"));
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", meal.name),
        node("p", `${withCups(meal.amount, meal.cups)}${meal.paused ? " · Paused" : ""}`, "pk-muted"));
      row.appendChild(detail);
      if (editable) {
        const actions = node("div", "", "pk-actions");
        actions.append(button("Edit", () => openMeal(meal)),
          button("Remove", () => preparePlan({ operation: "remove", day: day(), original_seconds: meal.seconds })));
        row.appendChild(actions);
      }
      list.appendChild(row);
    });
  }
  function renderRecords() {
    const list = $("record-list");
    clear(list);
    const records = latest.device ? latest.device.history : [];
    if (!records.length) list.appendChild(node("p", "No records today.", "pk-note"));
    records.forEach((record) => {
      const row = node("div", "", "pk-record-row");
      // "Today 8:20 AM": worked out by the hub, in its zone and time format.
      const when = record.when || `${record.date} ${record.time}`;
      row.appendChild(node("span", when, "pk-muted pk-when"));
      const detail = node("div", "", "pk-grow");
      // The amount ("1 portion · 0.1 cup") never splits, so no line starts with "·".
      const line = node("p", `${record.source} · `, "pk-muted");
      line.appendChild(node("span", withCups(record.amount, record.cups), "pk-record-amount"));
      detail.append(node("strong", record.name), line);
      row.append(detail, node("span", record.outcome, "pk-muted"));
      list.appendChild(row);
    });
    const requests = $("request-list");
    clear(requests);
    if (!latest.actions.length) requests.appendChild(node("p", "None yet.", "pk-note"));
    latest.actions.forEach((action) => {
      const row = node("div", "", "pk-record-row");
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", action.summary), node("p", action.message, "pk-muted"),
        node("p", hubTime(new Date(action.time), { dateStyle: "medium", timeStyle: "short" }), "pk-muted"));
      row.append(detail, node("span", action.state, "pk-tag"));
      requests.appendChild(row);
    });
  }
  function renderFood(device) {
    const food = $("food-status");
    // Amber when the feeder is reporting and says low, or is online but not reporting a level.
    const live = Boolean(device && !latest.stale && device.online === true);
    const level = !device ? null : device.food_low;
    const warn = level === true || (level === null && live);
    food.classList.toggle("pk-low", warn);
    const text = level === true ? "Low" : level === false ? "Plenty left" : "Unknown";
    if (warn) food.innerHTML = `${WARN_ICON}${text}`;
    else food.textContent = text;
  }
  function renderDevice() {
    const device = latest.device;
    $("device-name").textContent = device ? device.model : "Feeder";
    const name = device ? String(device.name || "").trim() : "";
    const sub = device && name.toLowerCase() !== String(device.model || "").trim().toLowerCase() ? name : "";
    $("device-sub").textContent = sub;
    $("device-sub").hidden = !sub;
    const online = !device || latest.stale ? "unknown" : device.online === true ? "yes" :
      device.online === false ? "no" : "unknown";
    $("online").dataset.online = online;
    $("online-text").textContent = { yes: "Online", no: "Offline", unknown: "Unknown" }[online];
    renderFood(device);
    $("desiccant").textContent = device && device.desiccant_days !== null ? `${device.desiccant_days} days left` : "Unknown";
    const today = device && device.today;
    $("today-fact").hidden = !today;
    $("today-meals").textContent = today ? `${today.done} of ${today.planned} meal${today.planned === 1 ? "" : "s"}` : "";
    const next = device && device.next_meal;
    $("next-time").textContent = next ? timeText(next.time) : "--:--";
    $("next-name").textContent = next ? next.name : "No meal scheduled";
    // "Today" is the feeder's day, worked out by the hub, not the browser's.
    $("next-detail").textContent = next ?
      `${next.is_today ? "" : `${next.day_name} · `}${withCups(next.amount, next.cups)}` : "";
  }
  function render() {
    document.body.classList.toggle("theme-night", Boolean(latest.night));
    message("notice", latest.writes_moved || latest.error || (latest.stale ? "Showing an out-of-date status." : ""));
    $("sync-label").textContent = latest.updated_at ?
      `Updated ${hubTime(new Date(latest.updated_at * 1000), { hour: "numeric", minute: "2-digit" })}` :
      "Not synced yet";
    applyFeed(latest.feed);
    renderDevice();
    renderFeed();
    renderSchedule();
    renderRecords();
  }
  async function refresh() {
    // One request at a time; a refresh asked for meanwhile runs once it's done.
    if (loading) { again = true; return; }
    loading = true;
    const mine = ++requested;
    $("refresh").disabled = true;
    try {
      const body = await request(app.dataset.stateUrl);
      if (mine > shown) { shown = mine; latest = body; render(); }
    } catch (error) {
      if (mine > shown) {
        shown = mine;
        latest = null;
        if ($("add-meal")) $("add-meal").disabled = true;
        if ($("pause-day")) $("pause-day").disabled = true;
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
  async function prepare(url, payload, dialogId) {
    if (preparing) return;
    preparing = true;
    if (dialogId) $(dialogId).close();
    try {
      draft = await request(url, payload);
      $("review-summary").textContent = draft.summary;
      $("send-confirm").disabled = false;
      $("send-confirm").textContent = "Save";
      $("review-dialog").showModal();
      message("result", "");
    } catch (error) { message("result", error.message); }
    finally { preparing = false; }
  }
  function preparePlan(change, dialogId) {
    if (!canEdit()) return;
    return prepare(app.dataset.planUrl, { change, revision: latest.device.plan_revision }, dialogId);
  }
  function openMeal(meal = null) {
    originalSeconds = meal ? meal.seconds : null;
    $("meal-title").textContent = meal ? "Edit meal" : "Add a meal";
    $("meal-day-label").textContent = `${$("schedule-day").selectedOptions[0].textContent} · ${latest.device.zone_label}`;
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
      const selected = entry === tab;
      entry.setAttribute("aria-selected", String(selected));
      entry.tabIndex = selected ? 0 : -1;
      $(entry.dataset.tab).hidden = !selected;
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
  on("meal-form", "submit", (event) => {
    event.preventDefault();
    const change = { operation: originalSeconds === null ? "add" : "edit", day: day(),
      time: $("meal-clock").value, name: $("meal-name").value, portions: Number($("meal-portions").value) };
    if (originalSeconds !== null) change.original_seconds = originalSeconds;
    preparePlan(change, "meal-dialog");
  });
  on("send-confirm", "click", async () => {
    if (!draft) return;
    const pending = draft;
    draft = null;
    $("send-confirm").disabled = true;
    $("send-confirm").textContent = "Saving";
    try { message("result", (await request(pending.confirm_url, {})).message); }
    catch (error) { message("result", `${error.message} No automatic retry will be made.`); }
    $("review-dialog").close();
    refresh();
  });
  on("add-meal", "click", () => openMeal());
  on("pause-day", "click", () => {
    const current = latest.device.plan_days.find((entry) => entry.day === day());
    preparePlan({ operation: "pause", day: day(), paused: !current.paused });
  });
  $("schedule-day").addEventListener("change", renderSchedule);
  $("refresh").addEventListener("click", refresh);
  // The SDK's scripts load after this one (end of <body>).
  document.addEventListener("DOMContentLoaded", () => {
    if (hasHold() && hold) {
      window.bdh.hold(hold, async () => {
        // What the screen showed when the hold completed: amount, account and feeder.
        const count = chosen;
        const scope = feedNow && feedNow.scope;
        if (!scope) return { state: "err", label: "Not sent", sub: "Not ready", reset: 6000 };
        const result = await send(app.dataset.feedUrl, { intent: newIntent(), portions: count, scope }, applyFeed);
        if (result.state === "ok") result.toast = `Fed ${portionsText(count)}`;
        refresh();
        return result;
      });
    }
    renderFeed();
  });
  refresh();
  setInterval(renderFeed, 250);
  setInterval(() => { if (!document.hidden) refresh(); }, 15000);
})();
