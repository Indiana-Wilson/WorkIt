"use strict";

const app = {
  activeTab: "view",
  busy: false,
  draggedId: null,
  expiryRefreshPending: false,
  serverClockOffset: 0,
  state: null,
  toastTimer: null,
};

const elements = {
  allList: document.querySelector("#all-list"),
  confirmation: document.querySelector("#lock-confirmation"),
  countdown: document.querySelector("#lock-countdown"),
  deferButton: document.querySelector("#defer-button"),
  dragNote: document.querySelector("#drag-note"),
  duration: document.querySelector("#lock-duration"),
  emptyNote: document.querySelector("#empty-note"),
  enterBottomButton: document.querySelector("#enter-bottom-button"),
  enterTopButton: document.querySelector("#enter-top-button"),
  finishButton: document.querySelector("#finish-button"),
  lockButton: document.querySelector("#lock-button"),
  lockChip: document.querySelector("#lock-chip"),
  lockExplainer: document.querySelector("#lock-explainer"),
  nextCard: document.querySelector("#next-card"),
  nextTask: document.querySelector("#next-task"),
  panels: Object.fromEntries(
    [...document.querySelectorAll(".tab-panel")].map((panel) => [panel.id.replace("panel-", ""), panel]),
  ),
  positionLabel: document.querySelector("#position-label"),
  priorityChip: document.querySelector("#priority-chip"),
  prioritySelect: document.querySelector("#priority-select"),
  showAllContents: document.querySelector("#show-all-contents"),
  tabs: Object.fromEntries(
    [...document.querySelectorAll(".tab")].map((tab) => [tab.dataset.tab, tab]),
  ),
  taskInput: document.querySelector("#task-input"),
  toast: document.querySelector("#toast"),
  viewLockNotice: document.querySelector("#view-lock-notice"),
};

function showToast(message) {
  window.clearTimeout(app.toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.add("is-visible");
  app.toastTimer = window.setTimeout(() => {
    elements.toast.classList.remove("is-visible");
  }, 3600);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    cache: "no-store",
    ...options,
  });
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("The local server sent an unexpected response.");
  }
  if (!response.ok) {
    throw new Error(data.error || "Something went wrong.");
  }
  return data;
}

async function refreshState({ quiet = false } = {}) {
  try {
    applyState(await api("/api/state"));
  } catch (error) {
    if (!quiet) {
      showToast(error.message || "Could not reach the local server.");
    }
  }
}

function applyState(nextState) {
  app.state = nextState;
  app.serverClockOffset = nextState.server_time * 1000 - Date.now();
  app.expiryRefreshPending = false;
  if (nextState.locked && app.activeTab === "all") {
    app.activeTab = "view";
  }
  render();
}

function activateTab(tabName) {
  if (tabName === "all" && app.state?.locked) {
    return;
  }
  app.activeTab = tabName;
  render();
  if (tabName === "enter") {
    window.setTimeout(() => elements.taskInput.focus(), 0);
  }
}

function switchTab(direction) {
  const availableTabs = Object.entries(elements.tabs)
    .filter(([, tab]) => !tab.hidden)
    .map(([name]) => name);
  const currentIndex = availableTabs.indexOf(app.activeTab);
  const nextIndex = (currentIndex + direction + availableTabs.length) % availableTabs.length;
  activateTab(availableTabs[nextIndex]);
}

function renderTabs() {
  const locked = Boolean(app.state?.locked);
  elements.tabs.all.hidden = locked;
  elements.tabs.all.setAttribute("aria-hidden", String(locked));
  Object.entries(elements.tabs).forEach(([name, tab]) => {
    const active = name === app.activeTab;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", String(active));
    elements.panels[name].hidden = !active;
  });
}

function renderView() {
  const tasks = app.state?.tasks || [];
  const topTask = tasks[0];
  const locked = Boolean(app.state?.locked);
  const hasTask = Boolean(topTask);
  const priority = app.state?.priority || "high";

  elements.priorityChip.textContent = `${priority === "high" ? "High" : "Low"} Priority`;
  elements.priorityChip.classList.toggle("is-low", priority === "low");
  elements.lockChip.hidden = !locked;
  elements.nextTask.textContent = topTask?.text || "Your stack is clear.";
  elements.emptyNote.hidden = hasTask;
  elements.nextCard.classList.toggle("is-empty", !hasTask);
  elements.positionLabel.textContent = hasTask ? "Top of stack" : "Nothing queued";
  elements.finishButton.disabled = !hasTask || app.busy;
  elements.deferButton.disabled = !hasTask || locked || app.busy;
  elements.viewLockNotice.hidden = !locked;
  elements.enterTopButton.disabled = app.busy;
  elements.enterBottomButton.disabled = app.busy;
  elements.taskInput.disabled = app.busy;
}

