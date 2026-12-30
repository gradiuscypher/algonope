import { api, el, notify, reportError } from "./api.js";
import { adminTabId, renderAdmin, selectAdminTab } from "./admin.js";
import { renderDiscover } from "./discover.js";
import { renderLibrary } from "./library.js";

const routes = {
  library: { label: "Library", render: renderLibrary },
  discover: { label: "Discover", render: renderDiscover },
  admin: { label: "Admin", render: renderAdmin },
};
const page = document.documentElement;
const header = document.querySelector("[data-layout-header]");
const nav = header.querySelector(".layout-top-nav");
const wordmark = header.querySelector(".wordmark");
const sessionName = header.querySelector(".session-name");
const signOut = header.querySelector(".sign-out");
const palette = header.querySelector("[data-layout-palette]");
let root = document.getElementById("main");
let session;
let view;
let checkingSession;
let changingSession = false;
let checkAfterChange = false;
const sessionChannel =
  typeof BroadcastChannel === "function"
    ? new BroadcastChannel("algonope-session")
    : null;

function measureHeader() {
  page.style.setProperty(
    "--layout-header-height",
    `${Math.ceil(header.getBoundingClientRect().height)}px`,
  );
}
measureHeader();
new ResizeObserver(measureHeader).observe(header);

const preferredTheme = matchMedia("(prefers-color-scheme: dark)");
function nextTheme() {
  const current =
    page.dataset.theme || (preferredTheme.matches ? "dark" : "light");
  return current === "dark" ? "light" : "dark";
}
function updateThemeControl() {
  const next = nextTheme();
  palette.textContent = `${next === "light" ? "Light" : "Dark"} mode`;
  palette.setAttribute("aria-label", `Switch to ${next} mode`);
}
palette.addEventListener("click", () => {
  page.dataset.theme = nextTheme();
  try {
    localStorage.setItem("algonope-theme", page.dataset.theme);
  } catch {}
  updateThemeControl();
});
preferredTheme.addEventListener("change", updateThemeControl);
updateThemeControl();
palette.hidden = false;

function focusAt(target, scrollTarget = target) {
  if (!target.hasAttribute("tabindex")) target.tabIndex = -1;
  target.focus({ preventScroll: true });
  scrollTarget.scrollIntoView({ block: "start" });
}
function skipToMain(event) {
  event.preventDefault();
  focusAt(root);
}
function handleCurrentLink(event, link) {
  if (
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  )
    return;
  if (link.hash === "#main") {
    skipToMain(event);
  } else if (link.hash === location.hash) {
    event.preventDefault();
    openRoute();
  }
}
document.querySelector(".skip-link").addEventListener("click", skipToMain);
wordmark.addEventListener("click", (event) =>
  handleCurrentLink(event, wordmark),
);
nav.addEventListener("click", (event) => {
  const link = event.target.closest("a");
  if (link) handleCurrentLink(event, link);
});

function disposeView(previous) {
  previous.cleanup?.({ discardProgress: previous.user !== session?.user });
}

function replaceView(name, focus) {
  if (view) disposeView(view);
  const nextRoot = el("main", {
    class: "layout-gutter",
    id: "main",
    tabindex: -1,
    "data-area": name,
  });
  root.replaceWith(nextRoot);
  root = nextRoot;
  view = { name, root, focus };
  return view;
}

function errorView(target, message, retry) {
  const error = el("p", { role: "alert" }, message);
  target.replaceChildren(
    el(
      "section",
      { class: "route-status" },
      el("h1", {}, "Could not open this page"),
      error,
      el("button", { type: "button", onclick: retry }, "Try again"),
    ),
  );
}

