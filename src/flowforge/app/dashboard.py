"""Dependency-free run monitoring dashboard for the FlowForge WSGI API."""

from __future__ import annotations

import html
import ipaddress
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from types import MappingProxyType
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from ..domain.errors import FlowForgeError

LOGGER = logging.getLogger(__name__)

DASHBOARD_PATH = "/dashboard"
DASHBOARD_ASSET_PREFIX = "/dashboard/assets/"
DASHBOARD_STYLESHEET_PATH = "/dashboard/assets/dashboard.css"
DASHBOARD_SCRIPT_PATH = "/dashboard/assets/dashboard.js"
DEFAULT_API_BASE = "/api/v1"
DEFAULT_REFRESH_INTERVAL_SECONDS = 15
MIN_REFRESH_INTERVAL_SECONDS = 1
MAX_REFRESH_INTERVAL_SECONDS = 3600
DEFAULT_DASHBOARD_TITLE = "FlowForge Dashboard"
MAX_DASHBOARD_TITLE_LENGTH = 160

StartResponse = Callable[
    [str, list[tuple[str, str]], Any],
    Callable[[bytes], Any],
]
WSGIApplication = Callable[
    [dict[str, Any], StartResponse],
    Iterable[bytes],
]

_API_BASE_PATH_PATTERN = re.compile(r"^[A-Za-z0-9._~/-]+$")
_HOSTNAME_PATTERN = re.compile(r"^[a-z0-9.-]+$")
_TEMPLATE_FIELD_PATTERN = re.compile(r"\{\{(TITLE|API_BASE|REFRESH_INTERVAL)\}\}")


class DashboardError(FlowForgeError):
    """Base class for dashboard configuration and serving errors."""

    code = "DASHBOARD_ERROR"


class DashboardConfigurationError(DashboardError, ValueError):
    """Raised when the monitoring dashboard configuration is invalid."""

    code = "DASHBOARD_CONFIGURATION_ERROR"


def _configuration_error(message: str, *, field_name: str) -> DashboardConfigurationError:
    return DashboardConfigurationError(message, details={"field": field_name})


def _normalize_title(value: object) -> str:
    if not isinstance(value, str):
        raise _configuration_error(
            "DashboardConfig.title must be a string",
            field_name="title",
        )
    title = value.strip()
    if not title:
        raise _configuration_error(
            "DashboardConfig.title must not be empty",
            field_name="title",
        )
    if len(title) > MAX_DASHBOARD_TITLE_LENGTH:
        raise _configuration_error(
            "DashboardConfig.title is too long",
            field_name="title",
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in title):
        raise _configuration_error(
            "DashboardConfig.title must not contain control characters",
            field_name="title",
        )
    return title


def _normalize_refresh_interval(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _configuration_error(
            "DashboardConfig.refresh_interval_seconds must be an integer",
            field_name="refresh_interval_seconds",
        )
    if not MIN_REFRESH_INTERVAL_SECONDS <= value <= MAX_REFRESH_INTERVAL_SECONDS:
        raise _configuration_error(
            "DashboardConfig.refresh_interval_seconds must be between "
            f"{MIN_REFRESH_INTERVAL_SECONDS} and {MAX_REFRESH_INTERVAL_SECONDS}",
            field_name="refresh_interval_seconds",
        )
    return value


def _normalize_hostname(hostname: str) -> str:
    candidate = hostname.strip().lower()
    if not candidate:
        raise ValueError("hostname is empty")
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        try:
            ascii_host = candidate.encode("idna").decode("ascii").lower()
        except UnicodeError as error:
            raise ValueError("hostname cannot be IDNA encoded") from error
        if not _HOSTNAME_PATTERN.fullmatch(ascii_host) or ".." in ascii_host:
            raise ValueError("hostname contains invalid characters")
        labels = ascii_host.split(".")
        if any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        ):
            raise ValueError("hostname contains an invalid label")
        return ascii_host
    if isinstance(address, ipaddress.IPv6Address):
        return f"[{address.compressed}]"
    return str(address)


def _normalize_api_base(value: object) -> str:
    if not isinstance(value, str):
        raise _configuration_error(
            "DashboardConfig.api_base must be a string",
            field_name="api_base",
        )
    raw = value.strip()
    if not raw or len(raw) > 2048:
        raise _configuration_error(
            "DashboardConfig.api_base must be a non-empty URL or path",
            field_name="api_base",
        )
    if any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in raw
    ):
        raise _configuration_error(
            "DashboardConfig.api_base must not contain whitespace or control characters",
            field_name="api_base",
        )
    if "\\" in raw or "?" in raw or "#" in raw or raw.startswith("//"):
        raise _configuration_error(
            "DashboardConfig.api_base must not contain credentials, a query, "
            "a fragment, or a backslash",
            field_name="api_base",
        )
    try:
        parsed = urlsplit(raw)
    except ValueError as error:
        raise _configuration_error(
            "DashboardConfig.api_base is not a valid URL or path",
            field_name="api_base",
        ) from error

    if parsed.scheme:
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise _configuration_error(
                "DashboardConfig.api_base must use http or https",
                field_name="api_base",
            )
        if not parsed.netloc or "@" in parsed.netloc:
            raise _configuration_error(
                "DashboardConfig.api_base must not include credentials",
                field_name="api_base",
            )
        if parsed.path and not parsed.path.startswith("/"):
            raise _configuration_error(
                "DashboardConfig.api_base path must be absolute",
                field_name="api_base",
            )
        try:
            hostname = _normalize_hostname(parsed.hostname or "")
            port = parsed.port
        except (UnicodeError, ValueError) as error:
            raise _configuration_error(
                "DashboardConfig.api_base has an invalid hostname or port",
                field_name="api_base",
            ) from error
        _, separator, port_part = parsed.netloc.rpartition(":")
        if separator and not port_part:
            raise _configuration_error(
                "DashboardConfig.api_base has an empty port",
                field_name="api_base",
            )
        if port is not None and not 1 <= port <= 65535:
            raise _configuration_error(
                "DashboardConfig.api_base port must be between 1 and 65535",
                field_name="api_base",
            )
        path = parsed.path.rstrip("/")
        if path and not _API_BASE_PATH_PATTERN.fullmatch(path):
            raise _configuration_error(
                "DashboardConfig.api_base contains unsupported path characters",
                field_name="api_base",
            )
        if any(segment in {".", ".."} for segment in path.split("/") if segment):
            raise _configuration_error(
                "DashboardConfig.api_base must not contain dot path segments",
                field_name="api_base",
            )
        if "//" in path:
            raise _configuration_error(
                "DashboardConfig.api_base must not contain empty path segments",
                field_name="api_base",
            )
        netloc = hostname if port is None else f"{hostname}:{port}"
        return urlunsplit((scheme, netloc, path, "", ""))

    if parsed.netloc or not raw.startswith("/"):
        raise _configuration_error(
            "DashboardConfig.api_base must start with a single '/' or use http/https",
            field_name="api_base",
        )
    path = parsed.path.rstrip("/")
    if not path:
        return "/"
    if not _API_BASE_PATH_PATTERN.fullmatch(path):
        raise _configuration_error(
            "DashboardConfig.api_base contains unsupported path characters",
            field_name="api_base",
        )
    if any(segment in {".", ".."} for segment in path.split("/") if segment):
        raise _configuration_error(
            "DashboardConfig.api_base must not contain dot path segments",
            field_name="api_base",
        )
    if "//" in path:
        raise _configuration_error(
            "DashboardConfig.api_base must not contain empty path segments",
            field_name="api_base",
        )
    return path


