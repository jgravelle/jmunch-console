"""Evidence snapshot: one compact, read-only, timestamped record an external
harness can read instead of scraping the UI or rescanning transcripts.

Served by server.py as ``GET /api/snapshot`` (the cached record, never a scan)
and ``POST /api/snapshot/refresh`` (an explicit, single-flight collection).

This module holds the parts that need no live suite: the vocabulary, the
builder that turns raw source readings into the snapshot, and the store that
makes refresh single-flight and reads non-blocking. server.py supplies the
readers. Tests drive the builder and the store with synthetic readings.

Rules the builder keeps:

- Installed release and observed serving identity are separate sections.
  A version on PATH says nothing about what a running server loaded.
- Index freshness and coverage are separate from package health. A stale index
  never marks a package unhealthy, and the reverse.
- The token savings counter, modeled cost and attributable billing are three
  separate subsections with their own basis. None stands in for another.
- Unknown and unavailable are stated, never zero. ``None`` means "no value";
  every ``None`` sits next to a ``state`` and a ``reason``.
- "Not detected" is not "absent". A detector names its scope, and the snapshot
  never claims proven absence of a serving process.
- Collecting it changes nothing: no kill, reindex, settings write or restart.
"""

from __future__ import annotations

import copy
import datetime
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

SCHEMA = "jmunch-console/evidence-snapshot@1"

# Source status vocabulary (collection.sources[*].status).
OK = "ok"                # read succeeded with live data
FIXTURE = "fixture"      # sample data, only when the console runs with fixtures forced
UNAVAILABLE = "unavailable"  # the source could not answer (CLI missing, failed, fell back)
TIMEOUT = "timeout"      # the source did not answer within its budget
ERROR = "error"          # the reader raised

# Serving state vocabulary.
OBSERVED = "observed"
NOT_DETECTED = "not_detected"  # detectors ran and saw nothing IN THEIR SCOPE
UNKNOWN = "unknown"

# Seconds after which a harness should treat the record as old. Advisory: the
# snapshot reports its own age and never refreshes itself.
STALE_AFTER_S = 300
# A refresh that finished this recently is reused rather than re-collected, so a
# harness polling refresh in a loop cannot turn it into a rescan per poll.
MIN_REFRESH_INTERVAL_S = 15
# Per-source budget. Sources run in parallel; one slow source marks itself
# `timeout` and the snapshot is published as partial. `list-repos` alone can
# take 60s+ on a machine with many indexes (see server.repos), and the readers
# contend for the same CLI, so the budget is generous; GET never waits on it.
SOURCE_TIMEOUT_S = 90
# List caps. Every list that can grow with the machine ships with its cap and a
# `*_total` / `*_truncated` pair, so a caller never reads a capped list as whole.
MAX_REPOS = 100
MAX_INSTANCES = 50
MAX_PIDS = 50

GUARANTEES = {
    "read_only": True,
    "actions": "none: collecting or reading the snapshot never stops a process, "
               "reindexes, writes a setting or restarts anything",
    "refresh": "explicit and single-flight; GET never collects",
    "diagnostic_only": "index, token and cost figures are diagnostic evidence, "
                       "not a proxy for task acceptance",
    "null_means": "no value is known; read the adjacent state and reason. "
                  "null is never zero",
}

# Transports and placements the console's detectors cannot see. Listed in every
# not_detected verdict so "none seen" is never read as "none running".
NOT_COVERED = [
    "servers on another host, in a container or VM, or under a remote supervisor",
    "HTTP/SSE servers reached over the network rather than spawned on this host",
    "processes owned by another OS user that this user cannot enumerate",
    "jCodeMunch servers registered under a different index store (CODE_INDEX_PATH)",
]


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Source readings
# --------------------------------------------------------------------------- #

def reading(status: str, data=None, *, observed_at: float | None = None,
            reason: str | None = None) -> dict:
    """One source's raw result, as a reader returns it."""
    r = {"status": status, "data": data, "observed_at": observed_at}
    if reason:
        r["reason"] = reason
    return r


