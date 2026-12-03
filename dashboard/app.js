/* Self-Healing Control Room — dependency-free dashboard */
"use strict";

const REFRESH_MS = 5000;
const PROM = "/api/prometheus/api/v1";

const $ = (id) => document.getElementById(id);
const state = {
  timer: null,
  lastUpdate: null,
  refreshing: false,
  failures: new Set(),
  healer: null,
  alerts: null,
};

/* ------------------------------------------------------------------ utils */
function fmtNum(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return Number(value).toFixed(digits);
}

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

function timeAgo(input) {
  if (!input) return "—";
  const ms = typeof input === "number" ? (input < 1e12 ? input * 1000 : input) : Date.parse(input);
  if (Number.isNaN(ms)) return "—";
  const diff = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diff < 5) return "just now";
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

function shortImage(image) {
  if (!image) return "—";
  const withoutDigest = image.split("@")[0];
  const parts = withoutDigest.split("/");
  const name = parts[parts.length - 1];
  return name;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char];
  });
}

function setBadge(id, text, kind) {
  const el = $(id);
  if (!el) return;
  el.textContent = text;
  el.className = `badge${kind ? ` ${kind}` : ""}`;
}

function setCard(id, kind) {
  const el = $(id);
  if (!el) return;
  el.classList.remove("ok", "warn", "bad");
  if (kind) el.classList.add(kind);
}

