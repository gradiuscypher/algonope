import {
  api,
  el,
  mediaErrorCode,
  notify,
  reportError,
  saveProgress,
} from "./api.js";
import { attachCast } from "./cast.js";

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const numberFormat = new Intl.NumberFormat();
const saveInterval = 10_000;
const playbackRates = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
const maxPlaybackRate = playbackRates.at(-1);
const speedSaveFailure = "Could not save playback speed for this channel.";

function validPlaybackRate(rate) {
  return typeof rate === "number" && rate >= 0.25 && rate <= maxPlaybackRate;
}

function rateOption(rate) {
  return el("option", { value: rate }, `${rate}×`);
}

function videoPath(record) {
  return `/api/videos/${encodeURIComponent(record.id)}`;
}

function playErrorCode(error) {
  return error?.name === "NotSupportedError" ? "unsupported" : "unknown";
}

function timeLabel(seconds) {
  const time = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(time / 3600);
  const minutes = Math.floor(time / 60) % 60;
  const remainder = String(time % 60).padStart(2, "0");
  return hours
    ? `${hours}:${String(minutes).padStart(2, "0")}:${remainder}`
    : `${minutes}:${remainder}`;
}

const titles = new Intl.Collator(undefined, {
  sensitivity: "base",
  numeric: true,
});
const videoOrders = {
  newest: (a, b) => b.published - a.published,
  oldest: (a, b) => (a.published || Infinity) - (b.published || Infinity),
  recent: (a, b) => b.updated - a.updated,
  title: (a, b) => titles.compare(a.title, b.title),
};

function watchState(video) {
  return video.watched
    ? "watched"
    : video.position > 0
      ? "in-progress"
      : "unwatched";
}

function shelfSort(label, initial, onChange) {
  const select = el(
    "select",
    { "aria-label": `Sort ${label}`, onchange: onChange },
    el("option", { value: "recent" }, "Recently watched"),
    el("option", { value: "newest" }, "Newest first"),
    el("option", { value: "oldest" }, "Oldest first"),
    el("option", { value: "title" }, "Title A–Z"),
  );
  select.value = initial;
  return select;
}

function sectionLabel(index, label) {
  return el("p", { class: "eyebrow library-index" }, `// ${index}  ${label}`);
}

function card(record, open) {
  const {
    id,
    title,
    channel_name: channel,
    published,
    position,
    duration,
    watched,
  } = record;
  const resumable = !watched && position > 0;
  const action = watched ? "Watch again" : resumable ? "Resume" : "Play";
  const status = watched
    ? "Watched"
    : resumable
      ? `Resume at ${timeLabel(position)}`
      : "Unwatched";
  const image = el("img", {
    alt: "",
    loading: "lazy",
    decoding: "async",
    width: "320",
    height: "180",
    src: `https://i.ytimg.com/vi/${encodeURIComponent(id)}/mqdefault.jpg`,
    onerror: () => image.remove(),
  });
  const media = el(
    "span",
    { class: "library-thumbnail" },
    el(
      "span",
      { class: "library-thumbnail-symbol", "aria-hidden": "true" },
      "▶",
    ),
    image,
    duration > 0
      ? el(
          "span",
          { class: "library-duration", "aria-hidden": "true" },
          timeLabel(duration),
        )
      : null,
  );
  const date = published ? new Date(published * 1000) : null;
  return el(
    "button",
    {
      type: "button",
      class: "library-card",
      "aria-label": `${action}: ${title} — ${channel}, ${status}`,
      onclick: (event) => open(record, event.currentTarget),
    },
    media,
    el(
      "span",
      { class: "library-card-text" },
      el("span", { class: "library-card-title" }, title),
      el(
        "span",
        { class: "library-card-meta" },
        channel,
        date
          ? el(
              "time",
              { datetime: date.toISOString() },
              dateFormat.format(date),
            )
          : null,
      ),
      el(
        "span",
        { class: "library-card-status" },
        status,
        el("span", { "aria-hidden": "true" }, "→"),
      ),
      resumable && duration > 0
        ? el("progress", {
            class: "library-card-progress",
            max: duration,
            value: Math.min(position, duration),
            "aria-hidden": "true",
          })
        : null,
    ),
  );
}