function renderAllList() {
  const contentsVisible = elements.showAllContents.checked;
  elements.allList.hidden = !contentsVisible;
  elements.dragNote.hidden = !contentsVisible;
  const tasks = app.state?.tasks || [];
  elements.allList.replaceChildren();
  if (!contentsVisible) {
    return;
  }
  if (!tasks.length) {
    const message = document.createElement("div");
    message.className = "all-empty";
    message.textContent = "Nothing in the stack yet. Add a task from Enter to get moving.";
    elements.allList.append(message);
    return;
  }

  tasks.forEach((task, index) => {
    const item = document.createElement("article");
    item.className = "stack-item";
    item.dataset.taskId = String(task.id);
    item.draggable = !app.busy;
    item.setAttribute("aria-label", `Task ${index + 1}: ${task.text}`);

    const number = document.createElement("span");
    number.className = "stack-number";
    number.textContent = String(index + 1).padStart(2, "0");

    const text = document.createElement("p");
    text.className = "stack-text";
    text.textContent = task.text;

    const handle = document.createElement("span");
    handle.className = "drag-handle";
    handle.setAttribute("aria-hidden", "true");
    handle.textContent = "•••";

    item.append(number, text, handle);
    item.addEventListener("dragstart", onDragStart);
    item.addEventListener("dragend", onDragEnd);
    item.addEventListener("dragover", onDragOver);
    item.addEventListener("dragleave", onDragLeave);
    item.addEventListener("drop", onDrop);
    elements.allList.append(item);
  });
}

function renderLockPanel() {
  const locked = Boolean(app.state?.locked);
  const canLock = elements.confirmation.checked && elements.duration.value && !locked && !app.busy;
  elements.duration.disabled = locked || app.busy;
  elements.confirmation.disabled = locked || app.busy;
  elements.lockButton.disabled = !canLock;
  elements.lockButton.querySelector("span").textContent = locked ? "Locked In" : "Lock In";
  elements.lockExplainer.classList.toggle("is-active", locked);
  renderCountdown();
}

function renderPriorityPanel() {
  elements.prioritySelect.value = app.state?.priority || "high";
  elements.prioritySelect.disabled = Boolean(app.state?.locked) || app.busy;
}

function render() {
  renderTabs();
  renderView();
  renderAllList();
  renderLockPanel();
  renderPriorityPanel();
}

function currentServerTime() {
  return (Date.now() + app.serverClockOffset) / 1000;
}

function plural(value, unit) {
  return `${value} ${unit}${value === 1 ? "" : "s"}`;
}

function remainingLabel(seconds) {
  if (seconds >= 24 * 60 * 60) {
    return plural(Math.ceil(seconds / (24 * 60 * 60)), "day");
  }
  if (seconds >= 60 * 60) {
    return plural(Math.ceil(seconds / (60 * 60)), "hour");
  }
  if (seconds >= 60) {
    return plural(Math.ceil(seconds / 60), "minute");
  }
  return plural(Math.max(1, Math.ceil(seconds)), "second");
}

function renderCountdown() {
  const expiresAt = app.state?.lock_expires_at;
  if (!app.state?.locked || !expiresAt) {
    elements.countdown.textContent = "No Lock In session is active.";
    return;
  }
  const seconds = expiresAt - currentServerTime();
  if (seconds <= 0) {
    elements.countdown.textContent = "Lock In is ending…";
    if (!app.expiryRefreshPending) {
      app.expiryRefreshPending = true;
      refreshState({ quiet: true });
    }
    return;
  }
  elements.countdown.textContent = `Lock In has ${remainingLabel(seconds)} to go.`;
}

async function mutate(request, successMessage = "") {
  if (app.busy) {
    return false;
  }
  app.busy = true;
  render();
  try {
    applyState(await request());
    if (successMessage) {
      showToast(successMessage);
    }
    return true;
  } catch (error) {
    showToast(error.message || "Something went wrong.");
    await refreshState({ quiet: true });
    return false;
  } finally {
    app.busy = false;
    render();
  }
}

async function addTask(placement) {
  const text = elements.taskInput.value;
  if (!text.trim()) {
    showToast("Write a task before adding it to the stack.");
    elements.taskInput.focus();
    return;
  }
  const added = await mutate(
    () => api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ text, placement }),
    }),
    placement === "top" ? "Added to the top of the stack." : "Added to the bottom of the stack.",
  );
  if (added) {
    elements.taskInput.value = "";
    elements.taskInput.focus();
  }
}

