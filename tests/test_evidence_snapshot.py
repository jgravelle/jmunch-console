"""Acceptance tests for the evidence snapshot (jmunch-console#3).

Standard library only, synthetic data only. Run from the repo root:

    python -m unittest discover -s tests -v
"""

import ast
import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import evidence_snapshot as ev  # noqa: E402

PIDS = ["jcodemunch", "jdocmunch", "jdatamunch"]
META = {"product_ids": PIDS, "host": "test-host", "platform": "linux", "console_version": "0.0.0",
        "console_pid": 1, "read_only": True, "fixtures_forced": False, "mcp_bin": "jcodemunch-mcp"}
T = 1_800_000_000.0


def ok(data):
    return ev.reading(ev.OK, data, observed_at=T)


def products(jcm="1.108.444"):
    return ok({"products": [
        {"id": "jcodemunch", "installed": True, "version": jcm, "latest_version": "v1.108.444",
         "update_available": False, "editable": False, "broken": False},
        {"id": "jdocmunch", "installed": True, "version": "1.150.0", "latest_version": "v1.150.0",
         "update_available": False, "editable": False, "broken": False},
        {"id": "jdatamunch", "installed": False},
    ]})


def install_status(installed="1.108.444", servers=()):
    return ok({"index_store": "/synthetic/.code-index", "servers": {
        "installed_version": installed, "package_dir": "/synthetic/site-packages/jcodemunch_mcp",
        "scope": "servers registered under this index store on this machine",
        "servers": list(servers)}})


def server(pid, version, *, restart_required=False, pkg="/synthetic/site-packages/jcodemunch_mcp"):
    return {"pid": pid, "client_id": "jcodemunch-mcp", "version": version, "transport": "stdio",
            "started_at": "2026-11-01T00:00:00+00:00", "package_dir": pkg,
            "restart_required": restart_required, "reason": "synthetic"}


def processes(**by_product):
    return ok({"method": "synthetic ps", "groups": [
        {"product": p, "procs": [{"pid": x} for x in by_product.get(p, [])]} for p in PIDS]})


def repos(*rows):
    return ok({"repos": list(rows)})


def repo(rid, freshness):
    return {"repo_id": rid, "display_name": rid, "source_root": "/synthetic/" + rid, "has_source": True,
            "indexed_at": "2026-11-16T10:00:00", "freshness": freshness, "file_count": 10,
            "symbol_count": 100, "watcher_state": "idle", "lock_holder": None}


def diagnostics(db=True, enabled=True, watcher=False):
    return ok({"index_dir": "/synthetic/.code-index", "watcher_running": watcher, "heartbeat": {"age_s": 12.0},
               "perf_telemetry_db": db, "perf_telemetry_enabled": enabled})


def surface(name="full", vis=90, cat=94):
    return ok({"surface": name, "profile": name, "visible_tools": vis, "catalog_tools": cat,
               "schema_tokens_visible": 4538, "schema_tokens_catalog": 25713})


def savings(total=1000):
    return ok({"tokens_saved_total": total, "usd_saved_total": total * 5 / 1e6 if total is not None else None,
               "model": "opus", "rate": 5.0, "windows": {}})


def usage():
    return ok({"local": {"available": True, "day_usd": 1.5}, "cost": {"available": False}})


def roi(attributable=True):
    if attributable:
        return ok({"available": True, "window_days": 30, "cost_per_durable": 2.0, "total_cost_usd": 20.0,
                   "total_durable": 10, "contributor_count": 1, "attributable": True})
    return ok({"available": True, "window_days": 30, "cost_per_durable": None, "total_cost_usd": 0.0,
               "total_durable": 0, "contributor_count": 0, "attributable": False})


def baseline(**over):
    r = {"products": products(), "install_status": install_status(servers=[server(10, "1.108.444")]),
         "processes": processes(jcodemunch=[10]), "repos": repos(repo("a", "fresh")),
         "diagnostics": diagnostics(), "surface": surface(), "savings": savings(), "usage": usage(),
         "roi": roi()}
    r.update(over)
    return r