def collect(readers: dict, timeout_s: float = SOURCE_TIMEOUT_S) -> dict:
    """Run every reader in parallel with a per-source budget. A reader that
    raises becomes an `error` reading; one that overruns becomes `timeout`. The
    overrunning thread is left to finish on its own (Python threads cannot be
    cancelled); its result is discarded, and the console's own caches still
    serialize it against the next refresh."""
    out: dict = {}
    ex = ThreadPoolExecutor(max_workers=max(1, len(readers)), thread_name_prefix="snapshot")
    try:
        def timed(fn):
            t0 = time.time()
            return fn(), int((time.time() - t0) * 1000)

        futs = {name: ex.submit(timed, fn) for name, fn in readers.items()}
        deadline = time.time() + timeout_s
        for name, fut in futs.items():
            ms = None
            try:
                r, ms = fut.result(timeout=max(0.0, deadline - time.time()))
                if not isinstance(r, dict) or "status" not in r:
                    r = reading(ERROR, reason="reader returned no status")
            except FutureTimeout:
                r = reading(TIMEOUT, reason=f"no answer within {timeout_s:.0f}s")
                ms = int(timeout_s * 1000)
            except Exception as exc:  # a reader must never sink the snapshot
                r = reading(ERROR, reason=f"{type(exc).__name__}: {exc}")
            r["duration_ms"] = ms
            out[name] = r
    finally:
        ex.shutdown(wait=False)
    return out


def _usable(r: dict | None) -> bool:
    return bool(r) and r.get("status") in (OK, FIXTURE)


def _unavail(r: dict | None, what: str) -> dict:
    """Section body for a source that could not answer."""
    status = (r or {}).get("status", UNAVAILABLE)
    reason = (r or {}).get("reason") or f"{what} did not answer"
    return {"state": UNAVAILABLE if status not in (TIMEOUT, ERROR) else status, "reason": reason}


# --------------------------------------------------------------------------- #
# Section builders. Each takes raw readings and returns a JSON-safe dict.
# --------------------------------------------------------------------------- #

def _packages(products_r: dict, product_ids: list) -> dict:
    """Installed release and package health, per product. Scope: this host's
    PATH and the console's own interpreter. Never consults a running server."""
    scope = "this host: the product CLI on PATH, its own interpreter, and the console's interpreter"
    if not _usable(products_r):
        body = _unavail(products_r, "the product probe")
        return {"scope": scope, **body,
                "products": {pid: {"state": UNKNOWN} for pid in product_ids}}
    rows = {p.get("id"): p for p in (products_r["data"] or {}).get("products", [])}
    out = {}
    for pid in product_ids:
        p = rows.get(pid)
        if p is None:
            out[pid] = {"state": UNKNOWN, "reason": "product probe returned no row"}
            continue
        if not p.get("installed"):
            out[pid] = {"state": "not_installed",
                        "reason": "not found in this scope; another interpreter or host may still have it"}
            continue
        ver = p.get("version")
        health = "broken" if p.get("broken") else ("ok" if ver else UNKNOWN)
        out[pid] = {
            "state": "installed",
            "version": ver,
            "version_state": OBSERVED if ver else UNKNOWN,
            "latest_release": p.get("latest_version"),
            "update_available": p.get("update_available"),
            "editable": p.get("editable"),
            "health": health,
        }
    return {"scope": scope, "state": OK, "products": out}


def _serving_instance(s: dict, installed_dir: str | None) -> dict:
    pkg = s.get("package_dir")
    same = None if not (pkg and installed_dir) else (pkg == installed_dir)
    return {
        "pid": s.get("pid"),
        "version": s.get("version"),
        "build": s.get("build"),
        "transport": s.get("transport"),
        "started_at": s.get("started_at"),
        "client_id": s.get("client_id"),
        "package_dir": pkg,
        "same_install_as_cli": same,
        "restart_required": s.get("restart_required"),
        "reason": s.get("reason"),
    }