function onDragStart(event) {
  if (app.busy) {
    event.preventDefault();
    return;
  }
  app.draggedId = Number(event.currentTarget.dataset.taskId);
  event.currentTarget.classList.add("is-dragging");
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", String(app.draggedId));
}

function onDragEnd(event) {
  event.currentTarget.classList.remove("is-dragging");
  app.draggedId = null;
  document.querySelectorAll(".stack-item.drop-before, .stack-item.drop-after").forEach((item) => {
    item.classList.remove("drop-before", "drop-after");
  });
}

function dragPosition(event, target) {
  const bounds = target.getBoundingClientRect();
  return event.clientY < bounds.top + bounds.height / 2 ? "before" : "after";
}

function onDragOver(event) {
  if (!app.draggedId || Number(event.currentTarget.dataset.taskId) === app.draggedId) {
    return;
  }
  event.preventDefault();
  const position = dragPosition(event, event.currentTarget);
  event.currentTarget.classList.toggle("drop-before", position === "before");
  event.currentTarget.classList.toggle("drop-after", position === "after");
  event.dataTransfer.dropEffect = "move";
}

function onDragLeave(event) {
  event.currentTarget.classList.remove("drop-before", "drop-after");
}

async function onDrop(event) {
  event.preventDefault();
  const target = event.currentTarget;
  target.classList.remove("drop-before", "drop-after");
  const sourceId = app.draggedId || Number(event.dataTransfer.getData("text/plain"));
  const targetId = Number(target.dataset.taskId);
  if (!sourceId || sourceId === targetId || !app.state) {
    return;
  }

  const ids = app.state.tasks.map((task) => task.id);
  const sourceIndex = ids.indexOf(sourceId);
  ids.splice(sourceIndex, 1);
  const targetIndex = ids.indexOf(targetId);
  ids.splice(targetIndex + (dragPosition(event, target) === "after" ? 1 : 0), 0, sourceId);

  await mutate(
    () => api("/api/tasks/order", { method: "PUT", body: JSON.stringify({ ids }) }),
    "Stack reordered.",
  );
}

elements.tabs.view.addEventListener("click", () => activateTab("view"));
elements.tabs.enter.addEventListener("click", () => activateTab("enter"));
elements.tabs.all.addEventListener("click", () => activateTab("all"));
elements.tabs.lock.addEventListener("click", () => activateTab("lock"));
elements.tabs.priority.addEventListener("click", () => activateTab("priority"));

document.addEventListener("keydown", (event) => {
  if (event.key !== "Tab" || !event.ctrlKey || event.altKey || event.metaKey) {
    return;
  }
  event.preventDefault();
  switchTab(event.shiftKey ? -1 : 1);
});

elements.enterTopButton.addEventListener("click", () => addTask("top"));
elements.enterBottomButton.addEventListener("click", () => addTask("bottom"));
elements.showAllContents.addEventListener("change", renderAllList);
elements.taskInput.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || (!event.ctrlKey && !event.shiftKey)) {
    return;
  }
  event.preventDefault();
  addTask(event.shiftKey ? "top" : "bottom");
});

elements.finishButton.addEventListener("click", () => {
  const task = app.state?.tasks[0];
  if (!task) {
    return;
  }
  mutate(
    () => api("/api/tasks/finish", { method: "POST", body: JSON.stringify({ task_id: task.id }) }),
    "Task finished.",
  );
});

elements.deferButton.addEventListener("click", () => {
  const task = app.state?.tasks[0];
  if (!task) {
    return;
  }
  mutate(
    () => api("/api/tasks/defer", { method: "POST", body: JSON.stringify({ task_id: task.id }) }),
    "Moved to the bottom of the stack.",
  );
});

elements.duration.addEventListener("change", renderLockPanel);
elements.confirmation.addEventListener("change", renderLockPanel);
elements.prioritySelect.addEventListener("change", () => {
  const priority = elements.prioritySelect.value;
  mutate(
    () => api("/api/priority", {
      method: "PUT",
      body: JSON.stringify({ priority }),
    }),
    `Viewing ${priority === "high" ? "High" : "Low"} Priority.`,
  );
});
elements.lockButton.addEventListener("click", async () => {
  const days = Number(elements.duration.value);
  const locked = await mutate(
    () => api("/api/lock", {
      method: "POST",
      body: JSON.stringify({ days, confirmed: elements.confirmation.checked }),
    }),
    "You are locked in.",
  );
  if (locked) {
    elements.confirmation.checked = false;
  }
});

window.addEventListener("focus", () => refreshState({ quiet: true }));
window.setInterval(renderCountdown, 250);

refreshState();
