(() => {
  "use strict";
  // Baseline: the Connect display's WebView (Chromium 134). Newer DOM/fetch APIs
  // are feature-tested so an older WebView degrades instead of throwing.
  //
  // This page never sends anything to the feeder. Feeding and schedule changes go to
  // the hub's own hold-to-confirm sheet (bdh.confirm); the hub checks who may do it,
  // sends it through the connector once, and this page follows the hub's answer.
  const $ = (id) => document.getElementById(id);
  const message = (id, text) => { $(id).textContent = text; $(id).hidden = !text; };
  const portionsText = (count) => `${count} portion${count === 1 ? "" : "s"}`;
  const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const WARN_ICON = '<svg class="pk-warn" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3z" fill="currentColor"/><path d="M12 10v5M12 18v.01" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>';
  // Within ten minutes the button counts down; past that it says when.
  const COUNTDOWN = 600;
  function clear(element) { while (element.firstChild) element.removeChild(element.firstChild); }
  // The hub's sheet is there only inside the hub (not on the app's own port).
  const hasSheet = () => Boolean(window.bdh && window.bdh.embedded && typeof window.bdh.confirm === "function");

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

  const app = $("petkit-app");
  if (!app) return;
  let latest = null;
  let selected = null;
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
  // Requests made from this page, newest first: {command_id, portions, at, text, final}.
  const mine = [];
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
  const connected = (device) => Boolean(device && device.hub === "connected" && device.key);
  const cupsFor = (device, count) => {
    const choice = device && device.feed.choices.find((entry) => entry.portions === count);
    return choice ? choice.cups : null;
  };
  // Seconds until the next feed is allowed: the hub's limits, and this feeder's own cooldown.
  function waitFor(device) {
    let at = device.next_feed_at || 0;
    const local = device.feed.cooldown_seconds > 0 ? latest.now + device.feed.cooldown_seconds : 0;
    at = Math.max(at, local);
    return at ? Math.max(0, Math.ceil(at - now())) : 0;
  }
  // Why the feed button can't feed right now, as its label; null when it can.
  function blocked() {
    if (!latest) return loading ? "Loading" : "Not ready";
    const device = feeder();
    if (!device) return "Not ready";
    if (!connected(device)) return "Waiting to connect";
    if (noSheet || !hasSheet()) return "Open on the hub to feed";
    if (asking) return "Waiting for the hub";
    if (device.online === false) return "Feeder offline";
    const left = waitFor(device);
    if (left > COUNTDOWN) return `Limit reached · try at ${hubTime(new Date((now() + left) * 1000), { hour: "numeric", minute: "2-digit" })}`;
    if (left > 0) return `Next feed ${clock(left)}`;
    if (latest.stale || latest.error) return "Not ready";
    if (!device.supported) return "Not supported";
    if (device.feeding === true) return "Feeding now";
    if (!device.can_feed) return "Not ready";
    return null;
  }
  function renderFeed() {
    const device = feeder();
    const usable = Boolean(device && connected(device) && device.supported);
    if (device && !picked) chosen = device.feed.last_portions;
    chips.forEach((chip) => {
      const count = Number(chip.dataset.portions);
      chip.setAttribute("aria-checked", String(count === chosen));
      chip.tabIndex = count === chosen ? 0 : -1;
      chip.disabled = !usable || asking;
      chip.querySelector("small").textContent = cupsFor(device, count) || "";
    });
    $("portion-cups").textContent = device && device.feed.portion_cups ? `1 portion = ${device.feed.portion_cups}` : "";
    const why = blocked();
    go.querySelector(".pk-go-label").textContent = why || `Feed ${portionsText(chosen)}`;
    const sub = go.querySelector(".pk-go-sub");
    sub.textContent = why ? "" : (cupsFor(device, chosen) || "");
    sub.hidden = !sub.textContent;
    go.disabled = Boolean(why);
  }
  function choose(count, focus) {
    if (asking) return;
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

  // The result line under the button, in the hub's words (icon, words, tone, detail).
  function showResult(text) {
    const box = $("result");
    clear(box);
    if (!text) { box.hidden = true; return; }
    box.dataset.tone = text.tone;
    box.appendChild(node("strong", text.words));
    if (text.detail) box.appendChild(node("span", ` ${text.detail}`, "pk-muted"));
    box.hidden = false;
  }
  // Follow one command until the hub says it's final; "Fed" only when the feeder's own
  // record shows it (the connector reports it against this command).
  async function follow(entry) {
    for (let tries = 0; tries < 120 && !entry.final; tries += 1) {
      try {
        const res = await request(`${app.dataset.commandUrl.replace("ID", encodeURIComponent(entry.command_id))}?portions=${entry.portions || ""}`);
        entry.text = res.text;
        entry.final = res.final;
        entry.at = res.at || entry.at;
        if (mine[0] === entry) showResult(res.text);
        renderRequests();
      } catch (error) {
        // Keep the last answer; the hub still has the request.
      }
      if (!entry.final) await new Promise((resolve) => { setTimeout(resolve, tries < 10 ? 1500 : 5000); });
    }
    refresh();
  }
  // Sheet errors the page explains; "cancelled" (the person let go) says nothing.
  function sheetError(error, what) {
    const code = error && error.code;
    if (code === "cancelled") return;
    if (code === "no_shell") { noSheet = true; return; }
    if (code === "timeout") { message("notice", `The hub didn't answer. Check History before trying again.`); return; }
    if (code === "rate_limited" && typeof error.retry_after === "number") {
      showResult({ tone: "neutral", words: "Not allowed: too soon", detail: `Try again in ${clock(Math.ceil(error.retry_after))}.` });
      return;
    }
    showResult({ tone: "neutral", words: `Not ${what}`, detail: (error && error.message) || "The hub refused it." });
  }
  async function ask(device, control, value, what, portions) {
    if (asking) return;
    asking = true;
    showResult(null);
    renderFeed();
    try {
      const res = await window.bdh.confirm({ key: device.key, control, value, request_id: newId() });
      const entry = { command_id: res.command_id, portions, at: now(), final: false,
        text: { tone: "pending", words: "Sending", detail: "" }, what };
      mine.unshift(entry);
      showResult(entry.text);
      follow(entry);
    } catch (error) {
      sheetError(error, what);
    } finally {
      asking = false;
      renderFeed();
    }
  }
  go.addEventListener("click", () => {
    const device = feeder();
    if (blocked() || !device) return;
    ask(device, "feed", chosen, "sent", chosen);
  });

  function canEdit() {
    const device = feeder();
    return Boolean(latest && latest.is_admin && !latest.stale && !latest.error && connected(device) &&
      device.online === true && device.plan_editable && hasSheet() && !noSheet);
  }
  function renderSchedule() {
    const device = feeder();
    ((device && device.amount_choices) || []).forEach((choice) => {
      const option = $("meal-portions").querySelector(`option[value="${choice.portions}"]`);
      if (option) option.textContent = choice.label;
    });
    const editable = canEdit();
    // Hidden, not greyed, when they can't be used here.
    $("schedule-actions").hidden = !editable;
    const dayState = device && device.plan_days.find((entry) => entry.day === day());
    $("pause-day").textContent = dayState && dayState.paused ? "Resume day" : "Pause day";
    $("schedule-note").textContent = !device ? "No schedule from PetKit yet." :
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
          button("Remove", () => change({ operation: "remove", day: day(), original_seconds: meal.seconds })));
        row.appendChild(actions);
      }
      list.appendChild(row);
    });
  }
  function change(edit) {
    if (!canEdit()) return;
    const device = feeder();
    ask(device, "petkit_schedule_edit", { change: edit, revision: device.plan_revision }, "saved", null);
  }
  function renderRecords() {
    const device = feeder();
    const list = $("record-list");
    clear(list);
    const records = device ? device.history : [];
    if (!records.length) list.appendChild(node("p", "No records today.", "pk-note"));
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
      const title = entry.portions ? `Feed ${portionsText(entry.portions)}` : entry.what === "saved" ? "Schedule change" : "Request";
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
  // A feeder the hub hasn't connected yet: readings show, feeding waits for an admin.
  function renderConnect(device) {
    const waiting = Boolean(device && !connected(device));
    $("connect-note").hidden = !waiting;
    if (!waiting) return;
    $("connect-text").textContent = latest.is_admin ?
      "Connect this feeder in Settings → Connectors to feed from here." :
      "Feeding isn't available here right now.";
  }
  function renderDevice() {
    const device = feeder();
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
    $("next-detail").textContent = next ?
      `${next.is_today ? "" : `${next.day_name} · `}${withCups(next.amount, next.cups)}` : "";
    renderConnect(device);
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
    change(edit);
  });
  $("add-meal").addEventListener("click", () => openMeal());
  $("pause-day").addEventListener("click", () => {
    const current = feeder().plan_days.find((entry) => entry.day === day());
    change({ operation: "pause", day: day(), paused: !current.paused });
  });
  $("feeder-pick").addEventListener("change", (event) => {
    selected = event.target.value;
    picked = false;
    showResult(null);
    render();
  });
  $("schedule-day").addEventListener("change", renderSchedule);
  $("refresh").addEventListener("click", refresh);
  // The SDK's scripts load after this one (end of <body>).
  document.addEventListener("DOMContentLoaded", renderFeed);
  refresh();
  setInterval(renderFeed, 1000);
  setInterval(() => { if (!document.hidden) refresh(); }, 15000);
})();
