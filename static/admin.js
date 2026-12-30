import { api, el, notify, reportError } from "./api.js";
import { renderSettings } from "./settings.js";

const adminSections = {
  channels: {
    title: "Channels",
    description:
      "Add YouTube channels and choose which accounts can watch them.",
  },
  accounts: {
    title: "Accounts",
    description:
      "Manage family sign-ins. Adults can administer Algonope; kids can watch their assigned channels.",
  },
  storage: {
    title: "Storage",
    description:
      "Review server disk usage, retry failed downloads, or remove videos.",
  },
  settings: {
    title: "Settings",
    description: "Set download concurrency and the cooldown between attempts.",
  },
};
const adminViews = new WeakMap();

export function adminTabId(hash) {
  if (hash === "admin") return "channels";
  return Object.hasOwn(adminSections, hash) ? hash : null;
}

function setTabSelected(section, selected) {
  section.tab.tabIndex = selected ? 0 : -1;
  section.tab.setAttribute("aria-selected", String(selected));
  section.node.hidden = !selected;
}

export function selectAdminTab(root, id) {
  const view = adminViews.get(root);
  if (!view) return null;
  const next = view.sections[id];
  if (view.selected === next) return next.tab;

  if (view.dialog.open) view.dialog.close();
  if (view.selected) setTabSelected(view.selected, false);
  view.selected = next;
  setTabSelected(next, true);
  if (id === "storage") void view.refreshStorage();
  if (id === "settings") {
    try {
      if (view.refreshSettings) view.refreshSettings();
      else view.refreshSettings = renderSettings(next.body, view.refreshQueue);
    } catch (error) {
      reportError("render", "unknown", error);
      next.message.textContent = error.message;
    }
  }
  return next.tab;
}

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const timeFormat = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});
const numberFormat = new Intl.NumberFormat(undefined, {
  maximumFractionDigits: 1,
});
const channelNames = new Intl.Collator(undefined, { sensitivity: "base" });
const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];

const syncLabels = [
  "Paused · No assigned viewers",
  "Waiting for sync",
  "Sync reported a problem",
  "Last synced ",
];

const indexLabels = {
  queued: "Queued",
  running: "Indexing",
  ready: "Ready",
  failed: "Failed",
};

function syncState(channel) {
  if (!channel.user_ids.length) return 0;
  if (channel.last_sync === 0) return 1;
  return channel.error ? 2 : 3;
}

// A longest increasing subsequence of previous positions can stay in the DOM.
function stationaryRows(rows) {
  const tails = [];
  const predecessors = [];
  for (let index = 0; index < rows.length; index++) {
    let low = 0;
    let high = tails.length;
    while (low < high) {
      const mid = (low + high) >>> 1;
      if (rows[tails[mid]].position < rows[index].position) low = mid + 1;
      else high = mid;
    }
    predecessors[index] = tails[low - 1];
    tails[low] = index;
  }
  const stationary = new Set();
  for (
    let index = tails.at(-1);
    index !== undefined;
    index = predecessors[index]
  )
    stationary.add(rows[index]);
  return stationary;
}