def _api_base_origin(api_base: str) -> str | None:
    parsed = urlsplit(api_base)
    if not parsed.scheme:
        return None
    hostname = parsed.hostname or ""
    host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    port = parsed.port
    return f"{parsed.scheme}://{host}{f':{port}' if port is not None else ''}"


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    """Immutable configuration for the zero-build monitoring dashboard."""

    api_base: str = DEFAULT_API_BASE
    refresh_interval_seconds: int = DEFAULT_REFRESH_INTERVAL_SECONDS
    title: str = DEFAULT_DASHBOARD_TITLE

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_base", _normalize_api_base(self.api_base))
        object.__setattr__(
            self,
            "refresh_interval_seconds",
            _normalize_refresh_interval(self.refresh_interval_seconds),
        )
        object.__setattr__(self, "title", _normalize_title(self.title))


@dataclass(frozen=True, slots=True)
class _DashboardResponse:
    status_code: int
    body: bytes = b""
    content_type: str | None = None
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _DashboardAsset:
    content_type: str
    body: bytes


_DASHBOARD_CSS = r"""
:root {
  color-scheme: light;
  --bg: #eef2f7;
  --surface: #ffffff;
  --surface-muted: #f8fafc;
  --border: #d9e1ec;
  --text: #172033;
  --muted: #5f6f86;
  --accent: #155eef;
  --accent-strong: #0f49bd;
  --accent-soft: #eaf1ff;
  --ok: #16794b;
  --ok-soft: #e8f7ef;
  --warn: #9a6700;
  --warn-soft: #fff5d6;
  --bad: #b42318;
  --bad-soft: #fdeceb;
  --info: #175cd3;
  --info-soft: #e8f1ff;
  --shadow: 0 10px 30px rgba(23, 32, 51, 0.07);
  --radius: 14px;
}

* {
  box-sizing: border-box;
}

[hidden] {
  display: none !important;
}

html {
  min-height: 100%;
  background: var(--bg);
}

body {
  min-height: 100vh;
  margin: 0;
  color: var(--text);
  background:
    radial-gradient(circle at top left, rgba(21, 94, 239, 0.13), transparent 34rem),
    var(--bg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  line-height: 1.45;
}

button,
input,
select {
  font: inherit;
}

button:focus-visible,
input:focus-visible,
select:focus-visible,
a:focus-visible {
  outline: 3px solid rgba(21, 94, 239, 0.35);
  outline-offset: 2px;
}

.skip-link {
  position: absolute;
  top: -4rem;
  left: 1rem;
  z-index: 20;
  padding: 0.55rem 0.8rem;
  color: #ffffff;
  background: var(--accent-strong);
  border-radius: 8px;
}

.skip-link:focus {
  top: 1rem;
}

.app-shell {
  width: min(1480px, 100%);
  margin: 0 auto;
  padding: 1.1rem clamp(0.8rem, 2vw, 1.8rem) 2.5rem;
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  margin-bottom: 1rem;
  padding: 1rem 1.1rem;
  color: #f8fbff;
  background: linear-gradient(125deg, #10213d, #173563 62%, #1c4a86);
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

.brand {
  display: flex;
  align-items: center;
  gap: 0.8rem;
  min-width: 0;
}

.brand-mark {
  display: grid;
  flex: 0 0 auto;
  width: 2.75rem;
  height: 2.75rem;
  place-items: center;
  color: #0f2140;
  background: #ffffff;
  border-radius: 11px;
  font-size: 0.95rem;
  font-weight: 800;
  letter-spacing: 0.04em;
}

.brand h1 {
  margin: 0;
  overflow-wrap: anywhere;
  font-size: clamp(1.1rem, 2.2vw, 1.55rem);
  line-height: 1.15;
}

.brand p {
  margin: 0.2rem 0 0;
  color: #cbd9ef;
  font-size: 0.83rem;
}

.header-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.55rem;
}

.health-pill {
  display: inline-flex;
  align-items: center;
  min-height: 2.35rem;
  padding: 0.4rem 0.7rem;
  border: 1px solid rgba(255, 255, 255, 0.22);
  border-radius: 999px;
  font-size: 0.8rem;
  font-weight: 650;
}

.health-loading {
  color: #dbe6f7;
  background: rgba(255, 255, 255, 0.08);
}

.health-ok {
  color: #c9f7dd;
  background: rgba(22, 121, 75, 0.45);
}

.health-warn {
  color: #ffe7a3;
  background: rgba(154, 103, 0, 0.46);
}

.health-bad {
  color: #ffd0cc;
  background: rgba(180, 35, 24, 0.5);
}

.button {
  min-height: 2.35rem;
  padding: 0.42rem 0.78rem;
  color: #f8fbff;
  background: rgba(255, 255, 255, 0.12);
  border: 1px solid rgba(255, 255, 255, 0.28);
  border-radius: 9px;
  cursor: pointer;
  font-size: 0.82rem;
  font-weight: 650;
}

.button:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.2);
}

.button:disabled {
  cursor: wait;
  opacity: 0.6;
}

.button-primary {
  color: #11284e;
  background: #ffffff;
  border-color: #ffffff;
}

.button-primary:hover:not(:disabled) {
  background: #e8f0ff;
}

.alert,
.run-error {
  margin: 0 0 1rem;
  padding: 0.75rem 0.9rem;
  color: var(--bad);
  background: var(--bad-soft);
  border: 1px solid rgba(180, 35, 24, 0.25);
  border-radius: 10px;
  overflow-wrap: anywhere;
  font-size: 0.88rem;
}

.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

.toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  gap: 0.85rem;
  margin-bottom: 1rem;
  padding: 0.9rem 1rem;
}

.field {
  display: grid;
  flex: 1 1 18rem;
  gap: 0.28rem;
}

.field-compact {
  flex: 0 1 12rem;
}

.field label {
  color: var(--muted);
  font-size: 0.76rem;
  font-weight: 700;
  letter-spacing: 0.03em;
  text-transform: uppercase;
}

.field input,
.field select {
  width: 100%;
  min-height: 2.45rem;
  padding: 0.45rem 0.65rem;
  color: var(--text);
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 9px;
}

.field input::placeholder {
  color: #8997aa;
}

.toolbar-meta {
  flex: 1 1 auto;
  padding-bottom: 0.55rem;
  text-align: right;
}

.muted {
  color: var(--muted);
  font-size: 0.8rem;
}

.dashboard-grid {
  display: grid;
  grid-template-columns: minmax(270px, 350px) minmax(0, 1fr);
  gap: 1rem;
  align-items: start;
}

.workflows-panel {
  grid-column: 1;
  grid-row: 1 / span 2;
}

.runs-panel {
  grid-column: 2;
  grid-row: 1;
}

.detail-panel {
  grid-column: 2;
  grid-row: 2;
}

.panel {
  min-width: 0;
  padding: 1rem;
}

.panel-header,
.nodes-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.7rem;
}

.panel-header {
  margin-bottom: 0.7rem;
}

.panel h2,
.nodes-header h3 {
  margin: 0;
  font-size: 1rem;
  line-height: 1.25;
}

.nodes-header {
  margin: 1.1rem 0 0.65rem;
}

.count-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 1.8rem;
  min-height: 1.55rem;
  padding: 0.1rem 0.45rem;
  color: var(--info);
  background: var(--info-soft);
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 750;
}

.state-message {
  margin: 0.2rem 0 0;
  padding: 1rem 0.2rem;
  color: var(--muted);
  font-size: 0.88rem;
}

.workflow-list {
  display: grid;
  gap: 0.65rem;
  margin: 0;
  padding: 0;
  list-style: none;
}

.workflow-item {
  padding: 0.78rem;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 10px;
}

.workflow-item h3 {
  margin: 0;
  overflow-wrap: anywhere;
  font-size: 0.94rem;
}

.workflow-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  margin-top: 0.32rem;
  color: var(--muted);
  font-size: 0.76rem;
}

.workflow-description {
  margin: 0.45rem 0 0;
  color: var(--muted);
  overflow-wrap: anywhere;
  font-size: 0.82rem;
}

.table-wrap {
  width: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: 10px;
}

table {
  width: 100%;
  min-width: 640px;
  border-collapse: collapse;
  font-size: 0.83rem;
}

th,
td {
  padding: 0.62rem 0.7rem;
  text-align: left;
  vertical-align: top;
  border-bottom: 1px solid var(--border);
}

th {
  color: var(--muted);
  background: var(--surface-muted);
  font-size: 0.73rem;
  font-weight: 750;
  letter-spacing: 0.025em;
  text-transform: uppercase;
  white-space: nowrap;
}

tbody tr:last-child td {
  border-bottom: 0;
}

tbody tr:hover {
  background: #f8fbff;
}

tbody tr.is-selected {
  background: var(--accent-soft);
}

.link-button {
  padding: 0;
  color: var(--accent-strong);
  background: transparent;
  border: 0;
  cursor: pointer;
  font-weight: 700;
  text-align: left;
  text-decoration: underline;
  text-underline-offset: 2px;
  overflow-wrap: anywhere;
}

.link-button:hover {
  color: #082f7a;
}

.status-badge {
  display: inline-flex;
  align-items: center;
  padding: 0.16rem 0.48rem;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 750;
  line-height: 1.35;
  white-space: nowrap;
}

.status-pending {
  color: #475467;
  background: #eef2f6;
}

.status-running {
  color: var(--info);
  background: var(--info-soft);
}

.status-succeeded {
  color: var(--ok);
  background: var(--ok-soft);
}

.status-failed {
  color: var(--bad);
  background: var(--bad-soft);
}

.status-cancelled,
.status-skipped {
  color: var(--warn);
  background: var(--warn-soft);
}

.status-unknown {
  color: #475467;
  background: #eef2f6;
}

.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  font-size: 0.79rem;
  overflow-wrap: anywhere;
}

.numeric {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.details-cell {
  min-width: 12rem;
  overflow-wrap: anywhere;
}

.detail-summary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0.65rem;
  margin: 0;
}

.detail-summary div {
  min-width: 0;
  padding: 0.62rem 0.7rem;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 9px;
}

.detail-summary dt {
  margin-bottom: 0.2rem;
  color: var(--muted);
  font-size: 0.7rem;
  font-weight: 750;
  letter-spacing: 0.03em;
  text-transform: uppercase;
}

.detail-summary dd {
  margin: 0;
  overflow-wrap: anywhere;
  font-size: 0.86rem;
}

.run-error {
  margin-top: 0.8rem;
  margin-bottom: 0;
}

.noscript {
  margin: 1rem 0 0;
  padding: 0.8rem 1rem;
  color: var(--bad);
  background: var(--bad-soft);
  border: 1px solid rgba(180, 35, 24, 0.25);
  border-radius: 10px;
}

@media (max-width: 960px) {
  .dashboard-grid {
    grid-template-columns: 1fr;
  }

  .workflows-panel,
  .runs-panel,
  .detail-panel {
    grid-column: 1;
    grid-row: auto;
  }
}

@media (max-width: 640px) {
  .topbar {
    align-items: stretch;
  }

  .header-actions {
    width: 100%;
  }

  .health-pill {
    flex: 1 1 100%;
  }

  .button {
    flex: 1 1 auto;
  }

  .toolbar-meta {
    width: 100%;
    padding-bottom: 0;
    text-align: left;
  }
}

@media (prefers-reduced-motion: reduce) {
  *,
  *::before,
  *::after {
    scroll-behavior: auto !important;
  }
}
""".strip()