def _serving(install_r: dict, procs_r: dict, packages: dict, product_ids: list,
             host: str, mcp_bin: str) -> dict:
    """Observed serving identity per product, from two detectors with named
    scope, kept apart from the installed release. Skew compares the two."""
    proc_ok = _usable(procs_r)
    proc_groups = {g.get("product"): g for g in ((procs_r or {}).get("data") or {}).get("groups", [])} if proc_ok else {}
    proc_method = ((procs_r or {}).get("data") or {}).get("method")

    srv = ((install_r or {}).get("data") or {}).get("servers") if _usable(install_r) else None
    srv_ok = isinstance(srv, dict)

    detectors = [
        {
            "id": "jcm_install_status",
            "status": "ok" if srv_ok else ((install_r or {}).get("status") or UNAVAILABLE),
            **({"reason": (install_r or {}).get("reason") or "install-status reported no servers block (jcm older than 1.108.446?)"}
               if not srv_ok else {}),
            "source": f"{mcp_bin} install-status --json",
            "host": host,
            "process_scope": (srv or {}).get("scope") if srv_ok else
                             "servers registered under this host's jCodeMunch index store",
            "config_scope": {"index_store": ((install_r or {}).get("data") or {}).get("index_store")},
            "provider_scope": ["jcodemunch"],
            "reports": "pid, version, build, transport, start time, restart_required, as each server registered them",
        },
        {
            "id": "console_process_table",
            "status": "ok" if proc_ok else ((procs_r or {}).get("status") or UNAVAILABLE),
            **({"reason": (procs_r or {}).get("reason")} if not proc_ok and (procs_r or {}).get("reason") else {}),
            "source": proc_method or "OS process table",
            "host": host,
            "process_scope": "processes this console's OS user can enumerate on this host whose command "
                             "line is the product binary, or the jmunch-mcp proxy with that product's config",
            "config_scope": {"mcp_bin": mcp_bin},
            "provider_scope": list(product_ids),
            "reports": "pid and launch shape only; no version",
        },
    ]

    installed_rows = packages.get("products", {})
    out = {}
    for pid in product_ids:
        inst = installed_rows.get(pid, {})
        instances: list = []
        identity_known = False
        if pid == "jcodemunch" and srv_ok:
            instances = [_serving_instance(s, srv.get("package_dir")) for s in srv.get("servers") or []]
            identity_known = True
        proc_pids = [p.get("pid") for p in (proc_groups.get(pid) or {}).get("procs", [])]
        seen_by = []
        if instances:
            seen_by.append("jcm_install_status")
        if proc_pids:
            seen_by.append("console_process_table")

        ran = (pid == "jcodemunch" and srv_ok) or proc_ok
        if instances or proc_pids:
            state = OBSERVED
        elif ran:
            state = NOT_DETECTED
        else:
            state = UNAVAILABLE

        entry = {"state": state, "absence_proven": False, "detected_by": seen_by}
        if instances:
            # versions come from every instance, before the cap
            entry["versions"] = sorted({i["version"] for i in instances if i.get("version")})
            entry["instances"] = instances[:MAX_INSTANCES]
            entry["instances_total"] = len(instances)
            entry["instances_truncated"] = len(instances) > MAX_INSTANCES
        if proc_pids:
            entry["process_pids"] = proc_pids[:MAX_PIDS]
            entry["process_pids_total"] = len(proc_pids)
            entry["process_pids_truncated"] = len(proc_pids) > MAX_PIDS
        if not identity_known and proc_pids:
            entry["identity"] = UNKNOWN
            entry["identity_reason"] = ("a process was seen but no detector here reports what it loaded; "
                                        "ask the server itself (initialize serverInfo, or munch://runtime/identity)")
        if state == NOT_DETECTED:
            entry["reason"] = "no serving process seen within the detectors' scope; this is not proof none is running"
            entry["not_covered"] = list(NOT_COVERED)
        elif state == UNAVAILABLE:
            entry["reason"] = "no detector could run for this product"

        # Skew: installed release vs what the observed servers report loading.
        # For jcm, prefer install-status's own installed_version: it comes from
        # the same interpreter that judged each server, so the comparison is
        # like for like. Otherwise fall back to the package probe.
        inst_ver, basis = None, None
        if pid == "jcodemunch" and srv_ok and srv.get("installed_version"):
            inst_ver, basis = srv.get("installed_version"), "jcm install-status installed_version"
        elif inst.get("state") == "installed" and inst.get("version"):
            inst_ver, basis = inst.get("version"), "package probe (packages section)"
        served = entry.get("versions") or []
        if not served:
            skew = {"state": UNKNOWN, "reason": "no serving version observed"}
        elif not inst_ver:
            skew = {"state": UNKNOWN, "reason": "installed version unknown in this scope",
                    "serving_versions": served}
        else:
            off = sorted(v for v in served if v != inst_ver)
            skew = ({"state": "mismatch", "installed": inst_ver, "serving_versions": served,
                     "mismatched_versions": off}
                    if off else {"state": "match", "installed": inst_ver, "serving_versions": served})
            skew["installed_basis"] = basis
            pkg_ver = inst.get("version") if inst.get("state") == "installed" else None
            if pkg_ver and pkg_ver != inst_ver:
                skew["package_probe_disagrees"] = pkg_ver
        entry["skew"] = skew
        out[pid] = entry
    return {"detectors": detectors, "products": out}