async function getJSON(url, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch(url, {
      cache: "no-store",
      signal: controller.signal,
      ...options,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

/* ------------------------------------------------------------- prometheus */
async function promVector(query) {
  const data = await getJSON(`${PROM}/query?query=${encodeURIComponent(query)}`);
  const result = data?.data?.result?.[0];
  return result ?? null;
}

async function promValue(query) {
  const result = await promVector(query);
  if (!result) return null;
  const value = Number(result.value?.[1]);
  return Number.isNaN(value) ? null : value;
}

async function promRange(query, seconds = 1800, step = 30) {
  const end = Math.floor(Date.now() / 1000);
  const start = end - seconds;
  const url =
    `${PROM}/query_range?query=${encodeURIComponent(query)}` +
    `&start=${start}&end=${end}&step=${step}`;
  const data = await getJSON(url);
  const result = data?.data?.result?.[0];
  if (!result) return [];
  return result.values
    .map((entry) => Number(entry[1]))
    .filter((value) => !Number.isNaN(value));
}

const QUERIES = {
  appUp: 'up{job="app"}',
  healerUp: 'up{job="healer"}',
  ready: 'app_ready{job="app"}',
  uptime: 'app_uptime_seconds{job="app"}',
  reqRate: 'sum(rate(http_requests_total{job="app"}[5m]))',
  errRatio:
    '(sum(rate(http_requests_total{job="app",status=~"5.."}[5m])) / clamp_min(sum(rate(http_requests_total{job="app"}[5m])), 0.001)) or vector(0)',
  p95:
    'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="app"}[5m])))',
};

/* ------------------------------------------------------------------ charts */
function drawChart(svg, values, color, options = {}) {
  if (!svg) return;
  const width = 300;
  const height = 84;
  const pad = 4;

  if (!values || values.length < 2) {
    svg.innerHTML = `<text x="50%" y="50%" text-anchor="middle" fill="#64748b" font-size="11">not enough data</text>`;
    return;
  }

  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const floor = options.floor ?? 0;
  const bottom = Math.min(floor, lo);
  const top = Math.max(hi, options.minTop ?? hi, bottom + 0.0001);
  const span = top - bottom || 1;

  const points = values.map((value, index) => {
    const x = pad + (index * (width - 2 * pad)) / Math.max(1, values.length - 1);
    const y = height - pad - ((value - bottom) / span) * (height - 2 * pad);
    return [x, y];
  });

  const line = points
    .map(([x, y], index) => `${index === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`)
    .join(" ");

  const last = points[points.length - 1];
  const first = points[0];
  const area = `${line} L${last[0].toFixed(1)},${height - pad} L${first[0].toFixed(1)},${height - pad} Z`;
  const gradientId = `grad-${svg.id}`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="${gradientId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${color}" stop-opacity="0.32" />
        <stop offset="100%" stop-color="${color}" stop-opacity="0" />
      </linearGradient>
    </defs>
    <path d="${area}" fill="url(#${gradientId})" />
    <path d="${line}" fill="none" stroke="${color}" stroke-width="2"
      stroke-linejoin="round" stroke-linecap="round" />
    <circle cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="2.8"
      fill="${color}" />
  `;
}

/* ------------------------------------------------------------------ render */
function renderStatus(values) {
  const { appUp, ready, healerUp, uptime } = values;
  const healer = state.healer;
  const container = healer?.snapshot?.container;
  const buildInfo = values.buildInfo;

  let appKind = "warn";
  let appText = "UNKNOWN";
  if (appUp === 0) {
    appKind = "bad";
    appText = "DOWN";
  } else if (appUp === 1 && ready === 1) {
    appKind = "ok";
    appText = "HEALTHY";
  } else if (appUp === 1 && ready === 0) {
    appKind = "warn";
    appText = "NOT READY";
  }
  setCard("card-app", appKind);
  setBadge("app-badge", appText, appKind);
  $("app-state").textContent = appText === "HEALTHY" ? "Serving traffic" : appText === "DOWN" ? "Unreachable" : "Degraded";
  const version = buildInfo?.metric?.version ?? "unknown";
  const versionLabel = version === "dev" ? "dev build" : `v${version}`;
  $("app-meta").textContent = `${versionLabel} · uptime ${fmtDuration(uptime)} · restarts ${container?.restart_count ?? 0}`;

  const healerActive = healerUp === 1;
  const containerHealthy = healer?.snapshot?.healthy;
  let healerKind = healerActive ? (containerHealthy ? "ok" : "warn") : "bad";
  let healerText = healerActive ? (containerHealthy ? "ACTIVE" : "REMEDIATING") : "OFFLINE";
  setCard("card-healer", healerKind);
  setBadge("healer-badge", healerText, healerKind);
  $("healer-state").textContent = healerActive
    ? containerHealthy
      ? "Watching the app"
      : "Intervening"
    : "Not running";
  const actions = healer?.actions ?? {};
  const total = Object.values(actions).reduce((sum, count) => sum + count, 0);
  $("healer-meta").textContent = healer
    ? `${total} action${total === 1 ? "" : "s"} · ${healer.actions_in_window ?? 0} in window`
    : "waiting for healer status";

  const promOk = appUp !== null;
  const alertmanagerOk = state.alerts !== null;
  const platformKind = promOk && alertmanagerOk ? "ok" : promOk || alertmanagerOk ? "warn" : "bad";
  setCard("card-platform", platformKind);
  setBadge("platform-badge", platformKind === "ok" ? "ONLINE" : "DEGRADED", platformKind);
  $("platform-state").textContent = `${promOk ? "Prometheus up" : "Prometheus down"} · ${alertmanagerOk ? "Alertmanager up" : "Alertmanager down"}`;
  $("platform-meta").textContent = "metrics · alert routing · dashboards";

  const firing = (state.alerts ?? []).filter((alert) => alert.status?.state === "firing");
  const critical = firing.filter((alert) => alert.labels?.severity === "critical").length;
  const alertKind = critical > 0 ? "bad" : firing.length > 0 ? "warn" : "ok";
  setCard("card-alerts", alertKind);
  setBadge("alerts-badge", firing.length === 0 ? "CLEAR" : `${firing.length} FIRING`, alertKind);
  $("alerts-state").textContent =
    firing.length === 0 ? "All clear" : `${firing.length} alert${firing.length === 1 ? "" : "s"}`;
  $("alerts-meta").textContent = critical > 0 ? `${critical} critical · needs attention` : "no critical alerts";
}

function renderMetrics(values, ranges) {
  $("req-value").textContent = values.reqRate === null ? "—" : `${fmtNum(values.reqRate, 2)} req/s`;
  drawChart($("req-chart"), ranges.reqRate, "#5aa9ff", { floor: 0 });

  const err = values.errRatio;
  $("err-value").textContent = err === null ? "—" : `${fmtNum(err * 100, 1)}%`;
  $("err-value").style.color = err >= 0.2 ? "var(--red)" : err > 0 ? "var(--amber)" : "";
  drawChart($("err-chart"), ranges.errRatio, "#ff5f7e", { floor: 0, minTop: 0.01 });

  const p95 = values.p95;
  $("p95-value").textContent = p95 === null ? "—" : p95 >= 1 ? `${fmtNum(p95, 2)} s` : `${fmtNum(p95 * 1000, 0)} ms`;
  $("p95-value").style.color = p95 >= 1 ? "var(--amber)" : "";
  drawChart($("p95-chart"), ranges.p95, "#ffc861", { floor: 0, minTop: 0.01 });
}

function renderAlerts() {
  const list = $("alerts-list");
  const alerts = (state.alerts ?? []).filter((alert) => alert.status?.state !== "resolved");
  $("alert-count").textContent = String(alerts.length);
  $("alert-count").className = `pill${alerts.length ? " bad" : ""}`;

  if (!alerts.length) {
    list.innerHTML = `<p class="empty">No firing alerts — the stack is quiet.</p>`;
    return;
  }

  list.innerHTML = alerts
    .map((alert) => {
      const name = escapeHtml(alert.labels?.alertname ?? "Alert");
      const severity = alert.labels?.severity ?? "info";
      const summary = escapeHtml(alert.annotations?.summary ?? "No summary provided.");
      const service = escapeHtml(alert.labels?.service ?? "unknown");
      const stateLabel = escapeHtml(alert.status?.state ?? "pending");
      return `
        <article class="alert ${severity}">
          <div class="alert-top">
            <span class="alert-name">${name}</span>
            <span class="alert-state">${stateLabel}</span>
          </div>
          <p>${summary}</p>
          <footer>${service} · started ${timeAgo(alert.startsAt)}</footer>
        </article>`;
    })
    .join("");
}

function renderTimeline() {
  const history = state.healer?.history ?? [];
  const list = $("timeline");
  if (!history.length) {
    list.innerHTML = `<li class="empty">No remediation events yet. Inject a fault to see the healer work.</li>`;
    return;
  }

  list.innerHTML = history
    .slice(0, 20)
    .map((event) => {
      const result = escapeHtml(event.result ?? "");
      const action = escapeHtml(event.action ?? "action");
      const label = `${action.charAt(0).toUpperCase()}${action.slice(1)} ${result}`.trim();
      const message = escapeHtml(event.message ?? "");
      return `
        <li class="${result}">
          <strong>${label}</strong>
          <p>${message}</p>
          <time>${timeAgo(event.ts ?? event.at)}</time>
        </li>`;
    })
    .join("");
}

function renderDeploy() {
  const healer = state.healer;
  const deploy = healer?.deploy ?? {};
  const container = healer?.snapshot?.container ?? {};

  $("deploy-current").textContent = shortImage(deploy.current || container.image);
  $("deploy-current").title = deploy.current || container.image || "";
  $("deploy-previous").textContent = deploy.previous ? shortImage(deploy.previous) : "none";
  $("deploy-previous").title = deploy.previous || "";
  $("deploy-updated").textContent = deploy.updated_at ? `${timeAgo(deploy.updated_at)} (${deploy.source ?? "unknown"})` : "not recorded";
  $("deploy-source").textContent = deploy.source ? `via ${deploy.source}` : "no deploy state";
  $("deploy-restarts").textContent = String(container.restart_count ?? 0);

  const config = healer?.config;
  const chips = $("healer-config");
  if (!config) {
    chips.innerHTML = "";
    return;
  }
  chips.innerHTML = [
    ["poll", `${config.poll_seconds}s`],
    ["grace", `${config.grace_seconds}s`],
    ["cooldown", `${config.cooldown_seconds}s`],
    ["max", `${config.max_actions} / ${Math.round(config.window_seconds / 60)}m`],
  ]
    .map(([label, value]) => `<span class="chip">${label} <b>${value}</b></span>`)
    .join("");
}

/* ------------------------------------------------------------------- fetch */
async function loadHealer() {
  const data = await getJSON("/api/healer/status");
  state.healer = data;
  state.failures.delete("healer");
}

async function loadAlerts() {
  const data = await getJSON(
    "/api/alertmanager/api/v2/alerts?active=true&silenced=false&inhibited=false"
  );
  state.alerts = Array.isArray(data) ? data : [];
  state.failures.delete("alerts");
}

async function loadPrometheus() {
  const entries = Object.entries(QUERIES);
  const settled = await Promise.allSettled(entries.map(([, query]) => promValue(query)));
  const values = {};

  settled.forEach((result, index) => {
    values[entries[index][0]] = result.status === "fulfilled" ? result.value : null;
  });

  const buildInfo = await promVector('app_build_info{job="app"}').catch(() => null);
  values.buildInfo = buildInfo;

  const [reqRate, errRatio, p95] = await Promise.allSettled([
    promRange(QUERIES.reqRate),
    promRange(QUERIES.errRatio),
    promRange(QUERIES.p95),
  ]).then((results) =>
    results.map((result) => (result.status === "fulfilled" ? result.value : []))
  );

  state.failures.delete("prometheus");
  return { values, ranges: { reqRate, errRatio, p95 } };
}

async function refresh() {
  if (state.refreshing) return;
  state.refreshing = true;
  $("refresh").disabled = true;
  const live = $("live");
  live.className = "live warn";
  $("live-text").textContent = "syncing…";

  const tasks = await Promise.allSettled([loadHealer(), loadAlerts(), loadPrometheus()]);

  tasks.forEach((task, index) => {
    if (task.status === "rejected") {
      const name = ["healer", "alerts", "prometheus"][index];
      state.failures.add(name);
      console.warn(`[dashboard] ${name} refresh failed`, task.reason);
    }
  });

  const metrics = tasks[2].status === "fulfilled" ? tasks[2].value : null;

  if (metrics) {
    renderMetrics(metrics.values, metrics.ranges);
    renderStatus({ ...metrics.values, ...(metrics.values.buildInfo ? {} : {}) });
  } else {
    renderStatus({
      appUp: null,
      ready: null,
      healerUp: null,
      uptime: null,
      buildInfo: null,
    });
  }

  renderAlerts();
  renderTimeline();
  renderDeploy();

  state.lastUpdate = Date.now();
  state.refreshing = false;
  $("refresh").disabled = false;

  if (state.failures.size === 0) {
    live.className = "live ok";
    $("live-text").textContent = "live";
    $("footer-status").textContent = "all sources connected";
  } else {
    live.className = "live bad";
    $("live-text").textContent = `degraded: ${[...state.failures].join(", ")}`;
    $("footer-status").textContent = "some sources unreachable";
  }

  tick();
}

/* -------------------------------------------------------------------- tick */
function tick() {
  const now = new Date();
  $("clock").textContent = now.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });

  if (state.lastUpdate) {
    const seconds = Math.max(0, Math.round((Date.now() - state.lastUpdate) / 1000));
    if (seconds > 0) $("live-text").textContent = `updated ${seconds}s ago`;
  }
}

/* ------------------------------------------------------------------- toast */
let toastTimer = null;
function toast(message, kind = "ok") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.className = "toast";
  }, 3200);
}

/* ------------------------------------------------------------------ wiring */
function wireLinks() {
  const host = location.hostname || "127.0.0.1";
  document.querySelectorAll("[data-port]").forEach((link) => {
    link.href = `http://${host}:${link.dataset.port}${link.dataset.path || "/"}`;
  });
}

function wireChaos() {
  document.querySelectorAll("[data-chaos]").forEach((button) => {
    button.addEventListener("click", async () => {
      const mode = button.dataset.chaos;
      if (
        mode === "crash" &&
        !window.confirm("Crash the application process? The stack will self-heal automatically.")
      ) {
        return;
      }
      button.disabled = true;
      try {
        const response = await fetch("/api/chaos", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode }),
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        toast(
          mode === "healthy" ? "Service restored to healthy" : `Injected fault: ${mode}`,
          "ok"
        );
        setTimeout(refresh, 1200);
      } catch (error) {
        toast(`Chaos request failed: ${error.message}`, "bad");
      } finally {
        button.disabled = false;
      }
    });
  });
}

function boot() {
  wireLinks();
  wireChaos();
  $("refresh").addEventListener("click", refresh);
  refresh();
  state.timer = setInterval(refresh, REFRESH_MS);
  setInterval(tick, 1000);
}

document.addEventListener("DOMContentLoaded", boot);