export async function renderLibrary(root, user) {
  const result = await api("/api/library", "GET", undefined, user.id);
  if (!Array.isArray(result.channels) || !Array.isArray(result.videos)) {
    const error = new Error("Could not load the video library.");
    reportError("response", "invalid", error);
    throw error;
  }
  const { channels, videos } = result;
  const channelRates = new Map(
    channels.map(({ id, playback_rate: rate }) => [
      id,
      { rate: validPlaybackRate(rate) ? rate : 1, saving: false },
    ]),
  );
  const filter = el(
    "select",
    { id: "library-channel-filter", onchange: fillShelves },
    el("option", { value: "" }, "All channels"),
    ...channels.map((channel) =>
      el("option", { value: channel.id }, channel.name),
    ),
  );
  const search = el("input", {
    type: "search",
    id: "library-search",
    placeholder: "Search by title",
    oninput: fillShelves,
  });
  const hero = el(
    "header",
    { class: "library-hero" },
    el(
      "div",
      {},
      el("p", { class: "eyebrow library-tag" }, "LIBRARY"),
      el("h1", {}, "Video library"),
      el(
        "p",
        { class: "library-lede" },
        "Pick up where you left off, or find something new to watch.",
      ),
    ),
    channels.length
      ? el(
          "div",
          { class: "library-filter" },
          el("label", { for: filter.id }, "Channel"),
          filter,
          videos.length ? el("label", { for: search.id }, "Video title") : null,
          videos.length ? search : null,
        )
      : null,
  );
  const shelves = el("div", { class: "library-shelves" });
  const empty = el(
    "section",
    { class: "library-empty", "aria-labelledby": "library-empty-title" },
    sectionLabel("00", "Library"),
    el("h2", { id: "library-empty-title" }, "No videos yet"),
    el(
      "p",
      {},
      channels.length
        ? "While you wait for new videos, find older uploads from your channels and choose what to download."
        : user.role === "admin"
          ? "Add a channel, then come back when its videos are ready to watch."
          : "Videos will appear here when an adult adds a channel for you and its videos are ready.",
    ),
    channels.length
      ? el(
          "a",
          { class: "library-empty-link", href: "#discover" },
          "Discover older uploads →",
        )
      : user.role === "admin"
        ? el(
            "a",
            { class: "library-empty-link", href: "#channels" },
            "Manage channels →",
          )
        : null,
  );
  const listStatus = el("p", { class: "library-count", role: "status" });
  const continueSort = shelfSort("Continue watching", "recent", fillShelves);
  const latestSort = shelfSort("Latest videos", "newest", fillShelves);
  const state = el(
    "select",
    {
      "aria-label": "Filter Latest videos by watch status",
      onchange: fillShelves,
    },
    el("option", { value: "" }, "All watch statuses"),
    el("option", { value: "unwatched" }, "Unwatched"),
    el("option", { value: "in-progress" }, "In progress"),
    el("option", { value: "watched" }, "Watched"),
  );
  const continuing = el("ul", { class: "library-grid" });
  const continueSection = el(
    "section",
    {
      class: "library-band library-continue",
      "aria-labelledby": "library-continue-title",
    },
    sectionLabel("00", "In progress"),
    el(
      "div",
      { class: "library-band-heading" },
      el("h2", { id: "library-continue-title" }, "Continue watching"),
      continueSort,
    ),
    continuing,
  );
  const latest = el("ul", { class: "library-grid" });
  const noResults = el(
    "p",
    { class: "library-no-results" },
    "No matching videos. Try a different title, channel, or watch status.",
  );
  const latestSection = el(
    "section",
    {
      class: "library-band",
      "aria-labelledby": "library-latest-title",
    },
    sectionLabel("01", "Library"),
    el(
      "div",
      { class: "library-band-heading" },
      el("h2", { id: "library-latest-title" }, "Latest videos"),
      el("div", { class: "library-controls" }, listStatus, state, latestSort),
    ),
    latest,
    noResults,
  );
  shelves.append(
    ...(videos.length ? [continueSection, latestSection] : [empty]),
  );
  const view = el("div", { class: "library-view" }, hero, shelves);
  root.replaceChildren(view);

  let activePlayer;
  let alive = true;
  const writers = new Map();
  const cards = new Map();

  function fillShelves() {
    if (!videos.length) return;
    const channel = filter.value;
    const needle = search.value.trim().toLocaleLowerCase();
    const resume = [];
    const shown = [];
    const watchFilter = state.value;
    for (const record of videos) {
      if (channel && String(record.channel_id) !== channel) continue;
      if (needle && !record.title.toLocaleLowerCase().includes(needle))
        continue;
      const status = watchState(record);
      if (status === "in-progress") resume.push(record);
      if (!watchFilter || watchFilter === status) shown.push(record);
    }
    resume.sort(videoOrders[continueSort.value]);
    if (latestSort.value !== "newest")
      shown.sort(videoOrders[latestSort.value]);
    const build = (records, shelf) =>
      records.map((record) => {
        let pair = cards.get(record.id);
        if (!pair) {
          pair = {};
          cards.set(record.id, pair);
        }
        return (pair[shelf] ??= el("li", {}, card(record, openPlayer)));
      });
    continuing.replaceChildren(...build(resume, "continue"));
    continueSection.hidden = !resume.length;
    latest.replaceChildren(...build(shown, "latest"));
    latest.hidden = !shown.length;
    noResults.hidden = Boolean(shown.length);
    const count = `${numberFormat.format(shown.length)} ${shown.length === 1 ? "video" : "videos"}`;
    if (listStatus.textContent !== count) listStatus.textContent = count;
  }

  function flush(record, immediate = false) {
    const writer = writers.get(record);
    if (!writer) return;
    const { latest: snapshot, saved, sending } = writer;
    if (snapshot === saved || snapshot === sending || (sending && !immediate))
      return;
    writer.sending = snapshot;
    saveProgress(`${videoPath(record)}/progress`, snapshot, user.id)
      .then(() => {
        if (writer.sending !== snapshot) return;
        writer.saved = snapshot;
        writer.sending = null;
        writer.warned = false;
        if (alive) flush(record);
      })
      .catch((error) => {
        if (writer.sending !== snapshot) return;
        writer.sending = null;
        if (error?.name === "AbortError") return;
        if (alive && !writer.warned) notify("Could not save your place.");
        writer.warned = true;
      });
  }

  function update(record, position, duration, watched) {
    if (
      !Number.isFinite(duration) ||
      duration <= 0 ||
      !Number.isFinite(position)
    )
      return;
    const completed = Boolean(
      record.watched || watched || position >= duration * 0.95,
    );
    duration = Math.round(duration * 10) / 10 || duration;
    position = Math.min(duration, Math.max(0, Math.round(position * 10) / 10));
    if (
      record.position === position &&
      record.duration === duration &&
      Boolean(record.watched) === completed
    )
      return;
    Object.assign(record, {
      position,
      duration,
      watched: Number(completed),
      updated: Date.now() / 1000,
    });
    const writer = writers.get(record) ?? {};
    writer.latest = { position, duration, watched: completed };
    writers.set(record, writer);
  }

  async function savePlaybackRate(channelId, preference, rate) {
    preference.rate = rate;
    preference.failed = false;
    if (activePlayer?.channelId === channelId)
      activePlayer.speedStatus.textContent = "";
    if (preference.saving) return;
    preference.saving = true;

    // Keep one PUT in flight per channel and send only the latest queued rate.
    let sent;
    do {
      sent = preference.rate;
      try {
        const result = await api(
          `/api/channels/${channelId}/playback-rate`,
          "PUT",
          { playback_rate: sent },
          user.id,
        );
        if (result?.playback_rate !== sent) {
          const error = new Error("Invalid playback speed response.");
          reportError("response", "invalid", error);
          throw error;
        }
      } catch (error) {
        if (alive && sent === preference.rate && error?.name !== "AbortError") {
          preference.failed = true;
          if (activePlayer?.channelId === channelId)
            activePlayer.speedStatus.textContent = speedSaveFailure;
          else notify(speedSaveFailure);
        }
      }
    } while (alive && sent !== preference.rate);

    preference.saving = false;
  }

  function openPlayer(record, trigger) {
    const shelf = trigger.closest(".library-continue") ? "continue" : "latest";
    const path = videoPath(record);
    const resume = record.watched ? 0 : record.position;
    const openedAt = record.updated;
    const channelId = record.channel_id;
    const preference = channelRates.get(channelId);
    const heading = el("h2", { id: "library-playing-title" }, record.title);
    const castButton = el("button", { type: "button", hidden: true }, "Cast");
    const speed = el(
      "select",
      { id: "library-playback-speed", "aria-label": "Playback speed" },
      ...playbackRates.map(rateOption),
    );
    const speedField = el(
      "div",
      { class: "library-player-speed" },
      el("label", { for: speed.id }, "Speed"),
      speed,
    );
    const theaterButton = el(
      "button",
      {
        type: "button",
        class: "library-theater",
        "aria-pressed": "false",
        onclick: () => {
          const theater = dialog.classList.toggle("is-theater");
          theaterButton.setAttribute("aria-pressed", String(theater));
        },
      },
      "Theater mode",
    );
    const closeButton = el(
      "button",
      { type: "button", autofocus: true, onclick: () => close(true) },
      "Close player",
    );
    const media = el("video", {
      controls: true,
      playsinline: true,
      preload: "metadata",
      "aria-label": record.title,
    });
    const playbackError = el("p", {
      class: "library-playback-error",
      role: "status",
    });
    const speedStatus = el(
      "p",
      { class: "library-playback-error", role: "status" },
      preference.failed ? speedSaveFailure : null,
    );
    const dialog = el(
      "dialog",
      { class: "library-player", "aria-labelledby": heading.id },
      el(
        "div",
        { class: "library-player-head" },
        el(
          "div",
          {},
          el("p", { class: "eyebrow" }, record.channel_name),
          heading,
        ),
        el(
          "div",
          { class: "library-player-actions" },
          castButton,
          speedField,
          theaterButton,
          closeButton,
        ),
      ),
      media,
      playbackError,
      speedStatus,
    );

    let closing = false;
    let engaged = false;
    const casting = () => media.dataset.castActive === "true";
    const remote = media.remote;
    const remotePlayback = () =>
      casting() ||
      remote?.state === "connecting" ||
      remote?.state === "connected" ||
      Boolean(media.webkitCurrentPlaybackTargetIsWireless);
    let localRate = media.playbackRate;
    let extraRate;
    function showRate() {
      const value = String(localRate);
      if (extraRate && extraRate.value !== value) {
        extraRate.remove();
        extraRate = undefined;
      }
      if (!extraRate && !playbackRates.includes(localRate)) {
        extraRate = rateOption(localRate);
        speed.append(extraRate);
      }
      speed.value = value;
    }
    function applyRate(rate) {
      // A ratechange from our own write isn't a native-controls selection.
      localRate = rate;
      try {
        if (media.playbackRate !== rate) media.playbackRate = rate;
        if (media.defaultPlaybackRate !== rate)
          media.defaultPlaybackRate = rate;
        return media.playbackRate === rate;
      } catch (error) {
        if (error.name !== "NotSupportedError") throw error;
        return false;
      } finally {
        localRate = media.playbackRate;
      }
    }
    function rememberRate() {
      if (validPlaybackRate(localRate) && localRate !== preference.rate)
        void savePlaybackRate(channelId, preference, localRate);
      else speedStatus.textContent = preference.failed ? speedSaveFailure : "";
    }
    function restoreRate() {
      if (!closing && !remotePlayback()) applyRate(localRate);
    }
    function refreshSpeed() {
      if (closing) return;
      const hidden = speedField.hidden;
      speedField.hidden = remotePlayback();
      if (hidden && !speedField.hidden) restoreRate();
    }
    const castObserver = new MutationObserver(refreshSpeed);
    castObserver.observe(media, {
      attributes: true,
      attributeFilter: ["data-cast-active"],
    });
    for (const event of ["connecting", "connect", "disconnect"])
      remote?.addEventListener(event, refreshSpeed);
    media.addEventListener(
      "webkitcurrentplaybacktargetiswirelesschanged",
      refreshSpeed,
    );
    // A source swap can reset the element rate; restoring it is not a preference change.
    media.addEventListener("loadstart", restoreRate);
    media.addEventListener("loadedmetadata", restoreRate);
    media.addEventListener("ratechange", () => {
      const rate = media.playbackRate;
      if (
        closing ||
        remotePlayback() ||
        media.readyState === media.HAVE_NOTHING ||
        rate === localRate
      )
        return;
      applyRate(Math.min(rate, maxPlaybackRate));
      showRate();
      rememberRate();
    });
    speed.addEventListener("change", () => {
      if (closing || remotePlayback()) return;
      const applied = applyRate(Number(speed.value));
      showRate();
      if (applied) rememberRate();
      else speedStatus.textContent = "This playback speed is not supported.";
    });
    if (!applyRate(preference.rate))
      speedStatus.textContent = "This playback speed is not supported.";
    showRate();

    const localSample = () => {
      if (!casting() && engaged)
        update(record, media.currentTime, media.duration, media.ended);
    };
    const saveLocal = () => {
      if (!closing && !casting()) {
        localSample();
        flush(record);
      }
    };
    media.addEventListener(
      "loadedmetadata",
      () => {
        if (
          resume &&
          Number.isFinite(media.duration) &&
          resume < media.duration
        )
          media.currentTime = resume;
      },
      { once: true },
    );
    media.addEventListener("play", () => {
      if (!casting()) engaged = true;
    });
    media.addEventListener("seeking", () => {
      if (!casting()) engaged = true;
    });
    media.addEventListener("seeked", () => {
      if (media.paused) saveLocal();
    });
    media.addEventListener("pause", saveLocal);
    media.addEventListener("ended", saveLocal);
    const showPlaybackFailure = (code, error) => {
      if (closing || casting() || code === "aborted") return;
      reportError("playback", code, error);
      playbackError.textContent = "This video could not be played.";
    };
    media.addEventListener("error", () => {
      showPlaybackFailure(mediaErrorCode(media.error), media.error);
    });
    media.addEventListener("canplay", () => {
      playbackError.textContent = "";
    });
    const timer = setInterval(saveLocal, saveInterval);
    let backdropPointer;
    let backdropClick = false;
    const onBackdrop = (event) => {
      if (event.target !== dialog) return false;
      // Touch capture can keep targeting the dialog after moving back inside.
      const { left, top, right, bottom } = dialog.getBoundingClientRect();
      const { clientX, clientY } = event;
      return (
        clientX < left || clientX >= right || clientY < top || clientY >= bottom
      );
    };
    dialog.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary) return;
      backdropClick = false;
      backdropPointer =
        event.button === 0 && onBackdrop(event) ? event.pointerId : undefined;
    });
    dialog.addEventListener("pointerup", (event) => {
      if (event.pointerId !== backdropPointer) return;
      backdropPointer = undefined;
      backdropClick = event.button === 0 && onBackdrop(event);
    });
    dialog.addEventListener("pointercancel", (event) => {
      if (event.pointerId === backdropPointer) backdropPointer = undefined;
    });
    dialog.addEventListener("click", (event) => {
      const dismiss =
        backdropClick && event.target === dialog && event.detail > 0;
      backdropClick = false;
      // Keep the dialog in place until the tap's synthesized click reaches it.
      if (dismiss) close(true);
    });
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      close(true);
    });
    media.src = `${path}/stream`;
    view.append(dialog);
    const detachCast = attachCast(
      media,
      record,
      castButton,
      user.id,
      (position, duration, watched) => {
        update(record, position, duration, watched);
        if (!closing) flush(record);
      },
    );

    function close(restoreFocus, discardProgress = false) {
      if (closing) return;
      closing = true;
      castObserver.disconnect();
      clearInterval(timer);
      if (!discardProgress) localSample();
      detachCast();
      if (!discardProgress) flush(record, !alive);
      media.pause();
      media.removeAttribute("src");
      media.load();
      dialog.close();
      dialog.remove();
      activePlayer = undefined;
      if (restoreFocus) {
        if (record.updated !== openedAt) {
          cards.delete(record.id);
          fillShelves();
        }
        const pair = cards.get(record.id);
        (
          pair?.[shelf]?.firstElementChild ??
          pair?.latest?.firstElementChild ??
          state
        ).focus();
      }
    }

    activePlayer = { close, localSample, channelId, speedStatus };
    refreshSpeed();
    dialog.showModal();
    if (!casting()) {
      void media.play().catch((error) => {
        if (error?.name === "AbortError" || error?.name === "NotAllowedError")
          return;
        const failure = media.error;
        showPlaybackFailure(
          failure ? mediaErrorCode(failure) : playErrorCode(error),
          failure ?? error,
        );
      });
    }
  }

  // Cast samples run in the capture phase, so the final flush sees the receiver's position.
  function pagehide() {
    activePlayer?.localSample();
    for (const record of writers.keys()) flush(record, true);
  }

  fillShelves();
  window.addEventListener("pagehide", pagehide);
  return ({ discardProgress = false } = {}) => {
    alive = false;
    activePlayer?.close(false, discardProgress);
    if (!discardProgress)
      for (const record of writers.keys()) flush(record, true);
    window.removeEventListener("pagehide", pagehide);
  };
}
