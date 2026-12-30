import { api, mediaErrorCode, notify, reportError } from "./api.js";

const SDK_URL =
  "https://www.gstatic.com/cv/js/sender/v1/cast_sender.js?loadCastFramework=1";
const SAMPLE_MS = 5000;
let senderPromise;

function loadSender() {
  if (!window.chrome && !window.cast?.framework) return Promise.resolve(null);
  return (senderPromise ??= new Promise((resolve) => {
    let finished = false;
    const finish = (result, code, error) => {
      if (finished) return;
      finished = true;
      if (code) reportError("cast", code, error);
      resolve(result);
    };
    const initialize = (available) => {
      if (finished) return;
      if (!available) return finish(null);
      const framework = window.cast?.framework;
      const cast = window.chrome?.cast;
      if (!framework || !cast?.media) return finish(null, "unavailable");
      try {
        const context = framework.CastContext.getInstance();
        context.setOptions({
          receiverApplicationId: cast.media.DEFAULT_MEDIA_RECEIVER_APP_ID,
          autoJoinPolicy: cast.AutoJoinPolicy.ORIGIN_SCOPED,
        });
        finish({ context, framework, cast });
      } catch (error) {
        finish(null, castErrorCode(error), error);
      }
    };
    if (window.cast?.framework && window.chrome?.cast?.isAvailable) {
      initialize(true);
      return;
    }
    const script = document.createElement("script");
    const timeout = setTimeout(() => finish(null, "timeout"), 15000);
    window.__onGCastApiAvailable = (available) => {
      clearTimeout(timeout);
      initialize(available);
    };
    script.src = SDK_URL;
    script.async = true;
    script.onerror = () => {
      clearTimeout(timeout);
      finish(null, "network");
    };
    document.head.append(script);
  }));
}

function seconds(value, fallback = 0) {
  return Number.isFinite(value) && value >= 0 ? value : fallback;
}

function castErrorCode(error) {
  switch (error?.code ?? error) {
    case "cancel":
    case "load_media_cancelled":
      return "aborted";
    case "timeout":
      return "timeout";
    case "channel_error":
      return "network";
    case "receiver_unavailable":
    case "extension_missing":
      return "unavailable";
    case "extension_not_compatible":
      return "unsupported";
    case "invalid_parameter":
      return "invalid";
  }
  switch (error?.name) {
    case "AbortError":
    case "NotAllowedError":
      return "aborted";
    case "NetworkError":
      return "network";
    case "NotSupportedError":
      return "unsupported";
    case "NotFoundError":
      return "unavailable";
    case "TimeoutError":
      return "timeout";
    default:
      return "unknown";
  }
}