_DASHBOARD_JS = r"""
(() => {
  "use strict";

  const body = document.body;
  const rawApiBase = typeof body.dataset.apiBase === "string" ? body.dataset.apiBase : "/api/v1";
  const apiBase = rawApiBase.replace(/\/+$/, "");
  const parsedInterval = Number.parseInt(body.dataset.refreshInterval || "15", 10);
  const refreshIntervalSeconds = Number.isFinite(parsedInterval) && parsedInterval >= 1 && parsedInterval <= 3600
    ? parsedInterval
    : 15;
  const ALLOWED_STATUSES = new Set(["pending", "running", "succeeded", "failed", "cancelled", "skipped"]);
  const REQUEST_TIMEOUT_MS = 15000;

  const byId = (id) => document.getElementById(id);
  const elements = {
    globalError: byId("global-error"),
    healthStatus: byId("health-status"),
    refreshToggle: byId("refresh-toggle"),
    refreshNow: byId("refresh-now"),
    lastUpdated: byId("last-updated"),
    searchInput: byId("search-input"),
    statusFilter: byId("status-filter"),
    workflowCount: byId("workflow-count"),
    workflowState: byId("workflow-state"),
    workflowList: byId("workflow-list"),
    runCount: byId("run-count"),
    runState: byId("run-state"),
    runTableWrap: byId("run-table-wrap"),
    runsBody: byId("runs-body"),
    detailState: byId("detail-state"),
    detailContent: byId("detail-content"),
    detailRunId: byId("detail-run-id"),
    detailStatus: byId("detail-status"),
    detailWorkflow: byId("detail-workflow"),
    detailStarted: byId("detail-started"),
    detailFinished: byId("detail-finished"),
    detailDuration: byId("detail-duration"),
    detailError: byId("detail-error"),
    nodeCount: byId("node-count"),
    nodeTableWrap: byId("node-table-wrap"),
    nodeRows: byId("node-rows"),
    nodesEmpty: byId("nodes-empty"),
  };

  const state = {
    workflows: [],
    runs: [],
    runsTotal: 0,
    health: null,
    selectedRunId: null,
    selectedRun: null,
    search: "",
    status: "all",
    paused: false,
    inFlight: false,
    timerId: null,
    lastUpdatedAt: null,
    loading: { workflows: false, runs: false, health: false, detail: false },
    errors: { workflows: "", runs: "", health: "", detail: "" },
  };
  const requestSequence = { workflows: 0, runs: 0, health: 0, detail: 0 };

  function isRecord(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
  }

  function displayText(value, fallback) {
    if (typeof value === "string" && value.length > 0) return value;
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    return fallback;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function createTextElement(tagName, className, value) {
    const node = document.createElement(tagName);
    if (className) node.className = className;
    node.textContent = value;
    return node;
  }

  function showState(node, message) {
    node.textContent = message;
    node.hidden = false;
  }

  function hideState(node) {
    node.textContent = "";
    node.hidden = true;
  }

  function errorSummary(error) {
    if (isRecord(error)) {
      const code = displayText(error.code, "");
      const message = displayText(error.message, "Unknown error");
      return code ? `${code}: ${message}` : message;
    }
    return "Unknown error";
  }

  function apiUrl(pathname) {
    const path = pathname.startsWith("/") ? pathname : `/${pathname}`;
    return apiBase + path;
  }

  function healthUrl() {
    try {
      const apiRoot = new URL(apiBase || "/", window.location.href);
      return new URL("/health", apiRoot).toString();
    } catch (_error) {
      return "/health";
    }
  }

  async function fetchJson(url) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    try {
      let response;
      try {
        response = await fetch(url, {
          method: "GET",
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          cache: "no-store",
          signal: controller.signal,
        });
      } catch (error) {
        if (error && error.name === "AbortError") throw new Error("Request timed out");
        throw new Error("Network request failed");
      }
      let payload = null;
      const contentType = (response.headers.get("content-type") || "").toLowerCase();
      if (contentType.includes("json")) {
        try {
          payload = await response.json();
        } catch (_error) {
          payload = null;
        }
      }
      if (!response.ok) {
        const apiError = isRecord(payload) && isRecord(payload.error) ? payload.error : null;
        const code = apiError ? displayText(apiError.code, "") : "";
        const message = apiError ? displayText(apiError.message, "") : "";
        let summary = message || `Request failed (HTTP ${response.status})`;
        if (code) summary = `${code}: ${summary}`;
        throw new Error(summary);
      }
      return payload;
    } finally {
      window.clearTimeout(timeoutId);
    }
  }

  function extractItems(payload, label) {
    if (!isRecord(payload) || !Array.isArray(payload.items)) {
      throw new Error(`${label} API returned an invalid response`);
    }
    return payload.items.filter(isRecord);
  }

  function formatDuration(value) {
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "—";
    if (value < 1) return `${Math.round(value * 1000)} ms`;
    if (value < 60) return `${value.toFixed(2)} s`;
    const totalSeconds = Math.round(value);
    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const seconds = totalSeconds % 60;
    if (hours > 0) return `${hours}h ${minutes}m ${seconds}s`;
    return `${minutes}m ${seconds}s`;
  }

  function formatTimestamp(value) {
    if (typeof value !== "string" || value.trim() === "") return "—";
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return value;
    return parsed.toLocaleString();
  }

  function normalizeStatus(value) {
    const raw = typeof value === "string" ? value.toLowerCase() : "";
    return ALLOWED_STATUSES.has(raw) ? raw : "unknown";
  }

  function statusBadge(statusValue) {
    const raw = displayText(statusValue, "unknown");
    const normalized = normalizeStatus(raw);
    return createTextElement("span", `status-badge status-${normalized}`, raw);
  }

  function matchesSearch(values) {
    if (!state.search) return true;
    return values.some((value) => typeof value === "string" && value.toLowerCase().includes(state.search));
  }

  function findWorkflow(workflowId) {
    if (typeof workflowId !== "string") return null;
    return state.workflows.find((workflow) => workflow.id === workflowId) || null;
  }

  function renderHealth() {
    const node = elements.healthStatus;
    node.className = "health-pill";
    let text = "Checking health…";
    let tone = "health-loading";
    if (state.errors.health && !state.health) {
      tone = "health-bad";
      text = "API unavailable";
    } else if (isRecord(state.health)) {
      const rawStatus = displayText(state.health.status, "unknown");
      const normalized = rawStatus.toLowerCase();
      tone = normalized === "ok" || normalized === "healthy" ? "health-ok" : "health-warn";
      const service = displayText(state.health.service, "FlowForge");
      const version = displayText(state.health.version, "");
      text = `${service} · ${rawStatus}${version ? ` · v${version}` : ""}`;
    }
    node.classList.add(tone);
    node.textContent = text;
    if (state.errors.health) {
      node.title = `Health refresh failed: ${state.errors.health}`;
    } else {
      node.removeAttribute("title");
    }
  }

  function renderWorkflows() {
    const filtered = state.workflows.filter((workflow) => {
      const nodes = Array.isArray(workflow.nodes) ? workflow.nodes : [];
      const nodeIds = nodes.map((node) => (isRecord(node) ? displayText(node.id, "") : ""));
      return matchesSearch([
        displayText(workflow.id, ""),
        displayText(workflow.name, ""),
        displayText(workflow.description, ""),
        displayText(workflow.version, ""),
        ...nodeIds,
      ]);
    });
    elements.workflowCount.textContent = state.search
      ? `${filtered.length} / ${state.workflows.length}`
      : String(state.workflows.length);
    clearNode(elements.workflowList);

    if (state.loading.workflows && state.workflows.length === 0) {
      showState(elements.workflowState, "Loading workflows…");
      return;
    }
    if (state.errors.workflows && state.workflows.length === 0) {
      showState(elements.workflowState, `Unable to load workflows: ${state.errors.workflows}`);
      return;
    }
    if (state.workflows.length === 0) {
      showState(elements.workflowState, "No workflows have been created yet.");
      return;
    }
    if (filtered.length === 0) {
      showState(elements.workflowState, "No workflows match the current search.");
      return;
    }

    hideState(elements.workflowState);
    for (const workflow of filtered) {
      const workflowId = displayText(workflow.id, "unknown");
      const workflowName = displayText(workflow.name, workflowId);
      const version = displayText(workflow.version, "—");
      const nodeCount = Array.isArray(workflow.nodes) ? workflow.nodes.length : 0;
      const listItem = document.createElement("li");
      listItem.className = "workflow-item";
      listItem.appendChild(createTextElement("h3", "", workflowName));

      const meta = document.createElement("div");
      meta.className = "workflow-meta";
      meta.appendChild(createTextElement("span", "mono", `#${workflowId}`));
      meta.appendChild(createTextElement("span", "", `v${version}`));
      meta.appendChild(createTextElement("span", "", `${nodeCount} node${nodeCount === 1 ? "" : "s"}`));
      listItem.appendChild(meta);

      const description = displayText(workflow.description, "");
      if (description) {
        listItem.appendChild(createTextElement("p", "workflow-description", description));
      }
      elements.workflowList.appendChild(listItem);
    }
  }

  function runMatches(run) {
    if (state.status !== "all" && run.status !== state.status) return false;
    if (!state.search) return true;
    const workflow = findWorkflow(displayText(run.workflow_id, ""));
    const nodeIds = isRecord(run.node_runs) ? Object.keys(run.node_runs) : [];
    const values = [
      displayText(run.run_id, ""),
      displayText(run.workflow_id, ""),
      workflow ? displayText(workflow.name, "") : "",
      displayText(run.status, ""),
      ...nodeIds,
    ];
    if (isRecord(run.error)) values.push(displayText(run.error.message, ""));
    return matchesSearch(values);
  }

  function renderRuns() {
    const filtered = state.runs.filter(runMatches);
    if (state.search) {
      elements.runCount.textContent = `${filtered.length} / ${state.runs.length}`;
    } else if (state.runsTotal > state.runs.length) {
      elements.runCount.textContent = `${state.runs.length} of ${state.runsTotal}`;
    } else {
      elements.runCount.textContent = String(state.runsTotal);
    }
    clearNode(elements.runsBody);

    if (state.loading.runs && state.runs.length === 0) {
      elements.runTableWrap.hidden = true;
      showState(elements.runState, "Loading recent runs…");
      return;
    }
    if (state.errors.runs && state.runs.length === 0) {
      elements.runTableWrap.hidden = true;
      showState(elements.runState, `Unable to load recent runs: ${state.errors.runs}`);
      return;
    }
    if (state.runs.length === 0) {
      elements.runTableWrap.hidden = true;
      const message = state.status === "all" ? "No runs have been recorded yet." : "No runs match the selected status.";
      showState(elements.runState, message);
      return;
    }
    if (filtered.length === 0) {
      elements.runTableWrap.hidden = true;
      showState(elements.runState, "No runs match the current search.");
      return;
    }

    hideState(elements.runState);
    elements.runTableWrap.hidden = false;
    for (const run of filtered) {
      const runId = displayText(run.run_id, "unknown");
      const row = document.createElement("tr");
      if (runId === state.selectedRunId) row.className = "is-selected";

      const runCell = document.createElement("td");
      const runButton = document.createElement("button");
      runButton.type = "button";
      runButton.className = "link-button mono";
      runButton.textContent = runId;
      runButton.setAttribute("aria-label", `View details for run ${runId}`);
      runButton.addEventListener("click", () => selectRun(runId));
      runCell.appendChild(runButton);
      row.appendChild(runCell);

      const workflowId = displayText(run.workflow_id, "—");
      const workflow = findWorkflow(workflowId);
      const workflowLabel = workflow ? displayText(workflow.name, workflowId) : workflowId;
      row.appendChild(createTextElement("td", "", workflowLabel));

      const statusCell = document.createElement("td");
      statusCell.appendChild(statusBadge(run.status));
      row.appendChild(statusCell);

      row.appendChild(createTextElement("td", "", formatTimestamp(run.started_at)));
      row.appendChild(createTextElement("td", "numeric", formatDuration(run.duration)));
      elements.runsBody.appendChild(row);
    }
  }

  function renderRunDetail() {
    if (!state.selectedRunId) {
      elements.detailContent.hidden = true;
      showState(elements.detailState, "Select a run to inspect node-level status and duration.");
      return;
    }
    if (state.loading.detail && !state.selectedRun) {
      elements.detailContent.hidden = true;
      showState(elements.detailState, "Loading run details…");
      return;
    }
    if (state.errors.detail && !state.selectedRun) {
      elements.detailContent.hidden = true;
      showState(elements.detailState, `Unable to load run details: ${state.errors.detail}`);
      return;
    }
    if (!isRecord(state.selectedRun)) {
      elements.detailContent.hidden = true;
      showState(elements.detailState, "Run details are not available.");
      return;
    }

    const run = state.selectedRun;
    hideState(elements.detailState);
    elements.detailContent.hidden = false;
    elements.detailRunId.textContent = displayText(run.run_id, state.selectedRunId);

    clearNode(elements.detailStatus);
    elements.detailStatus.appendChild(statusBadge(run.status));

    const workflowId = displayText(run.workflow_id, "—");
    const workflow = findWorkflow(workflowId);
    elements.detailWorkflow.textContent = workflow
      ? `${displayText(workflow.name, workflowId)} (${workflowId})`
      : workflowId;
    elements.detailStarted.textContent = formatTimestamp(run.started_at);
    elements.detailFinished.textContent = formatTimestamp(run.finished_at);
    elements.detailDuration.textContent = formatDuration(run.duration);

    if (isRecord(run.error)) {
      elements.detailError.hidden = false;
      elements.detailError.textContent = `Run error: ${errorSummary(run.error)}`;
    } else {
      elements.detailError.hidden = true;
      elements.detailError.textContent = "";
    }

    const nodeRuns = isRecord(run.node_runs) ? Object.entries(run.node_runs) : [];
    elements.nodeCount.textContent = String(nodeRuns.length);
    clearNode(elements.nodeRows);
    if (nodeRuns.length === 0) {
      elements.nodeTableWrap.hidden = true;
      showState(elements.nodesEmpty, "No node executions were recorded for this run.");
      return;
    }

    hideState(elements.nodesEmpty);
    elements.nodeTableWrap.hidden = false;
    for (const [key, rawNodeRun] of nodeRuns) {
      const nodeRun = isRecord(rawNodeRun) ? rawNodeRun : {};
      const row = document.createElement("tr");
      row.appendChild(createTextElement("td", "mono", displayText(nodeRun.node_id, key)));
      row.appendChild(createTextElement("td", "", displayText(nodeRun.node_type, "—")));

      const statusCell = document.createElement("td");
      statusCell.appendChild(statusBadge(nodeRun.status));
      row.appendChild(statusCell);

      row.appendChild(createTextElement("td", "numeric", displayText(nodeRun.attempts, "—")));
      row.appendChild(createTextElement("td", "numeric", formatDuration(nodeRun.duration)));

      let details = "—";
      if (isRecord(nodeRun.error)) {
        details = `Error: ${errorSummary(nodeRun.error)}`;
      } else if (typeof nodeRun.skip_reason === "string" && nodeRun.skip_reason) {
        details = `Skipped: ${nodeRun.skip_reason}`;
      }
      row.appendChild(createTextElement("td", "details-cell", details));
      elements.nodeRows.appendChild(row);
    }
  }

  function renderGlobalError() {
    const labels = { workflows: "Workflows", runs: "Runs", health: "Health", detail: "Run details" };
    const seen = new Set();
    const messages = [];
    for (const [key, label] of Object.entries(labels)) {
      const message = state.errors[key];
      if (!message || seen.has(message)) continue;
      seen.add(message);
      messages.push(`${label}: ${message}`);
    }
    if (messages.length === 0) {
      elements.globalError.hidden = true;
      elements.globalError.textContent = "";
      return;
    }
    elements.globalError.hidden = false;
    elements.globalError.textContent = messages.join(" · ");
  }

  function renderRefreshState() {
    elements.refreshNow.disabled = state.inFlight;
    elements.refreshNow.setAttribute("aria-busy", state.inFlight ? "true" : "false");
    if (state.lastUpdatedAt instanceof Date && !Number.isNaN(state.lastUpdatedAt.getTime())) {
      elements.lastUpdated.textContent = `Last updated ${state.lastUpdatedAt.toLocaleTimeString()}`;
    } else if (!state.inFlight) {
      elements.lastUpdated.textContent = "Not refreshed yet";
    }
  }

  function renderAll() {
    renderHealth();
    renderWorkflows();
    renderRuns();
    renderRunDetail();
    renderGlobalError();
    renderRefreshState();
  }

  async function refreshWorkflows() {
    const sequence = ++requestSequence.workflows;
    state.loading.workflows = true;
    renderWorkflows();
    try {
      const payload = await fetchJson(apiUrl("/workflows?limit=100"));
      if (sequence !== requestSequence.workflows) return false;
      state.workflows = extractItems(payload, "Workflows");
      state.errors.workflows = "";
      state.lastUpdatedAt = new Date();
      return true;
    } catch (error) {
      if (sequence !== requestSequence.workflows) return false;
      state.errors.workflows = error instanceof Error ? error.message : "Request failed";
      return false;
    } finally {
      if (sequence === requestSequence.workflows) {
        state.loading.workflows = false;
        renderAll();
      }
    }
  }

  async function refreshRuns() {
    const sequence = ++requestSequence.runs;
    const requestedStatus = state.status;
    state.loading.runs = true;
    renderRuns();
    const statusQuery = requestedStatus === "all" ? "" : `&status=${encodeURIComponent(requestedStatus)}`;
    try {
      const payload = await fetchJson(apiUrl(`/runs?limit=100${statusQuery}`));
      if (sequence !== requestSequence.runs) return false;
      state.runs = extractItems(payload, "Runs");
      const total = isRecord(payload) && typeof payload.total === "number" && Number.isFinite(payload.total) && payload.total >= 0
        ? payload.total
        : state.runs.length;
      state.runsTotal = total;
      state.errors.runs = "";
      state.lastUpdatedAt = new Date();
      return true;
    } catch (error) {
      if (sequence !== requestSequence.runs) return false;
      state.errors.runs = error instanceof Error ? error.message : "Request failed";
      return false;
    } finally {
      if (sequence === requestSequence.runs) {
        state.loading.runs = false;
        renderAll();
      }
    }
  }

  async function refreshHealth() {
    const sequence = ++requestSequence.health;
    state.loading.health = true;
    renderHealth();
    try {
      const payload = await fetchJson(healthUrl());
      if (sequence !== requestSequence.health) return false;
      if (!isRecord(payload)) throw new Error("Health API returned an invalid response");
      state.health = payload;
      state.errors.health = "";
      state.lastUpdatedAt = new Date();
      return true;
    } catch (error) {
      if (sequence !== requestSequence.health) return false;
      state.errors.health = error instanceof Error ? error.message : "Request failed";
      return false;
    } finally {
      if (sequence === requestSequence.health) {
        state.loading.health = false;
        renderAll();
      }
    }
  }

  async function refreshDetail(runId) {
    if (typeof runId !== "string" || !runId) return false;
    const sequence = ++requestSequence.detail;
    state.loading.detail = true;
    renderRunDetail();
    try {
      const payload = await fetchJson(apiUrl(`/runs/${encodeURIComponent(runId)}`));
      if (sequence !== requestSequence.detail || state.selectedRunId !== runId) return false;
      if (!isRecord(payload)) throw new Error("Run API returned an invalid response");
      state.selectedRun = payload;
      state.errors.detail = "";
      state.lastUpdatedAt = new Date();
      return true;
    } catch (error) {
      if (sequence !== requestSequence.detail || state.selectedRunId !== runId) return false;
      state.errors.detail = error instanceof Error ? error.message : "Request failed";
      return false;
    } finally {
      if (sequence === requestSequence.detail && state.selectedRunId === runId) {
        state.loading.detail = false;
        renderAll();
      }
    }
  }

  function selectRun(runId) {
    if (typeof runId !== "string" || !runId) return;
    state.selectedRunId = runId;
    state.selectedRun = null;
    state.errors.detail = "";
    renderRuns();
    renderRunDetail();
    void refreshDetail(runId);
  }

  async function refreshAll() {
    if (state.inFlight) return;
    state.inFlight = true;
    renderRefreshState();
    const tasks = [refreshWorkflows(), refreshRuns(), refreshHealth()];
    if (state.selectedRunId) tasks.push(refreshDetail(state.selectedRunId));
    try {
      await Promise.allSettled(tasks);
    } finally {
      state.inFlight = false;
      renderRefreshState();
    }
  }

  function stopAutoRefresh() {
    if (state.timerId !== null) {
      window.clearInterval(state.timerId);
      state.timerId = null;
    }
  }

  function startAutoRefresh() {
    stopAutoRefresh();
    if (state.paused) return;
    state.timerId = window.setInterval(() => {
      if (!document.hidden) void refreshAll();
    }, refreshIntervalSeconds * 1000);
  }

  function updateRefreshControl() {
    elements.refreshToggle.textContent = state.paused ? "Resume auto-refresh" : "Pause auto-refresh";
    elements.refreshToggle.setAttribute("aria-pressed", state.paused ? "true" : "false");
    elements.refreshToggle.title = `Refresh every ${refreshIntervalSeconds} seconds`;
  }

  elements.searchInput.addEventListener("input", () => {
    state.search = elements.searchInput.value.trim().toLowerCase();
    renderWorkflows();
    renderRuns();
  });

  elements.statusFilter.addEventListener("change", () => {
    const selected = elements.statusFilter.value;
    state.status = ALLOWED_STATUSES.has(selected) ? selected : "all";
    state.runs = [];
    state.runsTotal = 0;
    state.errors.runs = "";
    renderRuns();
    void refreshRuns();
  });

  elements.refreshToggle.addEventListener("click", () => {
    state.paused = !state.paused;
    updateRefreshControl();
    if (state.paused) {
      stopAutoRefresh();
    } else {
      startAutoRefresh();
      void refreshAll();
    }
  });

  elements.refreshNow.addEventListener("click", () => {
    void refreshAll();
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !state.paused) void refreshAll();
  });

  updateRefreshControl();
  startAutoRefresh();
  void refreshAll();
})();
""".strip()