function size(bytes) {
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${numberFormat.format(bytes)} ${units[unit]}`;
}

function button(text, attrs = {}) {
  return el("button", { type: "button", ...attrs }, text);
}

function field(title, control) {
  return el("label", { class: "adm-field" }, el("span", {}, title), control);
}

function username(value = "") {
  return el("input", {
    name: "username",
    autocomplete: "username",
    required: true,
    minlength: 1,
    maxlength: 40,
    value,
  });
}

function password() {
  return el("input", {
    name: "password",
    type: "password",
    autocomplete: "new-password",
    required: true,
    minlength: 8,
    maxlength: 128,
  });
}

function roleName(role) {
  return role === "admin" ? "Adult / admin" : "Kid";
}

function roleSelect(role) {
  const select = el(
    "select",
    { name: "role" },
    el("option", { value: "kid" }, roleName("kid")),
    el("option", { value: "admin" }, roleName("admin")),
  );
  select.value = role;
  return select;
}

function section(id) {
  const { title, description } = adminSections[id];
  const tab = button(title, {
    id: `adm-tab-${id}`,
    role: "tab",
    "aria-controls": `adm-panel-${id}`,
    "aria-selected": "false",
    tabindex: -1,
    "data-admin-section": id,
    onclick: () => {
      if (adminTabId(location.hash.slice(1)) !== id) location.hash = id;
    },
  });
  const message = el("p", { class: "adm-message", role: "alert" });
  const body = el("div", { class: "adm-body" });
  const node = el(
    "section",
    {
      id: `adm-panel-${id}`,
      role: "tabpanel",
      tabindex: 0,
      hidden: true,
      class: "panel adm-panel",
      "aria-labelledby": tab.id,
      "data-admin-section": id,
    },
    el(
      "header",
      { class: "adm-section-head" },
      el("h2", {}, title),
      el("p", {}, description),
    ),
    message,
    body,
  );
  return { tab, node, body, message };
}

function timestamp(value, format) {
  const date = new Date(value * 1000);
  return el("time", { datetime: date.toISOString() }, format.format(date));
}

const storageLabels = {
  ready: "Ready",
  failed: "Failed",
  pending: "Pending",
  retrying: "Retrying",
  downloading: "Downloading",
};

function downloadQueue() {
  const labels = {
    pending: "Waiting (total)",
    retrying: "Retrying",
    downloading: "Downloading",
    failed: "Failed",
  };
  const counts = el("dl", { class: "adm-queue-counts" });
  const values = Object.entries(labels).map(([key, label]) => {
    const value = el("dd", {}, "—");
    counts.append(el("div", {}, el("dt", {}, label), value));
    return [key, value];
  });
  const status = el("p", { class: "adm-queue-status" }, "Checking queue…");
  const liveStatus = el("p", { class: "visually-hidden", role: "status" });
  const node = el(
    "section",
    { class: "adm-queue", "aria-labelledby": "adm-queue-title" },
    el("h2", { id: "adm-queue-title" }, "Download queue"),
    counts,
    status,
    liveStatus,
  );
  let disposed = false;
  let loading = false;
  let refreshPending = false;
  let pollTimer;
  let countdownTimer;

  function showStatus(text, announcement = text) {
    if (status.textContent !== text) status.textContent = text;
    if (liveStatus.textContent !== announcement)
      liveStatus.textContent = announcement;
  }

  function showCountdown(deadline) {
    const remaining = deadline - performance.now();
    const seconds = Math.ceil(remaining / 1000);
    if (seconds <= 0) {
      showStatus("Next download is eligible.");
      return;
    }
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor(seconds / 60) % 60;
    const duration = `${hours ? `${hours}h ` : ""}${minutes || hours ? `${minutes}m ` : ""}${seconds % 60}s`;
    showStatus(
      `Next eligible download in ${duration}.`,
      "Waiting for the download cooldown.",
    );
    countdownTimer = setTimeout(
      () => showCountdown(deadline),
      remaining - (seconds - 1) * 1000,
    );
  }

  function paint(queue) {
    clearTimeout(countdownTimer);
    for (const [key, value] of values) {
      const text = queue ? numberFormat.format(queue[key]) : "—";
      if (value.textContent !== text) value.textContent = text;
    }
    if (!queue) showStatus("Queue status unavailable.");
    else if (queue.low_disk)
      showStatus("Low disk space. New downloads are paused.");
    else if (!queue.pending)
      showStatus(queue.downloading ? "No downloads waiting." : "Queue idle.");
    else if (queue.next_in_seconds === null)
      showStatus("All download slots are busy.");
    else showCountdown(performance.now() + queue.next_in_seconds * 1000);
  }

  async function refresh() {
    clearTimeout(pollTimer);
    if (disposed || document.hidden) return;
    if (loading) {
      refreshPending = true;
      return;
    }
    loading = true;
    try {
      const queue = await api("/api/queue");
      if (!disposed && !document.hidden && !refreshPending) paint(queue);
    } catch (error) {
      reportError("render", "unknown", error);
      if (!disposed && !document.hidden && !refreshPending) paint(null);
    } finally {
      loading = false;
      const again = refreshPending;
      refreshPending = false;
      if (!disposed && !document.hidden) {
        if (again) void refresh();
        else pollTimer = setTimeout(refresh, 5000);
      }
    }
  }

  function onVisibility() {
    if (document.hidden) {
      clearTimeout(pollTimer);
      clearTimeout(countdownTimer);
    } else {
      status.textContent = "Checking queue…";
      void refresh();
    }
  }

  document.addEventListener("visibilitychange", onVisibility);
  return {
    node,
    refresh,
    dispose() {
      disposed = true;
      clearTimeout(pollTimer);
      clearTimeout(countdownTimer);
      document.removeEventListener("visibilitychange", onVisibility);
    },
  };
}

export async function renderAdmin(root, user) {
  const sections = Object.fromEntries(
    Object.keys(adminSections).map((id) => [id, section(id)]),
  );
  const { channels, accounts, storage } = sections;
  const areas = Object.values(sections);
  const tabs = areas.map(({ tab }) => tab);
  const tablist = el(
    "div",
    {
      class: "adm-tabs",
      role: "tablist",
      "aria-label": "Admin sections",
      onkeydown: (event) => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey)
          return;
        const index = tabs.indexOf(event.target);
        let next;
        switch (event.key) {
          case "ArrowLeft":
            next = (index + tabs.length - 1) % tabs.length;
            break;
          case "ArrowRight":
            next = (index + 1) % tabs.length;
            break;
          case "Home":
            next = 0;
            break;
          case "End":
            next = tabs.length - 1;
            break;
          default:
            return;
        }
        event.preventDefault();
        tabs[next].focus({ preventScroll: true });
        tabs[next].click();
      },
    },
    ...tabs,
  );
  const dialogTitle = el("h2", { id: "adm-confirm-title" });
  const dialogDescription = el("p", { id: "adm-confirm-description" });
  const cancel = button("Cancel", {
    type: "submit",
    value: "cancel",
    autofocus: true,
  });
  const confirm = button("Delete", {
    type: "submit",
    value: "delete",
    class: "primary",
  });
  const dialog = el(
    "dialog",
    {
      class: "adm-dialog",
      "aria-labelledby": dialogTitle.id,
      "aria-describedby": dialogDescription.id,
    },
    el(
      "form",
      { method: "dialog" },
      dialogTitle,
      dialogDescription,
      el("div", { class: "adm-actions" }, cancel, confirm),
    ),
  );
  const queue = downloadQueue();
  const page = el(
    "div",
    { class: "adm-page" },
    el(
      "header",
      { class: "adm-hero" },
      el("p", { class: "eyebrow" }, "ALGONOPE // ADMIN"),
      el("h1", {}, "Manage the library"),
    ),
    tablist,
    queue.node,
    ...areas.map(({ node }) => node),
    dialog,
  );
  root.replaceChildren(page);

  let active = true;
  let syncTimer;
  let channelRefreshLoading = false;
  let channelVersion = 0;
  const roster = new Map();
  const channelRows = new Map();
  const channelOrder = [];
  let sortColumn = "name";
  let sortDirection = 1;
  const accountRows = new Map();
  const pickers = new Set();
  const channelHeading = el(
    "h3",
    { id: "adm-saved-channels" },
    "Saved channels",
  );
  const sortHeaders = [
    ["name", "Channel"],
    ["viewers", "Viewers"],
    ["sync", "Sync status"],
    ["index", "Indexing"],
  ].map(([column, label]) =>
    el(
      "th",
      {
        scope: "col",
        role: "columnheader",
        class: "adm-sort-cell",
        "aria-sort": column === sortColumn ? "ascending" : null,
      },
      el(
        "button",
        {
          type: "button",
          class: "adm-sort",
          onclick: (event) => {
            sortDirection = sortColumn === column ? -sortDirection : 1;
            sortColumn = column;
            const selected = event.currentTarget.parentElement;
            for (const header of sortHeaders) {
              if (header !== selected) header.removeAttribute("aria-sort");
            }
            selected.setAttribute(
              "aria-sort",
              sortDirection === 1 ? "ascending" : "descending",
            );
            orderChannels();
          },
        },
        el("span", {}, label),
        el("span", { class: "adm-sort-arrow", "aria-hidden": "true" }),
      ),
    ),
  );
  const channelTable = el(
    "table",
    {
      class: "adm-channel-table",
      role: "table",
      "aria-labelledby": channelHeading.id,
    },
    el(
      "thead",
      { role: "rowgroup" },
      el(
        "tr",
        { role: "row" },
        ...sortHeaders,
        el("th", { scope: "col", role: "columnheader" }, "Actions"),
      ),
    ),
  );
  const channelWrap = el(
    "div",
    { class: "adm-channel-wrap", hidden: true },
    channelTable,
  );
  const channelRefreshMessage = el("p", {
    class: "adm-message",
    role: "status",
  });
  const accountList = el("div", { class: "adm-records" });
  const channelEmpty = el(
    "p",
    { class: "adm-empty" },
    "No channels yet. Add a YouTube channel to begin.",
  );
  const accountEmpty = el("p", { class: "adm-empty" }, "No accounts found.");
  accountList.append(accountEmpty);

  async function action(control, area, run) {
    const focused = document.activeElement;
    control.disabled = true;
    area.message.textContent = "";
    try {
      await run();
    } catch (error) {
      reportError("render", "unknown", error);
      if (active) area.message.textContent = error.message;
    } finally {
      control.disabled = false;
      if (
        active &&
        !area.node.hidden &&
        focused?.isConnected &&
        document.activeElement === document.body
      )
        focused.focus();
    }
  }

  function ask(title, description, label) {
    dialogTitle.textContent = title;
    dialogDescription.textContent = description;
    confirm.textContent = label;
    dialog.returnValue = "";
    return new Promise((resolve) => {
      dialog.addEventListener(
        "close",
        () => resolve(active && dialog.returnValue === "delete"),
        { once: true },
      );
      dialog.showModal();
    });
  }

  function populatePicker(picker, ids) {
    const selected = new Set(ids);
    picker.options.replaceChildren(
      ...Array.from(roster.values(), (account) => {
        const check = el("input", {
          type: "checkbox",
          name: "user_ids",
          value: account.id,
          checked: selected.has(account.id),
        });
        return el(
          "label",
          { class: "adm-check" },
          check,
          el(
            "span",
            {},
            account.username,
            el("small", {}, roleName(account.role)),
          ),
        );
      }),
    );
    picker.showCount();
  }

  function assignments(ids, isNew = false) {
    const count = el("p", { class: "adm-hint", role: "status" });
    const options = el("div", {
      class: "adm-checks",
      onchange: () => picker.showCount(),
    });
    const picker = {
      options,
      ids: () =>
        Array.from(options.querySelectorAll("input:checked"), (check) =>
          Number(check.value),
        ),
    };
    picker.showCount = () => {
      const total = picker.ids().length;
      count.textContent = `${total} ${total === 1 ? "viewer" : "viewers"} selected. ${
        isNew
          ? "Choose at least one account."
          : "Save with no viewers to pause this channel’s downloads."
      }`;
    };
    picker.node = el(
      "fieldset",
      { class: "adm-assignments" },
      el("legend", {}, "Viewer access"),
      count,
      options,
    );
    populatePicker(picker, ids);
    pickers.add(picker);
    return picker;
  }

  function refreshPickers() {
    for (const picker of pickers) {
      const focused = picker.options.contains(document.activeElement)
        ? document.activeElement.value
        : null;
      populatePicker(picker, picker.ids());
      if (focused !== null)
        picker.options.querySelector(`input[value="${focused}"]`)?.focus();
    }
  }

  function compareChannels(left, right) {
    const a = left.channel;
    const b = right.channel;
    if (sortColumn === "name")
      return (
        sortDirection * channelNames.compare(a.name, b.name) || a.id - b.id
      );
    const difference =
      sortColumn === "viewers"
        ? a.user_ids.length - b.user_ids.length ||
          channelNames.compare(left.viewerNames, right.viewerNames)
        : sortColumn === "index"
          ? channelNames.compare(left.indexLabel, right.indexLabel) ||
            a.indexed_count - b.indexed_count
          : left.syncState - right.syncState || a.last_sync - b.last_sync;
    return (
      sortDirection * difference ||
      channelNames.compare(a.name, b.name) ||
      a.id - b.id
    );
  }

  function orderChannels() {
    if (
      !channelOrder.some(
        (row, index) =>
          index > 0 && compareChannels(channelOrder[index - 1], row) > 0,
      )
    )
      return;

    channelOrder.forEach((row, index) => {
      row.position = index;
    });
    channelOrder.sort(compareChannels);
    const stationary = stationaryRows(channelOrder);
    const focused = document.activeElement;
    const preserveFocus = channelTable.contains(focused);
    let next = null;
    for (let index = channelOrder.length - 1; index >= 0; index--) {
      const row = channelOrder[index];
      if (!stationary.has(row)) {
        if (channelTable.isConnected && channelTable.moveBefore)
          channelTable.moveBefore(row.group, next);
        else channelTable.insertBefore(row.group, next);
      }
      next = row.group;
    }
    if (preserveFocus && document.activeElement !== focused)
      focused.focus({ preventScroll: true });
  }

  function showChannelViewers(row) {
    const names = [];
    for (const id of row.channel.user_ids) {
      const account = roster.get(id);
      if (account) names.push(account.username);
    }
    const viewerNames = names.sort(channelNames.compare).join(", ");
    if (row.viewerNames !== viewerNames) {
      row.viewerNames = viewerNames;
      row.viewers.textContent = viewerNames || "None";
    }
  }

  function showChannelStatus(row, channel) {
    const previous = row.channel;
    row.channel = channel;
    if (
      previous?.user_ids.length !== channel.user_ids.length ||
      channel.user_ids.some((id, index) => id !== previous.user_ids[index])
    )
      showChannelViewers(row);
    const renamed = previous?.name !== channel.name;
    if (renamed) {
      row.name.textContent = channel.name;
      row.edit.setAttribute("aria-label", `Edit access for ${channel.name}`);
      const form = row.group.querySelector("form");
      if (form) {
        form.setAttribute("aria-label", `Viewer access for ${channel.name}`);
        form
          .querySelector('[type="submit"]')
          .setAttribute("aria-label", `Save access for ${channel.name}`);
        form
          .querySelector('[type="button"]')
          .setAttribute(
            "aria-label",
            `Cancel access edits for ${channel.name}`,
          );
      }
    }
    const label = channel.user_ids.length
      ? (indexLabels[channel.index_status] ?? "Not indexed")
      : "Paused";
    if (
      row.indexLabel !== label ||
      previous.indexed_count !== channel.indexed_count
    ) {
      row.indexLabel = label;
      const count = channel.indexed_count;
      row.indexStatus.textContent =
        count || label === "Ready"
          ? `${label} · ${numberFormat.format(count)} ${count === 1 ? "video" : "videos"}`
          : label;
    }
    if (!previous || previous.index_error !== channel.index_error)
      row.indexError.textContent = channel.index_error ?? "";
    const state = syncState(channel);
    if (
      row.syncState !== state ||
      (state === 3 && previous.last_sync !== channel.last_sync)
    ) {
      row.syncState = state;
      row.status.textContent = syncLabels[state];
      if (state === 3)
        row.status.append(timestamp(channel.last_sync, timeFormat));
    }
    if (!previous || previous.error !== channel.error)
      row.error.textContent = channel.error ?? "";
    const syncLabel = channel.error ? "Retry sync" : "Sync now";
    if (row.sync.textContent !== syncLabel) row.sync.textContent = syncLabel;
    if (renamed || Boolean(previous?.error) !== Boolean(channel.error))
      row.sync.setAttribute("aria-label", `${syncLabel} for ${channel.name}`);
    const disabled = state === 0 || row.syncPending;
    if (row.sync.disabled !== disabled) row.sync.disabled = disabled;
  }

  function watchSync() {
    clearTimeout(syncTimer);
    if (!active || document.hidden || channelRefreshLoading) return;
    for (const { channel } of channelRows.values()) {
      if (
        channel.user_ids.length &&
        (channel.last_sync === 0 ||
          channel.index_status === "queued" ||
          channel.index_status === "running")
      ) {
        syncTimer = setTimeout(refreshChannelStatus, 5000);
        return;
      }
    }
    channelRefreshMessage.textContent = "";
  }

  async function refreshChannelStatus() {
    if (!active || document.hidden || channelRefreshLoading) return;
    channelRefreshLoading = true;
    const version = channelVersion;
    try {
      const result = await api("/api/channels");
      if (!active || document.hidden || version !== channelVersion) return;
      channelRefreshMessage.textContent = "";
      for (const channel of result.channels) {
        const row = channelRows.get(channel.id);
        if (row) showChannelStatus(row, channel);
      }
      orderChannels();
    } catch (error) {
      reportError("render", "unknown", error);
      const message = `Could not refresh channel status: ${error.message}`;
      if (
        active &&
        !document.hidden &&
        version === channelVersion &&
        channelRefreshMessage.textContent !== message
      )
        channelRefreshMessage.textContent = message;
    } finally {
      channelRefreshLoading = false;
      watchSync();
    }
  }

  function addChannelRow(channel) {
    const viewers = el("td", { class: "adm-viewers", role: "cell" });
    const status = el("p", { class: "adm-status" });
    const syncError = el("p", { class: "adm-record-error" });
    const sync = button("Sync now", {
      onclick: async () => {
        row.syncPending = true;
        await action(sync, channels, async () => {
          await api(`/api/channels/${channel.id}/sync`, "POST");
          if (!active) return;
          channelVersion++;
          showChannelStatus(row, { ...row.channel, last_sync: 0 });
          orderChannels();
          watchSync();
          notify(`Sync queued for ${row.channel.name}.`);
        });
        row.syncPending = false;
        if (active) showChannelStatus(row, row.channel);
      },
    });
    const editorCell = el("td", {
      colspan: sortHeaders.length + 1,
      role: "cell",
    });
    const editor = el(
      "tr",
      {
        class: "adm-channel-editor",
        id: `adm-channel-access-${channel.id}`,
        role: "row",
        hidden: true,
      },
      editorCell,
    );
    const edit = button("Edit access", {
      "aria-label": `Edit access for ${channel.name}`,
      "aria-controls": editor.id,
      "aria-expanded": "false",
      onclick: () => {
        if (editor.hidden) openAccess();
        else closeAccess();
      },
    });
    const name = el("span");
    const row = {
      name,
      viewers,
      status,
      error: syncError,
      indexStatus: el("p", { class: "adm-status" }),
      indexError: el("p", { class: "adm-record-error" }),
      sync,
      edit,
      syncPending: false,
    };
    let access;

    function closeAccess() {
      const focused = document.activeElement;
      const restoreFocus =
        editor.contains(focused) || focused === document.body;
      pickers.delete(access);
      access = undefined;
      editor.hidden = true;
      editorCell.replaceChildren();
      edit.setAttribute("aria-expanded", "false");
      if (!channels.node.hidden && restoreFocus) edit.focus();
    }

    function openAccess() {
      const picker = assignments(row.channel.user_ids);
      access = picker;
      const cancel = button("Cancel", {
        "aria-label": `Cancel access edits for ${row.channel.name}`,
        onclick: closeAccess,
      });
      const fields = el(
        "fieldset",
        { class: "adm-form-fields" },
        picker.node,
        el(
          "div",
          { class: "adm-actions" },
          button("Save access", {
            type: "submit",
            "aria-label": `Save access for ${row.channel.name}`,
          }),
          cancel,
        ),
      );
      editorCell.append(
        el(
          "form",
          {
            "aria-label": `Viewer access for ${row.channel.name}`,
            onsubmit: async (event) => {
              event.preventDefault();
              const user_ids = picker.ids();
              let saved = false;
              edit.disabled = true;
              await action(fields, channels, async () => {
                const result = await api(`/api/channels/${channel.id}`, "PUT", {
                  user_ids,
                });
                if (!active) return;
                channelVersion++;
                showChannelStatus(row, result.channel);
                orderChannels();
                watchSync();
                void queue.refresh();
                saved = true;
                notify(`Viewer access saved for ${row.channel.name}.`);
              });
              edit.disabled = false;
              if (saved) closeAccess();
            },
          },
          fields,
        ),
      );
      editor.hidden = false;
      edit.setAttribute("aria-expanded", "true");
      (picker.options.querySelector("input") ?? cancel).focus();
    }

    row.group = el(
      "tbody",
      { role: "rowgroup" },
      el(
        "tr",
        { class: "adm-channel", role: "row" },
        el(
          "th",
          { scope: "row", role: "rowheader" },
          name,
          el("small", { class: "adm-id" }, channel.youtube_id),
        ),
        viewers,
        el("td", { class: "adm-sync", role: "cell" }, status, syncError),
        el(
          "td",
          { class: "adm-index", role: "cell" },
          row.indexStatus,
          row.indexError,
        ),
        el(
          "td",
          { class: "adm-channel-actions", role: "cell" },
          el("div", { class: "adm-actions" }, sync, edit),
        ),
      ),
      editor,
    );
    showChannelStatus(row, channel);
    channelTable.append(row.group);
    channelRows.set(channel.id, row);
    channelOrder.push(row);
    if (channelRows.size === 1) {
      channelEmpty.hidden = true;
      channelWrap.hidden = false;
    }
  }

  function mountChannels() {
    const source = el("input", {
      name: "source",
      type: "text",
      placeholder: "@handle",
      spellcheck: "false",
      required: true,
      "aria-describedby": "adm-channel-source-help",
    });
    const access = assignments([], true);
    const fields = el(
      "fieldset",
      { class: "adm-form-fields" },
      field("YouTube channel", source),
      el(
        "p",
        { id: "adm-channel-source-help", class: "adm-hint" },
        "Enter a channel handle, channel ID, or YouTube channel URL.",
      ),
      access.node,
      el(
        "div",
        { class: "adm-actions" },
        button("Add channel", { type: "submit", class: "primary" }),
      ),
    );
    const form = el(
      "form",
      {
        class: "adm-inset",
        onsubmit: (event) => {
          event.preventDefault();
          const value = source.value.trim();
          if (!value) {
            channels.message.textContent = "Enter a YouTube channel.";
            source.focus();
            return;
          }
          const user_ids = access.ids();
          if (!user_ids.length) {
            channels.message.textContent =
              "Select at least one account for the new channel.";
            access.options.querySelector("input")?.focus();
            return;
          }
          void action(fields, channels, async () => {
            const result = await api("/api/channels", "POST", {
              source: value,
              user_ids,
            });
            if (!active) return;
            addChannelRow(result.channel);
            orderChannels();
            source.value = "";
            populatePicker(access, []);
            watchSync();
            void queue.refresh();
            notify(`${result.channel.name} added to your channels.`);
          });
        },
      },
      el("h3", {}, "Add a channel"),
      fields,
    );
    channels.body.replaceChildren(
      form,
      el("div", { class: "adm-subhead" }, channelHeading),
      channelRefreshMessage,
      channelEmpty,
      channelWrap,
    );
  }

  function showAccount(account) {
    roster.set(account.id, account);
    const row = accountRows.get(account.id);
    if (row) {
      row.name.textContent = account.username;
      row.role.textContent = roleName(account.role);
      row.username.value = account.username;
      row.select.value = account.role;
    } else {
      addAccountRow(account);
    }
    refreshPickers();
    for (const row of channelRows.values()) {
      if (row.channel.user_ids.includes(account.id)) showChannelViewers(row);
    }
    if (sortColumn === "viewers") orderChannels();
  }

  function addAccountRow(account) {
    const own = account.id === user.id;
    const path = `/api/users/${account.id}`;
    const name = el("strong", {}, account.username);
    const role = el("span", { class: "adm-badge" }, roleName(account.role));
    const profileName = username(account.username);
    const profileRole = roleSelect(account.role);
    const profileFields = el(
      "fieldset",
      { class: "adm-form-fields" },
      el("legend", {}, "Profile"),
      field("Username", profileName),
      own
        ? el(
            "p",
            { class: "adm-hint" },
            "You can’t change the role of the account you’re signed in to.",
          )
        : field("Role", profileRole),
      el(
        "div",
        { class: "adm-actions" },
        button("Save profile", { type: "submit" }),
      ),
    );
    const profile = el(
      "form",
      {
        onsubmit: (event) => {
          event.preventDefault();
          const payload = { username: profileName.value.trim() };
          if (!own) payload.role = profileRole.value;
          void action(editor, accounts, async () => {
            const result = await api(path, "PATCH", payload);
            if (!active) return;
            if (own) {
              location.reload();
              return;
            }
            showAccount(result.user);
            notify(`Profile saved for ${result.user.username}.`);
          });
        },
      },
      profileFields,
    );
    const newPassword = password();
    const resetFields = el(
      "fieldset",
      { class: "adm-form-fields" },
      el("legend", {}, "Reset password"),
      field("New password", newPassword),
      el("p", { class: "adm-hint" }, "Use 8–128 characters."),
      el(
        "div",
        { class: "adm-actions" },
        button("Reset password", { type: "submit" }),
      ),
    );
    const reset = el(
      "form",
      {
        onsubmit: (event) => {
          event.preventDefault();
          const payload = { password: newPassword.value };
          void action(editor, accounts, async () => {
            await api(path, "PATCH", payload);
            if (!active) return;
            reset.reset();
            if (own) {
              location.reload();
              return;
            }
            notify(`Password reset for ${roster.get(account.id).username}.`);
          });
        },
      },
      resetFields,
    );
    const remove = button("Delete account", {
      onclick: async () => {
        const target = roster.get(account.id).username;
        if (
          !(await ask(
            `Delete ${target}?`,
            "This permanently removes the account, its channel assignments, and its watch history. Shared channels and videos are kept.",
            "Delete account",
          ))
        )
          return;
        await action(editor, accounts, async () => {
          await api(path, "DELETE");
          if (!active) return;
          const next =
            record.nextElementSibling ?? record.previousElementSibling;
          const focused = document.activeElement;
          const restoreFocus =
            record.contains(focused) || focused === document.body;
          record.remove();
          accountRows.delete(account.id);
          roster.delete(account.id);
          accountEmpty.hidden = accountRows.size !== 0;
          refreshPickers();
          channelVersion++;
          for (const row of channelRows.values()) {
            if (row.channel.user_ids.includes(account.id)) {
              showChannelStatus(row, {
                ...row.channel,
                user_ids: row.channel.user_ids.filter(
                  (id) => id !== account.id,
                ),
              });
            }
          }
          orderChannels();
          watchSync();
          void queue.refresh();
          if (!accounts.node.hidden && restoreFocus)
            (next?.querySelector("summary") ?? accounts.node).focus();
          notify(`${target} deleted.`);
        });
      },
    });
    const editor = el(
      "fieldset",
      { "aria-label": "Account settings" },
      el("div", { class: "adm-account-edit" }, profile, reset),
      own ? null : el("div", { class: "adm-account-remove" }, remove),
    );
    const record = el(
      "details",
      { class: "adm-record adm-account" },
      el(
        "summary",
        {},
        name,
        role,
        own ? el("span", { class: "adm-hint" }, "You") : null,
      ),
      editor,
    );
    accountRows.set(account.id, {
      name,
      role,
      username: profileName,
      select: profileRole,
    });
    accountList.append(record);
    accountEmpty.hidden = true;
  }

  function mountAccounts() {
    const newName = username();
    const newPassword = password();
    const role = roleSelect("kid");
    const fields = el(
      "fieldset",
      { class: "adm-form-fields" },
      el(
        "div",
        { class: "adm-form-grid" },
        field("Username", newName),
        field("Password", newPassword),
        field("Role", role),
      ),
      el(
        "p",
        { class: "adm-hint" },
        "Usernames can be 1–40 characters; passwords must be 8–128 characters.",
      ),
      el(
        "div",
        { class: "adm-actions" },
        button("Create account", { type: "submit", class: "primary" }),
      ),
    );
    const form = el(
      "form",
      {
        class: "adm-inset",
        onsubmit: (event) => {
          event.preventDefault();
          const payload = {
            username: newName.value.trim(),
            password: newPassword.value,
            role: role.value,
          };
          void action(fields, accounts, async () => {
            const result = await api("/api/users", "POST", payload);
            if (!active) return;
            showAccount(result.user);
            form.reset();
            notify(`${result.user.username} can now sign in.`);
          });
        },
      },
      el("h3", {}, "Create an account"),
      fields,
    );
    accounts.body.replaceChildren(
      form,
      el("div", { class: "adm-subhead" }, el("h3", {}, "Family accounts")),
      accountList,
    );
  }

  let managementLoading = false;
  async function loadManagement() {
    if (managementLoading) return;
    managementLoading = true;
    const areas = [channels, accounts];
    const retryArea = areas.find((area) =>
      area.body.contains(document.activeElement),
    );
    for (const area of areas) {
      area.message.textContent = "";
      area.body.replaceChildren(
        el("p", { class: "adm-empty", role: "status" }, "Loading…"),
      );
    }
    try {
      const [users, result] = await Promise.all([
        api("/api/users"),
        api("/api/channels"),
      ]);
      if (!active) return;
      for (const account of users.users) {
        roster.set(account.id, account);
        addAccountRow(account);
      }
      for (const channel of result.channels) addChannelRow(channel);
      orderChannels();
      mountChannels();
      mountAccounts();
      watchSync();
    } catch (error) {
      reportError("render", "unknown", error);
      if (!active) return;
      for (const area of areas) {
        area.message.textContent = error.message;
        area.body.replaceChildren(
          el(
            "div",
            { class: "adm-inset" },
            button("Try again", { onclick: loadManagement }),
          ),
        );
      }
    } finally {
      managementLoading = false;
      if (
        active &&
        retryArea &&
        !retryArea.node.hidden &&
        document.activeElement === document.body
      )
        retryArea.body.querySelector("input, button")?.focus();
    }
  }

  const metrics = el("dl", { class: "adm-metrics" });
  const storageList = el("ul", {
    class: "adm-storage-list",
    role: "list",
    "aria-label": "Videos, oldest first",
  });
  const storageEmpty = el(
    "p",
    { class: "adm-empty" },
    "No videos to manage yet.",
  );
  const selectionSummary = el("p", { class: "adm-selection", role: "status" });
  const oldestCount = el("input", {
    type: "number",
    min: 1,
    step: 1,
    value: 5,
    required: true,
  });
  const selected = new Set();
  const videoRows = new Map();
  let storageLoading = false;
  let storageDeleting = false;
  let storageRetrying = false;
  const deleteVideos = button("Delete selected", {
    class: "primary",
    onclick: async () => {
      if (
        !selected.size ||
        storageLoading ||
        storageDeleting ||
        storageRetrying
      )
        return;
      const ids = [...selected];
      const bytes = selectedBytes();
      const count = `${ids.length} ${ids.length === 1 ? "video" : "videos"}`;
      if (
        !(await ask(
          `Delete ${count}?`,
          `This deletes ${size(bytes)} of video files from the server and removes these videos from every viewer’s library and the Jellyfin export. They won’t be downloaded again.`,
          `Delete ${count}`,
        ))
      )
        return;
      storageDeleting = true;
      updateStorageChecks();
      updateSelection();
      updateRetryActions();
      await action(deleteVideos, storage, async () => {
        await api("/api/storage/delete", "POST", { ids });
        if (!active) return;
        for (const id of ids) {
          selected.delete(id);
          videoRows.get(id)?.node.remove();
          videoRows.delete(id);
        }
        updateSelection();
        storageEmpty.hidden = videoRows.size > 0;
        notify(`Deleted ${count}.`);
      });
      if (active) {
        // The server can delete some files before returning an error.
        void queue.refresh();
        await loadStorage({ keepMessage: true });
      }
      storageDeleting = false;
      if (active) {
        updateStorageChecks();
        updateSelection();
        updateRetryActions();
        if (
          !storage.node.hidden &&
          (document.activeElement === document.body ||
            (deleteVideos.disabled && document.activeElement === deleteVideos))
        )
          refreshStorage.focus();
      }
    },
  });
  const clearSelection = button("Clear selection", {
    onclick: () => {
      for (const id of selected) videoRows.get(id).check.checked = false;
      selected.clear();
      updateSelection();
      oldestCount.focus();
    },
  });
  const refreshStorage = button("Refresh usage", {
    onclick: () => loadStorage(),
  });
  const previewOldest = button("Preview oldest", { type: "submit" });
  const preview = el(
    "form",
    {
      class: "adm-preview",
      onsubmit: (event) => {
        event.preventDefault();
        let remaining = oldestCount.valueAsNumber;
        selected.clear();
        for (const [id, row] of videoRows) {
          row.check.checked = row.deletable && remaining-- > 0;
          if (row.check.checked) selected.add(id);
        }
        updateSelection();
      },
    },
    field("Oldest videos to select", oldestCount),
    previewOldest,
  );
  const storageControls = el(
    "div",
    { class: "adm-storage-tools adm-inset" },
    el(
      "div",
      {},
      el("h3", {}, "Review videos"),
      el(
        "p",
        { class: "adm-hint" },
        "Choose individual videos or preview the oldest by publish date. Videos downloading now cannot be deleted. Nothing is deleted until you confirm.",
      ),
    ),
    preview,
    el("div", { class: "adm-actions" }, clearSelection, deleteVideos),
    selectionSummary,
  );

  function selectedBytes() {
    let bytes = 0;
    for (const id of selected) bytes += videoRows.get(id).bytes;
    return bytes;
  }

  function updateSelection() {
    const count = selected.size;
    const text = count
      ? `${count} selected · ${size(selectedBytes())}`
      : "No videos selected.";
    if (selectionSummary.textContent !== text)
      selectionSummary.textContent = text;
    clearSelection.disabled = !count || storageDeleting;
    refreshStorage.disabled =
      storageLoading || storageDeleting || storageRetrying;
    deleteVideos.disabled = !count || refreshStorage.disabled;
    oldestCount.disabled = videoRows.size === 0 || storageDeleting;
    previewOldest.disabled = oldestCount.disabled;
  }

  function updateStorageChecks() {
    for (const row of videoRows.values())
      row.check.disabled = !row.deletable || storageDeleting;
  }

  function updateRetryActions() {
    const disabled = storageLoading || storageDeleting || storageRetrying;
    for (const retry of storageList.querySelectorAll(".adm-video-retry"))
      retry.disabled = disabled;
  }

  function storageStatus(video, check) {
    const status = el(
      "span",
      { class: "adm-badge" },
      storageLabels[video.status] ?? video.status,
    );
    const error = video.error
      ? el("p", { class: "adm-record-error" }, video.error)
      : null;
    const retry =
      video.status === "failed"
        ? button("Retry download", {
            class: "adm-video-retry",
            "aria-label": `Retry download: ${video.title}`,
            onclick: async () => {
              if (storageLoading || storageDeleting || storageRetrying) return;
              const focused = document.activeElement === retry;
              let queued = false;
              storageRetrying = true;
              await action(retry, storage, async () => {
                updateSelection();
                updateRetryActions();
                const result = await api("/api/storage/retry", "POST", {
                  video_id: video.id,
                });
                if (!active) return;
                queued = true;
                status.textContent = storageLabels[result.status];
                error?.remove();
                if (
                  focused &&
                  !storage.node.hidden &&
                  (document.activeElement === retry ||
                    document.activeElement === document.body)
                ) {
                  check.focus({ preventScroll: true });
                }
                retry.remove();
                notify(`Download queued: ${video.title}`);
                void queue.refresh();
              });
              storageRetrying = false;
              if (active) {
                updateSelection();
                updateRetryActions();
                if (!queued) await loadStorage({ keepMessage: true });
              }
            },
          })
        : null;
    return el("div", { class: "adm-video-status" }, status, error, retry);
  }

  function paintStorage(data, previousFocus) {
    metrics.replaceChildren(
      ...[
        ["Video files", data.used],
        ["Free on disk", data.free],
        ["Disk capacity", data.total],
      ].map(([label, bytes]) =>
        el("div", {}, el("dt", {}, label), el("dd", {}, size(bytes))),
      ),
    );
    const focused =
      document.activeElement === document.body
        ? previousFocus
        : document.activeElement;
    let focusId;
    let focusRetry;
    if (storageList.contains(focused)) {
      for (const [id, row] of videoRows) {
        if (row.node.contains(focused)) {
          focusId = id;
          focusRetry = focused !== row.check;
          break;
        }
      }
    }
    videoRows.clear();
    data.videos.sort(
      (a, b) =>
        (a.published || Infinity) - (b.published || Infinity) ||
        a.id.localeCompare(b.id),
    );
    const rows = document.createDocumentFragment();
    for (const video of data.videos) {
      const deletable = video.status !== "downloading";
      if (!deletable) selected.delete(video.id);
      const check = el("input", {
        type: "checkbox",
        checked: selected.has(video.id),
        disabled: !deletable || storageDeleting,
        onchange: () => {
          if (check.checked) selected.add(video.id);
          else selected.delete(video.id);
          updateSelection();
        },
      });
      const node = el(
        "li",
        { class: "adm-storage-row" },
        el(
          "label",
          { class: "adm-check" },
          check,
          el(
            "span",
            {},
            el("strong", {}, video.title),
            el("small", {}, video.channel_name),
          ),
        ),
        el(
          "div",
          { class: "adm-video-date" },
          video.published
            ? timestamp(video.published, dateFormat)
            : "Unknown date",
        ),
        el("div", { class: "adm-video-size" }, size(video.bytes)),
        storageStatus(video, check),
      );
      videoRows.set(video.id, { check, bytes: video.bytes, node, deletable });
      rows.append(node);
    }
    storageList.replaceChildren(rows);
    for (const id of selected) if (!videoRows.has(id)) selected.delete(id);
    storageEmpty.hidden = videoRows.size > 0;
    updateSelection();
    if (focusId !== undefined && !storage.node.hidden) {
      const row = videoRows.get(focusId);
      const target =
        (focusRetry && row?.node.querySelector(".adm-video-retry")) ||
        (row?.deletable && row.check) ||
        storage.node;
      target.focus({ preventScroll: true });
    }
  }

  async function loadStorage({ keepMessage = false } = {}) {
    if (storageLoading || storageRetrying) return;
    storageLoading = true;
    const initial = !metrics.isConnected;
    if (!keepMessage) storage.message.textContent = "";
    const previousFocus = document.activeElement;
    const focusRefresh =
      previousFocus === refreshStorage ||
      (initial && storage.body.contains(previousFocus));
    if (initial)
      storage.body.replaceChildren(
        el("p", { class: "adm-empty", role: "status" }, "Loading storage…"),
      );
    updateSelection();
    updateRetryActions();
    refreshStorage.setAttribute("aria-busy", "true");
    try {
      const result = await api("/api/storage");
      if (!active) return;
      paintStorage(result, previousFocus);
      if (initial)
        storage.body.replaceChildren(
          metrics,
          el("div", { class: "adm-inset adm-refresh" }, refreshStorage),
          storageControls,
          storageEmpty,
          storageList,
        );
    } catch (error) {
      reportError("render", "unknown", error);
      if (!active) return;
      const message = `Could not refresh storage. ${error.message}`;
      storage.message.textContent =
        keepMessage && storage.message.textContent
          ? `${storage.message.textContent} ${message}`
          : message;
      if (initial)
        storage.body.replaceChildren(
          el(
            "div",
            { class: "adm-inset" },
            button("Try again", { onclick: () => loadStorage() }),
          ),
        );
    } finally {
      storageLoading = false;
      refreshStorage.removeAttribute("aria-busy");
      if (active) {
        updateSelection();
        updateRetryActions();
        if (!storage.node.hidden && document.activeElement === document.body) {
          if (focusRefresh)
            (refreshStorage.isConnected
              ? refreshStorage
              : storage.body.querySelector("button")
            ).focus();
          else if (storageList.contains(previousFocus))
            previousFocus.focus({ preventScroll: true });
        }
      }
    }
  }

  adminViews.set(root, {
    sections,
    dialog,
    refreshQueue: queue.refresh,
    refreshStorage: loadStorage,
  });
  selectAdminTab(root, adminTabId(location.hash.slice(1)) ?? "channels");
  document.addEventListener("visibilitychange", watchSync);
  void loadManagement();
  void queue.refresh();
  return () => {
    active = false;
    adminViews.delete(root);
    queue.dispose();
    clearTimeout(syncTimer);
    document.removeEventListener("visibilitychange", watchSync);
    if (dialog.open) dialog.close();
  };
}
