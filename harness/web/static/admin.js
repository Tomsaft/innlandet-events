// Beveg admin: review how the pipeline handled duplicates and correct mistakes.
// Plain JS, no libraries. All API text goes through textContent / createElement
// (titles come from scraped sites), never innerHTML.
"use strict";

(() => {
  // ---------- helpers ----------

  const $ = (id) => document.getElementById(id);

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }

  const DT = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Oslo", weekday: "short", day: "numeric", month: "short",
    year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const D_ONLY = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC", weekday: "short", day: "numeric", month: "short", year: "numeric",
  });
  const T_ONLY = new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Oslo", hour: "2-digit", minute: "2-digit" });
  const D_OSLO = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Oslo", weekday: "short", day: "numeric", month: "short", year: "numeric",
  });
  const DAY_KEY = new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Oslo", year: "numeric", month: "2-digit", day: "2-digit" });
  const ZWSP = String.fromCharCode(0x200b); // break opportunity in long rule names
  const DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/;

  function fmtDate(v) {
    if (v === null || v === undefined || v === "") return "–";
    const s = String(v);
    // A bare date is a calendar day, not UTC midnight; don't shift it.
    if (DATE_ONLY_RE.test(s)) {
      const d = new Date(s + "T00:00:00Z");
      return isNaN(d) ? s : D_ONLY.format(d);
    }
    const d = new Date(s);
    return isNaN(d) ? s : DT.format(d);
  }

  function sameInstant(a, b) {
    if (a === b) return true;
    if (!a || !b) return false;
    const da = new Date(a), db = new Date(b);
    return !isNaN(da) && !isNaN(db) && da.getTime() === db.getTime();
  }

  const norm = (v) => (v === null || v === undefined ? "" : String(v)).trim().toLowerCase();

  function fmtValue(v) {
    if (v === null || v === undefined) return "–";
    if (typeof v === "number") return Number.isInteger(v) ? String(v) : String(Math.round(v * 1000) / 1000);
    if (typeof v === "boolean") return v ? "yes" : "no";
    if (typeof v === "object") {
      try { return JSON.stringify(v); } catch { return String(v); }
    }
    return String(v);
  }

  function announce(msg) {
    const live = $("live");
    live.textContent = "";
    setTimeout(() => { live.textContent = msg; }, 30);
  }

  function safeUrl(u) {
    try {
      const url = new URL(String(u), location.href);
      return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
    } catch { return null; }
  }

  // ---------- API ----------

  class AuthError extends Error {}
  class ApiError extends Error {
    constructor(msg, status) { super(msg); this.status = status || 0; }
  }

  async function api(method, path, body, { authCall = false } = {}) {
    const opts = { method, credentials: "same-origin", headers: { Accept: "application/json" } };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch {
      throw new ApiError("Could not reach the server. Is it running?");
    }
    let data = null;
    const text = await res.text().catch(() => "");
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    const errText = data && typeof data.error === "string" && data.error ? data.error : null;
    if (res.status === 401) {
      if (authCall) throw new ApiError(errText || "Wrong username or password.", 401);
      showLogin("Your session has ended. Please log in again.");
      throw new AuthError(errText || "Not logged in");
    }
    if (!res.ok) throw new ApiError(errText || `Request failed (HTTP ${res.status}).`, res.status);
    if (data === null) throw new ApiError("The server sent an unexpected response.");
    return data;
  }

  // ---------- state ----------

  const TABS = ["merged", "near_miss", "skipped", "events", "overrides", "log"];
  const SEARCHABLE = new Set(["merged", "near_miss", "skipped", "events"]);
  const EMPTY = {
    merged: "No merged events in the latest run.",
    near_miss: "No near misses in the latest run.",
    skipped: "No skipped events in the latest run.",
    events: "No events in the latest run.",
    overrides: "No overrides yet.",
    log: "No admin actions logged yet.",
  };
  const S = { tab: "merged", q: "", reqSeq: 0, jumpTo: null, flash: "", flashCls: "", evFilter: "all" };

  // ---------- views ----------

  function showLogin(message) {
    $("boot").hidden = true;
    $("dash-view").hidden = true;
    $("logout").hidden = true;
    $("login-view").hidden = false;
    const err = $("login-error");
    err.textContent = message || "";
    err.hidden = !message;
    $("login-submit").disabled = false;
    $("login-pass").value = "";
    $("login-user").focus();
  }

  function showDash() {
    $("boot").hidden = true;
    $("login-view").hidden = true;
    $("dash-view").hidden = false;
    $("logout").hidden = false;
    loadSummary();
    selectTab(S.tab, false);
  }

  // ---------- login / logout ----------

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const user = $("login-user").value.trim();
    const pass = $("login-pass").value;
    const err = $("login-error");
    if (!user || !pass) {
      err.textContent = "Enter both username and password.";
      err.hidden = false;
      return;
    }
    const btn = $("login-submit");
    btn.disabled = true;
    btn.textContent = "Logging in…";
    err.hidden = true;
    try {
      await api("POST", "/api/admin/login", { username: user, password: pass }, { authCall: true });
      $("login-pass").value = "";
      showDash();
      $("dash-h").setAttribute("tabindex", "-1");
      $("dash-h").focus();
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
      $("login-pass").focus();
    } finally {
      btn.disabled = false;
      btn.textContent = "Log in";
    }
  });

  $("logout").addEventListener("click", async () => {
    const btn = $("logout");
    btn.disabled = true;
    try { await api("POST", "/api/admin/logout", {}); } catch { /* log out locally anyway */ }
    btn.disabled = false;
    showLogin("You are logged out.");
  });

  // ---------- summary ----------

  const COUNT_LABELS = [
    ["input", "Input events"], ["published", "Published"], ["merged", "Merged"],
    ["near_miss", "Near misses"], ["skipped", "Skipped"], ["overrides_active", "Active overrides"],
    ["overrides_conflict", "Override conflicts"], ["not_enriched", "Not enriched"],
    ["suspect_review", "Suspected injections"],
  ];
  const REASON_TEXT = { budget: "AI budget ran out", failed: "AI reply failed", limit: "skipped by --limit", suspect: "held back: possible prompt injection" };

  async function loadSummary() {
    const errEl = $("summary-error");
    try {
      renderSummary(await api("GET", "/api/admin/summary"));
      errEl.hidden = true;
    } catch (ex) {
      if (ex instanceof AuthError) return;
      errEl.textContent = "Could not load the summary: " + ex.message;
      errEl.hidden = false;
    }
  }

  function renderSummary(sum) {
    if (!sum || typeof sum !== "object") return;
    const run = sum.run || {};
    const c = sum.counts || {};
    const bits = [];
    if (run.id !== undefined && run.id !== null) bits.push(`Run ${run.id}`);
    if (run.stage) bits.push(`stage: ${run.stage}`);
    if (run.started_at) bits.push(`started ${fmtDate(run.started_at)}`);
    $("run-info").textContent = bits.length ? bits.join(" · ") : "No pipeline run found yet.";

    const dl = $("counts");
    dl.replaceChildren(...COUNT_LABELS.map(([k, label]) => {
      if (k === "suspect_review") return suspectReviewCount(label, c.suspect_review, c.suspect_in_halted_run);
      if (k === "overrides_conflict") {
        const n = Number(c[k]);
        const bad = Number.isFinite(n) && n > 0;
        return h("div", { class: "a-count-conflict" + (bad ? " is-bad" : "") },
          h("dt", { text: label }), h("dd", { text: c[k] ?? "–" }),
          bad ? h("dd", { class: "a-count-hint", text: "corrections that the latest data could not apply; see Overrides" }) : null);
      }
      if (k === "not_enriched") {
        // Informational: stored but not public. Neutral style, never red.
        const by = c.not_enriched_by_reason && typeof c.not_enriched_by_reason === "object" ? c.not_enriched_by_reason : {};
        const parts = Object.entries(by).filter(([, n]) => Number(n) > 0)
          .map(([r, n]) => `${REASON_TEXT[r] || r}: ${n}`);
        return h("div", { class: "a-count-info" },
          h("dt", { text: label }), h("dd", { text: c[k] ?? "–" }),
          h("dd", { class: "a-count-hint", text: "stored, but not enriched by the AI (budget ran out, reply failed, --limit, or held back as a possible prompt injection), so not published" }),
          parts.length ? h("dd", { class: "a-count-hint a-count-break", text: parts.join(" · ") }) : null);
      }
      return h("div", {}, h("dt", { text: label }), h("dd", { text: c[k] ?? "–" }));
    }).filter(Boolean));

    const lost = Number(c.lost);
    const box = $("lost");
    box.classList.toggle("ok", lost === 0);
    box.classList.toggle("bad", Number.isFinite(lost) && lost !== 0);
    $("lost-n").textContent = Number.isFinite(lost) ? String(lost) : "–";

    renderHalt(sum.halt);
    renderDeps(sum.dependencies);
  }

  // Human review of suspected prompt injections: {pending, approved, held}.
  // Pending > 0 says "Needs attention" in words, not only by colour.
  // halted: counts.suspect_in_halted_run (suspects from the newest, halted enrich run).
  function suspectReviewCount(label, sr, halted) {
    if (!sr || typeof sr !== "object") return null;   // older server without the review gate
    const num = (v) => { const n = Number(v); return Number.isFinite(n) && n > 0 ? n : 0; };
    const p = num(sr.pending), a = num(sr.approved), held = num(sr.held), hr = num(halted);
    return h("div", { class: "a-count-review" + (p > 0 ? " is-bad" : "") },
      h("dt", { text: label }),
      h("dd", { class: "a-count-line", text: `${p} awaiting review, ${a} approved, ${held} kept hidden` }),
      p > 0 ? h("dd", { class: "a-count-hint" },
        h("strong", { text: "Needs attention: " }),
        `${p} event${p === 1 ? "" : "s"} held back until a person reviews ${p === 1 ? "it" : "them"}. `,
        h("button", { class: "btn btn-plain btn-sm", type: "button", onclick: showNeedsReview }, "Show them"))
        : null,
      hr > 0 ? h("dd", { class: "a-count-hint" },
        h("strong", { text: `${hr} of them ${hr === 1 ? "is" : "are"} from a halted run; ` }),
        `reviewing ${hr === 1 ? "it" : "them"} is the way out of the halt.`)
        : null);
  }

  function showNeedsReview() {
    S.evFilter = "review";
    S.q = "";
    $("search").value = "";
    selectTab("events", true);
  }

  // Kill switch: the pipeline stopped a run; the public site keeps the last good run.
  // All values are ratios (0..1). Each reason carries `bound`: "min" trips when
  // value < threshold, "max" when value > threshold; `kind` here is only a fallback.
  const HALT_COND = {
    source_drop: { label: "Source returned far fewer items than last time", kind: "min", unit: "of last run" },
    suspect_share: { label: "Too many suspected prompt injections", kind: "max", unit: "of items" },
    failed_share: { label: "Too many failed AI replies", kind: "max", unit: "of items" },
    budget_coverage: { label: "AI budget ran out too early", kind: "min", unit: "of planned items enriched" },
  };

  function pct(v) {
    const n = Number(v);
    if (v === null || v === undefined || v === "" || !Number.isFinite(n)) return null;
    return `${Math.round(n * 1000) / 10} %`;
  }

  function renderHalt(halt) {
    const box = $("halt");
    if (!halt || typeof halt !== "object") {
      $("halt-reasons").replaceChildren();
      box.hidden = true;
      return;
    }
    const runBits = [];
    if (halt.run_id !== undefined && halt.run_id !== null) runBits.push(`run ${halt.run_id}`);
    if (halt.started_at) runBits.push(`started ${fmtDate(halt.started_at)}`);
    $("halt-msg").textContent = "Last pipeline run was halted by the kill switch"
      + (runBits.length ? ` (${runBits.join(", ")})` : "")
      + ". The public list still shows the last good run.";

    const reasons = Array.isArray(halt.reasons) ? halt.reasons.filter((r) => r && typeof r === "object") : [];
    $("halt-reasons").replaceChildren(...reasons.map((r) => {
      const cond = HALT_COND[r.condition] || { label: String(r.condition ?? "Unknown condition"), kind: null, unit: "" };
      const bound = r.bound === "min" || r.bound === "max" ? r.bound : cond.kind;
      const source = r.source !== null && r.source !== undefined && r.source !== "" ? String(r.source) : null;
      const v = pct(r.value), t = pct(r.threshold);
      let nums = null;
      if (v !== null && t !== null) {
        const lim = bound === "min" ? "minimum" : bound === "max" ? "maximum" : "threshold";
        nums = `${v}${cond.unit ? " " + cond.unit : ""} (${lim} ${t})`;
      } else if (v !== null) nums = v + (cond.unit ? " " + cond.unit : "");
      const why = r.why ? String(r.why) : null;
      const hint = r.condition === "source_drop"
        ? h("span", { class: "a-halt-hint" }, "If this drop is expected, accept it with: ",
          h("code", { text: `python run.py enrich --accept-drop ${source || "<source>"} --accept-reason "…"` }))
        : null;
      const review = r.condition === "suspect_share"
        ? h("span", { class: "a-halt-hint" }, "A person can approve or keep hidden each held event. Once reviewed, an event no longer counts against " +
          "the next run, as long as its text is unchanged; new suspects can still trip the limit. ",
          h("button", { class: "btn btn-secondary btn-sm", type: "button", onclick: showNeedsReview }, "Review the held events"))
        : null;
      return h("li", {},
        h("strong", { text: cond.label + (source && !(why || "").includes(source) ? ` (${source})` : "") }),
        nums ? [": ", h("span", { class: "a-halt-num", text: nums })] : null,
        why ? (nums ? " – " : ": ") + why : null,
        hint, review);
    }));
    if (!reasons.length) $("halt-reasons").append(h("li", { text: "No reason was recorded." }));

    const n = Number(halt.consecutive);
    $("halt-count").textContent = `Halted runs in a row: ${Number.isFinite(n) ? n : "–"}`;

    const ab = $("halt-abandoned");
    if (halt.abandoned === true) {
      ab.replaceChildren(
        "Autonomous operation is off: a STOP file was written. Find the cause, delete ",
        h("code", { text: "STOP" }), ", check with a real ", h("code", { text: "python run.py eval" }),
        ", then run one real ", h("code", { text: "python run.py all" }),
        ". See docs/safe-operation.md, “Re-enabling”.");
      ab.hidden = false;
    } else {
      ab.textContent = "";
      ab.hidden = true;
    }

    // The 3rd halt tried to write STOP but could not: autonomy is still ON.
    const abErr = $("halt-abandon-error");
    const errText = typeof halt.abandon_error === "string" ? halt.abandon_error.trim() : "";
    if (errText) {
      abErr.replaceChildren(
        "Abandonment FAILED: the STOP file could not be written (", errText,
        "). Autonomous operation is NOT switched off; create ", h("code", { text: "STOP" }),
        " by hand and fix the cause.");
      abErr.hidden = false;
    } else {
      abErr.replaceChildren();
      abErr.hidden = true;
    }
    box.hidden = false;
  }

  // Circuit breaker per outside endpoint (this server process, resets on restart).
  // Paused/testing get a text badge and a thick border, not colour alone.
  const DEP_STATE = {
    closed: { badge: "OK", cls: "is-ok" },
    open: { badge: "Paused", cls: "is-paused" },
    half_open: { badge: "Testing", cls: "is-testing" },
  };

  function renderDeps(deps) {
    const box = $("deps");
    const list = $("deps-list");
    if (!Array.isArray(deps) || !deps.length) {
      list.replaceChildren();
      box.hidden = true;
      return;
    }
    list.replaceChildren(...deps.filter((d) => d && typeof d === "object").map((d) => {
      const st = DEP_STATE[d.state] || { badge: String(d.state ?? "unknown"), cls: "" };
      const secs = Number(d.open_for_s);
      let what;
      if (d.state === "closed") what = null;   // the "OK" badge says it
      else if (d.state === "open") what = Number.isFinite(secs) ? `paused, calls resume in ${secs} s` : "paused";
      else if (d.state === "half_open") what = "testing again after a pause";
      else what = "state unknown";
      const fails = Number(d.fails_in_a_row);
      const opened = Number(d.times_opened);
      const extra = [
        `failures in a row: ${Number.isFinite(fails) ? fails : "–"}`,
        `paused ${Number.isFinite(opened) ? opened : "–"} ${opened === 1 ? "time" : "times"} since start`,
      ].join(" · ");
      return h("li", { class: "a-dep " + st.cls },
        h("span", { class: "a-dep-badge", text: st.badge }),
        h("span", { class: "a-dep-text" },
          h("strong", { text: String(d.name ?? "Unknown service") }),
          what ? h("span", { text: what }) : null,
          h("span", { class: "a-dep-extra", text: extra })));
    }));
    box.hidden = false;
  }

  // ---------- tabs ----------

  const tabButtons = () => Array.from(document.querySelectorAll(".a-tabs [role=tab]"));

  function selectTab(tab, focus) {
    if (!TABS.includes(tab)) tab = "merged";
    S.tab = tab;
    for (const b of tabButtons()) {
      const on = b.dataset.tab === tab;
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
      if (on && focus) b.focus();
    }
    $("panel").setAttribute("aria-labelledby", "tab-" + tab);
    $("search-wrap").hidden = !SEARCHABLE.has(tab);
    loadTab();
  }

  document.querySelector(".a-tabs").addEventListener("click", (e) => {
    const b = e.target.closest("[role=tab]");
    if (b) selectTab(b.dataset.tab, false);
  });
  document.querySelector(".a-tabs").addEventListener("keydown", (e) => {
    const btns = tabButtons();
    const i = btns.findIndex((b) => b.dataset.tab === S.tab);
    let j = null;
    if (e.key === "ArrowRight") j = (i + 1) % btns.length;
    else if (e.key === "ArrowLeft") j = (i - 1 + btns.length) % btns.length;
    else if (e.key === "Home") j = 0;
    else if (e.key === "End") j = btns.length - 1;
    if (j === null) return;
    e.preventDefault();
    selectTab(btns[j].dataset.tab, true);
  });

  let searchTimer = null;
  $("search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      const q = $("search").value.trim();
      if (q === S.q) return;
      S.q = q;
      loadTab();
    }, 300);
  });

  // ---------- panel loading ----------

  function panelState(cls, text) {
    $("panel").replaceChildren(h("p", { class: cls, text }));
  }

  async function loadTab() {
    const seq = ++S.reqSeq;
    const tab = S.tab;
    const panel = $("panel");
    panel.setAttribute("aria-busy", "true");
    panelState("a-state", "Loading…");
    const qs = S.q && SEARCHABLE.has(tab) ? "&q=" + encodeURIComponent(S.q) : "";
    let path;
    if (tab === "events") path = "/api/admin/events" + (qs ? "?" + qs.slice(1) : "");
    else if (tab === "overrides") path = "/api/admin/overrides";
    else if (tab === "log") path = "/api/admin/log?limit=100";
    else path = "/api/admin/decisions?kind=" + encodeURIComponent(tab) + qs;
    try {
      const data = await api("GET", path);
      if (seq !== S.reqSeq) return; // a newer request has started
      const items = Array.isArray(data.items) ? data.items : [];
      const flash = S.flash ? h("p", { class: S.flashCls || "a-flash", role: "status", text: S.flash }) : null;
      S.flash = "";
      S.flashCls = "";
      if (!items.length) {
        panel.replaceChildren(...[flash, h("p", { class: "a-empty",
          text: S.q && SEARCHABLE.has(tab) ? `Nothing matches “${S.q}”.` : EMPTY[tab] })].filter(Boolean));
      } else {
        const render = { events: renderEvents, overrides: renderOverrides, log: renderLog }[tab] || renderDecisions;
        // All events renders its own count line (it depends on the status filter).
        const count = tab === "events" ? null
          : h("p", { class: "muted small", text: `${items.length} item${items.length === 1 ? "" : "s"}` });
        if (tab === "merged") {
          const nConf = items.filter((it) => timeConflict(it)).length;
          if (nConf) count.append(` · ${nConf} with a time conflict (marked “Time conflict”)`);
        }
        panel.replaceChildren(...[flash, count].filter(Boolean), render(items, tab));
        if (S.jumpTo !== null && tab === "events") focusEvent(S.jumpTo);
      }
    } catch (ex) {
      if (seq !== S.reqSeq || ex instanceof AuthError) return;
      panel.replaceChildren(
        h("p", { class: "a-error", role: "alert", text: ex.message }),
        h("button", { class: "btn btn-secondary btn-sm", type: "button", onclick: () => loadTab() }, "Try again"));
    } finally {
      if (seq === S.reqSeq) panel.setAttribute("aria-busy", "false");
    }
  }

  // ---------- event rendering ----------

  const DIFF_FIELDS = ["title", "start", "venue", "source_id"];

  function diffSet(a, b) {
    const out = new Set();
    if (!a || !b) return out;
    for (const f of DIFF_FIELDS) {
      const same = f === "start" ? sameInstant(a[f], b[f]) : norm(a[f]) === norm(b[f]);
      if (!same) out.add(f);
    }
    return out;
  }

  function sourceLink(ev) {
    const url = safeUrl(ev.source_url);
    const label = ev.source_id || (url ? new URL(url).hostname : "–");
    if (!url) return document.createTextNode(String(label));
    return h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, String(label), h("span", { class: "sr-only", text: " (opens in a new tab)" }));
  }

  function field(label, value, isDiff) {
    const dd = h("dd", {});
    if (value instanceof Node) dd.append(value); else dd.textContent = value;
    if (isDiff) {
      dd.classList.add("diff");
      dd.append(h("span", { class: "sr-only", text: " (differs)" }));
    }
    return [h("dt", { text: label }), dd];
  }

  function eventBlock(ev, role, diffs) {
    if (!ev) {
      return h("div", { class: "a-ev" }, h("div", { class: "a-ev-role", text: role }),
        h("p", { class: "muted", text: "Event no longer listed in the latest data." }));
    }
    const d = diffs || new Set();
    const title = h("p", { class: "a-ev-title" + (d.has("title") ? " diff" : ""), text: ev.title || "(untitled)" });
    if (d.has("title")) title.append(h("span", { class: "sr-only", text: " (differs)" }));
    const where = [ev.venue, ev.municipality].filter(Boolean).join(", ");
    return h("div", { class: "a-ev" },
      h("div", { class: "a-ev-role", text: role }),
      title,
      ev.cancelled ? h("span", { class: "badge b-cancel", text: "Cancelled" }) : null,
      h("dl", { class: "a-fields" },
        field("Start", fmtDate(ev.start), d.has("start")),
        ev.end ? field("End", fmtDate(ev.end), false) : null,
        field("Venue", where || "–", d.has("venue")),
        field("Category", ev.category || "–", false),
        field("Source", sourceLink(ev), d.has("source_id")),
        field("ID", String(ev.id ?? "–"), false)));
  }

  function detailsBlock(details) {
    if (details === null || details === undefined) return null;
    let entries;
    if (typeof details === "object" && !Array.isArray(details)) entries = Object.entries(details);
    else entries = [["value", details]];
    if (!entries.length) return null;
    // Flatten nested plain objects to dotted keys (scores.title_jaccard: 0.5);
    // arrays of scalars become a comma list.
    const flat = [];
    const walk = (prefix, val, depth) => {
      if (val && typeof val === "object" && !Array.isArray(val) && depth < 3 && Object.keys(val).length) {
        for (const [k, v] of Object.entries(val)) walk(prefix ? `${prefix}.${k}` : k, v, depth + 1);
      } else if (Array.isArray(val) && val.every((x) => x === null || typeof x !== "object")) {
        flat.push([prefix, val.length ? val.map(fmtValue).join(", ") : "–"]);
      } else {
        flat.push([prefix, fmtValue(val)]);
      }
    };
    for (const [k, v] of entries) walk(k, v, 0);
    return h("div", { class: "a-details" },
      h("dl", { class: "a-fields" }, flat.map(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])));
  }

  function badge(cls, text) { return h("span", { class: "badge " + cls, text }); }

  // Readable names for match rules; unknown rules are shown as they come.
  const RULE_TEXT = { doors_vs_show: "doors vs show time" };
  function ruleText(rule) {
    const r = String(rule);
    return RULE_TEXT[r] || r.replace(/([,:_])/g, (m) => m + ZWSP);
  }

  // details.time_conflict: { start?: [published, dropped], end?: [published, dropped] }.
  function timeConflict(it) {
    const d = it && it.details && typeof it.details === "object" && !Array.isArray(it.details) ? it.details : null;
    const tc = d && d.time_conflict && typeof d.time_conflict === "object" && !Array.isArray(d.time_conflict) ? d.time_conflict : null;
    if (!tc) return null;
    const parts = [];
    for (const f of ["start", "end"]) {
      const pair = tc[f];
      if (Array.isArray(pair) && pair.length >= 2) parts.push([f, pair[0], pair[1]]);
    }
    return parts.length ? parts : null;
  }

  // Same Oslo day: "19:00 (published) vs 17:30 (other listing) on Sat 5 Dec 2026"; else full dates.
  function fmtTimePair(a, b) {
    const da = new Date(String(a)), db = new Date(String(b));
    const plain = (v) => v !== null && v !== undefined && v !== "" && !DATE_ONLY_RE.test(String(v));
    if (plain(a) && plain(b) && !isNaN(da) && !isNaN(db) && DAY_KEY.format(da) === DAY_KEY.format(db)) {
      return `${T_ONLY.format(da)} (published) vs ${T_ONLY.format(db)} (other listing) on ${D_OSLO.format(da)}`;
    }
    return `${fmtDate(a)} (published) vs ${fmtDate(b)} (other listing)`;
  }

  function timeConflictBlock(parts, canSplit) {
    return h("p", { class: "a-conflict a-time-conflict" },
      h("strong", { text: "Needs a look. Sources disagree on time: " }),
      parts.map(([f, a, b]) => `${f} ${fmtTimePair(a, b)}`).join("; "),
      canSplit ? ". If these are different events, use “Not duplicates”." : ".");
  }

  // ---------- inline confirm (note + confirm/cancel) ----------

  function openConfirm(container, { message, confirmLabel, withNote, run }) {
    const old = container.querySelector(".a-confirm");
    if (old) old.remove();
    const noteId = "note-" + Math.random().toString(36).slice(2);
    const note = withNote ? h("input", { id: noteId, class: "text-input", type: "text", maxlength: "500", placeholder: "Why? (optional)" }) : null;
    const err = h("p", { class: "a-error", role: "alert", hidden: true });
    const ok = h("button", { class: "btn btn-primary btn-sm", type: "button" }, confirmLabel);
    const cancel = h("button", { class: "btn btn-secondary btn-sm", type: "button" }, "Cancel");
    const box = h("div", { class: "a-confirm" },
      h("p", { text: message }),
      note ? h("label", { for: noteId, text: "Note (optional)" }) : null,
      note, err,
      h("div", { class: "a-actions" }, ok, cancel));
    const actionBtns = Array.from(container.querySelectorAll(".a-actions > button"));
    const setBusy = (busy) => {
      for (const b of [ok, cancel, ...actionBtns]) b.disabled = busy;
      ok.textContent = busy ? "Saving…" : confirmLabel;
    };
    cancel.addEventListener("click", () => {
      box.remove();
      if (actionBtns[0]) actionBtns[0].focus();
    });
    ok.addEventListener("click", async () => {
      setBusy(true);
      err.hidden = true;
      try {
        await run(note ? note.value.trim() : "");
      } catch (ex) {
        if (ex instanceof AuthError) return;
        // A 400 is the server explaining why it won't apply this correction:
        // an expected answer, shown calmly. Other failures are real errors.
        const refusal = ex.status === 400;
        err.className = refusal ? "a-refusal" : "a-error";
        err.replaceChildren(h("strong", { text: refusal ? "Not applied: " : "Error: " }), ex.message);
        err.hidden = false;
        setBusy(false);
      }
    });
    box.addEventListener("keydown", (e) => { if (e.key === "Escape") cancel.click(); });
    if (note) note.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); ok.click(); } });
    container.append(box);
    (note || ok).focus();
  }

  async function createOverride(kind, aId, bId, note) {
    const body = { kind, a_id: aId, b_id: bId };
    if (note) body.note = note;
    const res = await api("POST", "/api/admin/overrides", body);
    if (res.summary) renderSummary(res.summary); else loadSummary();
    const where = { split: "The two events are now published separately; the pair may show up under Near misses.",
      merge: "The pair now shows under Merged.", prefer: "The other version is now the one published." }[kind] || "";
    S.flash = `Override “${kind}” saved. ${where} You can undo it from the Overrides tab.`;
    announce(S.flash);
    loadTab();
  }

  async function revokeOverride(id, msg) {
    const res = await api("DELETE", "/api/admin/overrides/" + encodeURIComponent(id));
    if (res.summary) renderSummary(res.summary); else loadSummary();
    S.flash = msg || "Override revoked. The pipeline's own decision applies again.";
    announce(S.flash);
    loadTab();
  }

  // ---------- Merged / Near misses / Skipped ----------

  function renderDecisions(items, tab) {
    return h("ul", { class: "a-list", role: "list" }, items.map((it) => h("li", {}, decisionCard(it, tab))));
  }

  function decisionCard(it, tab) {
    const kind = it.kind || tab;
    const tConf = kind === "merged" ? timeConflict(it) : null;
    const card = h("article", { class: "a-card" + (tConf ? " is-conflict" : "") });
    const head = h("div", { class: "a-card-head" },
      it.stage ? badge("b-stage", "Stage: " + it.stage) : null,
      // Known rules get a readable name; others get zero-width spaces after , : and _ as break points.
      it.rule ? badge("b-rule", "Rule: " + ruleText(it.rule)) : null,
      tConf ? badge("b-conflict", "Time conflict") : null,
      it.override ? badge("b-override", `Override: ${it.override.kind || "?"} #${it.override.id}`) : null,
      it.override && Array.isArray(it.override.others) && it.override.others.length
        ? h("span", { class: "a-more", text: `(+${it.override.others.length} more override${it.override.others.length === 1 ? "" : "s"})` }) : null);
    card.append(head);

    if (kind === "skipped") {
      card.append(eventBlock(it.dropped || it.kept, "Skipped event", null));
      const d = it.details && typeof it.details === "object" ? it.details : {};
      const raw = d.start === null || d.start === undefined || d.start === "" ? "missing" : fmtValue(d.start);
      const stages = Array.isArray(d.stages) && d.stages.length ? d.stages.map(String).join(", ") : (it.stage || "–");
      card.append(h("div", { class: "a-why" },
        h("p", {}, h("strong", { text: "Start time could not be read: " }), raw),
        h("p", {}, h("strong", { text: "Skipped in: " }), stages)));
    } else {
      const diffs = diffSet(it.kept, it.dropped);
      const isNear = kind === "near_miss";
      card.append(h("div", { class: "a-pair" },
        eventBlock(it.kept, isNear ? "Event A" : "Kept", diffs),
        eventBlock(it.dropped, isNear ? "Event B" : "Dropped (merged into kept)", diffs)));
      if (tConf) card.append(timeConflictBlock(tConf, !it.override && it.kept && it.dropped));
      if (kind === "merged" && it.details && it.details.end_taken_from_dropped === true) {
        card.append(h("p", { class: "a-note muted small", text: "End time taken from the other listing." }));
      }
    }
    let detSrc = it.details;
    if (kind === "skipped" && detSrc && typeof detSrc === "object" && !Array.isArray(detSrc)) {
      detSrc = Object.fromEntries(Object.entries(detSrc).filter(([k]) => k !== "start" && k !== "stages"));
    }
    const det = detailsBlock(detSrc);
    if (det) card.append(det);

    const actions = h("div", { class: "a-actions" });
    if (it.override) {
      const ovId = it.override.id;
      const ovName = `${it.override.kind || "override"} #${ovId}`;
      actions.append(h("button", {
        class: "btn btn-danger btn-sm", type: "button",
        onclick: () => openConfirm(card, {
          message: `Revoke ${ovName}? This undoes the whole override, including every event it covers, ` +
            "not just the pair on this card. The pipeline's own decision applies again.",
          confirmLabel: `Confirm: revoke ${ovName}`, withNote: false, run: () => revokeOverride(ovId),
        }),
      }, `Revoke ${ovName}`));
    } else if (it.kept && it.dropped && kind === "merged") {
      actions.append(
        h("button", {
          class: "btn btn-secondary btn-sm", type: "button",
          onclick: () => openConfirm(card, {
            message: "Mark these as NOT duplicates? Both events will be published separately.",
            confirmLabel: "Confirm: not duplicates", withNote: true,
            run: (note) => createOverride("split", it.kept.id, it.dropped.id, note),
          }),
        }, "Not duplicates"),
        h("button", {
          class: "btn btn-secondary btn-sm", type: "button",
          onclick: () => openConfirm(card, {
            message: "Keep the other version? The dropped event is published instead of the kept one.",
            confirmLabel: "Confirm: keep other version", withNote: true,
            run: (note) => createOverride("prefer", it.dropped.id, it.kept.id, note),
          }),
        }, "Keep the other version"));
    } else if (it.kept && it.dropped && kind === "near_miss") {
      actions.append(h("button", {
        class: "btn btn-secondary btn-sm", type: "button",
        onclick: () => openConfirm(card, {
          message: "Merge these two events? Event A is kept, event B is merged into it.",
          confirmLabel: "Confirm: merge", withNote: true,
          run: (note) => createOverride("merge", it.kept.id, it.dropped.id, note),
        }),
      }, "Merge these"));
    }
    if (actions.childNodes.length) card.append(actions);
    return card;
  }

  // ---------- All events ----------

  const STATUS_CLASS = { published: "b-published", merged: "b-merged", skipped: "b-skipped", not_enriched: "b-info" };
  const STATUS_TEXT = { published: "Published", merged: "Merged", skipped: "Skipped", not_enriched: "Not enriched" };
  const FILTERS = ["all", "published", "merged", "skipped", "not_enriched", "suspect", "review"];
  const FILTER_TEXT = { ...STATUS_TEXT, all: "All", suspect: "Suspected injections", review: "Needs review" };

  // ---------- suspected prompt injections: human review ----------

  const REVIEW_KINDS = new Set(["approve_suspect", "hold_suspect"]);
  const ORIGIN_TEXT = {
    input: "flagged in the source text",
    output: "flagged in the AI's reply",
    unknown: "where it was flagged was not recorded (held before this was stored)",
  };
  const REVIEW_BADGE = {
    pending: ["b-conflict", "Needs review"],
    approved: ["b-active", "Approved after review"],
    held: ["b-inactive", "Kept hidden after review"],
  };

  // "pending" | "approved" | "held". A decision on text that has changed since
  // no longer applies, so the row counts as pending again.
  function reviewState(sus) {
    const d = sus && sus.decision && typeof sus.decision === "object" ? sus.decision : null;
    if (d && d.hash_status === "changed") return "pending";
    return sus && (sus.state === "approved" || sus.state === "held") ? sus.state : "pending";
  }

  // Why this text is not sent to the model again. not_resent is also set for a text
  // held before with no decision yet, so the wording follows the review state:
  // only an applying decision (approved / held) "covers" the text.
  function resendNote(sus, state) {
    if (!sus || !sus.not_resent) return null;
    const text = state === "approved" || state === "held"
      ? "Not sent to the AI again: a person's decision covers this text."
      : "Not sent to the AI again until a person decides.";
    return h("p", { class: "muted small a-suspect-resend", text });
  }

  // suspect.halted_run_id: null = live input; an int = the row comes from the newest
  // enrich run, which the kill switch halted. A reviewed suspect is not counted as a
  // new suspect by the kill switch, so reviewing is the way out of a suspect_share halt.
  // On such a row the event fields come from the halted run, but status and
  // merged_into stay live: say so when the live list still publishes the event.
  function haltedRunNote(ev, sus, state) {
    const n = sus ? sus.halted_run_id : null;
    if (!Number.isInteger(n)) return null;
    // Only when the halted text differs from the live one the decision covers
    // (an unchanged text, hash_status "current", is the same version) and the live
    // list actually shows the event (a held one is not public at all).
    const d = sus.decision && typeof sus.decision === "object" ? sus.decision : null;
    const live = !!d && d.hash_status === "changed" && d.applies_live === true
      && !!ev && (ev.status === "published" || ev.status === "merged");
    return h("p", { class: "a-suspect-halted" },
      h("strong", { text: `Held in run ${n}, which the kill switch halted. ` }),
      state === "pending" ? "Once reviewed, it no longer counts against the next run, as long as its text is unchanged."
        : "It has been reviewed: it no longer counts against the next run, as long as its text is unchanged.",
      live ? h("span", { class: "a-suspect-live", text: " The listed text is the newer one from the halted run; " +
        "the public list still shows the earlier version." }) : null);
  }

  // hash_status "changed" with applies_live true: the decision still covers the live
  // copy; only the newer text from the halted run is unreviewed.
  function changedNote(d) {
    if (d.applies_live === true) {
      return h("p", { class: "a-conflict" }, h("strong", {
        text: d.kind === "approve_suspect"
          ? "Approved text is live; a newer text from a halted run awaits review."
          : "Kept hidden on the live list; a newer text from a halted run awaits review.",
      }));
    }
    return h("p", { class: "a-conflict" },
      h("strong", { text: "Source text changed since the review: " }),
      `the decision no longer applies. Revoke the old decision${d.override_id !== undefined ? ` (#${d.override_id})` : ""}, then review the new text.`);
  }

  function suspectBlock(ev, sus) {
    const d = sus.decision && typeof sus.decision === "object" ? sus.decision : null;
    const changed = !!d && d.hash_status === "changed";
    const state = reviewState(sus);
    const by = d && d.by ? ` by ${d.by}` : "";
    const at = d && d.at ? ` at ${fmtDate(d.at)}` : "";
    const stateText = state === "approved" ? `Approved${by}${at}`
      : state === "held" ? `Kept hidden${by}${at}` : "Awaiting review";
    const rules = Array.isArray(sus.rules) ? sus.rules.filter((r) => r !== null && r !== undefined && r !== "") : [];
    const url = safeUrl(ev.source_url);
    const box = h("div", { class: "a-suspect" + (state === "pending" ? " is-pending" : "") },
      h("p", { class: "a-suspect-state" }, h("strong", { text: "Review: " }), stateText),
      haltedRunNote(ev, sus, state),
      changed ? changedNote(d) : null,
      d && !changed && d.inactive_reason
        ? h("p", { class: "a-conflict" }, h("strong", { text: "Decision does not apply: " }), String(d.inactive_reason)) : null,
      d && d.note ? h("p", { class: "a-row-meta" }, h("strong", { text: "Note: " }), String(d.note)) : null,
      h("p", {}, h("strong", { text: "Possible prompt injection: " }), ORIGIN_TEXT[sus.origin] || ORIGIN_TEXT.unknown, "."),
      rules.length
        ? h("div", {}, h("p", { class: "a-suspect-label", text: rules.length === 1 ? "Rule that matched:" : "Rules that matched:" }),
          h("ul", { class: "a-suspect-rules" }, rules.map((r) => h("li", {}, h("code", { text: ruleText(r) })))))
        : h("p", { class: "muted small", text: "No rule was recorded." }),
      resendNote(sus, state),
      url ? h("p", { class: "a-suspect-src" },
        h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Open the source page",
          h("span", { class: "sr-only", text: " (opens in a new tab)" })),
        state === "pending" ? " · Read the original listing before deciding." : null)
        : h("p", { class: "muted small", text: "No link to the source page. Do not approve what you cannot read at the source." }));

    const actions = h("div", { class: "a-actions" });
    if (d && d.override_id !== undefined && d.override_id !== null) {
      const oid = d.override_id;
      const liveToo = changed && d.applies_live === true;
      const label = changed && !liveToo ? "Revoke old decision" : "Revoke decision";
      const what = d.kind === "approve_suspect" ? "approval" : "decision to keep it hidden";
      actions.append(h("button", {
        class: "btn btn-danger btn-sm", type: "button",
        onclick: () => openConfirm(box, {
          message: liveToo
            ? `Revoke this ${what} (#${oid})? It still applies to the live list` +
              (d.kind === "approve_suspect" ? ", so the event is taken off the public page. " : ". ") +
              "After this you can review the newer text."
            : changed
            ? `Revoke old decision #${oid}? It no longer applies; after this you can review the new text.`
            : `Revoke this ${what} (#${oid})? The event is held back again and waits for a new review.`,
          confirmLabel: `Confirm: ${label.toLowerCase()}`, withNote: false,
          run: () => revokeOverride(oid, "Decision revoked. The event is held back again and waits for review."),
        }),
      }, label));
    } else if (state === "pending" && typeof sus.text_hash === "string" && sus.text_hash) {
      actions.append(
        h("button", {
          class: "btn btn-primary btn-sm", type: "button",
          onclick: () => openConfirm(box, {
            message: "Publish this event without an AI summary? Only do this if you have read the original " +
              "listing and it is a real event. The decision covers the source text as it is now; if it changes, " +
              "the event is held back again.",
            confirmLabel: "Confirm: approve and publish", withNote: true,
            run: (note) => createReview("approve_suspect", ev.id, sus.text_hash, note),
          }),
        }, "Approve and publish (without AI summary)"),
        h("button", {
          class: "btn btn-secondary btn-sm", type: "button",
          onclick: () => openConfirm(box, {
            message: "Keep this event hidden? It stays off the public page and is not sent to the AI again " +
              "while its source text stays the same.",
            confirmLabel: "Confirm: keep hidden", withNote: true,
            run: (note) => createReview("hold_suspect", ev.id, sus.text_hash, note),
          }),
        }, "Keep hidden"));
    } else if (state === "pending") {
      box.append(h("p", { class: "muted small", text: "Cannot be reviewed yet: no source-text hash was stored. " +
        "Run `python run.py enrich` again, then review it." }));
    }
    if (actions.childNodes.length) box.append(actions);
    return box;
  }

  async function createReview(kind, eid, textHash, note) {
    const body = { kind, a_id: eid, text_hash: textHash };
    if (note) body.note = note;
    let res;
    try {
      res = await api("POST", "/api/admin/overrides", body);
    } catch (ex) {
      if (ex instanceof ApiError && ex.status === 409) {
        S.flash = "The source text changed since you loaded it. Nothing was saved. The list has been " +
          "reloaded: read the original listing again before deciding.";
        S.flashCls = "a-refusal";
        announce(S.flash);
        loadSummary();
        loadTab();
        return;
      }
      throw ex;
    }
    if (res.summary) renderSummary(res.summary); else loadSummary();
    S.flash = kind === "approve_suspect"
      ? "Approved. The event is published without an AI summary. You can revoke this here or on the Overrides tab."
      : "Kept hidden. You can revoke this here or on the Overrides tab.";
    S.flashCls = "";
    announce(S.flash);
    loadTab();
  }
  let applyEventFilter = null; // set by renderEvents; used by focusEvent

  function renderEvents(items) {
    const titles = new Map(items.map((e) => [String(e.id), e.title]));
    const counts = { all: items.length, suspect: 0, review: 0 };
    for (const ev of items) {
      counts[ev.status] = (counts[ev.status] || 0) + 1;
      if (ev.suspect && typeof ev.suspect === "object") {
        counts.suspect++;
        if (reviewState(ev.suspect) === "pending") counts.review++;
      }
    }
    if (!FILTERS.includes(S.evFilter)) S.evFilter = "all";

    const rows = items.map((ev) => {
      const status = ev.status || "unknown";
      const where = [ev.venue, ev.municipality].filter(Boolean).join(", ");
      let statusText = STATUS_TEXT[status] || status;
      if (status === "not_enriched" && ev.reason) statusText += ": " + (REASON_TEXT[ev.reason] || ev.reason);
      const sus = ev.suspect && typeof ev.suspect === "object" ? ev.suspect : null;
      const rState = sus ? reviewState(sus) : null;
      const row = h("li", { class: "a-row" + (rState === "pending" ? " is-review" : ""), id: "ev-" + ev.id, tabindex: "-1",
        "data-status": status, "data-suspect": rState },
        h("div", { class: "a-row-top" },
          badge(STATUS_CLASS[status] || "b-rule", statusText),
          rState ? badge(...REVIEW_BADGE[rState]) : null,
          ev.cancelled ? badge("b-cancel", "Cancelled") : null,
          h("span", { class: "a-row-title", text: ev.title || "(untitled)" })),
        h("div", { class: "a-row-meta" },
          fmtDate(ev.start), where ? " · " + where : "", " · ", sourceLink(ev), ` · ID ${ev.id}`));
      if (status === "merged" && ev.merged_into !== null && ev.merged_into !== undefined) {
        const target = String(ev.merged_into);
        const tTitle = titles.get(target);
        row.append(h("div", { class: "a-row-meta" }, "Merged into: ",
          h("button", { class: "btn btn-plain btn-sm", type: "button", onclick: () => jumpToEvent(target) },
            tTitle ? `${tTitle} (ID ${target})` : `ID ${target}`)));
      }
      if (sus) row.append(suspectBlock(ev, sus));
      return row;
    });

    const shown = h("p", { class: "muted small", role: "status" });
    const empty = h("p", { class: "a-empty", hidden: true });
    const buttons = FILTERS.map((f) => h("button", {
      type: "button", "data-filter": f, "aria-pressed": f === S.evFilter ? "true" : "false",
      onclick: () => apply(f, true),
    }, `${FILTER_TEXT[f]} (${counts[f] || 0})`));
    // Filtering only toggles `hidden` on rows that already exist: no re-render.
    function apply(f, user) {
      S.evFilter = f;
      let n = 0;
      for (const r of rows) {
        const on = f === "all" || (f === "suspect" ? !!r.dataset.suspect
          : f === "review" ? r.dataset.suspect === "pending" : r.dataset.status === f);
        r.hidden = !on;
        if (on) n++;
      }
      for (const b of buttons) b.setAttribute("aria-pressed", b.dataset.filter === f ? "true" : "false");
      shown.textContent = f === "all" ? `${items.length} event${items.length === 1 ? "" : "s"}`
        : `Showing ${n} of ${items.length} events`;
      empty.textContent = f === "review" ? "No events need review in this list."
        : f === "suspect" ? "No suspected prompt injections in this list."
        : `No events with status “${STATUS_TEXT[f] || f}” in this list.`;
      empty.hidden = n > 0;
      if (user) announce(shown.textContent);
    }
    applyEventFilter = apply;
    const bar = h("div", { class: "a-filter", role: "group", "aria-label": "Filter by status" }, buttons);
    const list = h("ul", { class: "a-list", role: "list" }, rows);
    apply(S.evFilter, false);
    return h("div", {}, bar, shown, empty, list);
  }

  function focusEvent(id) {
    S.jumpTo = null;
    const el = document.getElementById("ev-" + id);
    if (!el) { announce(`Event ${id} is not in the list.`); return false; }
    if (el.hidden && applyEventFilter) applyEventFilter("all", false); // target hidden by the status filter
    document.querySelectorAll(".a-row.is-target").forEach((n) => n.classList.remove("is-target"));
    el.classList.add("is-target");
    el.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    el.focus({ preventScroll: true });
    return true;
  }

  function jumpToEvent(id) {
    if (document.getElementById("ev-" + id)) { focusEvent(id); return; }
    // Target filtered out by the search: clear it and reload, then jump.
    S.jumpTo = id;
    S.q = "";
    $("search").value = "";
    loadTab();
  }

  // ---------- Overrides ----------

  function miniEvent(ev, label) {
    if (!ev) {
      return h("div", { class: "a-mini a-mini-gone" }, h("strong", { text: label + ": " }), "Event no longer listed",
        h("div", { class: "muted", text: "Not in the latest pipeline input (it may have changed at the source)." }));
    }
    return h("div", { class: "a-mini" },
      h("strong", { text: label + ": " }), ev.title || "(untitled)",
      h("div", { class: "muted", text: `${fmtDate(ev.start)} · ${ev.source_id || "–"} · ID ${ev.id}` }));
  }

  const KIND_TEXT = { split: "split (not duplicates)", merge: "merge", prefer: "prefer (keep A over B)",
    approve_suspect: "Approved suspect", hold_suspect: "Kept suspect hidden" };

  function renderOverrides(items) {
    return h("ul", { class: "a-list", role: "list" }, items.map((ov) => {
      const isReview = REVIEW_KINDS.has(ov.kind);
      const kindName = KIND_TEXT[ov.kind] || String(ov.kind);
      const row = h("li", { class: "a-row" + (ov.stale ? " is-stale" : "") + (ov.conflict ? " is-conflict" : "") + (ov.inactive_reason ? " is-inactive" : "") },
        h("div", { class: "a-row-top" },
          badge("b-override", kindName),
          ov.active ? badge("b-active", "active") : badge("b-revoked", "revoked"),
          ov.stale ? badge("b-stale", "Stale — event no longer in the latest data") : null,
          ov.conflict ? badge("b-conflict", "Conflict") : null,
          ov.inactive_reason ? badge("b-inactive", "Inactive — " + String(ov.inactive_reason)) : null,
          h("span", { class: "a-row-meta", text: `#${ov.id} · created ${fmtDate(ov.created_at)}` +
            (ov.created_by ? ` by ${ov.created_by}` : "") +
            (ov.revoked_at ? ` · revoked ${fmtDate(ov.revoked_at)}` : "") })),
        ov.conflict ? h("p", { class: "a-conflict" }, h("strong", { text: "Could not be applied in the latest run: " }), String(ov.conflict)) : null,
        isReview
          ? h("div", { class: "a-ov-pair" }, miniEvent(ov.a, "Event"),
            ov.text_hash ? h("div", { class: "a-mini muted small" }, "Reviewed source text: ",
              h("code", { text: String(ov.text_hash).slice(0, 12) + (String(ov.text_hash).length > 12 ? "…" : "") }),
              ov.active && ov.inactive_reason ? "" : ov.active ? " (current)" : "") : null)
          : h("div", { class: "a-ov-pair" }, miniEvent(ov.a, "A"), miniEvent(ov.b, "B")),
        ov.note ? h("p", { class: "a-row-meta" }, h("strong", { text: "Note: " }), String(ov.note)) : null);
      if (ov.active) {
        row.append(h("div", { class: "a-actions" }, h("button", {
          class: "btn btn-danger btn-sm", type: "button",
          onclick: () => openConfirm(row, {
            message: isReview
              ? `Revoke “${kindName}” #${ov.id}? The event is held back again and waits for a new review.`
              : `Revoke ${kindName} #${ov.id}?`,
            confirmLabel: `Confirm: revoke #${ov.id}`, withNote: false,
            run: () => revokeOverride(ov.id, isReview
              ? "Decision revoked. The event is held back again and waits for review." : undefined),
          }),
        }, "Revoke")));
      }
      return row;
    }));
  }

  // ---------- Log ----------

  function renderLog(items) {
    const sorted = items.slice().sort((a, b) => {
      const ta = new Date(a.at).getTime(), tb = new Date(b.at).getTime();
      if (!isNaN(ta) && !isNaN(tb) && ta !== tb) return tb - ta;
      return (Number(b.id) || 0) - (Number(a.id) || 0);
    });
    return h("ul", { class: "a-list", role: "list" }, sorted.map((it) => {
      let payload = "";
      if (it.payload !== null && it.payload !== undefined && it.payload !== "") {
        try { payload = typeof it.payload === "string" ? it.payload : JSON.stringify(it.payload, null, 2); }
        catch { payload = String(it.payload); }
      }
      return h("li", { class: "a-row" },
        h("div", { class: "a-row-top" },
          badge("b-stage", String(it.action || "action")),
          h("span", { class: "a-row-meta", text: fmtDate(it.at) })),
        payload ? h("pre", { class: "a-log-payload", text: payload }) : null);
    }));
  }

  // ---------- boot ----------

  (async () => {
    try {
      const me = await api("GET", "/api/admin/me", undefined, { authCall: true });
      if (me && me.logged_in) showDash(); else showLogin();
    } catch (ex) {
      if (ex.status === 401) { showLogin(); return; }
      showLogin("Could not check the login: " + ex.message);
    }
  })();
})();
