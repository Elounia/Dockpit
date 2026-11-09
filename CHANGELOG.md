# Changelog

## 1.2.0 — 2026-11-09

- Add Resource Statistics & Logs leaderboard modal (`/api/stats/top` and `/api/history/top`) ranking containers by highest CPU, memory, or combined usage across 1 hour, 24 hours, 7 days, 30 days, or all time.
- Add persistent 5-minute bucket rollups SQLite tracking (`ResourceUsageTracker`) with automatic 35-day retention cleanup and in-memory live snapshot fallback.
- Add inline collapsible container log terminal within leaderboard cards featuring live search, timestamp toggling, copy, and log download.
- Add quick action links directly from leaderboard items to container inspection charts.
- Fix drawer tabs visibility leaking into non-container modals by enforcing strict `[hidden]` CSS specificity.
- Ensure resilient frontend fallback synthesizing rankings from live container data if the stats backend is temporarily unreachable.
- Fix container and stack history lookups: support case-insensitive matching (for lowercase Compose projects and capitalized stack titles), leading slashes, container IDs, and custom browser-assigned stack groupings.
- Fall back to cached daemon state to return empty sample points rather than 404 while history accumulates, preventing "History unavailable" errors.
- Trigger immediate full-range reload when toggling history ranges (5m/15m/1h) in container and stack charts.
- Patch list rows in-place by stack name and container key to preserve hover, focus, scroll, and expanded state across live polls.
- Decouple list ordering from refresh with a 10s evaluation interval, ~10% hysteresis margin to prevent reorder flicker, and an "Order paused · Re-sort" pill while user is engaged.
- Add container drawer tabs: Usage (default), Details, and Logs. Usage displays the unified chart with auto-scaled CPU, slim RAM, and dotted container memory limit.
- Add per-stack inline Usage panel displaying stacked area CPU and RAM breakdown per container, with row hover band highlighting.
- Unify history graphs into a single `HistoryChart` component with short-history span behavior, background tab pausing, and tiered fixed-memory `array('f')` ring buffers.
- Mount frontend assets read-only and serve HTML per request so edits appear on refresh without rebuilding.
- Show used/total RAM and equivalent logical CPUs alongside percentages in history tooltips.

- Redesign the overview with neutral surfaces, compact resource tiles and a single health status line.
- Show stacks as flat CPU/RAM rows; expand containers and open details or logs in a side drawer.
- Consolidate toolbar filters and merge freshness and diagnostics into an actionable system-status checklist.
- Report measurement reasons and fixes, poll duration, Dockpit CPU/RAM, hidden inventory and history capacity.
- Sample host CPU/RAM independently every second with a fixed 630-sample, tiered one-hour buffer and history deltas.
- Replace sparklines with a full-width canvas chart, monotone curves, range controls, and hover values.
- Limit chart animation to 300 ms per new sample and suspend client polling, log refresh and rendering in hidden tabs.
- Refresh the dashboard screenshot; retain offline assets, CSP, and zero runtime dependencies.

## 1.1.0 — 2026-10-31

- Fix socket health classification, stopped-container inventory and CLI snapshot compatibility.
- Preserve raw TTY logs and bound socket/CLI log reads during collection.
- Escape external UI data, render logs as text, remove wildcard CORS and add browser security headers.
- Exclude healthcheck output from inspection and document socket authority and log sensitivity.
- Mark stale/missing measurements and keep the poller alive after daemon failures.
- Add health issue filtering, bounded one-hour host history, diagnostics and readiness.
- Add searchable, refreshable, downloadable logs with timestamps and pause.
- Remember filters, sorting and expanded stacks; support application labels and host-aware port links.
- Bundle offline frontend assets and correct wheel package discovery.
- Make socket group configuration explicit and fix systemd installation.
- Add socket/API/browser/Docker checks, multi-architecture release workflow and GitHub reporting templates.

## 1.0.0

Initial Docker stack and Linux host monitoring dashboard.