def build(**over):
    snap = ev.build(baseline(**over), started=T, finished=T + 1, meta=META)
    json.dumps(snap)  # always JSON-serializable
    return snap


class ReducedToolSurface(unittest.TestCase):
    def test_reduced_surface_is_flagged(self):
        s = build(surface=surface("core", vis=19, cat=94))["surface"]
        self.assertTrue(s["reduced"])
        self.assertEqual(s["tools_not_visible"], 75)
        self.assertIn("unknown, not zero", s["reduced_note"])
        self.assertIn("not a per-request saving", s["schema_tokens_note"])

    def test_full_surface_with_hidden_extras_is_not_reduced(self):
        s = build()["surface"]
        self.assertFalse(s["reduced"])
        self.assertEqual(s["tools_not_visible"], 4)

    def test_surface_unavailable_does_not_touch_other_sections(self):
        snap = build(surface=ev.reading(ev.UNAVAILABLE, reason="old jcm"))
        self.assertEqual(snap["surface"]["state"], "unavailable")
        self.assertEqual(snap["index"]["state"], "ok")
        self.assertEqual(snap["state"], "partial")


class UnavailableTelemetry(unittest.TestCase):
    def test_telemetry_off_is_unavailable_with_nulls(self):
        p = build(diagnostics=diagnostics(db=False, enabled=False))["performance"]
        self.assertEqual(p["state"], "unavailable")
        self.assertIn("off", p["reason"])
        for k in ("latency_ms", "error_rate", "cache_hit_rate", "sample_window", "coverage"):
            self.assertIsNone(p[k])

    def test_enabled_but_unwritten(self):
        p = build(diagnostics=diagnostics(db=False, enabled=True))["performance"]
        self.assertEqual(p["state"], "unavailable")
        self.assertIn("restart", p["reason"])

    def test_db_present_but_not_exposed(self):
        p = build()["performance"]
        self.assertEqual(p["state"], "not_exposed")
        self.assertIsNone(p["latency_ms"])

    def test_probe_timeout_is_its_own_state(self):
        snap = build(diagnostics=ev.reading(ev.TIMEOUT, reason="slow"))
        self.assertEqual(snap["performance"]["state"], "timeout")
        self.assertEqual(snap["index"]["watcher"]["state"], "unavailable")
        self.assertIn("diagnostics", snap["collection"]["sources_unavailable"])

    def test_missing_savings_meter_is_null_not_zero(self):
        t = build(savings=savings(total=None))["tokens"]
        self.assertEqual(t["savings_counter"]["state"], "unavailable")
        self.assertIsNone(t["savings_counter"]["lifetime"])
        self.assertEqual(t["modeled_cost"]["savings_usd"]["state"], "unavailable")


class StaleIndex(unittest.TestCase):
    def test_stale_index_is_reported_and_package_health_is_untouched(self):
        snap = build(repos=repos(repo("main", "stale"), repo("b", "fresh")),
                     diagnostics=diagnostics(watcher=False))
        idx = snap["index"]
        self.assertEqual(idx["freshness_counts"], {"stale": 1, "fresh": 1})
        self.assertEqual(idx["repos"][0]["freshness"], "stale")
        self.assertEqual(idx["watcher"]["state"], "not_detected")
        self.assertFalse(idx["watcher"]["absence_proven"])
        self.assertEqual(snap["packages"]["products"]["jcodemunch"]["health"], "ok")

    def test_completeness_and_incremental_update_are_explicitly_unknown(self):
        r = build()["index"]["repos"][0]
        self.assertEqual(r["completeness"]["state"], "unknown")
        self.assertEqual(r["last_incremental_update"]["state"], "unknown")

    def test_completeness_passes_through_when_reported(self):
        row = dict(repo("big", "fresh"), partial=True)
        self.assertEqual(build(repos=repos(row))["index"]["repos"][0]["completeness"], {"partial": True})

    def test_broken_package_does_not_mark_index_stale(self):
        p = products()
        p["data"]["products"][0]["broken"] = True
        snap = build(products=p)
        self.assertEqual(snap["packages"]["products"]["jcodemunch"]["health"], "broken")
        self.assertEqual(snap["index"]["freshness_counts"], {"fresh": 1})


