(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const csrf = () => document.querySelector("[name=csrfmiddlewaretoken]").value;
  const message = (id, text) => { $(id).textContent = text; $(id).hidden = !text; };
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
  const single = $("single-confirm");
  if (single) {
    single.addEventListener("click", async () => {
      single.disabled = true;
      single.textContent = "Checking feeder...";
      try { message("single-result", (await request(single.dataset.url, {})).message); }
      catch (error) { message("single-result", `${error.message} This confirmation will not be resent.`); }
      single.textContent = "Request finished";
    });
  }
  const app = $("petkit-app");
  if (!app) return;
  let latest = null;
  let draft = null;
  let originalSeconds = null;
  let loading = false;
  let preparing = false;
  const day = () => Number($("schedule-day").value);
  const node = (tag, text, className = "") => {
    const result = document.createElement(tag);
    result.textContent = text;
    result.className = className;
    return result;
  };
  const button = (text, handler) => {
    const result = node("button", text, "button secondary");
    result.type = "button";
    result.addEventListener("click", handler);
    return result;
  };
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
    $("schedule-note").textContent = !device ? "No cloud plan available." :
      `${device.timezone}. ${dayState && dayState.paused ? "This day is paused. " : ""}` +
      (editable ? "Changes are saved to PETKIT after confirmation." :
        "Read-only. Admin access, a fresh online feeder and a supported plan are required.");
    const list = $("meal-list");
    list.replaceChildren();
    const rows = device ? device.schedule.filter((meal) => meal.day === day()) : [];
    if (!rows.length) list.append(node("p", "No meals listed for this day.", "note"));
    rows.forEach((meal) => {
      const row = node("div", "", "meal-row");
      row.append(node("span", meal.time, "meal-clock"));
      const detail = node("div", "", "grow");
      detail.append(node("strong", meal.name), node("p", `${meal.amount}${meal.paused ? " · Paused" : ""}`, "subtle"));
      row.append(detail);
      if (editable) {
        const actions = node("div", "", "actions");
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
    if (!records.length) list.append(node("p", "No recent cloud records are available.", "note"));
    records.forEach((record) => {
      const row = node("div", "", "record-row");
      const date = record.date.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");
      row.append(node("span", `${date} ${record.time}`, "subtle"));
      const detail = node("div", "", "grow");
      detail.append(node("strong", record.name), node("p", `${record.source} · ${record.amount}`, "subtle"));
      row.append(detail, node("span", record.outcome, "subtle"));
      list.append(row);
    });
    const requests = $("request-list");
    requests.replaceChildren();
    if (!latest.actions.length) requests.append(node("p", "No requests from this hub yet.", "note"));
    latest.actions.forEach((action) => {
      const row = node("div", "", "record-row");
      const detail = node("div", "", "grow");
      detail.append(node("strong", action.summary), node("p", action.message, "subtle"),
        node("p", new Date(action.time).toLocaleString(), "subtle"));
      row.append(detail, node("span", action.state, "badge"));
      requests.append(row);
    });
  }
  function render() {
    const device = latest.device;
    message("notice", latest.error || (latest.stale ? "Showing an out-of-date status. Controls are unavailable." : ""));
    $("sync-label").textContent = latest.updated_at ?
      `Last cloud sync ${new Date(latest.updated_at * 1000).toLocaleTimeString()}` : "No cloud sync yet";
    $("device-name").textContent = device ? device.name : "Your feeder";
    $("device-model").textContent = device ? device.model : "Model detected after account setup";
    $("online").textContent = !device || latest.stale ? "Unknown" :
      device.online === true ? "Online" : device.online === false ? "Offline" : "Unknown";
    $("food-status").textContent = !device ? "Unknown" :
      device.food_low === true ? "Running low" : device.food_low === false ? "Sensor clear" : "Unknown";
    $("feeding-state").textContent = device && device.feeding === true ? "Feeder reports dispensing in progress." : "";
    $("desiccant").textContent = device && device.desiccant_days !== null ? `${device.desiccant_days} days left` : "Unknown";
    $("account").textContent = {
      signed_in: "Signed in", signed_out: "Not signed in", checking: "Signing in...",
      not_configured: "Not set up",
    }[latest.account] || "Unknown";
    $("feed-now").disabled = !latest.can_control || latest.stale || Boolean(latest.error) || !device || !device.can_feed;
    $("permission").textContent = !latest.can_control ? "Ask an admin to enable guest feeding." :
      device && !device.supported ? device.control_note : "A screen confirmation is required. No automatic retries.";
    const next = device && device.next_meal;
    $("next-time").textContent = next ? next.time : "--:--";
    $("next-name").textContent = next ? next.name : "No upcoming meal listed";
    $("next-detail").textContent = next ? `${next.date} · ${next.amount}` : "Check the PETKIT app if a schedule is expected.";
    $("timezone").textContent = device ? device.timezone : "";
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
      $("feed-now").disabled = true;
      $("add-meal").disabled = true;
      $("pause-day").disabled = true;
      $("meal-list").replaceChildren(node("p", "Schedule unavailable until connection returns.", "note"));
      $("online").textContent = "Unknown";
      message("notice", `Status unavailable: ${error.message}`);
    } finally { loading = false; $("refresh").disabled = false; }
  }
  async function prepare(url, payload, dialogId) {
    if (preparing) return;
    preparing = true;
    if (dialogId) $(dialogId).close();
    message("result", "Preparing a confirmation; no command sent...");
    try {
      draft = await request(url, payload);
      $("review-summary").textContent = draft.summary;
      $("send-confirm").disabled = false;
      $("send-confirm").textContent = "Confirm";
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
  $("feed-now").addEventListener("click", () => $("feed-dialog").showModal());
  $("feed-form").addEventListener("submit", (event) => {
    event.preventDefault();
    prepare(app.dataset.prepareUrl, { portions: Number($("feed-portions").value) }, "feed-dialog");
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
    $("send-confirm").textContent = "Checking feeder...";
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
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 15000);
})();