_ASSETS: Mapping[str, _DashboardAsset] = MappingProxyType(
    {
        "dashboard.css": _DashboardAsset(
            "text/css; charset=utf-8",
            _DASHBOARD_CSS.encode("utf-8"),
        ),
        "dashboard.js": _DashboardAsset(
            "text/javascript; charset=utf-8",
            _DASHBOARD_JS.encode("utf-8"),
        ),
    }
)

_DASHBOARD_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <meta name="color-scheme" content="light">
  <title>{{TITLE}}</title>
  <link rel="stylesheet" href="/dashboard/assets/dashboard.css">
  <script src="/dashboard/assets/dashboard.js" defer></script>
</head>
<body data-api-base="{{API_BASE}}" data-refresh-interval="{{REFRESH_INTERVAL}}">
  <a class="skip-link" href="#main-content">Skip to main content</a>
  <div class="app-shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">FF</span>
        <div>
          <h1>{{TITLE}}</h1>
          <p>Workflow operations dashboard</p>
        </div>
      </div>
      <div class="header-actions">
        <div id="health-status" class="health-pill health-loading" role="status" aria-live="polite">Checking health…</div>
        <button id="refresh-toggle" class="button" type="button" aria-pressed="false">Pause auto-refresh</button>
        <button id="refresh-now" class="button button-primary" type="button">Refresh now</button>
      </div>
    </header>
    <div id="global-error" class="alert" role="alert" hidden></div>
    <main id="main-content">
      <section class="toolbar card" aria-label="Dashboard filters">
        <div class="field">
          <label for="search-input">Search</label>
          <input id="search-input" type="search" placeholder="Workflow, run ID, status, or node" autocomplete="off" spellcheck="false">
        </div>
        <div class="field field-compact">
          <label for="status-filter">Run status</label>
          <select id="status-filter">
            <option value="all">All statuses</option>
            <option value="pending">Pending</option>
            <option value="running">Running</option>
            <option value="succeeded">Succeeded</option>
            <option value="failed">Failed</option>
            <option value="cancelled">Cancelled</option>
            <option value="skipped">Skipped</option>
          </select>
        </div>
        <div class="toolbar-meta">
          <span id="last-updated" class="muted">Not refreshed yet</span>
        </div>
      </section>

      <div class="dashboard-grid">
        <section class="panel card workflows-panel" aria-labelledby="workflows-heading">
          <div class="panel-header">
            <h2 id="workflows-heading">Workflows</h2>
            <span id="workflow-count" class="count-badge">0</span>
          </div>
          <p id="workflow-state" class="state-message" role="status">Loading workflows…</p>
          <ul id="workflow-list" class="workflow-list" aria-label="Workflow list"></ul>
        </section>

        <section class="panel card runs-panel" aria-labelledby="runs-heading">
          <div class="panel-header">
            <h2 id="runs-heading">Recent runs</h2>
            <span id="run-count" class="count-badge">0</span>
          </div>
          <p id="run-state" class="state-message" role="status">Loading recent runs…</p>
          <div id="run-table-wrap" class="table-wrap" hidden>
            <table>
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Workflow</th>
                  <th scope="col">Status</th>
                  <th scope="col">Started</th>
                  <th scope="col">Duration</th>
                </tr>
              </thead>
              <tbody id="runs-body"></tbody>
            </table>
          </div>
        </section>

        <section class="panel card detail-panel" aria-labelledby="detail-heading">
          <div class="panel-header">
            <h2 id="detail-heading">Run details</h2>
          </div>
          <p id="detail-state" class="state-message" role="status">Select a run to inspect node-level status and duration.</p>
          <div id="detail-content" hidden>
            <dl class="detail-summary">
              <div><dt>Run ID</dt><dd id="detail-run-id" class="mono">—</dd></div>
              <div><dt>Status</dt><dd id="detail-status">—</dd></div>
              <div><dt>Workflow</dt><dd id="detail-workflow">—</dd></div>
              <div><dt>Started</dt><dd id="detail-started">—</dd></div>
              <div><dt>Finished</dt><dd id="detail-finished">—</dd></div>
              <div><dt>Duration</dt><dd id="detail-duration">—</dd></div>
            </dl>
            <div id="detail-error" class="run-error" role="alert" hidden></div>
            <div class="nodes-header">
              <h3>Node executions</h3>
              <span id="node-count" class="count-badge">0</span>
            </div>
            <p id="nodes-empty" class="state-message" hidden>No node executions were recorded for this run.</p>
            <div id="node-table-wrap" class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Node</th>
                    <th scope="col">Type</th>
                    <th scope="col">Status</th>
                    <th scope="col">Attempts</th>
                    <th scope="col">Duration</th>
                    <th scope="col">Details</th>
                  </tr>
                </thead>
                <tbody id="node-rows"></tbody>
              </table>
            </div>
          </div>
        </section>
      </div>
    </main>
    <noscript>
      <p class="noscript">JavaScript is required to load the FlowForge monitoring dashboard.</p>
    </noscript>
  </div>