function renderGate(setup, message, focus) {
  const { root: target } = replaceView("guest", focus);
  const username = el("input", {
    id: "username",
    name: "username",
    type: "text",
    autocomplete: "username",
    required: true,
    maxlength: 40,
    autocapitalize: "none",
    spellcheck: "false",
  });
  const password = el("input", {
    id: "password",
    name: "password",
    type: "password",
    maxlength: 128,
    required: true,
    minlength: setup ? 8 : null,
    autocomplete: setup ? "new-password" : "current-password",
    "aria-describedby": setup ? "password-hint" : null,
  });
  const label = setup ? "Create admin account" : "Sign in";
  const submit = el("button", { type: "submit", class: "primary" }, label);
  const feedback = el("p", { class: "gate-feedback", role: "alert" }, message);
  const form = el(
    "form",
    {
      class: "gate-form",
      onsubmit: async (event) => {
        event.preventDefault();
        if (!beginSessionChange()) return;
        submit.disabled = true;
        submit.textContent = setup ? "Creating account…" : "Signing in…";
        feedback.textContent = "";
        try {
          const { user } = await api(
            setup ? "/api/setup" : "/api/login",
            "POST",
            {
              username: username.value,
              password: password.value,
            },
          );
          if (!validUser(user)) throw invalidSession();
          setSession({ setup: false, user }, true);
          sessionChannel?.postMessage(null);
        } catch (error) {
          checkUncertainSession(error);
          reportError("render", "unknown", error);
          if (setup && error.status === 409) {
            setSession(
              { setup: false, user: null },
              true,
              "Setup is complete. Sign in to continue.",
            );
            checkAfterChange = true;
          } else {
            feedback.textContent = error.message;
          }
        } finally {
          finishSessionChange();
          submit.disabled = false;
          submit.textContent = label;
          if (root === target && document.activeElement === document.body)
            submit.focus();
        }
      },
    },
    el(
      "div",
      { class: "gate-field" },
      el("label", { for: "username" }, "Username"),
      username,
    ),
    el(
      "div",
      { class: "gate-field" },
      el("label", { for: "password" }, "Password"),
      password,
      setup
        ? el(
            "p",
            { id: "password-hint", class: "field-hint" },
            "At least 8 characters.",
          )
        : null,
    ),
    feedback,
    submit,
  );

  const practice = (name, number, description) =>
    el(
      "div",
      { class: `gate-practice ${name.toLowerCase()}-practice` },
      el(
        "dt",
        {},
        el("span", { class: "practice-number", "aria-hidden": "true" }, number),
        name,
      ),
      el("dd", {}, description),
    );
  const title = el(
    "h2",
    { id: "gate-title" },
    setup ? "Set up Algonope." : "Sign in.",
  );
  target.replaceChildren(
    el(
      "div",
      { class: "gate" },
      el(
        "section",
        { class: "gate-intro", "aria-labelledby": "gate-headline" },
        el("p", { class: "eyebrow gate-kicker" }, "YouTube / Family access"),
        el(
          "h1",
          { id: "gate-headline" },
          "The family",
          el("br"),
          "video library.",
        ),
        el(
          "p",
          { class: "gate-lede" },
          "Watch from the YouTube channels your family chooses.",
        ),
      ),
      el(
        "section",
        { class: "gate-access", "aria-labelledby": "gate-title" },
        el(
          "div",
          { class: "gate-access-meta eyebrow" },
          el("span", {}, setup ? "First run" : "Family account"),
          el("span", { "aria-hidden": "true" }, setup ? "/ 01" : "/ 02"),
        ),
        el(
          "div",
          { class: "gate-access-body" },
          title,
          el(
            "p",
            { class: "gate-description" },
            setup
              ? "Create the first admin account to add channels and family accounts."
              : "Use the username and password for your account.",
          ),
          form,
        ),
      ),
      el(
        "dl",
        { class: "gate-practices" },
        practice("Library", "01", "Watch the videos shared with your account."),
        practice("Admin", "02", "Choose channels and who can watch them."),
      ),
    ),
  );
  if (focus) focusAt(title);
}

function setSession(next, focus = false, message = "") {
  if (session) notify("");
  session = next;
  const { user } = next;
  wordmark.href = user ? "#library" : "#main";
  signOut.hidden = sessionName.hidden = nav.hidden = !user;
  sessionName.textContent = user?.username ?? "";
  nav.replaceChildren();
  if (user) {
    for (const [name, { label }] of Object.entries(routes)) {
      if (name === "admin" && user.role !== "admin") continue;
      nav.append(el("a", { href: `#${name}`, class: `nav-${name}` }, label));
    }
    openRoute(focus);
  } else {
    renderGate(next.setup, message, focus);
  }
}

function finishNavigation(current) {
  const tab = current.section && selectAdminTab(current.root, current.section);
  if (current.focus) {
    const destination = tab || current.root.querySelector("h1") || current.root;
    const scrollTarget =
      tab || current.name === "discover" ? current.root : destination;
    focusAt(destination, scrollTarget);
  }
  current.focus = false;
}