_COMPLETENESS_KEYS = ("complete", "partial", "truncated", "index_complete", "coverage")


def _index(repos_r: dict, diag_r: dict) -> dict:
    """Index root identity, freshness, coverage and watcher state. Package
    health is deliberately not consulted here."""
    diag = (diag_r or {}).get("data") or {} if _usable(diag_r) else {}
    running = diag.get("watcher_running")  # True / False / None (enumeration failed)
    watcher = {
        "state": OBSERVED if running is True else NOT_DETECTED if running is False else UNAVAILABLE,
        "scope": "reindex watcher processes (watch / watch-all / watch-claude) this console's OS user can see on this host",
    }
    if watcher["state"] == NOT_DETECTED:
        watcher["absence_proven"] = False
    hb = diag.get("heartbeat")
    heartbeat = ({"state": OBSERVED, "age_s": hb.get("age_s"),
                  "basis": "age of _session_live.json, which jcm servers rewrite (throttled) on tool calls; "
                           "it dates the file, and a server that stops writing it reads as idle"}
                 if isinstance(hb, dict) else
                 {"state": UNKNOWN, "reason": "no _session_live.json in the store; no server has written one"})
    base = {"store": diag.get("index_dir"), "watcher": watcher, "server_heartbeat_file": heartbeat}
    if not _usable(repos_r):
        return {**base, **_unavail(repos_r, "list-repos")}
    rows = (repos_r["data"] or {}).get("repos") or []
    repos_out = []
    counts: dict = {}
    for r in rows:
        fr = r.get("freshness") or UNKNOWN
        counts[fr] = counts.get(fr, 0) + 1
        comp = {k: r[k] for k in _COMPLETENESS_KEYS if k in r}
        repos_out.append({
            "repo_id": r.get("repo_id"),
            "display_name": r.get("display_name"),
            "source_root": r.get("source_root") or None,
            "source_present": r.get("has_source"),
            "indexed_at": r.get("indexed_at"),
            "freshness": fr,
            "file_count": r.get("file_count"),
            "symbol_count": r.get("symbol_count"),
            "completeness": comp or {"state": UNKNOWN,
                                     "reason": "list-repos does not report whether the file walk was complete"},
            "last_incremental_update": {"state": UNKNOWN,
                                        "reason": "list-repos does not report incremental updates apart from indexed_at"},
            "watcher_state": r.get("watcher_state"),
            "lock_holder": r.get("lock_holder"),
        })
    # freshness_counts cover every repo; only the per-repo rows are capped
    return {**base, "state": OK, "freshness_counts": counts,
            "repos": repos_out[:MAX_REPOS], "repos_total": len(repos_out),
            "repos_truncated": len(repos_out) > MAX_REPOS}


