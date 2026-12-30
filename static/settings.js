import { api, el, notify, reportError } from "./api.js";

const endpoint = "/api/settings";

export function renderSettings(root, onSaved) {
  const errorMessage = el("p", { class: "adm-message", role: "alert" });
  const loading = el("p", { class: "adm-empty", role: "status", hidden: true });
  const retry = el(
    "button",
    { type: "button", onclick: load },
    "Retry loading settings",
  );
  const retryActions = el(
    "div",
    { class: "adm-inset adm-actions", hidden: true },
    retry,
  );
  const hint = el(
    "p",
    { class: "adm-hint", id: "adm-download-limit-hint" },
    "The default is 1 job, and you can allow up to 4. Lowering the limit lets existing jobs finish. This does not limit channel lookups or feed checks.",
  );
  const cooldownHint = el(
    "p",
    { class: "adm-hint", id: "adm-download-cooldown-hint" },
    "Delay before the same slot can start another download. 900 seconds = 15 minutes (default); 0 disables the cooldown.",
  );
  const saved = el("span", { class: "adm-status" });
  const clearFeedback = () => {
    errorMessage.textContent = saved.textContent = "";
  };
  const select = el(
    "select",
    {
      name: "max_downloads",
      "aria-describedby": hint.id,
      onchange: clearFeedback,
    },
    ...[1, 2, 3, 4].map((limit) => el("option", { value: limit }, limit)),
  );
  const cooldown = el("input", {
    name: "cooldown_seconds",
    type: "number",
    min: 0,
    max: 86400,
    step: 1,
    required: true,
    "aria-describedby": cooldownHint.id,
    oninput: clearFeedback,
  });
  const save = el(
    "button",
    { type: "submit", class: "primary" },
    "Save settings",
  );
  const form = el(
    "form",
    { class: "adm-inset adm-form-fields", hidden: true, onsubmit: submit },
    el(
      "div",
      { class: "adm-form-grid" },
      el(
        "div",
        {},
        el(
          "label",
          { class: "adm-field" },
          el("span", {}, "Simultaneous downloads"),
          select,
        ),
        hint,
      ),
      el(
        "div",
        {},
        el(
          "label",
          { class: "adm-field" },
          el("span", {}, "Cooldown (seconds)"),
          cooldown,
        ),
        cooldownHint,
      ),
    ),
    el("div", { class: "adm-actions" }, save, saved),
  );
  root.replaceChildren(errorMessage, loading, retryActions, form);
  let current;
  let busy = false;
  void load();

  function showSettings(settings) {
    current = settings;
    select.value = settings.max_downloads;
    cooldown.value = settings.cooldown_seconds;
  }

  function setBusy(value) {
    busy = value;
    retry.disabled =
      select.disabled =
      cooldown.disabled =
      save.disabled =
        value;
  }

  async function load() {
    if (busy) return;
    const retryFocused = document.activeElement === retry;
    clearFeedback();
    loading.hidden = false;
    loading.textContent = "Loading download settings…";
    setBusy(true);
    try {
      showSettings(await api(endpoint));
      retryActions.hidden = true;
      form.hidden = false;
    } catch (error) {
      reportError("render", "unknown", error);
      errorMessage.textContent = `Could not load settings. ${error.message}`;
      form.hidden = true;
      retryActions.hidden = false;
    } finally {
      loading.hidden = true;
      setBusy(false);
      if (
        retryFocused &&
        !root.closest("[hidden]") &&
        (document.activeElement === retry ||
          document.activeElement === document.body)
      ) {
        (retryActions.hidden ? select : retry).focus();
      }
    }
  }

  async function submit(event) {
    event.preventDefault();
    if (busy) return;
    const focused = document.activeElement;
    const maxDownloads = Number(select.value);
    const cooldownSeconds = cooldown.valueAsNumber;
    setBusy(true);
    save.textContent = "Saving…";
    clearFeedback();
    try {
      const settings = await api(endpoint, "PUT", {
        max_downloads: maxDownloads,
        cooldown_seconds: cooldownSeconds,
      });
      showSettings(settings);
      saved.textContent = "Download settings saved.";
      if (root.isConnected) {
        void onSaved();
        notify(saved.textContent);
      }
    } catch (error) {
      reportError("render", "unknown", error);
      errorMessage.textContent = `Could not save settings. ${error.message} Select Save settings to retry.`;
    } finally {
      setBusy(false);
      save.textContent = "Save settings";
      if (
        !root.closest("[hidden]") &&
        form.contains(focused) &&
        document.activeElement === document.body
      ) {
        focused.focus();
      }
    }
  }

  return () => {
    if (
      !current ||
      (Number(select.value) === current.max_downloads &&
        cooldown.valueAsNumber === current.cooldown_seconds)
    )
      void load();
  };
}