class InstalledVersusServing(unittest.TestCase):
    def test_mismatch(self):
        st = install_status(installed="1.108.444", servers=[
            server(10, "1.108.444"), server(11, "1.108.442", restart_required=True)])
        jcm = build(install_status=st)["serving"]["products"]["jcodemunch"]
        self.assertEqual(jcm["state"], "observed")
        self.assertEqual(jcm["skew"]["state"], "mismatch")
        self.assertEqual(jcm["skew"]["mismatched_versions"], ["1.108.442"])
        self.assertEqual(jcm["skew"]["installed"], "1.108.444")
        stale = [i for i in jcm["instances"] if i["pid"] == 11][0]
        self.assertTrue(stale["restart_required"])
        self.assertTrue(stale["same_install_as_cli"])

    def test_match(self):
        jcm = build()["serving"]["products"]["jcodemunch"]
        self.assertEqual(jcm["skew"]["state"], "match")

    def test_other_install_and_disagreeing_probe_are_named(self):
        st = install_status(installed="1.108.444",
                            servers=[server(12, "1.108.442", restart_required=None, pkg="/elsewhere/jcodemunch_mcp")])
        jcm = build(install_status=st, products=products(jcm="1.108.445"))["serving"]["products"]["jcodemunch"]
        self.assertFalse(jcm["instances"][0]["same_install_as_cli"])
        self.assertIsNone(jcm["instances"][0]["restart_required"])
        self.assertEqual(jcm["skew"]["package_probe_disagrees"], "1.108.445")

    def test_installed_section_never_reads_serving(self):
        snap = build(install_status=install_status(servers=[server(10, "9.9.9")]))
        self.assertEqual(snap["packages"]["products"]["jcodemunch"]["version"], "1.108.444")

    def test_process_without_identity_is_unknown_not_matched(self):
        doc = build(processes=processes(jdocmunch=[20]))["serving"]["products"]["jdocmunch"]
        self.assertEqual(doc["state"], "observed")
        self.assertEqual(doc["identity"], "unknown")
        self.assertEqual(doc["skew"]["state"], "unknown")


class NotDetectedVersusAbsence(unittest.TestCase):
    def test_nothing_seen_is_not_detected_never_absent(self):
        snap = build(install_status=install_status(servers=[]), processes=processes())
        for pid in PIDS:
            e = snap["serving"]["products"][pid]
            self.assertEqual(e["state"], "not_detected")
            self.assertFalse(e["absence_proven"])
            self.assertTrue(any("HTTP" in n for n in e["not_covered"]))

    def test_detectors_that_could_not_run_are_unavailable(self):
        snap = build(install_status=ev.reading(ev.UNAVAILABLE, reason="no jcm"),
                     processes=ev.reading(ev.UNAVAILABLE, reason="enumeration failed"))
        for pid in PIDS:
            self.assertEqual(snap["serving"]["products"][pid]["state"], "unavailable")

    def test_sample_data_from_a_failed_live_read_is_never_observed(self):
        snap = build(repos=ev.reading(ev.UNAVAILABLE, reason="list-repos fell back to sample data"))
        self.assertEqual(snap["index"]["state"], "unavailable")
        self.assertNotIn("repos", snap["index"])

    def test_detector_scope_is_named(self):
        snap = build()
        self.assertEqual(len(snap["serving"]["detectors"]), 2)
        for d in snap["serving"]["detectors"]:
            for k in ("host", "process_scope", "config_scope", "provider_scope", "source", "status"):
                self.assertIn(k, d, (d["id"], k))
            self.assertEqual(d["host"], "test-host")
        self.assertEqual(snap["packages"]["scope"][:9], "this host")


