import { api, el, notify, reportError } from "./api.js";

const numberFormat = new Intl.NumberFormat();
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const pollInterval = 4_000;
const statuses = {
  available: "Available to download",
  ready: "In your Library",
  pending: "Download queued",
  retrying: "Retrying download…",
  downloading: "Downloading…",
  failed: "Download failed",
  deleted: "Removed from the Library",
};

function videoKey({ channel_id, id }) {
  return `${channel_id}:${id}`;
}

function canDownload(status) {
  return status === "available" || status === "failed";
}

function applyDownload(video, status) {
  // A search may already have seen the worker advance this download.
  if (
    canDownload(video.status) ||
    (status === "ready" && video.status !== "deleted")
  ) {
    video.status = status;
    video.error = null;
  }
}

function videoCard(video, download) {
  const image = el("img", {
    alt: "",
    loading: "lazy",
    decoding: "async",
    width: 320,
    height: 180,
    src: `https://i.ytimg.com/vi/${encodeURIComponent(video.id)}/mqdefault.jpg`,
    onerror: () => image.remove(),
  });
  const title = el("h2", { class: "discover-card-title" });
  const channel = el("span");
  const date = el("time");
  const status = el("p", { class: "discover-card-status", tabindex: -1 });
  const error = el("p", { class: "discover-error" });
  const actions = el("div", { class: "discover-card-actions" });
  const node = el(
    "li",
    { class: "discover-card" },
    el(
      "div",
      { class: "discover-thumbnail", "aria-hidden": "true" },
      el("span", {}, "▶"),
      image,
    ),
    el(
      "div",
      { class: "discover-card-body" },
      title,
      el("p", { class: "discover-card-meta" }, channel, date),
      status,
      error,
      actions,
    ),
  );
  let action;
  let actionType;
  let current;

  function update(record, submitting, requestError) {
    if (record.title !== current?.title) title.textContent = record.title;
    if (record.channel_name !== current?.channel_name)
      channel.textContent = record.channel_name;
    if (record.published !== current?.published) {
      date.hidden = !record.published;
      if (record.published) {
        const published = new Date(record.published * 1000);
        date.dateTime = published.toISOString();
        date.textContent = dateFormat.format(published);
      }
    }
    current = record;
    const downloadable = canDownload(record.status);
    const label =
      downloadable && submitting
        ? "Requesting download…"
        : statuses[record.status];
    if (status.textContent !== label) status.textContent = label;
    status.dataset.status = record.status;
    const message = (downloadable && requestError) || record.error || "";
    if (error.textContent !== message) error.textContent = message;
    error.hidden = !message;

    const type =
      record.status === "ready" ? "link" : downloadable ? "button" : null;
    if (type !== actionType) {
      const focused = action && document.activeElement === action;
      actionType = type;
      action =
        type === "link"
          ? el("a", { href: "#library" }, "Open Library")
          : type === "button"
            ? el("button", { type: "button", onclick: () => download(current) })
            : null;
      actions.replaceChildren();
      if (action) actions.append(action);
      actions.hidden = !action;
      if (focused) (action || status).focus({ preventScroll: true });
    }
    if (type === "button") {
      const label = record.status === "failed" ? "Retry download" : "Download";
      if (action.textContent !== label) action.textContent = label;
      action.setAttribute("aria-label", `${label}: ${record.title}`);
      action.setAttribute("aria-disabled", String(submitting));
    } else if (type === "link") {
      action.setAttribute("aria-label", `Open Library for ${record.title}`);
    }
  }

  return { node, update };
}