def _performance(diag_r: dict) -> dict:
    """Latency, error and cache-hit measurements. The suite exposes no CLI that
    emits them, and the console does not read jcm's telemetry.db schema
    directly, so this section reports why the numbers are absent."""
    empty = {"latency_ms": None, "error_rate": None, "cache_hit_rate": None,
             "sample_window": None, "coverage": None}
    if not _usable(diag_r):
        return {**_unavail(diag_r, "the diagnostics probe"), **empty}
    d = diag_r["data"] or {}
    db = d.get("perf_telemetry_db")
    flag = d.get("perf_telemetry_enabled")
    if not db:
        why = ("perf_telemetry_enabled is on but no server has written telemetry.db yet (it is created "
               "on the first tool call after a server restart)" if flag else
               "perf telemetry is off (perf_telemetry_enabled)" if flag is False else
               "telemetry.db is absent and the telemetry setting could not be read")
        return {"state": UNAVAILABLE, "reason": why, "telemetry_enabled": flag, **empty}
    return {"state": "not_exposed", "telemetry_enabled": flag, "telemetry_db_present": True,
            "reason": "telemetry.db exists, but the suite has no CLI that reports latency, error or "
                      "cache-hit figures from it, and the console does not read its schema directly",
            **empty}


def _surface(surface_r: dict) -> dict:
    if not _usable(surface_r):
        return _unavail(surface_r, "surface --json")
    s = surface_r["data"] or {}
    vis, cat = s.get("visible_tools"), s.get("catalog_tools")
    # Reduced = the configured surface or profile is narrower than full. A few
    # catalog tools can stay hidden even on `full` (optional extras), so a
    # visible < catalog count alone does not mean the user reduced the surface.
    names = [x for x in (s.get("surface"), s.get("profile")) if x]
    if names:
        reduced = any(x != "full" for x in names)
    elif isinstance(vis, int) and isinstance(cat, int):
        reduced = vis < cat
    else:
        reduced = None
    return {
        "state": OK,
        "basis": "the configured surface as the CLI resolves it from this host's config and environment; "
                 "a running server keeps the surface it started with",
        "surface": s.get("surface"),
        "profile": s.get("profile"),
        "visible_tools": vis,
        "catalog_tools": cat,
        "tools_not_visible": (cat - vis) if isinstance(vis, int) and isinstance(cat, int) else None,
        "reduced": reduced,
        "schema_tokens_visible": s.get("schema_tokens_visible"),
        "schema_tokens_catalog": s.get("schema_tokens_catalog"),
        "schema_tokens_note": "payload size of the tool definitions, not a per-request saving",
        **({"reduced_note": "tools outside the surface are not callable; figures absent for them are "
                            "unknown, not zero"} if reduced else {}),
    }


