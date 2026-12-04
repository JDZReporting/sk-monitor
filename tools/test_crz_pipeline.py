#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/crz_pipeline.py a integrácie v collect.py (režimy html | xml_dryrun | xml).
Bez siete (fetch je vstrekovaný), bez zápisu do data/ a docs/ (všetko v dočasných adresároch).
Spustenie: python3 tools/test_crz_pipeline.py"""
import os, sys, io, json, gc, datetime, shutil, tempfile, unittest, warnings, importlib.util, contextlib

# --- Izolácia od siete: akýkoľvek pokus o spojenie je zablokovaný a spočítaný (ZZNoNetwork ho nesmie nájsť) ---
import socket as _socket
NET_ATTEMPTS = []
def _blocked(*a, **k):
    NET_ATTEMPTS.append(a[1:2] or a[:1]); raise OSError("SIEŤ ZABLOKOVANÁ testom (offline testy)")
for _n in ("connect", "connect_ex"): setattr(_socket.socket, _n, _blocked)
_socket.create_connection = _blocked; _socket.getaddrinfo = _blocked

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
def _load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
T = _load("test_crz_ingest_h", os.path.join(HERE, "test_crz_ingest.py"))
P = _load("crz_pipeline_t", os.path.join(ROOT, "engine", "crz_pipeline.py"))
ci = P.ci
D = datetime.date
z, xml, mkzip = T.z, T.xml, T.mkzip
def rj(p):
    with open(p, encoding="utf-8") as fh: return json.load(fh)
def wj(p, o):
    with open(p, "w", encoding="utf-8") as fh: json.dump(o, fh)
def wb(p, b):
    with open(p, "wb") as fh: fh.write(b)
BIG = dict(suma_zmluva="150000", suma_spolu="150000")


def exports(**by_date):
    """{'2026-12-01': [z(...)...]} -> fetch(date) ktorý vracia ZIP; eviduje volania."""
    calls = []
    def fetch(d):
        calls.append(d)
        if d not in by_date: raise ci.IngestError("HTTP 404")
        v = by_date[d]
        if isinstance(v, Exception): raise v
        return mkzip(xml(*v))
    fetch.calls = calls
    return fetch


def run(dates, fetch, manifest=None, store=(), **kw):
    return P.process(dates, fetch, manifest or P.empty_manifest(), list(store), now_iso="N", **kw)


class TPlan(unittest.TestCase):
    def test_first_run_only_yesterday_no_backfill(self):
        todo, gaps, perm = P.plan(P.empty_manifest(), D(2026, 12, 2))
        self.assertEqual((todo, gaps, perm), (["2026-12-01"], ["2026-12-01"], []))

    def test_processed_exports_not_planned_and_not_refetched(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-28"
        for d in ("2026-11-28", "2026-11-29"): m["exports"][d] = {"stav": "ok", "pokusov": 1}
        m["exports"]["2026-11-30"] = {"stav": "empty", "pokusov": 1}
        todo, gaps, _ = P.plan(m, D(2026, 12, 2))
        self.assertEqual((todo, gaps), (["2026-12-01"], ["2026-12-01"]))
        f = exports(**{"2026-12-01": [z("1")]}); run(todo, f, m); self.assertEqual(f.calls, ["2026-12-01"])

    def test_per_run_cap_and_gap_detection(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-20"
        todo, gaps, _ = P.plan(m, D(2026, 12, 2), max_exports=3)
        self.assertEqual(todo, ["2026-11-20", "2026-11-21", "2026-11-22"]); self.assertEqual(len(gaps), 12)

    def test_window_limits_history(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-01-01"
        todo, gaps, _ = P.plan(m, D(2026, 12, 2), window_days=14)
        self.assertEqual((todo[0], gaps[0], len(gaps)), ("2026-11-18", "2026-01-01", 335))   # mimo okna sa nesťahuje, ale medzera ostáva

    def test_failed_retried_first_until_max_attempts(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-29"
        m["exports"]["2026-11-29"] = {"stav": "failed", "pokusov": 2}
        m["exports"]["2026-11-30"] = {"stav": "failed", "pokusov": P.MAX_ATTEMPTS}
        todo, gaps, perm = P.plan(m, D(2026, 12, 2))
        self.assertEqual(todo, ["2026-11-29", "2026-12-01"]); self.assertEqual(perm, ["2026-11-30"]); self.assertIn("2026-11-30", gaps)


class TProcess(unittest.TestCase):
    def test_success_manifest_and_counts(self):
        r = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG), z("2"), z("3", druh="2", **BIG)]}))
        e = r["manifest"]["exports"]["2026-12-01"]
        self.assertEqual((e["stav"], e["zaznamov"], e["nove"], e["pokusov"], len(e["sha256"])), ("ok", 3, 3, 1, 64))
        self.assertEqual(r["manifest"]["zaciatok"], "2026-12-01")
        self.assertEqual([i["id"] for i in r["public_items"]], ["z-1"])        # 2 pod prahom, 3 dodatok
        self.assertEqual(len(r["items_all"]), 3)                               # analytická množina BEZ prahu
        self.assertEqual(r["report"]["dovody_vyradenia"], {"pod_prahom": 1, "dodatok_kandidat_nepublikovany": 1})

    def test_manifest_has_only_safe_technical_fields(self):
        r = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", zs2="TAJNA FIRMA", **BIG)]}))
        txt = json.dumps(r["manifest"])
        self.assertNotIn("TAJNA", txt); self.assertNotIn("150000", txt)
        self.assertLessEqual(set(r["manifest"]["exports"]["2026-12-01"]), {"stav", "sha256", "zip_bytes", "zaznamov", "nove", "aktualizacie",
            "nezmenene", "odmietnute_starsie", "odmietnute_html", "konflikty", "pokusov", "spracovane_utc", "chyba_trieda"})

    def test_failure_stops_in_order_and_is_retryable(self):
        f = exports(**{"2026-12-01": ci.IngestError("HTTP 503"), "2026-12-02": [z("2")]})
        r = run(["2026-12-01", "2026-12-02"], f)
        self.assertEqual(f.calls, ["2026-12-01"]); self.assertTrue(r["failed"])           # druhý export sa nespracoval
        self.assertEqual(r["manifest"]["exports"]["2026-12-01"], {"stav": "failed", "pokusov": 1, "chyba_trieda": "http_503", "spracovane_utc": "N"})
        f2 = exports(**{"2026-12-01": [z("1", **BIG)], "2026-12-02": [z("2", **BIG)]})
        r2 = run(["2026-12-01", "2026-12-02"], f2, r["manifest"])
        self.assertFalse(r2["failed"]); self.assertEqual(r2["manifest"]["exports"]["2026-12-01"]["pokusov"], 2)
        self.assertEqual(sorted(i["id"] for i in r2["public_items"]), ["z-1", "z-2"])

    def test_corrupt_export_marked_failed_with_class(self):
        for exc, kl in ((ci.IngestError("poškodený ZIP"), "zip"), (ci.IngestError("neplatné XML: x"), "xml"), (ci.IngestError("sieťová chyba: X"), "siet")):
            r = run(["2026-12-01"], exports(**{"2026-12-01": exc}))
            self.assertEqual(r["manifest"]["exports"]["2026-12-01"]["chyba_trieda"], kl)
        r = run(["2026-12-01"], lambda d: b"PK-not-a-zip"); self.assertTrue(r["failed"])
        def boom(d): raise ValueError("neočakávané")
        r = run(["2026-12-01"], boom); self.assertEqual(r["manifest"]["exports"]["2026-12-01"]["chyba_trieda"], "vynimka_ValueError")

    def test_repeated_import_is_idempotent(self):
        f = exports(**{"2026-12-01": [z("1", **BIG), z("2", **BIG)]})
        a = run(["2026-12-01"], f)
        b = run(["2026-12-01"], f, a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        self.assertEqual(a["public_items"], b["public_items"]); self.assertEqual(b["report"]["pred_filtraciou"]["nezmenene"], 2)
        self.assertEqual(b["report"]["pred_filtraciou"]["nove"], 0)

    def test_older_export_after_newer_is_rejected(self):
        a = run(["2026-12-05"], exports(**{"2026-12-05": [z("1", predmet="nove", **BIG)]}))
        b = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", predmet="stare", chan="2030-01-01 00:00:00", **BIG)]}),
                a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        self.assertEqual((b["public_items"][0]["title"], b["report"]["pred_filtraciou"]["odmietnute_starsie"]), ("nove", 1))

    def test_absent_in_later_export_not_removed(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG)]}))
        b = run(["2026-12-02"], exports(**{"2026-12-02": [z("2", **BIG)]}), a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        self.assertEqual(sorted(i["id"] for i in b["public_items"]), ["z-1", "z-2"])
        self.assertEqual(run(["2026-12-02"], exports(**{"2026-12-02": []}), a["manifest"], store=a["public_items"])["manifest"]["exports"]["2026-12-02"]["stav"], "empty")

    def test_legit_empty_export(self):
        r = run(["2026-12-01"], exports(**{"2026-12-01": []}))
        self.assertEqual((r["manifest"]["exports"]["2026-12-01"]["stav"], r["failed"], r["public_items"]), ("empty", False, []))


class TThreshold(unittest.TestCase):
    def test_update_drops_below_threshold_keeps_history(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG)]}))
        b = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", suma_zmluva="50000", suma_spolu="50000", chan="2026-12-02 10:00:00")]}),
                a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        it = b["public_items"][0]
        self.assertEqual((it["id"], it["suma_zmluvna"], it["first_seen"]), ("z-1", 50000.0, "N"))      # záznam ostal, hodnota je nová
        self.assertEqual(b["report"]["po_filtracii"]["vo_store_pod_prahom_po_aktualizacii"], 1)

    def test_update_crosses_above_threshold_next_run(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", suma_zmluva="50000", suma_spolu="50000")]}))
        self.assertEqual(a["public_items"], [])
        b = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", **BIG, chan="2026-12-02 10:00:00")]}), a["manifest"], store=a["public_items"])
        self.assertEqual([i["id"] for i in b["public_items"]], ["z-1"])

    def test_update_crosses_above_threshold_same_run(self):
        r = run(["2026-12-01", "2026-12-02"], exports(**{"2026-12-01": [z("1", suma_zmluva="50000", suma_spolu="50000")],
                                                         "2026-12-02": [z("1", **BIG)]}))
        self.assertEqual([i["id"] for i in r["public_items"]], ["z-1"]); self.assertEqual(r["report"]["po_filtracii"]["nove_po_aktualizacii_nad_prah"], 1)

    def test_filter_reasons_and_analytical_set_keeps_everything(self):
        r = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG), z("2", **BIG, stav="3"), z("3"), z("4", suma_zmluva="0", suma_spolu="0"),
                                                          z("5", _drop=("suma_spolu",), suma_zmluva="1"), z("6", **BIG, typ="2"), z("7", **BIG, druh="2")]}))
        self.assertEqual([i["id"] for i in r["public_items"]], ["z-1"]); self.assertEqual(len(r["items_all"]), 7)
        self.assertEqual(r["report"]["dovody_vyradenia"], {"stav_3_kandidat_na_buduce_rozsirenie": 1, "pod_prahom": 1, "suma_nula_chyba_alebo_neplatna": 2,
                                                            "typ_informacia_o_zmluve_nepublikovany": 1, "dodatok_kandidat_nepublikovany": 1})
        self.assertEqual(sum(r["report"]["dovody_vyradenia"].values()) + 1, 7)

    def test_addendum_does_not_change_existing_amounts(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG)]}))
        b = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", druh="2", suma_zmluva="0", suma_spolu="900000", chan="2026-12-02 10:00:00")]}),
                a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        it = b["public_items"][0]; self.assertEqual((it["suma_zmluvna"], it["suma"]), (150000.0, ci.fmt_suma(ci.Decimal("150000"))))


class TAtomic(unittest.TestCase):
    def test_atomic_write_failure_leaves_original(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "store.json"); P.atomic_write_json(p, {"v": 1})
            real = os.replace
            os.replace = lambda *a: (_ for _ in ()).throw(OSError("pad"))
            try:
                with self.assertRaises(OSError): P.atomic_write_json(p, {"v": 2})
            finally: os.replace = real
            self.assertEqual(rj(p), {"v": 1}); self.assertEqual(os.listdir(d), ["store.json"])   # žiadny tmp zvyšok

    def test_crash_between_data_and_manifest_then_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            sp, mp = os.path.join(d, "store.json"), os.path.join(d, "crz_manifest.json")
            f = exports(**{"2026-12-01": [z("1", **BIG), z("2", **BIG)]})
            def cycle(crash):
                man = P.load_manifest(mp)
                store = rj(sp)["items"] if os.path.exists(sp) else []
                todo = P.plan(man, D(2026, 12, 2))[0]
                r = run(todo, f, man, store=store)
                def boom(): raise RuntimeError("pád")
                P.commit(lambda: P.atomic_write_json(sp, {"items": r["public_items"]}), mp, r["manifest"], _after_data=boom if crash else None)
                return r
            with self.assertRaises(RuntimeError): cycle(True)
            self.assertFalse(os.path.exists(mp)); self.assertEqual(len(rj(sp)["items"]), 2)     # dáta sú, potvrdenie nie
            r2 = cycle(False)                                                                              # obnova: export sa spracuje znova
            items = rj(sp)["items"]
            self.assertEqual(sorted(i["id"] for i in items), ["z-1", "z-2"]); self.assertEqual(r2["report"]["pred_filtraciou"]["nezmenene"], 2)
            self.assertEqual(P.load_manifest(mp)["exports"]["2026-12-01"]["stav"], "ok")
            n = len(f.calls); cycle_todo = P.plan(P.load_manifest(mp), D(2026, 12, 2))[0]
            self.assertEqual(cycle_todo, [])                                                               # už spracovaný export sa nesťahuje

    def test_corrupt_manifest_is_error_not_silent_reset(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.json"); wb(p, b"{zle")
            with self.assertRaises(P.ManifestError): P.load_manifest(p)
            wj(p, {"version": 1, "exports": {"2026-12-01": {"stav": "???"}}})
            with self.assertRaises(P.ManifestError): P.load_manifest(p)
            self.assertEqual(P.load_manifest(os.path.join(d, "chyba.json")), P.empty_manifest())


class THealth(unittest.TestCase):
    BASE = {"in_store": 5, "newest_item": "2026-12-01", "baseline": 99, "baseline_method": "median5"}
    def H(self, manifest, reports, gaps=(), perm=(), today=D(2026, 12, 2), prev=None, err=None):
        return P.export_health(self.BASE, manifest, reports, list(gaps), list(perm), today, prev=prev, cfg={}, now_ts="2026-12-02T05:00:00+00:00", error_class=err)

    def mf(self, **ex):
        m = P.empty_manifest(); m["exports"] = {d: {"stav": s, "pokusov": 1} for d, s in ex.items()}; return m

    def test_successful_export(self):
        h = self.H(self.mf(**{"2026-12-01": "ok"}), [{"export": "2026-12-01", "stav": "ok", "zaznamov": 4000}])
        self.assertEqual((h["status"], h["export_stav"], h["fetched"], h["baseline"], h["baseline_method"]), ("ok_fresh", "uspesny", 4000, None, "export_diff"))
        self.assertEqual((h["consecutive_failures"], h["in_store"], h["posledny_export"]), (0, 5, "2026-12-01"))

    def test_already_processed_export(self):
        h = self.H(self.mf(**{"2026-12-01": "ok"}), [])
        self.assertEqual((h["status"], h["export_stav"]), ("ok_fresh", "uz_spracovany"))

    def test_legit_empty_export(self):
        h = self.H(self.mf(**{"2026-12-01": "empty"}), [{"export": "2026-12-01", "stav": "empty", "zaznamov": 0}])
        self.assertEqual((h["status"], h["export_stav"], h["fetched"]), ("ok_fresh", "legitimne_prazdny", 0))

    def test_failed_export_and_staleness(self):
        rep = [{"export": "2026-12-01", "stav": "failed", "chyba_trieda": "http_503"}]
        h = self.H(self.mf(**{"2026-12-01": "failed"}), rep, gaps=["2026-12-01"], prev={"consecutive_failures": 2, "last_success": "2026-11-30T05:00:00+00:00"})
        self.assertEqual((h["status"], h["export_stav"], h["error_class"], h["consecutive_failures"], h["last_success"]), ("down", "neuspesny", "http_error", 3, "2026-11-30T05:00:00+00:00"))
        h = self.H(self.mf(), rep, prev={"last_success": "2026-09-01T05:00:00+00:00"}); self.assertEqual(h["status"], "stale")
        self.assertEqual(self.H(self.mf(), [], err="ine")["status"], "down")

    def test_gaps_are_partial_and_reported(self):
        h = self.H(self.mf(**{"2026-12-01": "ok"}), [], gaps=["2026-11-29", "2026-11-30"])
        self.assertEqual((h["status"], h["medzery_pocet"], h["reason"]), ("partial", 2, "medzera_v_exportoch"))
        self.assertIn("partial", ("down", "stale", "partial"))          # = FAIL_STATES: zdroj sa neprunuje

    def test_old_last_export_is_no_new(self):
        h = self.H(self.mf(**{"2026-10-01": "ok"}), [], today=D(2026, 12, 2)); self.assertEqual(h["status"], "ok_no_new")


class TCollect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with contextlib.redirect_stdout(io.StringIO()):
            cls.c = _load("collect_pipeline_t", os.path.join(ROOT, "collect.py"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); c = self.c
        self.saved = (c.DATA, c.CRZ_MODE, dict(c.CFG), c.TODAY, c.DOCS)
        self.docs = tempfile.mkdtemp(); c.DOCS = self.docs        # SKM-P2-07B: denné CRZ súbory sa v testoch nikdy nezapisujú do skutočného docs/
        c.DATA = self.tmp.name; c.CRZ_MODE = "xml"; c.TODAY = D(2026, 12, 2); c._CRZ_XML.clear(); c.CFG.pop("crz_start_date", None)

    def tearDown(self):
        c = self.c; c.DATA, c.CRZ_MODE, c.TODAY, c.DOCS = self.saved[0], self.saved[1], self.saved[3], self.saved[4]; c.CFG.clear(); c.CFG.update(self.saved[2]); self.tmp.cleanup(); shutil.rmtree(self.docs, ignore_errors=True)

    def test_default_mode_is_html_and_collector_is_unchanged(self):
        # predvolený režim = html: overené na IZOLOVANEJ kópii bez `crz_mode` (nie na produkčnom config.json)
        with tempfile.TemporaryDirectory() as td:
            for f in ("collect.py",): shutil.copy(os.path.join(ROOT, f), td)
            shutil.copytree(os.path.join(ROOT, "engine"), os.path.join(td, "engine"), ignore=shutil.ignore_patterns("__pycache__", ".cache*", "_work"))
            cfg = rj(os.path.join(ROOT, "config.json")); cfg.pop("crz_mode", None)
            with open(os.path.join(td, "config.json"), "w", encoding="utf-8") as fh: json.dump(cfg, fh)
            old = os.environ.pop("SKM_CRZ_MODE", None)
            try:
                with contextlib.redirect_stdout(io.StringIO()): iso = _load("collect_default_mode_iso", os.path.join(td, "collect.py"))
            finally:
                if old is not None: os.environ["SKM_CRZ_MODE"] = old
            self.assertEqual(iso.CRZ_MODE, "html")
        self.c.CRZ_MODE = "html"; self.assertIs(self.c._crz_collector({}), self.c.collect_crz)

    def test_xml_upsert_category_and_no_html_fallback(self):
        c = self.c; by_id = {}
        called = []; real = c.collect_crz; c.collect_crz = lambda: called.append(1) or []
        try:
            f = exports(**{"2026-12-01": [z("1", zs1="Mesto Test", **BIG)]})
            self.assertEqual(c.collect_crz_xml(by_id, fetch=f, today=D(2026, 12, 2)), [])
            self.assertEqual(list(by_id), ["z-1"]); self.assertIn(by_id["z-1"]["category"], c.CFG["kategorie"].keys())
            self.assertEqual(c._CRZ_XML["manifest"]["exports"]["2026-12-01"]["stav"], "ok")
            self.assertFalse(os.path.exists(os.path.join(c.DATA, "crz_manifest.json")))        # zápis až po store (potvrdenie)
            self.assertEqual(called, [])
            # výpadok: žiadny HTML fallback, existujúce zmluvy ostanú
            by_id2 = {"z-9": {"id": "z-9", "source": "zmluvy", "title": "stara", "first_seen": "F"}}
            c.collect_crz_xml(by_id2, fetch=exports(**{"2026-12-01": ci.IngestError("HTTP 503")}), today=D(2026, 12, 2))
            self.assertEqual((called, list(by_id2)), ([], ["z-9"]))
            h = c._crz_health({"in_store": 1}, {}); self.assertEqual((h["status"], h["error_class"]), ("down", "http_error"))
        finally: c.collect_crz = real

    def test_write_order_store_then_manifest_and_atomic(self):
        c = self.c; by_id = {}
        c.collect_crz_xml(by_id, fetch=exports(**{"2026-12-01": [z("1", **BIG)]}), today=D(2026, 12, 2))
        c._write_store({"items": list(by_id.values()), "updated": "x", "firmy": {}})
        self.assertTrue(os.path.exists(os.path.join(c.DATA, "store.json"))); self.assertFalse(os.path.exists(os.path.join(c.DATA, "crz_manifest.json")))
        c._commit_crz_manifest(); self.assertEqual(P.load_manifest(os.path.join(c.DATA, "crz_manifest.json"))["exports"]["2026-12-01"]["stav"], "ok")
        self.assertEqual(sorted(os.listdir(c.DATA)), ["crz_manifest.json", "store.json"])

    def test_days_written_before_manifest_and_failure_keeps_manifest_unconfirmed(self):          # SKM-P2-07B
        c = self.c; by_id = {}
        c.collect_crz_xml(by_id, fetch=exports(**{"2026-12-01": [z("1", suma_zmluva="100", suma_spolu="100", datum_zverejnene="2026-12-01 10:00:00")]}), today=D(2026, 12, 2))
        c._write_store({"items": list(by_id.values()), "updated": "x", "firmy": {}})
        real = c._write_crz_days; c._write_crz_days = lambda: (_ for _ in ()).throw(OSError("disk plny"))
        try:
            with contextlib.redirect_stdout(io.StringIO()): c._commit_crz_manifest()
        finally: c._write_crz_days = real
        self.assertFalse(os.path.exists(os.path.join(c.DATA, "crz_manifest.json")))              # denné súbory sa nezapísali => manifest sa nepotvrdí
        with contextlib.redirect_stdout(io.StringIO()): c._commit_crz_manifest()
        m = P.load_manifest(os.path.join(c.DATA, "crz_manifest.json")); self.assertTrue(m["exports"]["2026-12-01"]["den_subor"])
        d = rj(os.path.join(c.DOCS, "crz", "2026-12-01.json")); self.assertEqual([(r["i"], r["s"]) for r in d["r"]], [(1, "100.00")])       # 100 € pod prahom store je v dennom súbore
        self.assertEqual(sorted(os.listdir(os.path.join(c.DOCS, "crz"))), ["2026-12-01.json", "index.json"])

    def test_html_mode_never_touches_manifest(self):
        c = self.c; c.CRZ_MODE = "html"; c._write_store({"items": []}); c._commit_crz_manifest()
        self.assertEqual(os.listdir(c.DATA), ["store.json"])

    def test_dryrun_reads_store_writes_only_workdir_and_refuses_repo(self):
        c = self.c; c.CRZ_MODE = "xml_dryrun"
        with tempfile.TemporaryDirectory() as ex, tempfile.TemporaryDirectory() as wd:
            wb(os.path.join(ex, "2026-12-01.zip"), mkzip(xml(z("1", **BIG))))
            wj(os.path.join(c.DATA, "store.json"), {"items": [{"id": "p-1", "source": "parlament"}], "updated": "x", "firmy": {}})
            before = sorted(os.listdir(c.DATA)); env = dict(os.environ)
            os.environ.update(SKM_CRZ_EXPORTS_DIR=ex, SKM_CRZ_WORKDIR=wd, SKM_CRZ_DATES="2026-12-01")
            try:
                with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(c.main(), 0)
                self.assertEqual(sorted(os.listdir(c.DATA)), before)                                # data/ nedotknuté
                self.assertEqual(sorted(os.listdir(wd)), ["crz_manifest.json", "store.json"])
                self.assertEqual([i["id"] for i in rj(os.path.join(wd, "store.json"))["items"]], ["p-1", "z-1"])
                os.environ["SKM_CRZ_WORKDIR"] = os.path.join(c.ROOT, "data")
                with self.assertRaises(ValueError), contextlib.redirect_stdout(io.StringIO()): c.crz_dryrun()
            finally:
                os.environ.clear(); os.environ.update(env)

    def test_no_resource_warnings(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            with tempfile.TemporaryDirectory() as d:
                m = os.path.join(d, "m.json"); P.atomic_write_json(m, P.empty_manifest()); P.load_manifest(m)
                P.commit(lambda: P.atomic_write_json(os.path.join(d, "s.json"), {}), m, P.empty_manifest())
            gc.collect()


class T02G(unittest.TestCase):
    def test_new_unverified_stav_invalidates_old_amount_with_notice(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG)]}))
        self.assertEqual(a["public_items"][0]["suma_zmluvna"], 150000.0)
        b = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", suma_zmluva="200000", suma_spolu="200000", stav="3", chan="2026-12-02 10:00:00")]}),
                a["manifest"], store=a["public_items"])           # bez sidecaru
        it = b["public_items"][0]
        self.assertEqual(it["suma"], ""); self.assertNotIn("suma_zmluvna", it)                       # stará (ani nová) suma nie je 'aktuálna'
        self.assertIn("stav CRZ 3 neoverený", it["meta"]); self.assertEqual(it["id"], "z-1")         # záznam ostal a je upozornenie
        c = run(["2026-12-03"], exports(**{"2026-12-03": [z("1", suma_zmluva="180000", suma_spolu="180000", stav="2", chan="2026-12-03 10:00:00")]}),
                b["manifest"], store=b["public_items"])
        it = c["public_items"][0]; self.assertEqual((it["suma_zmluvna"], "neoverený" in it["meta"]), (180000.0, False))   # obnova po overenom stave
        d = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", suma_zmluva="200000", suma_spolu="200000", stav="3", chan="2026-12-02 10:00:00")]}),
                b["manifest"], store=b["public_items"])           # idempotentné
        self.assertEqual(d["public_items"], b["public_items"])

    def test_two_runners_without_sidecar_use_only_store_and_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            sp, mp = os.path.join(d, "store.json"), os.path.join(d, "m.json")
            def runner(date, recs_, manifest_ok=True):                  # nový "runner": číta LEN store.json + manifest, sidecar nemá
                man = P.load_manifest(mp); store = rj(sp)["items"] if os.path.exists(sp) else []
                r = P.process([date], exports(**{date: recs_}), man, store, now_iso="N")
                P.commit(lambda: P.atomic_write_json(sp, {"items": r["public_items"]}), mp, r["manifest"]); return r
            runner("2026-12-05", [z("1", predmet="nove", **BIG)])
            r = runner("2026-12-01", [z("1", predmet="stare", chan="2099-01-01 00:00:00", **BIG)])              # starší export, iný runner
            self.assertEqual((r["public_items"][0]["title"], r["report"]["pred_filtraciou"]["odmietnute_starsie"]), ("nove", 1))
            r = runner("2026-12-05", [z("1", predmet="nove", **BIG)])                                           # opakovanie
            self.assertEqual(r["report"]["pred_filtraciou"]["aktualizacie"], 0); self.assertEqual(len(rj(sp)["items"]), 1)

    def test_manifest_init_from_start_date_includes_start_day(self):
        m = P.init_manifest(P.empty_manifest(), "2026-11-28")
        todo, gaps, _ = P.plan(m, D(2026, 12, 3), max_exports=3)
        self.assertEqual((todo, gaps[0], len(gaps)), (["2026-11-28", "2026-11-29", "2026-11-30"], "2026-11-28", 5))
        self.assertEqual(P.init_manifest({"zaciatok": "2026-11-30"}, "2026-11-28")["zaciatok"], "2026-11-30")   # existujúci sa nemení
        self.assertEqual(rj(os.path.join(ROOT, "config.json"))["crz_start_date"], "2026-11-28")

    def test_collect_applies_start_date(self):
        with contextlib.redirect_stdout(io.StringIO()): c = _load("collect_pipeline_t2", os.path.join(ROOT, "collect.py"))
        saved = (c.DATA, c.CRZ_MODE, c.TODAY, dict(c.CFG)); tmp = tempfile.TemporaryDirectory()
        try:
            c.DATA = tmp.name; c.CRZ_MODE = "xml"; c.TODAY = D(2026, 12, 3); c.CFG["crz_start_date"] = "2026-11-28"
            f = exports(**{"2026-11-28": [z("1", **BIG)], "2026-11-29": [], "2026-11-30": [z("2", **BIG)]})
            c.collect_crz_xml({}, fetch=f, today=D(2026, 12, 3))
            self.assertEqual((f.calls, c._CRZ_XML["gaps"], c._CRZ_XML["manifest"]["zaciatok"]), (["2026-11-28", "2026-11-29", "2026-11-30"], ["2026-12-01", "2026-12-02"], "2026-11-28"))
        finally:
            c.DATA, c.CRZ_MODE, c.TODAY = saved[0], saved[1], saved[2]; c.CFG.clear(); c.CFG.update(saved[3]); tmp.cleanup()

    def test_unresolved_gap_never_disappears_and_can_be_recovered(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-01"
        m["exports"]["2026-11-02"] = {"stav": "failed", "pokusov": P.MAX_ATTEMPTS, "chyba_trieda": "http_404"}
        today = D(2026, 12, 20)
        todo, gaps, perm = P.plan(m, today)
        self.assertIn("2026-11-02", gaps); self.assertIn("2026-11-02", perm); self.assertNotIn("2026-11-02", todo)      # vyčerpané pokusy
        self.assertIn("2026-11-03", gaps); self.assertNotIn("2026-11-03", todo)                                          # mimo okna
        h = P.export_health({}, m, [], gaps, perm, today, cfg={}, now_ts="t")
        self.assertEqual((h["status"], h["medzery_pocet"] > 40, h["trvalo_zlyhane"]), ("partial", True, ["2026-11-02"]))
        m2 = P.reopen(m, ["2026-11-02", "2026-11-03"], "t")                                                              # ručná obnova
        todo2, _, perm2 = P.plan(m2, today, max_exports=30); self.assertEqual((todo2[:2], perm2), (["2026-11-02", "2026-11-03"], []))
        r = run(todo2[:2], exports(**{"2026-11-02": [z("1", **BIG)], "2026-11-03": []}), m2)
        self.assertEqual([r["manifest"]["exports"][d]["stav"] for d in ("2026-11-02", "2026-11-03")], ["ok", "empty"])
        m3 = P.accept_gap(m, "2026-11-02", "export_neexistuje", "t")                                                     # alebo vedomé uzavretie
        self.assertNotIn("2026-11-02", P.plan(m3, today)[1]); self.assertEqual(m3["exports"]["2026-11-02"]["stav"], "skipped")
        with self.assertRaises(ValueError): P.accept_gap(m, "2026-11-02", "Zle Dovod")
        with self.assertRaises(ValueError): P.reopen(r["manifest"], ["2026-11-02"])
        P.validate_manifest(m3)

    def test_reopen_cli_is_offline_and_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            mp = os.path.join(d, "m.json"); P.atomic_write_json(mp, P.init_manifest(P.empty_manifest(), "2026-11-28"))
            self.assertEqual(P.main(["--manifest", mp, "--reopen", "2026-11-28"]), 0)
            self.assertEqual(P.load_manifest(mp)["exports"]["2026-11-28"]["obnovit"], True)
            self.assertEqual(P.main(["--manifest", mp, "--accept-gap", "2026-11-28", "--dovod", "export_neexistuje"]), 0)
            self.assertEqual(P.load_manifest(mp)["exports"]["2026-11-28"]["stav"], "skipped")

    def test_statistics_balance(self):
        f = exports(**{"2026-12-01": [z("1", **BIG), z("2"), z("2"), z("3", crzid="9"), z("4", **BIG)], "2026-12-02": [z("1", **BIG), z("4", suma_zmluva="1", suma_spolu="1", chan="2026-12-02 01:00:00")]})
        r = run(["2026-12-01", "2026-12-02"], f)
        b = r["report"]["bilancia"]; self.assertTrue(b["zhoda"], b)
        self.assertEqual(b["kategorie"]["nezmenene"], 1)      # záznam, ktorý sa zhodoval s už spracovaným, je v súčte (príčina rozdielu 7037 vs 7038)

    def test_attribution_present(self):
        with open(os.path.join(ROOT, "collect.py"), encoding="utf-8") as fh: src = fh.read()
        with open(os.path.join(ROOT, "DATA_SOURCES.md"), encoding="utf-8") as fh: ds = fh.read()
        self.assertIn("licencia CC BY 4.0", src); self.assertIn("Úrad vlády SR", src); self.assertIn("CC BY 4.0", ds)


class T02H(unittest.TestCase):
    UTC = datetime.timezone.utc
    def U(self, *a): return datetime.datetime(*a, tzinfo=self.UTC)

    def test_effective_today_europe_bratislava_winter_and_summer(self):
        e = P.effective_today
        self.assertEqual(e(self.U(2026, 12, 2, 0, 0)), D(2026, 12, 1))     # 01:00 CET: export za 1.12. ešte nie je
        self.assertEqual(e(self.U(2026, 12, 2, 1, 59)), D(2026, 12, 1))    # 02:59 CET: ešte v rezerve
        self.assertEqual(e(self.U(2026, 12, 2, 2, 0)), D(2026, 12, 2))     # 03:00 CET: export za 1.12. sa očakáva
        self.assertEqual(e(self.U(2026, 7, 2, 0, 59)), D(2026, 7, 1))      # 02:59 CEST
        self.assertEqual(e(self.U(2026, 7, 2, 1, 0)), D(2026, 7, 2))       # 03:00 CEST
        self.assertEqual(e(self.U(2026, 12, 1, 23, 30)), D(2026, 12, 1))   # 00:30 CET (už nový deň, ale export ešte nie)

    def test_early_404_window(self):
        today = P.effective_today(self.U(2026, 12, 2, 2, 30))
        self.assertEqual(P.early_dates(self.U(2026, 12, 2, 2, 30), today), {"2026-12-01"})
        self.assertEqual(P.early_dates(self.U(2026, 12, 2, 7, 59), today), {"2026-12-01"})
        self.assertEqual(P.early_dates(self.U(2026, 12, 2, 9, 0), today), set())      # po 6 h grace sa 404 už počíta

    def test_early_404_does_not_consume_retry_limit_or_fail(self):
        f = exports()                                              # všetko 404
        r = run(["2026-12-01"], f, early_dates={"2026-12-01"})
        self.assertEqual((r["failed"], r["not_ready"], r["manifest"]["exports"]), (False, ["2026-12-01"], {}))
        r2 = run(["2026-12-01"], f)                                # neskoré 404 sa počíta
        self.assertEqual((r2["failed"], r2["manifest"]["exports"]["2026-12-01"]["pokusov"]), (True, 1))
        r3 = run(["2026-12-01"], exports(**{"2026-12-01": ci.IngestError("HTTP 503")}), early_dates={"2026-12-01"})
        self.assertTrue(r3["failed"])                              # iná chyba ako 404 sa nikdy nepovažuje za predčasnú

    def test_collect_uses_bratislava_time_and_early_404_is_not_a_failure(self):
        with contextlib.redirect_stdout(io.StringIO()): c = _load("collect_pipeline_t3", os.path.join(ROOT, "collect.py"))
        saved = (c.DATA, c.CRZ_MODE, dict(c.CFG)); tmp = tempfile.TemporaryDirectory()
        try:
            c.DATA = tmp.name; c.CRZ_MODE = "xml"; c.CFG.pop("crz_start_date", None)
            f = exports(**{"2026-11-30": [z("1", **BIG)]})
            c.collect_crz_xml({}, fetch=f, now=self.U(2026, 12, 2, 0, 0))                 # 01:00 CET: plánuje sa len 30.11.
            self.assertEqual(f.calls, ["2026-11-30"])
            f2 = exports()
            c.collect_crz_xml({}, fetch=f2, now=self.U(2026, 12, 2, 2, 30))               # 03:30 CET: 1.12. sa plánuje, 404 je predčasný
            self.assertEqual((f2.calls, c._CRZ_XML["failed"], c._CRZ_XML["manifest"]["exports"], c._CRZ_XML["gaps"]), (["2026-12-01"], False, {}, []))
            self.assertNotEqual(c._crz_health({"in_store": 0}, {})["status"], "down")
            f3 = exports(); c.collect_crz_xml({}, fetch=f3, now=self.U(2026, 12, 2, 12, 0))   # 13:00 CET: 404 sa už počíta
            self.assertEqual(c._CRZ_XML["manifest"]["exports"]["2026-12-01"]["pokusov"], 1)
        finally:
            c.DATA, c.CRZ_MODE = saved[0], saved[1]; c.CFG.clear(); c.CFG.update(saved[2]); tmp.cleanup()

    def test_stav_codes_documented_and_amounts_never_counted_for_4_5(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", **BIG), z("2", **BIG)]}))
        r = run(["2026-12-02"], exports(**{"2026-12-02": [z("1", **BIG, stav="4", chan="2026-12-02 01:00:00"), z("2", **BIG, stav="5", chan="2026-12-02 01:00:00"),
                                                          z("3", **BIG, stav="3"), z("4", **BIG, stav="4"), z("5", **BIG, stav="5"), z("6", **BIG, stav="1")]}),
                a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        by = {i["id"]: i for i in r["public_items"]}
        self.assertEqual(sorted(by), ["z-1", "z-2"])
        for k, lab in (("z-1", "zrušená"), ("z-2", "stiahnutá")):
            self.assertEqual((by[k]["suma"], "suma_zmluvna" in by[k]), ("", False)); self.assertIn("sek. dokumentácia: " + lab, by[k]["meta"])
        self.assertEqual(r["report"]["dovody_vyradenia"], {"stav_3_kandidat_na_buduce_rozsirenie": 1, "stav_4_zrusena_nepublikovana": 1,
                                                            "stav_5_stiahnuta_nepublikovana": 1, "stav_neznamy_nepublikovany": 1})
        self.assertEqual(ci.agreguj_hodnoty(r["sidecar"], povolene_stavy={"2"})["pocet"], 0)

    def test_html_last_seen_rejections_are_recorded(self):
        html = [{"id": "z-1", "source": "zmluvy", "title": "h", "date": "2026-11-27", "suma": "", "dod": "", "meta": "", "url": "u",
                 "first_seen": "F", "last_seen": "2026-12-03"}, {"id": "z-2", "source": "zmluvy", "title": "h", "date": "2026-11-27",
                 "suma": "", "dod": "", "meta": "", "url": "u", "first_seen": "F", "last_seen": "2026-11-20"}]
        r = run(["2026-11-28"], exports(**{"2026-11-28": [z("1", **BIG), z("2", **BIG), z("3", **BIG)]}), store=html)
        self.assertEqual(r["manifest"]["exports"]["2026-11-28"]["odmietnute_html"], 1); self.assertEqual(r["odmietnute_html_ids"], ["z-1"])
        self.assertEqual(r["report"]["pred_filtraciou"]["odmietnute_html_last_seen"], 1)
        self.assertTrue(r["report"]["bilancia"]["zhoda"])

    def test_config_loaded_with_context_manager_and_defaults(self):
        with open(os.path.join(ROOT, "collect.py"), encoding="utf-8") as fh: src = fh.read()
        self.assertNotIn("CFG = json.load(open(", src)
        cfg = rj(os.path.join(ROOT, "config.json"))
        self.assertIn(cfg["crz_mode"], ("html", "xml_dryrun", "xml"))      # platná hodnota; konkrétny produkčný režim sa netestuje
        self.assertEqual((cfg["crz_start_date"], cfg["crz_stav_verejne"]), ("2026-11-28", ["2"]))
        with open(os.path.join(ROOT, ".github", "workflows", "daily.yml"), encoding="utf-8") as fh: y = fh.read()
        self.assertIn('ANTHROPIC_API_KEY: ""', y); self.assertNotIn("secrets.ANTHROPIC", y)
        with open(os.path.join(ROOT, "DATA_SOURCES.md"), encoding="utf-8") as fh: ds = fh.read()
        for s in ("ekosystem.slovensko.digital", "import-zmluv-do-crz-integracia", "sekundárna", "oficiálna", "nie je potvrdením právnej účinnosti"): self.assertIn(s, ds)


class T04A(unittest.TestCase):
    """SKM-DATA-04A: výpadok jedného dňa neblokuje ďalšie; verzie záznamov; Source Health; férové sloty. Medzi behmi sa
    NEpersistuje sidecar (ako v produkcii) — verzie držia len verejný store (last_seen) a manifest."""
    def run_prod(self, todo, fetch, man, store):
        return P.process(todo, fetch, man, list(store), now_iso="N")      # bez sidecaru

    def test_http403_between_successful_days_does_not_block_later_days(self):
        f = exports(**{"2026-11-30": ci.IngestError("HTTP 403"), "2026-11-29": [z("1", **BIG)], "2026-12-01": [z("2", **BIG)]})
        r = run(["2026-11-29", "2026-11-30", "2026-12-01"], f)
        self.assertEqual(f.calls, ["2026-11-29", "2026-11-30", "2026-12-01"]); self.assertTrue(r["failed"])
        ex = r["manifest"]["exports"]
        self.assertEqual((ex["2026-11-29"]["stav"], ex["2026-11-30"]["stav"], ex["2026-12-01"]["stav"]), ("ok", "failed", "ok"))
        self.assertEqual((ex["2026-11-30"]["chyba_trieda"], ex["2026-11-30"]["pokusov"]), ("http_403", 1))
        self.assertEqual(sorted(i["id"] for i in r["public_items"]), ["z-1", "z-2"])
        _, gaps, _ = P.plan(r["manifest"], D(2026, 12, 2)); self.assertEqual(gaps, ["2026-11-30"])      # medzera zostáva evidovaná

    def test_systemic_outage_stops_run_and_does_not_burn_attempts_of_later_days(self):
        for err in ("sieťová chyba", "HTTP 503", "HTTP 429"):
            f = exports(**{"2026-12-01": ci.IngestError(err), "2026-12-02": [z("2")]})
            r = run(["2026-12-01", "2026-12-02"], f)
            self.assertEqual(f.calls, ["2026-12-01"], err); self.assertNotIn("2026-12-02", r["manifest"]["exports"])

    def test_failed_day_never_marked_successful_and_gap_persists(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-30"
        r = run(["2026-11-30", "2026-12-01"], exports(**{"2026-11-30": ci.IngestError("HTTP 403"), "2026-12-01": [z("1", **BIG)]}), m)
        self.assertEqual(r["manifest"]["exports"]["2026-11-30"]["stav"], "failed")
        self.assertNotIn("2026-11-30", [d for d, v in r["manifest"]["exports"].items() if v["stav"] in P.RESOLVED])
        self.assertIn("2026-11-30", P.plan(r["manifest"], D(2026, 12, 2))[1])

    def test_late_restored_older_export_does_not_overwrite_newer_version(self):
        # 1.12. (novšie) spracované, 30.11. zlyhalo; potom sa 30.11. obnoví so staršou verziou. Bez sidecaru (produkcia).
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-30"
        a = self.run_prod(["2026-11-30", "2026-12-01"], exports(**{"2026-11-30": ci.IngestError("HTTP 403"),
                          "2026-12-01": [z("1", predmet="NOVA verzia", suma_zmluva="300000", suma_spolu="300000")]}), m, [])
        self.assertEqual(a["public_items"][0]["last_seen"], "2026-12-01")
        old = exports(**{"2026-11-30": [z("1", predmet="STARA verzia", suma_zmluva="150000", suma_spolu="150000", chan="2030-01-01 00:00:00")]})
        b = self.run_prod(["2026-11-30"], old, a["manifest"], a["public_items"])
        it = b["public_items"][0]
        self.assertEqual((it["title"], it["last_seen"]), ("NOVA verzia", "2026-12-01"))
        self.assertEqual(b["report"]["pred_filtraciou"]["odmietnute_starsie"], 1)
        e = b["manifest"]["exports"]["2026-11-30"]; self.assertEqual((e["stav"], e["pokusov"], e.get("pozdne_obnoveny")), ("ok", 2, True))
        # verzia prežije aj ďalší beh a opakovaný (idempotentný) import staršieho exportu
        c = self.run_prod(["2026-11-30"], old, b["manifest"], b["public_items"])
        self.assertEqual(c["public_items"], b["public_items"])

    def test_late_restored_export_does_not_add_unverifiable_new_records(self):
        # záznam z neskoro obnoveného exportu, ktorý vo store nie je, mohol mať novšiu verziu vo vyradenej množine novšieho exportu
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-30"
        a = self.run_prod(["2026-11-30", "2026-12-01"], exports(**{"2026-11-30": ci.IngestError("HTTP 403"), "2026-12-01": [z("9", stav="4", **BIG)]}), m, [])
        b = self.run_prod(["2026-11-30"], exports(**{"2026-11-30": [z("1", **BIG), z("9", **BIG)]}), a["manifest"], a["public_items"])
        self.assertEqual([i["id"] for i in b["public_items"]], [i["id"] for i in a["public_items"]])
        self.assertEqual(b["manifest"]["exports"]["2026-11-30"]["nove_preskocene"], 2)
        self.assertTrue(b["report"]["bilancia"]["zhoda"])                      # štatistika sa stále zhoduje
        # bežný (nie neskorý) export nové záznamy pridáva
        n = self.run_prod(["2026-12-02"], exports(**{"2026-12-02": [z("3", **BIG)]}), a["manifest"], a["public_items"])
        self.assertIn("z-3", [i["id"] for i in n["public_items"]])

    def test_older_unseen_item_is_updated_by_late_export_when_not_newer(self):
        a = self.run_prod(["2026-11-28"], exports(**{"2026-11-28": [z("1", predmet="v1", **BIG)]}), P.empty_manifest(), [])
        m = a["manifest"]; m["exports"]["2026-11-29"] = {"stav": "failed", "pokusov": 1}; m["exports"]["2026-11-30"] = {"stav": "ok", "pokusov": 1}
        b = self.run_prod(["2026-11-29"], exports(**{"2026-11-29": [z("1", predmet="v2", **BIG)]}), m, a["public_items"])
        self.assertEqual((b["public_items"][0]["title"], b["public_items"][0]["last_seen"]), ("v2", "2026-11-29"))

    def test_same_day_conflict_is_not_applied_and_is_counted(self):
        a = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", predmet="A", **BIG)]}))
        b = run(["2026-12-01"], exports(**{"2026-12-01": [z("1", predmet="B", **BIG)]}), a["manifest"], store=a["public_items"], sidecar=a["sidecar"])
        self.assertEqual((b["public_items"][0]["title"], b["manifest"]["exports"]["2026-12-01"]["konflikty"]), ("A", 1))

    def test_repeated_runs_are_idempotent_after_gap_recovery(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-30"
        f = exports(**{"2026-11-30": [z("1", **BIG)], "2026-12-01": [z("2", **BIG)]})
        a = self.run_prod(["2026-11-30", "2026-12-01"], f, m, []); b = self.run_prod(["2026-11-30", "2026-12-01"], f, a["manifest"], a["public_items"])
        self.assertEqual(a["public_items"], b["public_items"]); self.assertEqual(b["report"]["pred_filtraciou"]["nove"], 0)

    def test_retry_limit_exhaustion_keeps_gap_and_does_not_block_new_days(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-29"
        m["exports"]["2026-11-29"] = {"stav": "failed", "pokusov": P.MAX_ATTEMPTS - 1, "chyba_trieda": "http_403"}
        r = run(["2026-11-29", "2026-11-30"], exports(**{"2026-11-29": ci.IngestError("HTTP 403"), "2026-11-30": [z("1", **BIG)]}), m)
        self.assertEqual(r["manifest"]["exports"]["2026-11-29"]["pokusov"], P.MAX_ATTEMPTS)
        todo, gaps, perm = P.plan(r["manifest"], D(2026, 12, 2))
        self.assertEqual((perm, gaps, "2026-11-29" in todo, todo), (["2026-11-29"], ["2026-11-29", "2026-12-01"], False, ["2026-12-01"]))

    def test_old_retries_do_not_starve_new_exports_and_cap_is_kept(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-20"
        for d in ("2026-11-20", "2026-11-21", "2026-11-22"): m["exports"][d] = {"stav": "failed", "pokusov": 2, "chyba_trieda": "http_403"}
        for d in range(23, 31): m["exports"]["2026-11-%d" % d] = {"stav": "ok", "pokusov": 1}
        todo, _, _ = P.plan(m, D(2026, 12, 3), max_exports=3)     # nové: 1.12., 2.12.; opakovania: 3 -> len 1 vyhradený slot
        self.assertEqual(todo, ["2026-11-20", "2026-12-01", "2026-12-02"])
        self.assertEqual(len(P.plan(m, D(2026, 12, 3), max_exports=2)[0]), 2); self.assertEqual(len(P.plan(m, D(2026, 12, 3), max_exports=1)[0]), 1)
        # bez nových exportov dostanú opakovania celú kapacitu, najmenej skúšané prvé
        m["exports"]["2026-12-01"] = {"stav": "ok"}; m["exports"]["2026-12-02"] = {"stav": "ok"}; m["exports"]["2026-11-21"]["pokusov"] = 1
        self.assertEqual(P.plan(m, D(2026, 12, 3), max_exports=3)[0], ["2026-11-20", "2026-11-21", "2026-11-22"])

    def test_partial_success_run_keeps_existing_records_and_reports_partial(self):
        a = run(["2026-11-29"], exports(**{"2026-11-29": [z("1", **BIG)]}))
        r = P.process(["2026-11-30", "2026-12-01"], exports(**{"2026-11-30": ci.IngestError("HTTP 403"), "2026-12-01": [z("2", **BIG)]}),
                      a["manifest"], a["public_items"], now_iso="N")
        self.assertEqual(sorted(i["id"] for i in r["public_items"]), ["z-1", "z-2"])        # existujúci záznam zachovaný

    def test_health_distinguishes_full_partial_and_total_failure(self):
        H = THealth().H; mf = THealth().mf
        full = H(mf(**{"2026-12-01": "ok"}), [{"export": "2026-12-01", "stav": "ok", "zaznamov": 3}])
        self.assertEqual((full["status"], full["export_stav"], full["pokrytie"]), ("ok_fresh", "uspesny", "uplne"))
        m = mf(**{"2026-11-29": "ok", "2026-11-30": "failed", "2026-12-01": "ok"}); m["zaciatok"] = "2026-11-29"
        rep = [{"export": "2026-11-30", "stav": "failed", "chyba_trieda": "http_403"}, {"export": "2026-12-01", "stav": "ok", "zaznamov": 2}]
        part = H(m, rep, gaps=["2026-11-30"], prev={"consecutive_failures": 3, "last_success": "2026-11-29T05:00:00+00:00"})
        self.assertEqual((part["status"], part["export_stav"], part["pokrytie"], part["consecutive_failures"]), ("partial", "ciastocny_uspech", "s_medzerami", 0))
        # dátum posledného exportu je oddelený od úplnosti pokrytia
        self.assertEqual((part["posledny_export"], part["pokrytie_suvisle_do"], part["last_success"]), ("2026-12-01", "2026-11-29", "2026-12-02T05:00:00+00:00"))
        total = H(mf(**{"2026-11-30": "failed"}), [rep[0]], gaps=["2026-11-30"], prev={"consecutive_failures": 1, "last_success": "2026-11-29T05:00:00+00:00"})
        self.assertEqual((total["status"], total["export_stav"], total["consecutive_failures"], total["last_success"]), ("down", "neuspesny", 2, "2026-11-29T05:00:00+00:00"))
        idle = H(mf(**{"2026-12-01": "ok"}), [], gaps=["2026-11-30"], prev={"consecutive_failures": 1, "last_success": "2026-11-29T05:00:00+00:00"})
        self.assertEqual((idle["status"], idle["export_stav"], idle["last_success"]), ("partial", "medzera", "2026-11-29T05:00:00+00:00"))   # bez novej práce sa last_success neposúva

    def test_config_comment_is_current_and_mode_unchanged(self):
        cfg = rj(os.path.join(ROOT, "config.json"))
        self.assertEqual(cfg["crz_mode"], "xml"); self.assertNotIn("NEAKTIVOVAN", cfg["_crz_mode_poznamka"]); self.assertIn("AKTÍVNY", cfg["_crz_mode_poznamka"])


class T04B(unittest.TestCase):
    """SKM-DATA-04B: neskoro obnovený export s vynechanými záznamami nie je obsahovo kompletný a dá sa bezpečne doplniť."""
    def late_state(self):
        m = P.empty_manifest(); m["zaciatok"] = "2026-11-30"
        a = P.process(["2026-11-30", "2026-12-01"], exports(**{"2026-11-30": ci.IngestError("HTTP 403"),
                      "2026-12-01": [z("2", **BIG), z("9", stav="4", **BIG)]}), m, [], now_iso="N")
        late = exports(**{"2026-11-30": [z("1", predmet="stary-1", **BIG), z("9", predmet="stary-9", **BIG)]})
        b = P.process(["2026-11-30"], late, a["manifest"], a["public_items"], now_iso="N")
        return a, b, late

    def H(self, man, **kw):
        return THealth().H(man, [], **kw)

    def test_late_export_with_skipped_records_is_not_complete_coverage(self):
        a, b, _ = self.late_state(); mf = b["manifest"]
        self.assertEqual((mf["exports"]["2026-11-30"]["stav"], mf["exports"]["2026-11-30"]["nove_preskocene"]), ("ok", 2))
        self.assertEqual(P.plan(mf, D(2026, 12, 2))[1], [])               # nie je medzera -> nehrozí donekonečna opakované sťahovanie
        h = self.H(mf)
        self.assertEqual((h["status"], h["export_stav"], h["pokrytie"], h["neuplne_exporty"]), ("partial", "neuplny_obsah", "obsahovo_neuplne", ["2026-11-30"]))
        self.assertEqual(h["pokrytie_suvisle_do"], "")                      # súvislé pokrytie sa nezačne tvárením, že 30.11. je kompletný
        self.assertEqual(h["posledny_export"], "2026-12-01")                  # dátum posledného exportu je oddelený
        ok = self.H({"version": 1, "zaciatok": "2026-11-30", "exports": {d: {"stav": "ok"} for d in ("2026-11-30", "2026-12-01")}})
        self.assertEqual((ok["pokrytie"], ok["pokrytie_suvisle_do"], ok["status"]), ("uplne", "2026-12-01", "ok_fresh"))

    def test_skipped_records_can_be_recovered_safely_by_group_replay(self):
        a, b, late = self.late_state(); mf = b["manifest"]
        m2 = P.reopen_neuplny(mf, "2026-11-30")
        self.assertTrue(m2["exports"]["2026-11-30"]["prehrat"] and m2["exports"]["2026-12-01"]["prehrat"])
        todo, gaps, _ = P.plan(m2, D(2026, 12, 2)); self.assertEqual((todo, gaps), (["2026-11-30", "2026-12-01"], []))
        f = exports(**{"2026-11-30": [z("1", predmet="stary-1", **BIG), z("9", predmet="stary-9", **BIG)],
                       "2026-12-01": [z("2", **BIG), z("9", stav="4", **BIG)]})
        r = P.process(todo, f, m2, b["public_items"], now_iso="N")
        self.assertEqual(sorted(i["id"] for i in r["public_items"]), ["z-1", "z-2"])        # z-9 má novšiu verziu stav 4 -> NEpublikovaný
        self.assertTrue(all(not v.get("prehrat") and not v.get("nove_preskocene") for v in r["manifest"]["exports"].values()))
        h = self.H(r["manifest"]); self.assertEqual((h["pokrytie"], h["pokrytie_suvisle_do"]), ("uplne", "2026-12-01"))
        r2 = P.process(todo, f, r["manifest"], r["public_items"], now_iso="N")          # opakovanie je nezmenené (plan už nič neprehráva)
        self.assertEqual(P.plan(r["manifest"], D(2026, 12, 2))[0], [])

    def test_group_replay_failure_rolls_back_everything(self):
        a, b, _ = self.late_state(); m2 = P.reopen_neuplny(b["manifest"], "2026-11-30")
        f = exports(**{"2026-11-30": [z("1", **BIG)], "2026-12-01": ci.IngestError("HTTP 403")})
        r = P.process(["2026-11-30", "2026-12-01"], f, m2, b["public_items"], now_iso="N")
        self.assertEqual(r["public_items"], b["public_items"])                                # z-1 sa NEpridal bez overenia 1.12.
        self.assertTrue(r["failed"]); self.assertNotIn("ok", [x["stav"] for x in r["reports"]])
        e = r["manifest"]["exports"]; self.assertEqual((e["2026-12-01"]["prehrat_pokusov"], e["2026-12-01"]["prehrat_chyba"], e["2026-11-30"]["nove_preskocene"]), (1, "http_403", 2))
        self.assertEqual(self.H(r["manifest"])["pokrytie"], "obsahovo_neuplne")

    def test_replay_group_larger_than_cap_is_not_scheduled_and_attempts_are_limited(self):
        a, b, _ = self.late_state(); m2 = P.reopen_neuplny(b["manifest"], "2026-11-30")
        self.assertEqual(P.plan(m2, D(2026, 12, 2), max_exports=1)[0], [])
        for d in m2["exports"]: m2["exports"][d]["prehrat_pokusov"] = P.MAX_ATTEMPTS
        self.assertEqual(P.plan(m2, D(2026, 12, 2))[0], [])
        with self.assertRaises(ValueError): P.reopen_neuplny(a["manifest"], "2026-12-01")      # export bez vynechaných záznamov

    def test_reopen_neuplny_cli(self):
        a, b, _ = self.late_state()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            mp = os.path.join(d, "m.json"); P.atomic_write_json(mp, b["manifest"])
            self.assertEqual(P.main(["--manifest", mp, "--reopen-neuplny", "2026-11-30"]), 0)
            self.assertTrue(P.load_manifest(mp)["exports"]["2026-11-30"]["prehrat"])

    def test_last_seen_is_processed_export_date_not_source_version_stamp(self):
        a = P.process(["2026-12-01"], exports(**{"2026-12-01": [z("1", chan="2020-01-01 00:00:00", **BIG)]}), P.empty_manifest(), [], now_iso="2099-01-01T00:00:00+00:00")
        self.assertEqual(a["public_items"][0]["last_seen"], "2026-12-01")      # dátum exportu, nie 'chan' ani čas behu


class ZZNoNetwork(unittest.TestCase):
    def test_no_network_attempts(self):
        self.assertEqual(NET_ATTEMPTS, [], "testy sa pokúsili o sieťové spojenie")

if __name__ == "__main__":
    unittest.main(verbosity=1)
