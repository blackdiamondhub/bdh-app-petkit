(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const csrf = () => document.querySelector("[name=csrfmiddlewaretoken]").value;
  const message = (id, text) => { $(id).textContent = text; $(id).hidden = !text; };
  const portionsText = (count) => `${count} portion${count === 1 ? "" : "s"}`;
  const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const RESULTS = ["ok", "maybe", "err"];
  const hasHold = () => Boolean(window.bdh && window.bdh.hold);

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

  // One hold = one POST. 4xx/503 with a JSON error means the view stopped before
  // anything reached PETKIT; anything else unexpected may have dispensed: "maybe".
  async function send(url, payload, onFeed) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 20000);
    try {
      const response = await fetch(url, {
        method: "POST", credentials: "same-origin", cache: "no-store", signal: ctl.signal,
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify(payload),
      });
      let body = null;
      try { body = await response.json(); } catch (error) { body = null; }
      if (body && body.feed && onFeed) onFeed(body.feed);
      const refused = (response.status >= 400 && response.status < 500) || response.status === 503;
      if (refused && body && body.error) {
        return { state: "err", label: "Not sent", sub: body.reason || "Feeder not ready", reset: 6000 };
      }
      if (!response.ok || !body) return { state: "maybe", sub: "Check the bowl" };
      if (body.state === "accepted") return { state: "ok", label: "Sent" };
      if (body.state === "rejected") return { state: "err", label: "Not sent", sub: "Feeder not ready", reset: 6000 };
      return { state: "maybe", sub: "Check the bowl" };
    } catch (error) {
      return { state: "maybe", sub: "Check the bowl" };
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
    if (!node) { node = document.createElement("span"); node.className = "sub"; button.append(node); }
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
    const render = () => {
      if (["holding", "pending"].includes(voice.dataset.hold) || RESULTS.includes(voice.dataset.hold)) return;
      const left = cooldownEnd ? Math.ceil((cooldownEnd - performance.now()) / 1000) : 0;
      const why = !hasHold() ? "Not ready" : finished ? "Sent" : left > 0 ? `Next feed ${clock(left)}` : null;
      setLabel(voice, why || label, why ? null : sub);
      voice.disabled = Boolean(why);
    };
    voice.addEventListener("bdh:holdstart", (event) => { if (finished) event.preventDefault(); });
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
    });
    setInterval(render, 250);
    return;
  }

  const app = $("petkit-app");
  if (!app) return;
  let latest = null;
  let draft = null;
  let originalSeconds = null;
  let loading = false;
  let preparing = false;
  let chosen = 1;
  let picked = false;
  let cooldownEnd = 0;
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
  const timeText = (hhmm) => {
    const [hours, minutes] = hhmm.split(":").map(Number);
    return new Date(2000, 0, 1, hours, minutes).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  };
  const cupsFor = (count) => {
    const choice = latest && latest.feed && latest.feed.choices.find((entry) => entry.portions === count);
    return choice ? choice.cups : null;
  };

  function applyFeed(feed) {
    cooldownEnd = feed.cooldown_seconds > 0 ? performance.now() + feed.cooldown_seconds * 1000 : 0;
    if (!picked) chosen = feed.last_portions;
    if (latest) latest.feed = feed;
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
    if (!device || latest.stale || latest.error) return "Not ready";
    if (!device.supported) return "Not supported";
    if (device.feeding === true) return "Feeding now";
    if (!device.can_feed) return "Not ready";
    return null;
  }
  function renderFeed() {
    const state = hold.dataset.hold || "idle";
    const device = latest && latest.device;
    const usable = Boolean(latest && latest.can_control && device && device.supported);
    chips.forEach((chip) => {
      const count = Number(chip.dataset.portions);
      chip.setAttribute("aria-checked", String(count === chosen));
      chip.tabIndex = count === chosen ? 0 : -1;
      chip.disabled = !usable || state === "pending";
      chip.querySelector("small").textContent = cupsFor(count) || "";
    });
    $("portion-cups").textContent = latest && latest.feed && latest.feed.portion_cups ?
      `1 portion = ${latest.feed.portion_cups}` : "";
    // Never change the text under a finger or while sending.
    if (state === "holding" || state === "pending") return;
    const why = blocked();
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
  hold.addEventListener("bdh:holdstart", (event) => {
    if (!blocked()) return;
    event.preventDefault();
    if (RESULTS.includes(hold.dataset.hold)) { window.bdh.hold.state(hold, "idle"); renderFeed(); }
  });
  hold.addEventListener("bdh:holdcancel", renderFeed);

  function canEdit() {
    return Boolean(latest && latest.is_admin && !latest.stale && !latest.error &&
      latest.device && latest.device.online === true && latest.device.plan_editable);
  }
  function renderSchedule() {
    const device = latest && latest.device;
    const editable = canEdit();
    $("add-meal").disabled = !editable;
    $("pause-day").disabled = !editable;
    const dayState = device && device.plan_days.find((entry) => entry.day === day());
    $("pause-day").textContent = dayState && dayState.paused ? "Resume day" : "Pause day";
    $("schedule-note").textContent = !device ? "No schedule from PETKIT yet." :
      `${device.timezone}${dayState && dayState.paused ? " · Paused" : ""}`;
    const list = $("meal-list");
    list.replaceChildren();
    const rows = device ? device.schedule.filter((meal) => meal.day === day()) : [];
    if (!rows.length) list.append(node("p", "No meals this day.", "pk-note"));
    rows.forEach((meal) => {
      const row = node("div", "", "pk-meal-row");
      row.append(node("span", timeText(meal.time), "pk-meal-clock"));
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", meal.name),
        node("p", `${withCups(meal.amount, meal.cups)}${meal.paused ? " · Paused" : ""}`, "pk-muted"));
      row.append(detail);
      if (editable) {
        const actions = node("div", "", "pk-actions");
        actions.append(button("Edit", () => openMeal(meal)),
          button("Remove", () => preparePlan({ operation: "remove", day: day(), original_seconds: meal.seconds })));
        row.append(actions);
      }
      list.append(row);
    });
  }
  function renderRecords() {
    const list = $("record-list");
    list.replaceChildren();
    const records = latest.device ? latest.device.history : [];
    if (!records.length) list.append(node("p", "No records today.", "pk-note"));
    records.forEach((record) => {
      const row = node("div", "", "pk-record-row");
      const date = record.date.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");
      const clockText = /^\d{2}:\d{2}$/.test(record.time) ? timeText(record.time) : record.time;
      row.append(node("span", `${date} ${clockText}`, "pk-muted"));
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", record.name),
        node("p", `${record.source} · ${withCups(record.amount, record.cups)}`, "pk-muted"));
      row.append(detail, node("span", record.outcome, "pk-muted"));
      list.append(row);
    });
    const requests = $("request-list");
    requests.replaceChildren();
    if (!latest.actions.length) requests.append(node("p", "None yet.", "pk-note"));
    latest.actions.forEach((action) => {
      const row = node("div", "", "pk-record-row");
      const detail = node("div", "", "pk-grow");
      detail.append(node("strong", action.summary), node("p", action.message, "pk-muted"),
        node("p", new Date(action.time).toLocaleString(), "pk-muted"));
      row.append(detail, node("span", action.state, "pk-tag"));
      requests.append(row);
    });
  }
  function renderDevice() {
    const device = latest.device;
    $("device-name").textContent = device ? device.model : "Feeder";
    const sub = device && device.name !== device.model ? device.name : "";
    $("device-sub").textContent = sub;
    $("device-sub").hidden = !sub;
    const online = !device || latest.stale ? "unknown" : device.online === true ? "yes" :
      device.online === false ? "no" : "unknown";
    $("online").dataset.online = online;
    $("online-text").textContent = { yes: "Online", no: "Offline", unknown: "Unknown" }[online];
    const food = $("food-status");
    food.classList.toggle("pk-low", Boolean(device && device.food_low === true));
    if (device && device.food_low === true) {
      food.innerHTML = '<svg class="pk-warn" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3z" fill="currentColor"/><path d="M12 10v5M12 18v.01" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>Low';
    } else {
      food.textContent = !device ? "Unknown" : device.food_low === false ? "Plenty left" : "Unknown";
    }
    $("desiccant").textContent = device && device.desiccant_days !== null ? `${device.desiccant_days} days left` : "Unknown";
    const today = device && device.today;
    $("today-fact").hidden = !today;
    $("today-meals").textContent = today ? `${today.done} of ${today.planned} meals` : "";
    const next = device && device.next_meal;
    $("next-time").textContent = next ? timeText(next.time) : "--:--";
    $("next-name").textContent = next ? next.name : "No meal scheduled";
    const isToday = next && next.date === new Date().toLocaleDateString("en-CA");
    $("next-detail").textContent = next ?
      `${isToday ? "" : `${next.day_name} · `}${withCups(next.amount, next.cups)}` : "";
  }
  function render() {
    document.body.classList.toggle("theme-night", Boolean(latest.night));
    message("notice", latest.error || (latest.stale ? "Showing an out-of-date status." : ""));
    $("sync-label").textContent = latest.updated_at ?
      `Updated ${new Date(latest.updated_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` :
      "Not synced yet";
    if (latest.feed) applyFeed(latest.feed);
    renderDevice();
    renderFeed();
    renderSchedule();
    renderRecords();
  }
  async function refresh() {
    if (loading) return;
    loading = true;
    $("refresh").disabled = true;
    try { latest = await request(app.dataset.stateUrl); render(); }
    catch (error) {
      latest = null;
      $("add-meal").disabled = true;
      $("pause-day").disabled = true;
      $("meal-list").replaceChildren(node("p", "Schedule unavailable.", "pk-note"));
      $("online").dataset.online = "unknown";
      $("online-text").textContent = "Unknown";
      message("notice", `Status unavailable: ${error.message}`);
    } finally { loading = false; $("refresh").disabled = false; renderFeed(); }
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
    $("meal-day-label").textContent = `${$("schedule-day").selectedOptions[0].textContent} · ${latest.device.timezone}`;
    $("meal-name").value = meal ? meal.name : "Meal";
    $("meal-clock").value = meal ? meal.time : "08:00";
    $("meal-portions").value = meal ? meal.portions : 1;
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
  $("meal-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const change = { operation: originalSeconds === null ? "add" : "edit", day: day(),
      time: $("meal-clock").value, name: $("meal-name").value, portions: Number($("meal-portions").value) };
    if (originalSeconds !== null) change.original_seconds = originalSeconds;
    preparePlan(change, "meal-dialog");
  });
  $("send-confirm").addEventListener("click", async () => {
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
  $("add-meal").addEventListener("click", () => openMeal());
  $("pause-day").addEventListener("click", () => {
    const current = latest.device.plan_days.find((entry) => entry.day === day());
    preparePlan({ operation: "pause", day: day(), paused: !current.paused });
  });
  $("schedule-day").addEventListener("change", renderSchedule);
  $("refresh").addEventListener("click", refresh);
  // The SDK's scripts load after this one (end of <body>).
  document.addEventListener("DOMContentLoaded", () => {
    if (hasHold()) {
      window.bdh.hold(hold, async () => {
        const count = chosen;
        const result = await send(app.dataset.feedUrl, { portions: count }, applyFeed);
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