async function openRoute(focus = true, retry = false) {
  const user = session?.user;
  if (!user) return;
  const hash = location.hash.slice(1);
  const section = user.role === "admin" ? adminTabId(hash) : null;
  const name = section ? "admin" : hash === "discover" ? "discover" : "library";
  if (!section && hash !== name)
    history.replaceState(history.state, "", `#${name}`);
  for (const link of nav.children) {
    if (link.hash === `#${name}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }

  if (!retry && view?.name === name && view.user === user) {
    view.section = section;
    view.focus ||= focus;
    if (view.ready) finishNavigation(view);
    return;
  }

  const { label, render } = routes[name];
  const current = replaceView(name, focus);
  current.user = user;
  current.section = section;
  current.root.setAttribute("aria-busy", "true");
  current.root.append(
    el("p", { class: "route-status", role: "status" }, `Opening ${label}…`),
  );
  try {
    const cleanup = await render(current.root, user);
    if (typeof cleanup === "function") current.cleanup = cleanup;
    if (view !== current) {
      disposeView(current);
      return;
    }
  } catch (error) {
    reportError("render", "unknown", error);
    if (view !== current) return;
    errorView(current.root, error.message, () => openRoute(true, true));
  }
  current.root.removeAttribute("aria-busy");
  current.ready = true;
  finishNavigation(current);
}

window.addEventListener("hashchange", () => openRoute());

function beginSessionChange() {
  if (changingSession) return false;
  changingSession = true;
  checkAfterChange ||= Boolean(checkingSession);
  checkingSession = undefined;
  return true;
}

function checkUncertainSession(error) {
  // A lost response can leave a successful cookie change unconfirmed.
  checkAfterChange ||= !(error.status >= 400 && error.status < 500);
}

function finishSessionChange() {
  changingSession = false;
  if (checkAfterChange) {
    checkAfterChange = false;
    void loadSession();
  }
}

signOut.addEventListener("click", async () => {
  if (!beginSessionChange()) return;
  signOut.disabled = true;
  try {
    await api("/api/logout", "POST");
    history.replaceState(
      history.state,
      "",
      `${location.pathname}${location.search}`,
    );
    setSession({ setup: false, user: null }, true);
    sessionChannel?.postMessage(null);
  } catch (error) {
    checkUncertainSession(error);
    reportError("render", "unknown", error);
    notify(error.message);
  } finally {
    finishSessionChange();
    signOut.disabled = false;
    if (!signOut.hidden && document.activeElement === document.body)
      signOut.focus();
  }
});

function validUser(user) {
  return (
    Number.isInteger(user?.id) &&
    typeof user.username === "string" &&
    (user.role === "admin" || user.role === "kid")
  );
}

function invalidSession() {
  const error = new Error("Could not read your sign-in status.");
  reportError("response", "invalid", error);
  return error;
}

async function loadSession({
  focus = false,
  reportFailure = false,
  authChanged = false,
} = {}) {
  if (changingSession) {
    checkAfterChange ||= authChanged;
    return;
  }
  if (
    checkingSession &&
    !authChanged &&
    (!reportFailure || checkingSession.reportFailure)
  )
    return;

  const check = { reportFailure };
  checkingSession = check;
  const previous = session;
  const target = root;
  if (!previous && focus) {
    target.setAttribute("aria-busy", "true");
    target.replaceChildren(
      el("p", { class: "route-status", role: "status" }, "Opening Algonope…"),
    );
  }
  try {
    const next = await api("/api/session");
    if (checkingSession !== check) return;
    if (
      typeof next.setup !== "boolean" ||
      (next.user !== null && !validUser(next.user))
    )
      throw invalidSession();

    if (
      !previous ||
      previous.setup !== next.setup ||
      previous.user?.id !== next.user?.id ||
      previous.user?.role !== next.user?.role
    ) {
      setSession(
        next,
        previous ? !document.hidden : focus,
        previous?.user && !next.user
          ? "Your session ended. Sign in again."
          : "",
      );
    } else if (next.user && previous.user.username !== next.user.username) {
      sessionName.textContent = previous.user.username = next.user.username;
    }
  } catch (error) {
    if (checkingSession !== check) return;
    reportError("render", "unknown", error);
    if (!previous) {
      target.removeAttribute("aria-busy");
      errorView(target, error.message, () => loadSession({ focus: true }));
      if (focus) focusAt(target.querySelector("h1"));
    } else if (reportFailure) {
      notify(error.message);
    }
  } finally {
    if (checkingSession === check) checkingSession = undefined;
  }
}

window.addEventListener("session-unauthorized", () => {
  if (session?.user) void loadSession({ reportFailure: true });
});

function refreshOnReturn() {
  if (session && !document.hidden) void loadSession();
}

window.addEventListener("focus", refreshOnReturn);
document.addEventListener("visibilitychange", refreshOnReturn);
window.addEventListener("pageshow", (event) => {
  if (event.persisted) refreshOnReturn();
});
sessionChannel?.addEventListener("message", () => {
  void loadSession({ authChanged: true, reportFailure: true });
});

void loadSession();