export function attachCast(video, record, button, viewerId, onProgress) {
  button.hidden = true;
  // A receiver interprets localhost as itself, not the sender.
  if (["localhost", "127.0.0.1", "[::1]"].includes(location.hostname))
    return () => {};

  const lifetime = new AbortController();
  const listen = (target, event, handler, options) => {
    target.addEventListener(event, handler, {
      ...options,
      signal: lifetime.signal,
    });
  };
  const endpoint = `/api/videos/${encodeURIComponent(record.id)}/cast`;
  async function signedUrl() {
    const { url } = await api(endpoint, "POST", {}, viewerId);
    try {
      if (typeof url === "string" && url) {
        const target = new URL(url, location.origin);
        if (target.origin === location.origin) return target.href;
      }
    } catch {
      // Report a fixed error without exposing the signed URL.
    }
    const error = new Error("Invalid remote playback response.");
    reportError("response", "invalid", error);
    throw error;
  }
  const remote = video.remote;
  const airPlay = typeof video.webkitShowPlaybackTargetPicker === "function";
  const originalRemoteDisabled = video.disableRemotePlayback;
  const hideNativeControl =
    video.controlsList?.supports?.("noremoteplayback") &&
    !video.controlsList.contains("noremoteplayback");
  if (hideNativeControl) video.controlsList.add("noremoteplayback");
  if (airPlay) video.disableRemotePlayback = true;

  let sender, session, media, mediaTimer, transfer, localControls;
  let busy = false;
  let nativeAvailable = airPlay;
  let nativeWatchId, nativeUrl, nativeSwitch, originalSource;
  let nativePreparing = false;
  let nativeActive = false;
  let lastPosition, lastDuration, lastWatched, lastPlaying, lastSampleTime;
  let lastReceiverPlaying = false;
  let watched = Boolean(record.watched);
  const closed = () => lifetime.signal.aborted;
  const localSample = () => ({
    position: seconds(video.currentTime),
    duration: seconds(video.duration, seconds(record.duration)),
    playing: !video.paused && !video.ended,
  });

  function report(position, duration, ended, playing, force = false) {
    if (duration > 0) position = Math.min(position, duration);
    watched ||= ended || (duration > 0 && position >= duration * 0.95);
    if (
      force ||
      position !== lastPosition ||
      duration !== lastDuration ||
      watched !== lastWatched ||
      playing !== lastPlaying
    ) {
      lastPosition = position;
      lastDuration = duration;
      lastWatched = watched;
      lastPlaying = playing;
      lastSampleTime = performance.now();
      onProgress(position, duration, watched);
    }
  }

  function reportNative(force) {
    const { position, duration, playing } = nativeSwitch ?? localSample();
    report(position, duration, video.ended, playing, force);
  }

  function sampleGoogle(force) {
    const { PlayerState, IdleReason } = sender.cast.media;
    const idle = media.playerState === PlayerState.IDLE;
    const ended = idle && media.idleReason === IdleReason.FINISHED;
    const duration = seconds(
      media.media?.duration,
      lastDuration ?? seconds(record.duration),
    );
    let position = seconds(media.getEstimatedTime(), lastPosition ?? 0);
    if (ended && duration > 0) position = duration;
    else if (idle && position === 0) position = lastPosition ?? 0;
    const playing =
      media.playerState === PlayerState.PLAYING ||
      media.playerState === PlayerState.BUFFERING;
    report(position, duration, ended, playing, force);
    return {
      position,
      playing: idle && !ended ? lastReceiverPlaying : playing,
    };
  }

  function googleAvailable() {
    return (
      sender &&
      sender.context.getCastState() !==
        sender.framework.CastState.NO_DEVICES_AVAILABLE
    );
  }

  function update() {
    if (media || transfer || nativeActive || nativeSwitch)
      video.dataset.castActive = "true";
    else delete video.dataset.castActive;
    const google = googleAvailable();
    const native =
      nativeAvailable &&
      video.readyState >= 1 &&
      !nativePreparing &&
      !nativeSwitch;
    button.hidden = !(media || nativeActive || google || native);
    button.disabled = busy || Boolean(nativeSwitch);
    if (media) button.textContent = "Stop casting";
    else if (nativeActive) button.textContent = "Playback device";
    else if (google) button.textContent = "Cast";
    else if (!nativeUrl) button.textContent = "Prepare remote playback";
    else button.textContent = airPlay ? "AirPlay" : "Cast";
  }

  function resume({ position, playing }) {
    if (video.currentTime !== position) video.currentTime = position;
    if (playing) {
      void video.play().catch((error) => {
        if (closed()) return;
        const code = castErrorCode(error);
        if (code === "aborted") return;
        const failure = video.error;
        reportError(
          nativeUrl ? "cast" : "playback",
          failure ? mediaErrorCode(failure) : code,
          failure ?? error,
        );
      });
    }
  }

  function releaseGoogle(snapshot) {
    clearInterval(mediaTimer);
    media?.removeUpdateListener(mediaChanged);
    media = undefined;
    transfer = undefined;
    if (localControls !== undefined) video.controls = localControls;
    localControls = undefined;
    if (snapshot) resume(snapshot);
    update();
  }

  function takeGoogleOwnership() {
    update();
    localControls ??= video.controls;
    video.pause();
    video.controls = false;
  }

  function mediaChanged(alive) {
    const snapshot = sampleGoogle(false);
    if (alive && media.playerState !== sender.cast.media.PlayerState.IDLE) {
      lastReceiverPlaying = snapshot.playing;
    } else {
      if (media.idleReason === sender.cast.media.IdleReason.ERROR) {
        reportError("cast", "unknown");
        notify("The receiver could not play this video.");
      }
      releaseGoogle(snapshot);
    }
  }

  function syncMedia(event) {
    if (transfer || nativeActive || nativeSwitch) return;
    const next = event?.mediaSession ?? session?.getMediaSession();
    if (next === media) return;
    if (media) releaseGoogle(sampleGoogle(true));
    if (
      next?.media?.customData?.algonopeVideo !== record.id ||
      typeof next.media.contentId !== "string" ||
      !next.media.contentId.startsWith(`${location.origin}/`) ||
      next.playerState === sender.cast.media.PlayerState.IDLE
    )
      return;

    lastPosition = seconds(video.currentTime, seconds(record.position));
    lastDuration = seconds(video.duration, seconds(record.duration));
    media = next;
    takeGoogleOwnership();
    media.addUpdateListener(mediaChanged);
    mediaTimer = setInterval(() => sampleGoogle(false), SAMPLE_MS);
    lastReceiverPlaying = sampleGoogle(true).playing;
  }

  function bindSession(next) {
    const event = sender.framework.SessionEventType.MEDIA_SESSION;
    if (session !== next) {
      session?.removeEventListener(event, syncMedia);
      if (media) releaseGoogle(sampleGoogle(true));
      session = next;
      session?.addEventListener(event, syncMedia);
    }
    syncMedia();
  }

  function sessionChanged({ sessionState }) {
    const states = sender.framework.SessionState;
    if (
      sessionState === states.SESSION_STARTED ||
      sessionState === states.SESSION_RESUMED
    ) {
      bindSession(sender.context.getCurrentSession());
    } else if (sessionState === states.SESSION_ENDING && media) {
      sampleGoogle(true);
    } else if (sessionState === states.SESSION_ENDED) {
      bindSession(null);
      if (transfer) releaseGoogle(transfer);
    }
    update();
  }

  async function startGoogle() {
    const { context, cast } = sender;
    if (!context.getCurrentSession()) await context.requestSession();
    if (closed()) return;
    const target = context.getCurrentSession();
    bindSession(target);
    if (!target || media) return;
    const url = await signedUrl();
    if (
      closed() ||
      target !== context.getCurrentSession() ||
      media ||
      nativeActive
    )
      return;

    const info = new cast.media.MediaInfo(url, "video/mp4");
    info.streamType = cast.media.StreamType.BUFFERED;
    info.metadata = new cast.media.GenericMediaMetadata();
    info.metadata.title = record.title;
    info.customData = { algonopeVideo: record.id };
    const request = new cast.media.LoadRequest(info);
    const snapshot = (transfer = localSample());
    request.currentTime = snapshot.position;
    request.autoplay = snapshot.playing;
    takeGoogleOwnership();
    try {
      const error = await target.loadMedia(request);
      if (error) throw error;
      if (closed() || transfer !== snapshot) return;
      transfer = undefined;
      syncMedia();
      if (!media) {
        const error = new Error("Receiver stopped loading");
        reportError("cast", "unavailable", error);
        throw error;
      }
    } catch (error) {
      if (
        !closed() &&
        (transfer === snapshot || (session === target && !media))
      ) {
        releaseGoogle(snapshot);
        throw error;
      }
    }
  }

  function stopGoogle() {
    const snapshot = sampleGoogle(true);
    session.endSession(true);
    if (media) releaseGoogle(snapshot);
  }

  function switchNativeSource(url, snapshot) {
    nativeSwitch = snapshot;
    update();
    video.src = url;
  }

  async function prepareNative() {
    if (
      nativePreparing ||
      nativeUrl ||
      closed() ||
      media ||
      transfer ||
      video.readyState < 1
    )
      return;
    nativePreparing = true;
    update();
    try {
      const url = await signedUrl();
      if (closed() || media || transfer) return;
      originalSource = video.getAttribute("src") ?? video.currentSrc;
      nativeUrl = url;
      switchNativeSource(url, localSample());
    } catch (error) {
      if (!closed()) {
        const code = castErrorCode(error);
        reportError("cast", code, error);
        if (code !== "aborted")
          notify("Unable to prepare this video for remote playback.");
      }
    } finally {
      nativePreparing = false;
      if (!closed()) update();
    }
  }

  function nativeChanged() {
    const active =
      remote?.state === "connecting" ||
      remote?.state === "connected" ||
      Boolean(video.webkitCurrentPlaybackTargetIsWireless);
    if (active === nativeActive || !nativeUrl) return;
    nativeActive = active;
    if (active) update();
    reportNative(true);
    if (!active) update();
  }

  listen(video, "loadedmetadata", () => {
    if (nativeSwitch) {
      resume(nativeSwitch);
      nativeSwitch = undefined;
      if (airPlay && nativeUrl)
        video.disableRemotePlayback = originalRemoteDisabled;
      if (sender) syncMedia();
      update();
    } else update();
  });
  listen(video, "error", () => {
    if (media || (!nativeUrl && !nativeSwitch)) return;
    const code = mediaErrorCode(video.error);
    if (!nativeUrl) {
      if (code !== "aborted") {
        reportError("playback", code, video.error);
        notify("This video could not be played.");
      }
      return;
    }
    reportError("cast", code, video.error);
    const snapshot =
      nativeSwitch ??
      (nativeActive && lastPosition !== undefined
        ? {
            position: lastPosition,
            duration: lastDuration,
            playing: lastPlaying,
          }
        : localSample());
    if (nativeActive)
      report(
        snapshot.position,
        snapshot.duration,
        false,
        snapshot.playing,
        true,
      );
    nativeActive = false;
    nativeUrl = undefined;
    if (airPlay) video.disableRemotePlayback = true;
    switchNativeSource(originalSource, snapshot);
    if (code !== "aborted")
      notify("Remote playback failed. Returning to local playback.");
  });
  listen(video, "timeupdate", () => {
    if (
      nativeActive &&
      !nativeSwitch &&
      performance.now() - lastSampleTime >= SAMPLE_MS
    )
      reportNative(false);
  });
  for (const event of ["pause", "seeked", "ended"]) {
    listen(video, event, () => {
      if (nativeActive && !nativeSwitch) reportNative(false);
    });
  }

  if (airPlay) {
    listen(video, "webkitplaybacktargetavailabilitychanged", (event) => {
      if (!nativeUrl) return;
      nativeAvailable = event.availability === "available";
      update();
    });
    listen(
      video,
      "webkitcurrentplaybacktargetiswirelesschanged",
      nativeChanged,
    );
  }
  if (remote) {
    for (const event of ["connecting", "connect", "disconnect"])
      listen(remote, event, nativeChanged);
    if (!airPlay) {
      void remote
        .watchAvailability((available) => {
          if (closed()) return;
          nativeAvailable = available;
          update();
        })
        .then((id) => {
          if (closed()) void remote.cancelWatchAvailability(id).catch(() => {});
          else nativeWatchId = id;
        })
        .catch((error) => {
          const code = castErrorCode(error);
          if (!closed() && code !== "unsupported")
            reportError("cast", code, error);
        });
    }
  }

  listen(button, "click", async () => {
    if (busy || nativeSwitch) return;
    busy = true;
    update();
    try {
      if (media) stopGoogle();
      else if (!nativeActive && googleAvailable()) await startGoogle();
      else if (nativeUrl) {
        // Open the picker on a fresh gesture after preparing the signed URL.
        if (airPlay) video.webkitShowPlaybackTargetPicker();
        else await remote.prompt();
      } else {
        // Assigning a new source interrupts local playback, even on an idle AirPlay device.
        await prepareNative();
      }
    } catch (error) {
      if (!closed()) {
        const code = castErrorCode(error);
        reportError("cast", code, error);
        if (code !== "aborted")
          notify("Unable to play this video on the selected device.");
      }
    } finally {
      busy = false;
      if (!closed()) update();
    }
  });

  function flush() {
    if (media) sampleGoogle(true);
    else if (nativeActive || nativeSwitch || transfer) {
      const { position, duration, playing } =
        nativeSwitch ?? transfer ?? localSample();
      report(position, duration, video.ended, playing, true);
    }
  }
  listen(window, "pagehide", flush, { capture: true });
  void loadSender()
    .then((result) => {
      if (!result || closed()) return;
      sender = result;
      const { context, framework } = sender;
      context.addEventListener(
        framework.CastContextEventType.CAST_STATE_CHANGED,
        update,
      );
      context.addEventListener(
        framework.CastContextEventType.SESSION_STATE_CHANGED,
        sessionChanged,
      );
      bindSession(context.getCurrentSession());
      update();
    })
    .catch((error) => {
      if (!closed()) reportError("cast", castErrorCode(error), error);
    });

  return () => {
    if (closed()) return;
    flush();
    lifetime.abort();
    if (sender) {
      const { context, framework } = sender;
      context.removeEventListener(
        framework.CastContextEventType.CAST_STATE_CHANGED,
        update,
      );
      context.removeEventListener(
        framework.CastContextEventType.SESSION_STATE_CHANGED,
        sessionChanged,
      );
      session?.removeEventListener(
        framework.SessionEventType.MEDIA_SESSION,
        syncMedia,
      );
      releaseGoogle();
    }
    if (nativeWatchId !== undefined)
      void remote.cancelWatchAvailability(nativeWatchId).catch(() => {});
    if (hideNativeControl) video.controlsList.remove("noremoteplayback");
    if (airPlay) video.disableRemotePlayback = originalRemoteDisabled;
    delete video.dataset.castActive;
    button.hidden = true;
    button.disabled = false;
  };
}