class EmptyAttributionWindow(unittest.TestCase):
    def test_empty_window_is_not_zero(self):
        a = build(roi=roi(attributable=False))["tokens"]["attributable"]
        d = a["delivery"]
        self.assertEqual(d["state"], "empty_window")
        self.assertIsNone(d["cost_per_durable_usd"])
        self.assertIsNone(d["attributed_cost_usd"])
        self.assertIsNone(d["durable_changes"])
        self.assertIn("not evidence of zero", d["reason"])
        self.assertEqual(a["org_billing_7d_usd"]["state"], "unavailable")
        self.assertIsNone(a["org_billing_7d_usd"]["value"])

    def test_three_figures_stay_separate(self):
        t = build()["tokens"]
        self.assertEqual(set(t) >= {"savings_counter", "modeled_cost", "attributable"}, True)
        self.assertEqual(t["savings_counter"]["unit"], "tokens")
        # the meter also counts in-process callers, so its basis must not claim servers only
        self.assertIn("import the tools directly", t["savings_counter"]["basis"])
        self.assertIn("not an invoice", t["modeled_cost"]["basis"])
        self.assertIn("not a complete cost inventory", t["providers_not_covered"])


class Collect(unittest.TestCase):
    def test_timeout_and_error_readers_mark_partial(self):
        def slow():
            time.sleep(2)
            return ok({})

        def boom():
            raise RuntimeError("synthetic")

        r = ev.collect({"slow": slow, "boom": boom, "fine": lambda: ok({"x": 1})}, timeout_s=0.3)
        self.assertEqual(r["slow"]["status"], "timeout")
        self.assertEqual(r["boom"]["status"], "error")
        self.assertIn("synthetic", r["boom"]["reason"])
        self.assertEqual(r["fine"]["status"], "ok")
        self.assertIsInstance(r["fine"]["duration_ms"], int)


class ConcurrentReaders(unittest.TestCase):
    def _store(self, gate, counter, **kw):
        def collect(**_opts):
            counter.append(1)
            gate.wait(5)
            return build()
        return ev.SnapshotStore(collect, **kw)

    def test_refresh_is_single_flight_and_reads_never_block(self):
        gate, counter = threading.Event(), []
        store = self._store(gate, counter)
        results, reads = [], []

        def refresher():
            results.append(store.refresh(wait=True, timeout=5)["result"])

        def reader():
            t0 = time.time()
            d = store.read()
            reads.append((time.time() - t0, d["state"], d["refresh"]["in_progress"]))

        rs = [threading.Thread(target=refresher) for _ in range(8)]
        for t in rs:
            t.start()
        time.sleep(0.1)  # all refreshers are now waiting on one collection
        readers = [threading.Thread(target=reader) for _ in range(16)]
        for t in readers:
            t.start()
        for t in readers:
            t.join()
        gate.set()
        for t in rs:
            t.join()

        self.assertEqual(len(counter), 1, "one collection for 8 concurrent refreshes")
        self.assertEqual(sorted(results), ["joined"] * 7 + ["started"])
        self.assertTrue(all(dt < 0.5 for dt, _s, _p in reads), reads)
        self.assertTrue(all(s == "never_collected" and p for _dt, s, p in reads))

        ids = {store.read()["snapshot_id"] for _ in range(10)}
        self.assertEqual(len(ids), 1)

    def test_reader_copies_are_isolated(self):
        gate, counter = threading.Event(), []
        gate.set()
        store = self._store(gate, counter)
        store.refresh()
        a = store.read()
        a["serving"]["products"].clear()
        self.assertTrue(store.read()["serving"]["products"])

    def test_recent_refresh_is_reused(self):
        gate, counter = threading.Event(), []
        gate.set()
        store = self._store(gate, counter, min_interval_s=60)
        self.assertEqual(store.refresh()["result"], "started")
        r = store.refresh()
        self.assertEqual(r["result"], "recent")
        self.assertGreater(r["retry_after_s"], 0)
        self.assertEqual(len(counter), 1)

    def test_age_and_staleness_come_from_the_clock(self):
        now = [T]
        store = ev.SnapshotStore(lambda **_o: build(), stale_after_s=300, clock=lambda: now[0])
        store.refresh()
        now[0] += 301
        d = store.read()
        self.assertEqual(d["age_s"], 301.0)
        self.assertTrue(d["stale"])

    def test_failed_collection_keeps_previous_snapshot(self):
        calls = []

        def collect(**_o):
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("synthetic failure")
            return build()

        store = ev.SnapshotStore(collect, min_interval_s=0)
        store.refresh()
        first = store.read()["snapshot_id"]
        r = store.refresh()
        self.assertIn("synthetic failure", r["failed"])
        d = store.read()
        self.assertEqual(d["snapshot_id"], first)
        self.assertIn("synthetic failure", d["refresh"]["last_error"])

    def test_wait_false_returns_at_once(self):
        gate, counter = threading.Event(), []
        store = self._store(gate, counter)
        t0 = time.time()
        self.assertEqual(store.refresh(wait=False)["result"], "started")
        self.assertLess(time.time() - t0, 0.5)
        self.assertEqual(store.refresh(wait=False)["result"], "joined")
        gate.set()

    def test_opts_reach_the_collector(self):
        seen = []
        store = ev.SnapshotStore(lambda **o: seen.append(o) or build())
        store.refresh(fresh=True)
        self.assertEqual(seen, [{"fresh": True}])