</body>
</html>
"""


def _render_dashboard_html(config: DashboardConfig) -> bytes:
    values = {
        "TITLE": html.escape(config.title, quote=True),
        "API_BASE": html.escape(config.api_base, quote=True),
        "REFRESH_INTERVAL": html.escape(str(config.refresh_interval_seconds), quote=True),
    }
    rendered = _TEMPLATE_FIELD_PATTERN.sub(
        lambda match: values[match.group(1)],
        _DASHBOARD_HTML_TEMPLATE,
    )
    return rendered.encode("utf-8")


def _content_security_policy(api_base: str) -> str:
    connect_sources = ["'self'"]
    origin = _api_base_origin(api_base)
    if origin is not None and origin not in connect_sources:
        connect_sources.append(origin)
    directives = (
        "default-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
        "object-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        f"connect-src {' '.join(connect_sources)}",
    )
    return "; ".join(directives)


def _text_response(
    status_code: int,
    message: str,
    *,
    headers: tuple[tuple[str, str], ...] = (),
) -> _DashboardResponse:
    return _DashboardResponse(
        status_code=status_code,
        body=f"{message}\n".encode("utf-8"),
        content_type="text/plain; charset=utf-8",
        headers=headers,
    )


def _dashboard_owned_path(path: str) -> bool:
    return path == DASHBOARD_PATH or path.startswith(f"{DASHBOARD_PATH}/")


@dataclass(frozen=True, slots=True)
class DashboardWSGIApp:
    """Thread-safe WSGI callable serving the dashboard and delegating other routes."""

    config: DashboardConfig | None = None
    application: WSGIApplication | None = field(
        default=None,
        kw_only=True,
        repr=False,
        compare=False,
    )
    _html: bytes = field(init=False, repr=False, compare=False)
    _csp: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        resolved_config = DashboardConfig() if self.config is None else self.config
        if not isinstance(resolved_config, DashboardConfig):
            raise TypeError("config must be a DashboardConfig or None")
        if self.application is not None and not callable(self.application):
            raise TypeError("application must be callable")
        object.__setattr__(self, "config", resolved_config)
        object.__setattr__(self, "_html", _render_dashboard_html(resolved_config))
        object.__setattr__(self, "_csp", _content_security_policy(resolved_config.api_base))

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: StartResponse,
    ) -> Iterable[bytes]:
        raw_path = str(environ.get("PATH_INFO", "/") or "/")
        method = str(environ.get("REQUEST_METHOD", "GET") or "GET").upper()
        if not _dashboard_owned_path(raw_path):
            if self.application is not None:
                return self.application(environ, start_response)
            response = _text_response(404, "Not found")
            return self._send(start_response, response, head=method == "HEAD")

        try:
            response = self._dispatch_dashboard(method, raw_path)
        except Exception:
            LOGGER.exception("Unhandled error while serving FlowForge dashboard")
            response = _text_response(500, "Internal server error")
        return self._send(start_response, response, head=method == "HEAD")

    def _dispatch_dashboard(self, method: str, raw_path: str) -> _DashboardResponse:
        path = raw_path.rstrip("/") or "/"
        if path == DASHBOARD_PATH:
            if method not in {"GET", "HEAD"}:
                return _text_response(
                    405,
                    "Method not allowed",
                    headers=(("Allow", "GET, HEAD"),),
                )
            return _DashboardResponse(
                status_code=200,
                body=self._html,
                content_type="text/html; charset=utf-8",
            )

        if path.startswith(DASHBOARD_ASSET_PREFIX):
            asset_name = unquote(path[len(DASHBOARD_ASSET_PREFIX) :])
            if not asset_name or "/" in asset_name or "\\" in asset_name:
                return _text_response(404, "Not found")
            asset = _ASSETS.get(asset_name)
            if asset is None:
                return _text_response(404, "Not found")
            if method not in {"GET", "HEAD"}:
                return _text_response(
                    405,
                    "Method not allowed",
                    headers=(("Allow", "GET, HEAD"),),
                )
            return _DashboardResponse(
                status_code=200,
                body=asset.body,
                content_type=asset.content_type,
            )

        return _text_response(404, "Not found")

    def _send(
        self,
        start_response: StartResponse,
        response: _DashboardResponse,
        *,
        head: bool,
    ) -> list[bytes]:
        try:
            phrase = HTTPStatus(response.status_code).phrase
        except ValueError:
            phrase = "Response"
        headers = [
            ("Content-Security-Policy", self._csp),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
            ("Permissions-Policy", "camera=(), geolocation=(), microphone=()"),
            ("Cache-Control", "no-store"),
        ]
        if response.content_type is not None:
            headers.append(("Content-Type", response.content_type))
        headers.append(("Content-Length", str(len(response.body))))
        headers.extend(response.headers)
        start_response(f"{response.status_code} {phrase}", headers)
        if head or not response.body:
            return []
        return [response.body]


def create_dashboard_app(
    config: DashboardConfig | None = None,
) -> DashboardWSGIApp:
    """Create a standalone WSGI app serving only dashboard routes."""

    return DashboardWSGIApp(config=config)


def mount_dashboard(
    application: WSGIApplication,
    config: DashboardConfig | None = None,
) -> DashboardWSGIApp:
    """Mount dashboard routes in front of an existing WSGI application."""

    if not callable(application):
        raise TypeError("application must be callable")
    return DashboardWSGIApp(config=config, application=application)


__all__ = [
    "DASHBOARD_ASSET_PREFIX",
    "DASHBOARD_PATH",
    "DASHBOARD_SCRIPT_PATH",
    "DASHBOARD_STYLESHEET_PATH",
    "DEFAULT_API_BASE",
    "DEFAULT_DASHBOARD_TITLE",
    "DEFAULT_REFRESH_INTERVAL_SECONDS",
    "MAX_DASHBOARD_TITLE_LENGTH",
    "MAX_REFRESH_INTERVAL_SECONDS",
    "MIN_REFRESH_INTERVAL_SECONDS",
    "DashboardConfig",
    "DashboardConfigurationError",
    "DashboardError",
    "DashboardWSGIApp",
    "create_dashboard_app",
    "mount_dashboard",
]