def _tokens(savings_r: dict, usage_r: dict, roi_r: dict) -> dict:
    """Three separate figures with separate bases. None stands in for another."""
    # 1. Savings counter: tokens, as jcm's meter counted them.
    if _usable(savings_r):
        sv = savings_r["data"] or {}
        total = sv.get("tokens_saved_total")
        counter = {
            "state": OK if total is not None else UNAVAILABLE,
            "unit": "tokens",
            "basis": "per-lookup estimates in jcm's savings meter (_savings.json), not billed amounts. "
                     "Every process that runs jcm tools against this store adds to it: MCP servers, and also "
                     "scripts, tests or benchmarks that import the tools directly. Calls served over MCP are "
                     "the ones that also move _tool_counters.json and the server heartbeat file",
            "lifetime": total,
            "windows": sv.get("windows") or {},
            "window_basis": sv.get("window_basis"),
        }
        if total is None:
            counter["reason"] = "_savings.json is absent or unreadable"
    else:
        counter = {**_unavail(savings_r, "the savings meter"), "unit": "tokens", "lifetime": None}

    # 2. Modeled cost: list-price arithmetic, never billing.
    modeled = {"basis": "list-price arithmetic; not an invoice"}
    if _usable(savings_r):
        sv = savings_r["data"] or {}
        modeled["savings_usd"] = {
            "state": OK if sv.get("usd_saved_total") is not None else UNAVAILABLE,
            "value": sv.get("usd_saved_total"),
            "model": sv.get("model"),
            "input_rate_usd_per_mtok": sv.get("rate"),
            "basis": "lifetime tokens saved x the model's input list rate",
        }
    else:
        modeled["savings_usd"] = _unavail(savings_r, "the savings meter")
    local = ((usage_r or {}).get("data") or {}).get("local") if _usable(usage_r) else None
    if isinstance(local, dict) and local.get("available"):
        modeled["spend_24h_usd"] = {
            "state": OK, "value": local.get("day_usd"),
            "basis": "token counts in local Claude Code transcripts x API list rates",
            "provider_scope": ["Claude Code transcripts on this host"],
        }
    else:
        modeled["spend_24h_usd"] = {"state": UNAVAILABLE, "value": None,
                                    "reason": "no local Claude Code transcripts were readable",
                                    "provider_scope": ["Claude Code transcripts on this host"]}

    # 3. Attributable billing and delivery.
    attr: dict = {"basis": "provider billing when a key allows it, and modeled spend joined to durable "
                           "changes; each entry states its own basis"}
    cost = ((usage_r or {}).get("data") or {}).get("cost") if _usable(usage_r) else None
    if isinstance(cost, dict) and cost.get("available"):
        attr["org_billing_7d_usd"] = {"state": OK, "value": cost.get("week_usd"),
                                      "provider_scope": ["Anthropic organization (Admin API cost report)"]}
    else:
        attr["org_billing_7d_usd"] = {"state": UNAVAILABLE, "value": None,
                                      "reason": (cost or {}).get("reason") or "no Admin API key configured",
                                      "provider_scope": ["Anthropic organization (Admin API cost report)"]}
    if _usable(roi_r):
        roi = roi_r["data"] or {}
        if roi.get("attributable") and roi.get("cost_per_durable") is not None:
            attr["delivery"] = {
                "state": "attributed",
                "window_days": roi.get("window_days"),
                "cost_per_durable_usd": roi.get("cost_per_durable"),
                "attributed_cost_usd": roi.get("total_cost_usd"),
                "durable_changes": roi.get("total_durable"),
                "contributing_repos": roi.get("contributor_count"),
                "cost_basis": "modeled (list price), joined to git outcomes",
            }
        else:
            attr["delivery"] = {
                "state": "empty_window",
                "window_days": roi.get("window_days"),
                "cost_per_durable_usd": None,
                "attributed_cost_usd": None,
                "durable_changes": None,
                "contributing_repos": roi.get("contributor_count", 0),
                "reason": "no spend in this window could be joined to a durable change; "
                          "this is not evidence of zero cost or zero output",
            }
    else:
        attr["delivery"] = {**_unavail(roi_r, "the delivery roll-up"), "cost_per_durable_usd": None}

    return {
        "providers_covered": ["Claude Code (local transcripts)", "Anthropic Admin API (when a key is set)"],
        "providers_not_covered": "any other model vendor, harness or agent; this is not a complete cost inventory",
        "savings_counter": counter,
        "modeled_cost": modeled,
        "attributable": attr,
    }


def build(readings: dict, *, started: float, finished: float, meta: dict) -> dict:
    """Assemble the snapshot from source readings. Pure: no I/O."""
    product_ids = meta["product_ids"]
    packages = _packages(readings.get("products"), product_ids)
    sources = {}
    for name, r in sorted(readings.items()):
        s = {"status": r.get("status"), "observed_at": iso(r.get("observed_at")),
             "duration_ms": r.get("duration_ms")}
        if r.get("reason"):
            s["reason"] = r["reason"]
        sources[name] = s
    bad = sorted(n for n, r in readings.items() if r.get("status") not in (OK, FIXTURE))
    return {
        "schema": SCHEMA,
        "snapshot_id": uuid.uuid4().hex[:12],
        "state": "partial" if bad else "complete",
        "collected_at": iso(finished),
        "collection": {
            "started_at": iso(started),
            "finished_at": iso(finished),
            "duration_ms": int((finished - started) * 1000),
            "partial": bool(bad),
            "sources_unavailable": bad,
            "sources": sources,
        },
        "scope": {
            "host": meta.get("host"),
            "platform": meta.get("platform"),
            "console": {"version": meta.get("console_version"), "pid": meta.get("console_pid"),
                        "read_only": meta.get("read_only"), "fixtures_forced": meta.get("fixtures_forced")},
        },
        "guarantees": GUARANTEES,
        "packages": packages,
        "serving": _serving(readings.get("install_status"), readings.get("processes"), packages,
                            product_ids, meta.get("host"), meta.get("mcp_bin")),
        "index": _index(readings.get("repos"), readings.get("diagnostics")),
        "performance": _performance(readings.get("diagnostics")),
        "surface": _surface(readings.get("surface")),
        "tokens": _tokens(readings.get("savings"), readings.get("usage"), readings.get("roi")),
    }