class ListCaps(unittest.TestCase):
    def test_lists_carry_total_and_truncated(self):
        many = [repo("r%d" % i, "stale" if i % 2 else "fresh") for i in range(ev.MAX_REPOS + 5)]
        srv = [server(1000 + i, "1.108.442" if i == 0 else "1.108.444") for i in range(ev.MAX_INSTANCES + 3)]
        pids = list(range(2000, 2000 + ev.MAX_PIDS + 2))
        snap = build(repos=repos(*many), install_status=install_status(servers=srv),
                     processes=processes(jcodemunch=pids))
        idx = snap["index"]
        self.assertEqual(len(idx["repos"]), ev.MAX_REPOS)
        self.assertEqual(idx["repos_total"], ev.MAX_REPOS + 5)
        self.assertTrue(idx["repos_truncated"])
        self.assertEqual(sum(idx["freshness_counts"].values()), ev.MAX_REPOS + 5)
        jcm = snap["serving"]["products"]["jcodemunch"]
        self.assertEqual(len(jcm["instances"]), ev.MAX_INSTANCES)
        self.assertEqual(jcm["instances_total"], ev.MAX_INSTANCES + 3)
        self.assertTrue(jcm["instances_truncated"])
        self.assertEqual(jcm["skew"]["state"], "mismatch")  # judged on every instance
        self.assertEqual(jcm["process_pids_total"], ev.MAX_PIDS + 2)
        self.assertTrue(jcm["process_pids_truncated"])

    def test_small_lists_say_not_truncated(self):
        snap = build()
        self.assertFalse(snap["index"]["repos_truncated"])
        self.assertFalse(snap["serving"]["products"]["jcodemunch"]["instances_truncated"])


class NoActions(unittest.TestCase):
    """Structural guard: the snapshot code in server.py calls nothing that kills,
    spawns, writes settings, reindexes or restarts."""

    FORBIDDEN = {"_kill_pids", "kill_process", "restart_server", "_spawn_terminal", "reindex",
                 "index_new", "delete_index", "config_set", "config_unset", "console_set",
                 "_write_console_settings", "_set_console_flag", "start_watcher", "stop_watcher",
                 "console_restart", "console_stop", "_console_reexec", "upgrade", "install",
                 "uninstall", "enable_server_logging", "disable_server_logging", "clear_logs"}

    def test_snapshot_readers_call_no_action(self):
        tree = ast.parse((ROOT / "server.py").read_text(encoding="utf-8"))
        funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and (n.name.startswith("_snap") or n.name.startswith("snapshot_"))]
        self.assertGreaterEqual(len(funcs), 10)
        for fn in funcs:
            called = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            self.assertFalse(called & self.FORBIDDEN, (fn.name, called & self.FORBIDDEN))

    def test_module_has_no_subprocess_or_writes(self):
        src = (ROOT / "evidence_snapshot.py").read_text(encoding="utf-8")
        for bad in ("subprocess", "os.kill", "open(", "write_text", "shutil"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