export async function renderDiscover(root, user) {
  const { channels } = await api("/api/discover", "GET", undefined, user.id);
  if (!Array.isArray(channels))
    throw new Error("Could not load your assigned channels.");
  if (!root.isConnected) return;

  const heading = el(
    "h1",
    { id: "discover-results-heading", tabindex: -1 },
    "Uploads",
  );
  const bar = el("div", { class: "discover-results-heading" }, heading);
  const results = el(
    "section",
    { class: "discover-results", "aria-labelledby": heading.id },
    el("p", { class: "eyebrow discover-index" }, "// Upload archive"),
    bar,
  );
  root.replaceChildren(results);
  if (!channels.length) {
    results.append(
      el(
        "section",
        { class: "panel discover-empty" },
        el("h2", {}, "No assigned channels"),
        el(
          "p",
          {},
          "You can browse uploads once an admin shares a channel with your account.",
        ),
        el("a", { href: "#library" }, "Back to Library"),
      ),
    );
    return;
  }

  const channel = el(
    "select",
    {
      id: "discover-channel",
      "aria-label": "Channel",
      onchange: browseChannel,
    },
    el("option", { value: "" }, "All assigned channels"),
    ...channels.map(({ id, name }) => el("option", { value: id }, name)),
  );
  const count = el("p", { class: "discover-count" });
  bar.append(channel, count);
  const message = el("p", { class: "discover-message", hidden: true });
  const summary = el("div", {
    class: "visually-hidden",
    role: "status",
    "aria-atomic": "true",
  });
  const requestError = el("p", { class: "discover-error", role: "alert" });
  const retrySearch = el("button", { type: "button" }, "Try again");
  const searchFailure = el(
    "div",
    { class: "panel discover-notice", hidden: true },
    requestError,
    retrySearch,
  );
  const indexErrors = el("ul", { class: "discover-index-errors" });
  const retryIndex = el("button", { type: "button" }, "Retry failed channels");
  const indexFailure = el(
    "div",
    { class: "panel discover-notice", hidden: true },
    el("h2", {}, "Some uploads may be missing"),
    el("p", {}, "Algonope could not check these channels for uploads:"),
    indexErrors,
    retryIndex,
  );
  const grid = el("ul", { class: "discover-grid", role: "list", hidden: true });
  const previous = el(
    "button",
    {
      type: "button",
      "aria-label": "Previous page",
      onclick: () => goToPage(result.page - 1),
    },
    "Previous",
  );
  const next = el(
    "button",
    {
      type: "button",
      "aria-label": "Next page",
      onclick: () => goToPage(result.page + 1),
    },
    "Next",
  );
  const pageLabel = el("p", { id: "discover-page-label" });
  const jumpPage = el("input", {
    id: "discover-jump-page",
    type: "number",
    inputmode: "numeric",
    min: 1,
    step: 1,
    required: true,
    "aria-describedby": pageLabel.id,
  });
  const paging = el(
    "nav",
    { class: "discover-paging", "aria-label": "Upload pages", hidden: true },
    previous,
    pageLabel,
    next,
    el(
      "form",
      {
        class: "discover-page-jump",
        onsubmit: (event) => {
          event.preventDefault();
          goToPage(jumpPage.valueAsNumber);
        },
      },
      el("label", { for: jumpPage.id }, "Go to page"),
      jumpPage,
      el("button", { type: "submit" }, "Go"),
    ),
  );
  results.append(summary, searchFailure, indexFailure, message, grid, paging);

  let disposed = false;
  let activeSearch;
  let request;
  let result;
  let shownErrors = [];
  let timer;
  let revision = 0;
  const cards = new Map();
  const submissions = new Set();
  const downloadErrors = new Map();
  const laterDownloads = new Map();
  const isActive = () => !disposed && root.isConnected;

  function setMessage(text, totalText = "") {
    message.hidden = !text;
    if (message.textContent !== text) message.textContent = text;
    if (count.textContent !== totalText) count.textContent = totalText;
    const announcement =
      text && totalText ? `${text} ${totalText}` : text || totalText;
    if (summary.textContent !== announcement)
      summary.textContent = announcement;
  }

  function schedulePoll() {
    clearTimeout(timer);
    if (!isActive() || document.hidden || request || !result) return;
    if (
      result.indexing ||
      result.videos.some(
        ({ status }) =>
          status === "pending" ||
          status === "retrying" ||
          status === "downloading",
      )
    ) {
      timer = setTimeout(
        () => void search(activeSearch, { poll: true }),
        pollInterval,
      );
    }
  }

  function showCard(video) {
    const key = videoKey(video);
    let card = cards.get(key);
    if (!card) {
      card = videoCard(video, download);
      cards.set(key, card);
    }
    if (!canDownload(video.status)) downloadErrors.delete(key);
    card.update(video, submissions.has(key), downloadErrors.get(key));
    return card.node;
  }

  function showResults() {
    const { videos, indexing, errors, page, page_size: size, total } = result;
    const kept = new Set();
    let cursor = grid.firstChild;
    for (const video of videos) {
      const node = showCard(video);
      kept.add(videoKey(video));
      if (node === cursor) cursor = cursor.nextSibling;
      else {
        const focused = node.contains(document.activeElement)
          ? document.activeElement
          : null;
        grid.insertBefore(node, cursor);
        focused?.focus({ preventScroll: true });
      }
    }
    for (const [key, card] of cards) {
      if (!kept.has(key)) {
        if (card.node.contains(document.activeElement))
          heading.focus({ preventScroll: true });
        card.node.remove();
        cards.delete(key);
      }
    }
    grid.hidden = !videos.length;

    if (
      shownErrors.length !== errors.length ||
      errors.some(
        ({ channel_id, name, error }, i) =>
          channel_id !== shownErrors[i].channel_id ||
          name !== shownErrors[i].name ||
          error !== shownErrors[i].error,
      )
    ) {
      indexErrors.replaceChildren(
        ...errors.map(({ name, error }) =>
          el(
            "li",
            {},
            el("strong", {}, name),
            ` — ${error || "Uploads could not be checked."}`,
          ),
        ),
      );
      shownErrors = errors;
    }
    if (!errors.length && indexFailure.contains(document.activeElement))
      heading.focus({ preventScroll: true });
    indexFailure.hidden = !errors.length;
    if (indexing) {
      setMessage(
        videos.length
          ? "Checking channels for uploads. The list may change as they come in."
          : "Checking channels for uploads. Results will appear here.",
        videos.length ? `${numberFormat.format(total)} found so far` : "",
      );
    } else {
      const found =
        total === 1 ? "1 upload" : `${numberFormat.format(total)} uploads`;
      const totalText = videos.length
        ? `${numberFormat.format((page - 1) * size + 1)}–${numberFormat.format((page - 1) * size + videos.length)} of ${found}`
        : "";
      setMessage(
        videos.length
          ? ""
          : errors.length
            ? "No results from the channels checked so far."
            : channel.options.length === 1
              ? "No assigned channels."
              : "No uploads found for this selection.",
        totalText,
      );
    }
    const pages = Math.max(1, Math.ceil(total / size));
    const focused = document.activeElement;
    if (
      (page <= 1 && focused === previous) ||
      (page >= pages && focused === next) ||
      (pages <= 1 && paging.contains(focused))
    )
      heading.focus({ preventScroll: true });
    previous.disabled = page <= 1;
    next.disabled = page >= pages;
    jumpPage.max = pages;
    const label = `Page ${numberFormat.format(page)} of ${numberFormat.format(pages)}`;
    if (pageLabel.textContent !== label) pageLabel.textContent = label;
    paging.hidden = pages <= 1;
  }

  function browseChannel() {
    void search(
      {
        query: "",
        channel_id: channel.value ? Number(channel.value) : null,
        page: 1,
      },
      { reveal: false },
    );
  }

  async function search(
    filters,
    {
      poll = false,
      refresh = false,
      keep = refresh || poll,
      reveal = !poll,
    } = {},
  ) {
    clearTimeout(timer);
    const token = {};
    request = token;
    activeSearch = filters;
    const startedAt = revision;
    retryIndex.disabled = refresh;
    if (!poll) {
      if (reveal) revealResults();
      searchFailure.hidden = true;
      if (!keep) {
        grid.hidden = paging.hidden = indexFailure.hidden = true;
        jumpPage.value = "";
        grid.replaceChildren();
        cards.clear();
        downloadErrors.clear();
        result = null;
      }
      setMessage(
        refresh ? "Retrying channel uploads…" : "Looking for uploads…",
      );
    }
    try {
      const next = await api(
        "/api/discover/search",
        "POST",
        refresh ? { ...filters, refresh: true } : filters,
        user.id,
      );
      if (!isActive() || request !== token) return;
      if (
        !Array.isArray(next.videos) ||
        !Array.isArray(next.errors) ||
        !next.page_size
      )
        throw new Error("Could not read the upload results.");
      const lastPage = Math.max(1, Math.ceil(next.total / next.page_size));
      if (next.page > lastPage) {
        void search(
          { ...filters, page: lastPage },
          { poll, keep, reveal: false },
        );
        return;
      }
      // A search that started before a download was queued may still say it is available.
      for (const [key, update] of laterDownloads) {
        if (update.revision <= startedAt) laterDownloads.delete(key);
      }
      for (const video of next.videos) {
        const update = laterDownloads.get(videoKey(video));
        if (update) applyDownload(video, update.status);
      }
      result = next;
      activeSearch = { ...filters, page: next.page };
      if (searchFailure.contains(document.activeElement))
        heading.focus({ preventScroll: true });
      searchFailure.hidden = true;
      showResults();
    } catch (error) {
      if (!isActive() || request !== token) return;
      if (error.status === 404 && filters.channel_id !== null) {
        if (
          results.contains(document.activeElement) &&
          document.activeElement !== channel
        )
          heading.focus({ preventScroll: true });
        channel.querySelector(`option[value="${filters.channel_id}"]`).remove();
        channel.value = "";
        notify("That channel is no longer assigned to your account.");
        browseChannel();
        return;
      }
      reportError("render", "unknown", error);
      if (requestError.textContent !== error.message)
        requestError.textContent = error.message;
      retrySearch.onclick = () => {
        void search(filters, { refresh, keep: Boolean(result) });
      };
      searchFailure.hidden = false;
      setMessage(
        result
          ? "Showing the last results received."
          : "Could not load uploads.",
      );
    } finally {
      if (request === token) {
        request = undefined;
        if (isActive()) {
          retryIndex.disabled = false;
          schedulePoll();
        }
      }
    }
  }

  async function download(video) {
    const key = videoKey(video);
    if (submissions.has(key)) return;
    submissions.add(key);
    downloadErrors.delete(key);
    showCard(video);
    let status;
    let stale = false;
    try {
      ({ status } = await api(
        "/api/discover/download",
        "POST",
        { channel_id: video.channel_id, video_id: video.id },
        user.id,
      ));
      if (!isActive()) return;
      laterDownloads.set(key, { status, revision: ++revision });
    } catch (error) {
      if (!isActive()) return;
      reportError("render", "unknown", error);
      downloadErrors.set(key, error.message);
      stale = error.status === 404 || error.status === 409;
      notify("Could not request the download.");
    } finally {
      submissions.delete(key);
      if (isActive()) {
        const visible = result?.videos.find((item) => videoKey(item) === key);
        if (visible) {
          if (status) applyDownload(visible, status);
          showCard(visible);
        }
        if (status)
          notify(`${statuses[visible?.status ?? status]}: ${video.title}`);
        if (stale && visible && !request)
          void search(activeSearch, { poll: true });
        else schedulePoll();
      }
    }
  }

  function revealResults() {
    heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: "start" });
  }

  function goToPage(page) {
    if (page === result.page) revealResults();
    else void search({ ...activeSearch, page });
  }

  retryIndex.addEventListener("click", () => {
    heading.focus({ preventScroll: true });
    void search(activeSearch, { refresh: true });
  });
  document.addEventListener("visibilitychange", schedulePoll);
  browseChannel();
  return () => {
    disposed = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", schedulePoll);
  };
}