# --------------------------------------------------------------------------- #
# Store: one published snapshot, non-blocking reads, single-flight refresh.
# --------------------------------------------------------------------------- #

class SnapshotStore:
    """Holds the last published snapshot. Readers get a deep copy and never
    wait on a collection. At most one collection runs at a time: a refresh that
    arrives while one is in flight joins it instead of starting another."""

    def __init__(self, collect_fn, *, min_interval_s: float = MIN_REFRESH_INTERVAL_S,
                 stale_after_s: float = STALE_AFTER_S, clock=time.time):
        self._collect_fn = collect_fn  # () -> snapshot dict
        self._min_interval = min_interval_s
        self._stale_after = stale_after_s
        self._clock = clock
        self._lock = threading.Lock()
        self._current: dict | None = None
        self._published_at: float | None = None
        self._last_success: float | None = None
        self._inflight: threading.Event | None = None
        self._inflight_started: float | None = None
        self._last_error: str | None = None
        self.collections = 0  # how many collections actually ran

    # -- reads ------------------------------------------------------------ #

    def _refresh_status(self) -> dict:
        return {
            "in_progress": self._inflight is not None,
            "in_progress_since": iso(self._inflight_started),
            "last_successful_refresh_at": iso(self._last_success),
            "last_error": self._last_error,
            "endpoint": "POST /api/snapshot/refresh",
            "single_flight": True,
            "min_interval_s": self._min_interval,
        }

    def read(self) -> dict:
        with self._lock:
            snap = copy.deepcopy(self._current)
            published = self._published_at
            status = self._refresh_status()
        now = self._clock()
        if snap is None:
            return {
                "schema": SCHEMA,
                "state": "never_collected",
                "collected_at": None,
                "age_s": None,
                "stale": None,
                "reason": "no snapshot has been collected since the console started; "
                          "POST /api/snapshot/refresh collects one",
                "guarantees": GUARANTEES,
                "refresh": status,
            }
        age = round(now - published, 1)
        snap["age_s"] = age
        snap["stale_after_s"] = self._stale_after
        snap["stale"] = age > self._stale_after
        snap["refresh"] = status
        return snap

    # -- refresh ---------------------------------------------------------- #

    def refresh(self, *, wait: bool = True, timeout: float = 120.0, **opts) -> dict:
        """Start a collection unless one is running or one just finished.

        Returns {"result": ...}: `started` (this call began a collection),
        `joined` (one was already running; this call shares it), `recent` (one
        finished under min_interval_s ago and is reused, with retry_after_s) or
        `pending` (wait ran out before the collection finished). A collection
        that raised adds "failed": the previous snapshot stays published. *opts*
        go to the collect function, and only when this call starts one. The
        caller reads the published snapshot with read() afterwards."""
        with self._lock:
            now = self._clock()
            if self._inflight is not None:
                ev, result = self._inflight, "joined"
            elif self._published_at is not None and now - self._published_at < self._min_interval:
                return {"result": "recent",
                        "retry_after_s": round(self._min_interval - (now - self._published_at), 1)}
            else:
                ev = self._inflight = threading.Event()
                self._inflight_started = now
                result = "started"
                threading.Thread(target=self._run, args=(ev, opts), name="snapshot-refresh", daemon=True).start()
        if wait and not ev.wait(timeout):
            return {"result": "pending", "joined": result == "joined"}
        if not wait:
            return {"result": result}
        err = getattr(ev, "error", None)
        return {"result": result, **({"failed": err} if err else {})}

    def _run(self, ev: threading.Event, opts: dict) -> None:
        try:
            snap = self._collect_fn(**opts)
            err = None
        except Exception as exc:  # publish nothing; keep the previous snapshot
            snap, err = None, f"{type(exc).__name__}: {exc}"
        with self._lock:
            if snap is not None:
                self._current = snap
                self._published_at = self._clock()
                self._last_success = self._published_at
                self._last_error = None
            else:
                self._last_error = err
            self.collections += 1
            self._inflight = None
            self._inflight_started = None
        ev.error = err
        ev.set()
