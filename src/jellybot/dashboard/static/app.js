/*
 * Jellykeeperr owner dashboard. Vanilla JS, no framework, no build step.
 *
 * Rules that keep the page simple and safe:
 *  - API data only enters the DOM through textContent (el() with `text` or text nodes).
 *  - No HTML-string setters, no eval, no inline event attributes (CSP script-src 'self').
 *  - Relative URLs only: the page lives at /ui/ and calls api/... beneath it.
 */
(function () {
  "use strict";

  var CSRF_HEADER = "X-Jellybot-CSRF";
  var POLL_MS = 10000;
  var AUTO_EVERY_MS = 5000;
  var AUTO_MAX_MS = 10 * 60 * 1000;

  var HEALTH_LABEL = { ok: "OK", warn: "Warning", bad: "Problem", idle: "Idle" };
  var HEALTH_SYMBOL = { ok: "✓", warn: "!", bad: "✗", idle: "–" };

  var STEP_INFO = {
    locked: { label: "Locked", symbol: "•", tone: "idle" },
    todo: { label: "To do", symbol: "○", tone: "idle" },
    waiting: { label: "Waiting for you", symbol: "…", tone: "warn" },
    passed: { label: "Passed", symbol: "✓", tone: "ok" },
    failed: { label: "Failed", symbol: "✗", tone: "bad" },
    skipped: { label: "Skipped", symbol: "–", tone: "idle" }
  };

  var STEP_DEFAULT_MSG = {
    passed: "All checks passed.",
    failed: "Some checks failed. Fix the items below, then run the test again.",
    waiting: "Waiting for you to finish the action. Checks run automatically.",
    skipped: "Skipped. You can run the test again at any time."
  };

  var state = {
    view: "boot",          // boot | login | onboarding | monitor | error
    gen: 0,                // bumped on every view change; late responses compare against it
    csrf: "",
    dryRun: false,
    version: "",
    banner: null,          // the alert region of the current view
    busy: false,           // an onboarding action is in flight
    steps: [],
    complete: false,
    selectedId: undefined, // undefined = not chosen yet, null = completion panel
    auto: null,            // automatic re-check of a "waiting" step
    autoStopped: null,     // step id the owner stopped (or timed out) manually
    autoNote: "",
    focusTitle: false,
    focusSummary: false,
    stepNote: null,        // { stepId, text }: inline note for a step action (e.g. 429 cooldown)
    ob: null,              // onboarding view refs
    mon: null              // monitor view refs
  };

  var app = document.getElementById("app");

  /* ---------- small DOM helpers ---------- */

  function has(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function str(value) {
    return value === undefined || value === null ? "" : String(value);
  }

  function arr(value) {
    return Array.isArray(value) ? value : [];
  }

  function appendKids(node, kid) {
    if (kid === undefined || kid === null || kid === false) {
      return;
    }
    if (Array.isArray(kid)) {
      kid.forEach(function (k) {
        appendKids(node, k);
      });
      return;
    }
    node.appendChild(typeof kid === "string" ? document.createTextNode(kid) : kid);
  }

  // el("button", {type: "button", text: "Run", listen: ["click", fn]}, child, ...)
  function el(tag, props) {
    var node = document.createElement(tag);
    var p = props || {};
    Object.keys(p).forEach(function (key) {
      var value = p[key];
      if (value === undefined || value === null || value === false) {
        return;
      }
      if (key === "text") {
        node.textContent = String(value);
      } else if (key === "class") {
        node.className = String(value);
      } else if (key === "listen") {
        node.addEventListener(value[0], value[1]);
      } else {
        node.setAttribute(key, value === true ? "" : String(value));
      }
    });
    for (var i = 2; i < arguments.length; i++) {
      appendKids(node, arguments[i]);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function setRoot(node) {
    clear(app);
    app.appendChild(node);
  }

  function sym(text) {
    return el("span", { class: "sym", "aria-hidden": "true", text: text });
  }

  function chipRaw(cls, symbol, label) {
    return el("span", { class: "chip " + cls }, sym(symbol), el("span", { text: label }));
  }

  function healthKey(status) {
    return has(HEALTH_LABEL, status) ? status : "idle";
  }

  function healthChip(status, label) {
    var key = healthKey(status);
    return chipRaw("chip-" + key, HEALTH_SYMBOL[key], label || HEALTH_LABEL[key]);
  }

  function stepChip(status) {
    var info = has(STEP_INFO, status) ? STEP_INFO[status] : STEP_INFO.todo;
    return chipRaw("chip-" + info.tone, info.symbol, info.label);
  }

  function mutedP(text, extraClass) {
    return el("p", { class: "muted " + (extraClass || ""), text: text });
  }

  /* ---------- HTTP ---------- */

  // Resolves with parsed JSON (or null). Rejects with an Error that has .status (0 = network).
  function request(method, path, body) {
    var opts = { method: method, credentials: "same-origin", cache: "no-store", headers: {} };
    if (method !== "GET") {
      opts.headers[CSRF_HEADER] = state.csrf || "";
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body || {});
    }
    return fetch("api/" + path, opts).then(
      function (res) {
        return res.text().then(
          function (raw) {
            var data = null;
            if (raw) {
              try {
                data = JSON.parse(raw);
              } catch (e) {
                data = null;
              }
            }
            if (!res.ok) {
              var err = new Error(data && typeof data.error === "string" ? data.error : "");
              err.status = res.status;
              throw err;
            }
            return data;
          },
          function () {
            return null;
          }
        );
      },
      function () {
        var netErr = new Error("network");
        netErr.status = 0;
        throw netErr;
      }
    );
  }

  function describe(err) {
    var s = err ? err.status : 0;
    if (s === 401) {
      return "Your session ended. Sign in again.";
    }
    if (s === 409) {
      return "That is not possible right now" + (err.message ? ": " + err.message : ".");
    }
    if (s === 429) {
      return "Too many attempts. Wait a minute, then try again.";
    }
    if (s === 503) {
      return "Jellykeeperr is temporarily unavailable. Try again in a moment.";
    }
    if (s === 0) {
      return "Cannot reach Jellykeeperr. Check the connection or the tunnel, then retry.";
    }
    return "Request failed (HTTP " + s + ").";
  }

  /* ---------- views, banner, lifecycle ---------- */

  // Start a new view: invalidates in-flight responses and stops per-view timers.
  function enter(view) {
    state.gen += 1;
    state.view = view;
    state.auto = null;
    state.autoNote = "";
    if (state.mon) {
      clearTimeout(state.mon.timer);
    }
    state.mon = null;
    state.ob = null;
    state.banner = null;
    state.stepNote = null;
  }

  function makeBanner() {
    var node = el("div", { class: "banner", role: "alert", hidden: true });
    state.banner = node;
    return node;
  }

  function clearNotice() {
    if (state.banner) {
      state.banner.hidden = true;
    }
  }

  function notify(text, retry) {
    var node = state.banner;
    if (!node) {
      return;
    }
    clear(node);
    node.appendChild(el("span", { text: text }));
    if (retry) {
      node.appendChild(
        el("button", {
          type: "button",
          class: "btn",
          text: "Retry",
          listen: [
            "click",
            function () {
              clearNotice();
              retry();
            }
          ]
        })
      );
    }
    node.hidden = false;
  }

  function topbar(extra) {
    return el(
      "header",
      { class: "topbar" },
      el(
        "div",
        { class: "brand" },
        el("h1", { class: "brand-name", text: "Jellykeeperr" }),
        el("span", { class: "brand-sub", text: "Owner dashboard" })
      ),
      el(
        "div",
        { class: "top-right" },
        extra,
        el("button", { type: "button", class: "btn btn-ghost", text: "Log out", listen: ["click", logout] })
      )
    );
  }

  function page(header, body) {
    return el("div", { class: "page" }, header, el("main", { class: "main" }, body));
  }

  function route(session) {
    state.dryRun = !!session.dry_run;
    state.version = str(session.version);
    if (session.onboarding_complete) {
      showMonitor();
    } else {
      showOnboarding();
    }
  }

  function onSignedOut(message) {
    state.csrf = "";
    state.steps = [];
    state.selectedId = undefined;
    viewLogin(message || "Your session ended. Sign in again.");
  }

  function viewError(message, retry) {
    enter("error");
    var banner = makeBanner();
    setRoot(el("main", { class: "main center" }, banner));
    notify(message, retry);
  }

  /* ---------- login ---------- */

  function viewLogin(message) {
    enter("login");
    var banner = makeBanner();
    var help = el("p", {
      id: "token-help",
      class: "muted small",
      text: "Use JELLYBOT_DASHBOARD_TOKEN from ~/stacks/jellybot/.env"
    });
    var input = el("input", {
      id: "token",
      name: "token",
      type: "password",
      autocomplete: "off",
      autocapitalize: "none",
      autocorrect: "off",
      spellcheck: "false",
      required: true,
      "aria-describedby": "token-help"
    });
    var submit = el("button", { type: "submit", class: "btn btn-primary btn-block", text: "Sign in" });
    var form = el(
      "form",
      { class: "login-form", listen: ["submit", onSubmit] },
      el("label", { for: "token", class: "field-label", text: "Dashboard token" }),
      input,
      help,
      submit
    );
    var card = el(
      "section",
      { class: "card login-card" },
      el("h2", { class: "panel-title", text: "Sign in" }),
      banner,
      form
    );
    setRoot(el("main", { class: "main center" }, card));
    if (message) {
      notify(message);
    }
    input.focus();

    function onSubmit(ev) {
      ev.preventDefault();
      if (submit.disabled) {
        return;
      }
      var token = input.value;
      clearNotice();
      if (!token.trim()) {
        notify("Enter the dashboard token.");
        input.focus();
        return;
      }
      submit.disabled = true;
      var gen = state.gen;
      request("POST", "login", { token: token })
        .then(function (data) {
          if (gen !== state.gen) {
            return null;
          }
          state.csrf = str(data && data.csrf);
          input.value = "";
          return request("GET", "session").then(function (session) {
            if (gen === state.gen) {
              state.csrf = str(session.csrf) || state.csrf;
              route(session);
            }
          });
        })
        .catch(function (err) {
          if (gen !== state.gen) {
            return;
          }
          submit.disabled = false;
          if (err.status === 401) {
            notify("That token is not correct.");
          } else {
            notify(describe(err));
          }
          input.select();
        });
    }
  }

  function logout() {
    request("POST", "logout", {})
      .catch(function () {
        return null;
      })
      .then(function () {
        state.csrf = "";
        viewLogin("Signed out.");
      });
  }

  /* ---------- onboarding ---------- */

  function showOnboarding() {
    enter("onboarding");
    state.selectedId = undefined;
    state.complete = false;
    state.steps = [];
    var ob = (state.ob = {});
    ob.count = el("p", { class: "step-count", text: "Loading steps…" });
    ob.progress = el("progress", { class: "progress", max: "1", value: "0", "aria-label": "Onboarding progress" });
    ob.stepper = el("ol", { class: "stepper" });
    ob.panel = el("section", { class: "card panel", "aria-busy": "false" }, mutedP("Loading…"));
    var header = topbar([]);
    var body = el(
      "div",
      { class: "ob" },
      makeBanner(),
      el("div", { class: "ob-head" }, ob.count, ob.progress),
      el(
        "div",
        { class: "ob-grid" },
        el("nav", { class: "card side", "aria-label": "Onboarding steps" }, ob.stepper),
        ob.panel
      )
    );
    setRoot(page(header, body));
    loadOnboarding();
  }

  function loadOnboarding() {
    var gen = state.gen;
    request("GET", "onboarding").then(
      function (data) {
        if (gen !== state.gen) {
          return;
        }
        clearNotice();
        applySteps(data);
        renderOnboarding();
      },
      function (err) {
        if (gen !== state.gen) {
          return;
        }
        if (err.status === 401) {
          onSignedOut();
          return;
        }
        notify(describe(err), loadOnboarding);
      }
    );
  }

  function applySteps(data) {
    state.steps = data && Array.isArray(data.steps) ? data.steps : [];
    state.complete = !!(data && data.complete);
    pickSelected();
  }

  function findStep(id) {
    for (var i = 0; i < state.steps.length; i++) {
      if (state.steps[i].id === id) {
        return state.steps[i];
      }
    }
    return null;
  }

  function indexOfStep(id) {
    for (var i = 0; i < state.steps.length; i++) {
      if (state.steps[i].id === id) {
        return i;
      }
    }
    return -1;
  }

  function isDone(step) {
    return step.status === "passed" || step.status === "skipped";
  }

  function currentStep() {
    return findStep(state.selectedId) || null;
  }

  // First step that is unlocked and not yet passed/skipped; otherwise the last step (or null when complete).
  function defaultStepId() {
    var pending = state.steps.filter(function (s) {
      return !isDone(s) && s.status !== "locked";
    })[0];
    if (pending) {
      return pending.id;
    }
    if (state.complete || state.steps.length === 0) {
      return null;
    }
    return state.steps[state.steps.length - 1].id;
  }

  function pickSelected() {
    if (state.selectedId === null && state.complete) {
      return;
    }
    var sel = findStep(state.selectedId);
    if (sel && sel.status !== "locked") {
      return;
    }
    state.selectedId = defaultStepId();
  }

  function renderOnboarding() {
    if (!state.ob) {
      return;
    }
    renderHeader();
    renderStepper();
    renderPanel();
  }

  function renderHeader() {
    var ob = state.ob;
    var total = state.steps.length;
    var done = state.steps.filter(isDone).length;
    var step = currentStep();
    ob.progress.setAttribute("max", String(total || 1));
    ob.progress.setAttribute("value", String(done));
    if (step) {
      ob.count.textContent = "Step " + (indexOfStep(step.id) + 1) + " of " + total + " · " + done + " done";
    } else if (state.complete) {
      ob.count.textContent = "All " + total + " steps complete";
    } else {
      ob.count.textContent = "No onboarding steps reported";
    }
  }

  function renderStepper() {
    var ob = state.ob;
    var focusedId = null;
    if (document.activeElement && document.activeElement.getAttribute) {
      focusedId = document.activeElement.getAttribute("data-step-id");
    }
    clear(ob.stepper);
    state.steps.forEach(function (s, i) {
      var locked = s.status === "locked";
      var selected = s.id === state.selectedId;
      var button = el(
        "button",
        {
          type: "button",
          class: "step-btn",
          "data-step-id": s.id,
          disabled: locked,
          "aria-current": selected ? "step" : false,
          listen: [
            "click",
            function () {
              selectStep(s.id);
            }
          ]
        },
        el("span", { class: "step-num", "aria-hidden": "true", text: String(i + 1) }),
        el(
          "span",
          { class: "step-main" },
          el("span", { class: "step-title", text: str(s.title) }),
          el("span", { class: "step-meta" }, stepChip(s.status), el("span", { class: "muted small", text: s.required ? "Required" : "Optional" }))
        )
      );
      ob.stepper.appendChild(el("li", { class: selected ? "is-selected" : "" }, button));
    });
    if (focusedId) {
      Array.prototype.forEach.call(ob.stepper.querySelectorAll("button[data-step-id]"), function (b) {
        if (b.getAttribute("data-step-id") === focusedId && !b.disabled) {
          b.focus();
        }
      });
    }
  }

  function selectStep(id) {
    state.selectedId = id;
    state.autoNote = "";
    state.stepNote = null;
    renderOnboarding();
  }

  // Continue: move to the next step, or to the completion panel after the last one.
  function goNext() {
    if (state.busy) {
      return;
    }
    var idx = indexOfStep(state.selectedId);
    var next = state.steps[idx + 1];
    if (next) {
      state.selectedId = next.id;
    } else {
      state.selectedId = state.complete ? null : defaultStepId();
    }
    state.autoNote = "";
    state.focusTitle = true;
    renderOnboarding();
  }

  function renderPanel() {
    var ob = state.ob;
    if (!ob) {
      return;
    }
    syncAuto();
    var step = currentStep();
    var key = step ? step.id : "__none__";
    if (ob.panelKey !== key) {
      ob.panelKey = key;
      ob.actionKey = "";
      buildPanel(step);
      if (state.focusTitle && ob.title) {
        ob.title.focus();
      }
    }
    state.focusTitle = false;
    if (step) {
      // The status chip is refreshed on every render; the rest of the panel only when the step or its actions change.
      if (ob.statusSlot) {
        clear(ob.statusSlot);
        ob.statusSlot.appendChild(stepChip(step.status));
      }
      var sig = [step.id, step.status, step.required ? "req" : "opt", step.start_label || "", state.auto ? "auto" : ""].join("|");
      if (sig !== ob.actionKey) {
        ob.actionKey = sig;
        buildActions(step);
      }
      renderResults(step);
      setAutoLine(state.auto ? "Checking every 5 s." : state.autoNote);
      if (state.focusSummary && ob.summary) {
        ob.summary.focus();
      }
    }
    state.focusSummary = false;
    applyBusy();
  }

  function buildPanel(step) {
    var ob = state.ob;
    var panel = ob.panel;
    clear(panel);
    ob.title = null;
    ob.statusSlot = null;
    ob.summary = null;
    ob.actions = null;
    ob.results = null;
    ob.autoLine = null;
    ob.buttons = {};
    ob.cont = null;

    if (!step) {
      if (state.complete) {
        ob.openBtn = el("button", {
          type: "button",
          class: "btn btn-primary",
          text: "Open monitoring",
          listen: ["click", openMonitoring]
        });
        panel.appendChild(el("h2", { class: "panel-title", tabindex: "-1", text: "Onboarding complete" }));
        panel.appendChild(el("p", { class: "lead", text: "Every required check passes. The monitoring dashboard is unlocked." }));
        panel.appendChild(el("div", { class: "btn-row" }, ob.openBtn));
      } else {
        panel.appendChild(mutedP("No onboarding steps were reported. Retry in a moment."));
      }
      return;
    }

    ob.title = el("h2", { class: "panel-title", id: "step-title", tabindex: "-1", text: str(step.title) });
    ob.statusSlot = el("div", { class: "panel-status" });
    panel.appendChild(
      el(
        "div",
        { class: "panel-head" },
        el("div", null, el("p", { class: "eyebrow", text: step.required ? "Required step" : "Optional step" }), ob.title),
        ob.statusSlot
      )
    );
    if (step.description) {
      panel.appendChild(el("p", { class: "lead", text: str(step.description) }));
    }
    var instructions = arr(step.instructions);
    if (instructions.length) {
      panel.appendChild(
        el(
          "ol",
          { class: "instructions" },
          instructions.map(function (line) {
            return el("li", { text: str(line) });
          })
        )
      );
    }
    ob.actions = el("div", { class: "actions" });
    ob.results = el("div", { class: "results" });
    ob.cont = el("button", {
      type: "button",
      class: "btn btn-primary",
      text: "Continue",
      listen: ["click", goNext]
    });
    panel.appendChild(ob.actions);
    panel.appendChild(ob.results);
    panel.appendChild(el("div", { class: "panel-foot" }, ob.cont));
  }

  function buildActions(step) {
    var ob = state.ob;
    var box = ob.actions;
    clear(box);
    var st = step.status;
    var buttons = {};
    var canAct = st !== "locked";
    var canStart = !!step.start_label && (st === "todo" || st === "failed" || st === "waiting");
    var canSkip = !step.required && (st === "todo" || st === "failed" || st === "waiting");

    if (canStart) {
      buttons.start = el("button", {
        type: "button",
        class: "btn btn-primary",
        text: str(step.start_label),
        listen: [
          "click",
          function () {
            startStep(step.id);
          }
        ]
      });
    }
    if (canAct) {
      buttons.test = el("button", {
        type: "button",
        class: canStart ? "btn" : "btn btn-primary",
        text: "Run test",
        listen: [
          "click",
          function () {
            runTest(step.id);
          }
        ]
      });
    }
    if (canSkip) {
      buttons.skip = el("button", {
        type: "button",
        class: "btn btn-ghost",
        text: "Skip this step",
        listen: [
          "click",
          function () {
            skipStep(step.id);
          }
        ]
      });
    }
    if (state.auto && state.auto.stepId === step.id) {
      buttons.stop = el("button", {
        type: "button",
        class: "btn",
        text: "Stop automatic checks",
        listen: [
          "click",
          function () {
            stopWaiting(step.id, "Automatic checks stopped. Press Run test to check again.");
          }
        ]
      });
    }
    box.appendChild(el("div", { class: "btn-row" }, buttons.start, buttons.test, buttons.skip, buttons.stop));
    ob.autoLine = el("p", { class: "auto-line muted small" });
    box.appendChild(ob.autoLine);
    ob.buttons = buttons;
  }

  function setAutoLine(text) {
    if (state.ob && state.ob.autoLine) {
      state.ob.autoLine.textContent = str(text);
    }
  }

  // Disable every action while a request is in flight. Stop stays usable.
  function applyBusy() {
    var ob = state.ob;
    if (!ob || !ob.panel) {
      return;
    }
    var busy = state.busy;
    var buttons = ob.buttons || {};
    Object.keys(buttons).forEach(function (key) {
      if (key !== "stop") {
        buttons[key].disabled = busy;
      }
    });
    if (ob.cont) {
      var step = currentStep();
      ob.cont.disabled = busy || !step || !isDone(step);
    }
    ob.panel.setAttribute("aria-busy", busy ? "true" : "false");
  }

  function renderResults(step) {
    var box = state.ob.results;
    clear(box);
    state.ob.summary = null;
    if (state.stepNote && state.stepNote.stepId === step.id) {
      box.appendChild(el("p", { class: "step-note", role: "alert", text: state.stepNote.text }));
    }
    if (step.status === "locked") {
      box.appendChild(mutedP("Finish the earlier steps first."));
      return;
    }
    var result = step.result;
    if (!result) {
      box.appendChild(mutedP("Not checked yet."));
      return;
    }
    var tone = has(STEP_INFO, result.status) ? STEP_INFO[result.status].tone : "idle";
    var message = str(result.message) || STEP_DEFAULT_MSG[result.status] || "";
    var summary = el(
      "div",
      { class: "summary summary-" + tone, role: "status", tabindex: "-1" },
      sym(has(STEP_INFO, result.status) ? STEP_INFO[result.status].symbol : "•"),
      el("p", { text: message })
    );
    state.ob.summary = summary;
    box.appendChild(summary);

    var checks = arr(result.checks);
    if (checks.length) {
      box.appendChild(
        el(
          "ul",
          { class: "checks" },
          checks.map(function (c) {
            var ok = !!c.ok;
            return el(
              "li",
              { class: "check " + (ok ? "check-ok" : "check-bad") },
              sym(ok ? "✓" : "✗"),
              el("span", { class: "sr-only", text: ok ? "Passed: " : "Failed: " }),
              el(
                "div",
                { class: "check-body" },
                el("p", { class: "check-name", text: str(c.name) }),
                c.detail ? el("p", { class: "check-detail", text: str(c.detail) }) : null,
                !ok && c.hint ? el("p", { class: "check-hint", text: "What to do: " + str(c.hint) }) : null
              )
            );
          })
        )
      );
    }
  }

  function runTest(stepId) {
    state.autoStopped = null;
    stepAction(stepId, "test", true);
  }

  function startStep(stepId) {
    state.autoStopped = null;
    stepAction(stepId, "start", true);
  }

  function skipStep(stepId) {
    stepAction(stepId, "skip", true);
  }

  // Runs one onboarding action, then reloads the whole step list so every status is current.
  function stepAction(stepId, action, manual) {
    if (state.busy || state.view !== "onboarding") {
      return;
    }
    var gen = state.gen;
    var wasComplete = state.complete;
    state.busy = true;
    state.autoNote = "";
    state.stepNote = null;
    if (manual) {
      state.focusSummary = true;
    }
    clearNotice();
    applyBusy();
    var path = "onboarding/" + encodeURIComponent(stepId) + "/" + action;
    request("POST", path, {})
      .then(function (view) {
        if (gen !== state.gen) {
          return null;
        }
        if (view && view.id) {
          var idx = indexOfStep(view.id);
          if (idx >= 0) {
            state.steps[idx] = view;
          }
        }
        return request("GET", "onboarding").then(function (data) {
          if (gen === state.gen) {
            applySteps(data);
          }
        });
      })
      .catch(function (err) {
        if (gen !== state.gen) {
          return;
        }
        if (err.status === 401) {
          onSignedOut();
          return;
        }
        if (err.status === 429) {
          // e.g. "wait N s before starting again": show it on the step, keep the page usable.
          state.stepNote = { stepId: stepId, text: err.message || describe(err) };
          return;
        }
        notify(describe(err));
      })
      .then(function () {
        if (gen !== state.gen) {
          return;
        }
        state.busy = false;
        if (!wasComplete && state.complete) {
          state.selectedId = null;
        }
        if (state.auto) {
          state.auto.nextAt = Date.now() + AUTO_EVERY_MS;
        }
        renderOnboarding();
      });
  }

  // A "waiting" step is re-tested every 5 s for up to 10 minutes while the tab is visible.
  function syncAuto() {
    var step = currentStep();
    var waiting = !!step && step.status === "waiting";
    if (!waiting) {
      state.auto = null;
      state.autoStopped = null;
      return;
    }
    if (state.auto && state.auto.stepId !== step.id) {
      state.auto = null;
    }
    if (state.auto || state.autoStopped === step.id) {
      return;
    }
    var now = Date.now();
    state.auto = { stepId: step.id, since: now, nextAt: now + AUTO_EVERY_MS };
    state.autoNote = "";
  }

  function stopWaiting(stepId, note) {
    state.autoStopped = stepId;
    state.auto = null;
    state.autoNote = note;
    renderPanel();
  }

  function tickAuto() {
    var a = state.auto;
    if (!a) {
      return;
    }
    var now = Date.now();
    var elapsed = now - (a.since || now);
    if (elapsed >= AUTO_MAX_MS) {
      stopWaiting(a.stepId, "Stopped after 10 minutes. Press Run test to keep checking.");
      return;
    }
    if (document.hidden) {
      setAutoLine("Paused while this tab is hidden.");
      return;
    }
    if (state.busy) {
      setAutoLine("Checking…");
      return;
    }
    if (now >= a.nextAt) {
      setAutoLine("Checking…");
      stepAction(a.stepId, "test", false);
      return;
    }
    setAutoLine(
      "Checking again in " +
        Math.ceil((a.nextAt - now) / 1000) +
        " s. Stops after 10 minutes (" +
        Math.floor(elapsed / 60000) +
        " min so far)."
    );
  }

  function openMonitoring() {
    var gen = state.gen;
    request("GET", "session").then(
      function (session) {
        if (gen !== state.gen) {
          return;
        }
        state.csrf = str(session.csrf) || state.csrf;
        route(session);
      },
      function (err) {
        if (gen !== state.gen) {
          return;
        }
        if (err.status === 401) {
          onSignedOut();
          return;
        }
        notify(describe(err), openMonitoring);
      }
    );
  }

  /* ---------- monitoring ---------- */

  function showMonitor() {
    enter("monitor");
    var mon = (state.mon = { timer: null, inFlight: false, lastOk: 0, staleReason: "", grid: null });
    mon.chips = el("div", { class: "chips" });
    mon.age = el("span", { class: "muted small", text: "not updated yet" });
    mon.stale = el("p", { class: "stale", role: "status", hidden: true });
    mon.grid = el("div", { class: "grid" });
    mon.version = el("span", { class: "muted small", text: state.version ? "Version " + state.version : "" });
    var footer = el(
      "footer",
      { class: "foot" },
      el("button", {
        type: "button",
        class: "link-btn",
        text: "Re-run onboarding",
        listen: ["click", rerunOnboarding]
      }),
      mon.version
    );
    var body = el("div", { class: "mon" }, makeBanner(), mon.stale, mon.grid, footer);
    setRoot(page(topbar([mon.chips, mon.age]), body));
    pollDashboard();
  }

  function rerunOnboarding() {
    if (!window.confirm("Re-run onboarding? All onboarding results are cleared, and monitoring stays hidden until the required steps pass again.")) {
      return;
    }
    var gen = state.gen;
    request("POST", "onboarding/reset", {}).then(
      function () {
        if (gen === state.gen) {
          showOnboarding();
        }
      },
      function (err) {
        if (gen !== state.gen) {
          return;
        }
        if (err.status === 401) {
          onSignedOut();
          return;
        }
        notify(describe(err), rerunOnboarding);
      }
    );
  }

  function scheduleNext() {
    var mon = state.mon;
    if (!mon || state.view !== "monitor" || document.hidden) {
      return;
    }
    clearTimeout(mon.timer);
    mon.timer = setTimeout(pollDashboard, POLL_MS);
  }

  function pollDashboard() {
    var mon = state.mon;
    if (!mon || state.view !== "monitor" || mon.inFlight || document.hidden) {
      return;
    }
    clearTimeout(mon.timer);
    mon.timer = null;
    mon.inFlight = true;
    var gen = state.gen;
    request("GET", "dashboard").then(
      function (data) {
        if (gen !== state.gen) {
          return;
        }
        mon.inFlight = false;
        mon.lastOk = Date.now();
        mon.staleReason = "";
        mon.stale.hidden = true;
        clearNotice();
        renderMonitor(data && data.widgets);
        scheduleNext();
      },
      function (err) {
        if (gen !== state.gen) {
          return;
        }
        mon.inFlight = false;
        if (err.status === 401) {
          onSignedOut();
          return;
        }
        if (err.status === 409) {
          showOnboarding();
          return;
        }
        mon.staleReason = describe(err);
        refreshAge();
        scheduleNext();
      }
    );
  }

  function renderMonitor(list) {
    var mon = state.mon;
    var widgets = arr(list).slice();
    widgets.sort(function (a, b) {
      return (Number(a.order) || 100) - (Number(b.order) || 100);
    });
    renderChips(widgets);
    clear(mon.grid);
    if (!widgets.length) {
      mon.grid.appendChild(mutedP("No panels yet."));
    }
    widgets.forEach(function (w) {
      mon.grid.appendChild(widgetCard(w));
    });
    refreshAge();
  }

  function findWidget(widgets, id) {
    return widgets.filter(function (w) {
      return w.id === id;
    })[0];
  }

  function renderChips(widgets) {
    var mon = state.mon;
    var avail = findWidget(widgets, "availability");
    var mode = findWidget(widgets, "mode");
    clear(mon.chips);
    if (avail) {
      var availStatus = avail.data ? avail.data.status : "idle";
      mon.chips.appendChild(healthChip(availStatus, str(avail.data && avail.data.value) || "Unknown"));
    }
    if (mode) {
      var modeStatus = mode.data ? mode.data.status : "idle";
      mon.chips.appendChild(healthChip(modeStatus, str(mode.data && mode.data.value) || "Mode"));
    } else {
      mon.chips.appendChild(healthChip(state.dryRun ? "warn" : "ok", state.dryRun ? "DRY RUN" : "LIVE"));
    }
  }

  // "updated 12s ago", and the stale warning when the last poll failed.
  function refreshAge() {
    var mon = state.mon;
    if (!mon) {
      return;
    }
    var secs = mon.lastOk ? Math.max(0, Math.floor((Date.now() - mon.lastOk) / 1000)) : null;
    mon.age.textContent = secs === null ? "not updated yet" : "updated " + secs + "s ago";
    if (mon.staleReason) {
      mon.stale.textContent =
        "Could not refresh: " + mon.staleReason + (secs === null ? "" : " Showing data from " + secs + "s ago.");
      mon.stale.hidden = false;
    }
  }

  function widgetCard(w) {
    try {
      var size = w.size === "m" || w.size === "l" ? w.size : "s";
      var card = el(
        "section",
        { class: "card widget w-" + size },
        el("h3", { class: "widget-title", text: str(w.title) || str(w.id) || "Panel" })
      );
      var body = widgetBody(w);
      appendKids(card, body);
      return card;
    } catch (e) {
      return el(
        "section",
        { class: "card widget w-s" },
        el("h3", { class: "widget-title", text: str(w.title) || str(w.id) || "Panel" }),
        mutedP("This panel could not be shown.")
      );
    }
  }

  function widgetBody(w) {
    var d = w.data || {};
    if (w.kind === "stat") {
      var key = healthKey(d.status);
      return [
        el(
          "p",
          { class: "stat-value" },
          el("span", { text: d.value === undefined || d.value === null ? "–" : String(d.value) }),
          d.unit ? el("span", { class: "stat-unit", text: " " + str(d.unit) }) : null
        ),
        el(
          "div",
          { class: "stat-foot" },
          healthChip(key),
          d.trend ? el("span", { class: "muted small", text: str(d.trend) }) : null
        )
      ];
    }
    if (w.kind === "health" || w.kind === "list") {
      var items = arr(d.items);
      if (!items.length) {
        return [mutedP(str(d.empty) || (w.kind === "health" ? "Nothing reported." : "Nothing to show."), "empty")];
      }
      return [
        el(
          "ul",
          { class: "rows" },
          items.map(function (it) {
            var detail = w.kind === "health" ? it.detail : it.meta;
            return el(
              "li",
              { class: "row" },
              el(
                "div",
                { class: "row-main" },
                el("span", { class: "row-title", text: str(w.kind === "health" ? it.name : it.text) }),
                detail ? el("span", { class: "muted small", text: str(detail) }) : null
              ),
              healthChip(it.status)
            );
          })
        )
      ];
    }
    if (w.kind === "table") {
      var rows = arr(d.rows);
      if (!rows.length) {
        return [mutedP(str(d.empty) || "Nothing to show.", "empty")];
      }
      return [
        el(
          "div",
          { class: "table-wrap", tabindex: "0", role: "region", "aria-label": str(w.title) || "Table" },
          el(
            "table",
            { class: "data" },
            el(
              "thead",
              null,
              el(
                "tr",
                null,
                arr(d.columns).map(function (c) {
                  return el("th", { scope: "col", text: str(c) });
                })
              )
            ),
            el(
              "tbody",
              null,
              rows.map(function (r) {
                return el(
                  "tr",
                  null,
                  arr(r).map(function (cell) {
                    return el("td", { text: str(cell) });
                  })
                );
              })
            )
          )
        )
      ];
    }
    return [mutedP("Unsupported panel type: " + str(w.kind), "")];
  }

  /* ---------- timers and events ---------- */

  function onVisibility() {
    if (state.view === "monitor" && state.mon) {
      if (document.hidden) {
        clearTimeout(state.mon.timer);
      } else {
        pollDashboard();
      }
    }
    if (state.view === "onboarding" && state.auto && !document.hidden) {
      state.auto.nextAt = Date.now();
    }
  }

  function onSecondTick() {
    if (state.view === "monitor") {
      refreshAge();
    }
    if (state.auto) {
      tickAuto();
    }
  }

  /* ---------- boot ---------- */

  function boot() {
    // Relative API URLs need the trailing slash: /ui/ not /ui.
    if (location.pathname.charAt(location.pathname.length - 1) !== "/") {
      location.replace(location.pathname + "/" + location.search);
      return;
    }
    enter("boot");
    setRoot(el("main", { class: "main center" }, makeBanner(), mutedP("Loading dashboard…")));
    request("GET", "session").then(
      function (session) {
        state.csrf = str(session.csrf);
        route(session);
      },
      function (err) {
        if (err.status === 401) {
          viewLogin();
          return;
        }
        viewError(describe(err), boot);
      }
    );
  }

  document.addEventListener("visibilitychange", onVisibility);
  window.setInterval(onSecondTick, 1000);
  boot();
})();
