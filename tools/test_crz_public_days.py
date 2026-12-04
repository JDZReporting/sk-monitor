#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/crz_public_days.py (denné verejné CRZ súbory + index pokrytia) a rozšírenia security_gate.py pre docs/crz/.
Bez siete, všetko v dočasných adresároch. Spustenie: python3 tools/test_crz_public_days.py"""
import os, sys, json, shutil, subprocess, tempfile, unittest, datetime, importlib.util
import socket as _socket
def _blocked(*a, **k): raise OSError("SIEŤ ZABLOKOVANÁ testom")
for _n in ("connect", "connect_ex"): setattr(_socket.socket, _n, _blocked)
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
def _load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
T = _load("test_crz_ingest_h2", os.path.join(HERE, "test_crz_ingest.py")); P = _load("crz_pipeline_d", os.path.join(ROOT, "engine", "crz_pipeline.py"))
D = _load("crz_public_days_t", os.path.join(ROOT, "engine", "crz_public_days.py"))
z, xml, mkzip = T.z, T.xml, T.mkzip; ci = P.ci
TODAY = datetime.date(2026, 12, 4)


def fetcher(**by_date):
    def f(d):
        if d not in by_date: raise ci.IngestError("HTTP 404")
        v = by_date[d]
        if isinstance(v, Exception): raise v
        return mkzip(xml(*v))
    return f


class Env:
    """Jeden 'repozitár': docs/crz + manifest + store (items_all sa prenáša medzi behmi tak ako data/store.json)."""
    def __init__(self):
        self.tmp = tempfile.mkdtemp(); self.crz = os.path.join(self.tmp, "docs", "crz"); self.man = P.init_manifest(P.empty_manifest(), "2026-11-28"); self.store = []
    def run(self, fetch, today=TODAY, mark=True):
        todo, gaps, perm = P.plan(self.man, today, max_exports=5)
        res = P.process(todo, fetch, self.man, self.store, thr=100000, public_stavy=("2",), now_iso="2026-12-04T05:00:00+00:00")
        self.store = res["public_items"]                      # ako data/store.json (len nad prah)
        man, st = D.update(self.crz, res["manifest"], res["items_all"], res["sidecar"], res["reports"], today) if mark else (res["manifest"], None)
        self.man = man; return res, st
    def day(self, d):
        p = os.path.join(self.crz, d + ".json"); return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None
    def ids(self, d): return sorted(r["i"] for r in (self.day(d) or {"r": []})["r"])
    def index(self): return json.load(open(os.path.join(self.crz, "index.json"), encoding="utf-8"))
    def snapshot(self): return {f: open(os.path.join(self.crz, f), "rb").read() for f in sorted(os.listdir(self.crz))}
    def cleanup(self): shutil.rmtree(self.tmp, ignore_errors=True)


def rec(i, d="2026-12-01", **kw):
    f = dict(datum_zverejnene=d + " 10:00:00", chan=d + " 10:00:00"); f.update(kw); return z(str(i), **f)


class TDays(unittest.TestCase):
    def setUp(self): self.e = Env()
    def tearDown(self): self.e.cleanup()

    def test_no_financial_threshold_and_whitelist(self):
        self.e.run(fetcher(**{"2026-12-01": [rec(1, suma_zmluva="100", suma_spolu="100"), rec(2, suma_zmluva="5000000", suma_spolu="5000000"), rec(3, suma_zmluva="0", suma_spolu="0")]}))
        d = self.e.day("2026-12-01"); self.assertEqual(self.e.ids("2026-12-01"), [1, 2, 3])                      # aj 100 € aj nula v exporte
        self.assertEqual(self.e.store and sorted(x["id"] for x in self.e.store), ["z-2"])                          # store si ponecháva svoj prah 100 000
        self.assertEqual(D.validate_day(d, "2026-12-01"), [])
        for r in d["r"]: self.assertEqual(set(r), set(D.RECORD_FIELDS)); self.assertNotIn("TAJNE", json.dumps(r))   # interné pole z XML nikdy nepreteká
        k = {r["i"]: (r["k"], r["s"]) for r in d["r"]}; self.assertEqual(k, {1: ("z", "100.00"), 2: ("z", "5000000.00"), 3: ("0", None)})                 # nula nikdy ako 0 €

    def test_excluded_record_types(self):
        self.e.run(fetcher(**{"2026-12-01": [rec(1), rec(2, druh="2"), rec(3, typ="2"), rec(4, stav="4"), rec(5, stav="3"), rec(6, stav="5")]}))
        self.assertEqual(self.e.ids("2026-12-01"), [1])                                                              # dodatok, informácia o zmluve, stavy 3/4/5 nie

    def test_ambiguous_total_smaller_than_original(self):
        self.e.run(fetcher(**{"2026-12-01": [rec(1, suma_zmluva="1000", suma_spolu="400")]}))
        self.assertEqual([(r["k"], r["s"]) for r in self.e.day("2026-12-01")["r"]], [("n", "400.00")])

    def test_publication_date_not_export_date(self):
        self.e.run(fetcher(**{"2026-12-02": [rec(1, d="2026-12-01"), rec(2, d="2026-12-02")]}))
        self.assertEqual(self.e.ids("2026-12-01"), [1]); self.assertEqual(self.e.ids("2026-12-02"), [2])

    def test_update_cancel_reinstate_without_duplicates(self):
        self.e.run(fetcher(**{"2026-12-01": [rec(1, suma_zmluva="100", suma_spolu="100")]}))
        self.e.run(fetcher(**{"2026-12-02": [rec(1, suma_zmluva="250", suma_spolu="250")]}))                       # aktualizácia sumy
        r = self.e.day("2026-12-01")["r"]; self.assertEqual([(x["i"], x["s"], x["e"]) for x in r], [(1, "250.00", "2026-12-02")])
        self.e.run(fetcher(**{"2026-12-03": [rec(1, stav="4")]}))                                                   # zrušená -> zmizne zo zoznamu
        self.assertEqual(self.e.ids("2026-12-01"), [])
        self.e.run(fetcher(**{"2026-12-04": [rec(1, stav="2", suma_zmluva="300", suma_spolu="300")]}), today=datetime.date(2026, 12, 5))   # opäť zverejnená
        self.assertEqual([(x["i"], x["s"]) for x in self.e.day("2026-12-01")["r"]], [(1, "300.00")])

    def test_date_change_moves_record_between_files(self):
        self.e.run(fetcher(**{"2026-12-01": [rec(1, d="2026-12-01")]}))
        self.e.run(fetcher(**{"2026-12-02": [rec(1, d="2026-11-30")]}))
        self.assertEqual(self.e.ids("2026-12-01"), []); self.assertEqual(self.e.ids("2026-11-30"), [1])

    def test_apply_older_export_never_overrides_newer(self):
        r = lambda s, e: {"i": 7, "d": "2026-12-01", "t": "t", "p": "p", "o": "o", "pi": "", "oi": "", "s": s, "k": "z", "c": "", "e": e}
        days, st = D.apply({}, [(7, r("200.00", "2026-12-03"), "2026-12-03"), (7, r("100.00", "2026-12-02"), "2026-12-02")])           # vstup v opačnom poradí
        self.assertEqual(days["2026-12-01"][7]["s"], "200.00")
        days2, st2 = D.apply(days, [(7, r("100.00", "2026-12-02"), "2026-12-02")])                                                         # neskoro doručený starší export
        self.assertEqual((days2["2026-12-01"][7]["s"], st2["odmietnute_starsie"]), ("200.00", 1))
        days3, st3 = D.apply(days, [(7, None, "2026-12-02")]); self.assertIn(7, days3["2026-12-01"])                                        # ani zrušenie zo staršieho exportu
        days4, st4 = D.apply(days, [(7, None, "2026-12-04")]); self.assertNotIn(7, days4["2026-12-01"])

    def test_late_delivered_export_marked_incomplete_not_silently_added(self):
        self.e.run(fetcher(**{"2026-12-02": [rec(1, d="2026-12-02")]}))
        # deň 12-01 doručený neskoro: nové záznamy sa nemôžu bezpečne pridať (novší export už existuje)
        self.e.run(fetcher(**{"2026-12-01": [rec(2, d="2026-12-01")]}), mark=True)
        idx = {x["d"]: x for x in self.e.index()["dni"]}
        self.assertEqual(self.e.ids("2026-12-01"), []); self.assertEqual(idx["2026-12-01"]["stav"], "neuplny")                       # čestne neúplné, nie 'ok'

    def test_idempotent_and_deterministic(self):
        f = fetcher(**{"2026-12-01": [rec(i) for i in (5, 3, 9)], "2026-12-02": [rec(4, d="2026-12-02")]}); todo = ["2026-12-01", "2026-12-02"]
        def once():
            res = P.process(todo, f, P.init_manifest(P.empty_manifest(), "2026-11-28"), [], thr=100000)
            return D.update(self.e.crz, res["manifest"], res["items_all"], res["sidecar"], res["reports"], TODAY)
        once(); a = self.e.snapshot(); m1 = {k: os.stat(os.path.join(self.e.crz, k)).st_mtime_ns for k in a}
        man, st = once()                                                                                          # rovnaký vstup znova
        self.assertEqual(self.e.snapshot(), a); self.assertEqual({k: os.stat(os.path.join(self.e.crz, k)).st_mtime_ns for k in a}, m1)     # nič sa neprepísalo
        self.assertEqual((st["zapisane"], st["nezmenene"]), (0, 2)); self.assertEqual(self.e.ids("2026-12-01"), [3, 5, 9])                  # zoradené podľa ID

    def test_write_failure_is_atomic_and_rerun_has_no_duplicates(self):
        f = fetcher(**{"2026-12-01": [rec(1), rec(2)]}); todo = ["2026-12-01"]
        res = P.process(todo, f, self.e.man, [], thr=100000)
        orig = D._atomic_write; calls = []
        def boom(p, d):
            calls.append(p)
            if len(calls) == 2: raise OSError("disk plny")
            return orig(p, d)
        D._atomic_write = boom
        try:
            with self.assertRaises(OSError): D.update(self.e.crz, res["manifest"], res["items_all"], res["sidecar"], res["reports"], TODAY)
        finally: D._atomic_write = orig
        self.assertFalse([x for x in os.listdir(self.e.crz) if x.startswith(".")])                              # žiadny polovičný dočasný súbor
        D.update(self.e.crz, res["manifest"], res["items_all"], res["sidecar"], res["reports"], TODAY)          # opakovanie po páde
        self.assertEqual(self.e.ids("2026-12-01"), [1, 2])

    def test_index_reflects_real_coverage(self):
        man = {"version": 1, "zaciatok": "2026-11-28", "exports": {
            "2026-11-28": {"stav": "ok", "den_subor": True}, "2026-11-29": {"stav": "ok"}, "2026-11-30": {"stav": "failed", "pokusov": 5, "chyba_trieda": "http_403"},
            "2026-12-01": {"stav": "empty", "den_subor": True}, "2026-12-02": {"stav": "ok", "den_subor": True, "nove_preskocene": 3}, "2026-12-03": {"stav": "skipped", "dovod": "x"}}}
        i = D.build_index(man, {"2026-11-28": {1: 1}}, TODAY); s = {x["d"]: x for x in i["dni"]}
        self.assertEqual(len(i["dni"]), 30); self.assertEqual(i["do"], "2026-12-03")
        self.assertEqual([s[d]["stav"] for d in ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-11-20")],
                         ["ok", "len_store", "chyba", "prazdny", "neuplny", "preskoceny", "nespracovany"])
        self.assertEqual(s["2026-11-30"]["chyba"], "http_403"); self.assertEqual(s["2026-11-28"]["n"], 1); self.assertEqual(D.validate_index(i), [])

    def test_window_prune_and_future_dates(self):
        old = os.path.join(self.e.crz, "2026-10-01.json"); os.makedirs(self.e.crz)
        open(old, "w").write(json.dumps({"v": 1, "d": "2026-10-01", "r": []}))
        self.e.run(fetcher(**{"2026-12-01": [rec(1), rec(2, d="2027-01-05")]}))
        self.assertFalse(os.path.exists(old)); self.assertEqual(self.e.ids("2026-12-01"), [1]); self.assertFalse(os.path.exists(os.path.join(self.e.crz, "2027-01-05.json")))

    def test_corrupt_existing_file_is_never_overwritten_silently(self):
        os.makedirs(self.e.crz); open(os.path.join(self.e.crz, "2026-12-01.json"), "w").write("{nie json")
        with self.assertRaises(D.DaysError): self.e.run(fetcher(**{"2026-12-01": [rec(1)]}))
        self.assertEqual(open(os.path.join(self.e.crz, "2026-12-01.json")).read(), "{nie json")

    def test_validators_reject_unexpected(self):
        ok = {"i": 1, "d": "2026-12-01", "t": "t", "p": "", "o": "", "pi": "", "oi": "", "s": "1.00", "k": "z", "c": "", "e": "2026-12-01"}
        self.assertEqual(D.validate_record(ok), [])
        for bad in ({**ok, "skore": 9}, {**ok, "s": "1,0"}, {**ok, "k": "q"}, {**ok, "k": "0", "s": "1.00"}, {**ok, "pi": "123"}, {**ok, "t": "x" * 301}, {**ok, "i": True}):
            self.assertTrue(D.validate_record(bad), bad)
        self.assertTrue(D.validate_day({"v": 1, "d": "2026-12-01", "r": [ok, ok]}, "2026-12-01"))                   # duplicitné ID
        self.assertTrue(D.validate_day({"v": 1, "d": "2026-12-02", "r": [ok]}, "2026-12-02"))                       # záznam v súbore nesprávneho dňa


class TGate(unittest.TestCase):
    """security_gate.py v dočasnom strome (gate si berie ROOT z umiestnenia skriptu)."""
    def setUp(self):
        self.t = tempfile.mkdtemp(); os.makedirs(os.path.join(self.t, "tools")); os.makedirs(os.path.join(self.t, "docs", "crz"))
        shutil.copy(os.path.join(HERE, "security_gate.py"), os.path.join(self.t, "tools", "security_gate.py"))
        self.ok = {"i": 1, "d": "2026-12-01", "t": "t", "p": "p", "o": "o", "pi": "", "oi": "", "s": "1.00", "k": "z", "c": "", "e": "2026-12-01"}
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [self.ok]}); self.w("index.json", {"v": 1, "okno_dni": 30, "do": "2026-12-03", "dni": [{"d": "2026-12-01", "stav": "ok", "n": 1}]})
    def tearDown(self): shutil.rmtree(self.t, ignore_errors=True)
    def w(self, name, obj, raw=None):
        with open(os.path.join(self.t, "docs", "crz", name), "w", encoding="utf-8") as fh: fh.write(raw if raw is not None else json.dumps(obj))
    def gate(self):
        p = subprocess.run([sys.executable, os.path.join(self.t, "tools", "security_gate.py")], capture_output=True, text=True); return p.returncode, p.stdout
    def test_clean_passes(self): self.assertEqual(self.gate()[0], 0, self.gate()[1])
    def test_unexpected_record_field_rejected(self):
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [{**self.ok, "riziko_skore": 0.9}]}); rc, out = self.gate(); self.assertEqual(rc, 1); self.assertIn("riziko_skore", out)
    def test_unexpected_toplevel_and_index_keys_rejected(self):
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [], "poznamka": "x"}); self.assertEqual(self.gate()[0], 1)
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": []}); self.w("index.json", {"v": 1, "okno_dni": 30, "do": "2026-12-03", "dni": [], "hypoteza": 1}); self.assertEqual(self.gate()[0], 1)
        self.w("index.json", {"v": 1, "okno_dni": 30, "do": "2026-12-03", "dni": [{"d": "2026-12-01", "stav": "ok", "n": 1, "skore": 3}]}); self.assertEqual(self.gate()[0], 1)
    def test_unexpected_files_rejected(self):
        for name in ("extra.json", "2026-12-01.json.bak", "novy.html", "2026-12-01b.json"):
            self.w(name, {}, raw="{}"); rc, out = self.gate(); self.assertEqual(rc, 1, name); os.remove(os.path.join(self.t, "docs", "crz", name))
        self.w("novy.json", {}, raw="{}"); self.assertIn("MIMO POVOLENÝCH NÁZVOV", self.gate()[1])                         # .json pod docs/crz/ s iným názvom
        os.remove(os.path.join(self.t, "docs", "crz", "novy.json")); self.assertEqual(self.gate()[0], 0)
    def test_oversize_file_fails_not_skipped(self):
        big = {"v": 1, "d": "2026-12-01", "r": [{**self.ok, "i": n, "t": "x" * 300} for n in range(1, 10500)]}; self.w("2026-12-01.json", big)
        self.assertGreater(os.path.getsize(os.path.join(self.t, "docs", "crz", "2026-12-01.json")), 3_000_000); rc, out = self.gate(); self.assertEqual(rc, 1); self.assertIn("NAD LIMITOM", out)
        self.w("2026-12-01.json", None, raw=" " * 21_000_000 + json.dumps({"v": 1, "d": "2026-12-01", "r": []})); rc, out = self.gate(); self.assertEqual(rc, 1); self.assertIn("NAD LIMITOM", out)   # ani > 20 MB sa nepreskočí
    def test_invalid_json_types_and_duplicates_rejected(self):
        self.w("2026-12-01.json", None, raw="{nie json"); self.assertEqual(self.gate()[0], 1)
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [self.ok, self.ok]}); self.assertEqual(self.gate()[0], 1)
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [{**self.ok, "s": 1.0}]}); self.assertEqual(self.gate()[0], 1)
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-02", "r": []}); self.assertEqual(self.gate()[0], 1)
    def test_secret_and_sentinel_still_scanned_in_crz_files(self):
        self.w("2026-12-01.json", {"v": 1, "d": "2026-12-01", "r": [{**self.ok, "t": "ghp_" + "a" * 36}]}); rc, out = self.gate(); self.assertEqual(rc, 1); self.assertIn("TAJOMSTVO", out)
    def test_gate_whitelist_matches_engine(self):
        sp = importlib.util.spec_from_file_location("gate_consts", os.path.join(HERE, "security_gate.py")); src = open(os.path.join(HERE, "security_gate.py"), encoding="utf-8").read()
        ns = {}; exec(src.split("# ---- 3) Blocklist")[0].split("# ---- 2b)")[1].join(["import re, os, json\n#", ""]), ns)
        self.assertEqual(ns["CRZ_RECORD_FIELDS"], set(D.RECORD_FIELDS)); self.assertEqual(ns["CRZ_DAY_KEYS"], set(D.DAY_KEYS)); self.assertEqual(ns["CRZ_INDEX_KEYS"], set(D.INDEX_KEYS))
        self.assertEqual(ns["CRZ_INDEX_DAY_KEYS"], set(D.INDEX_DAY_KEYS)); self.assertEqual(ns["CRZ_STAVY_DNA"], set(D.STAVY_DNA)); self.assertEqual(ns["CRZ_MAX_LEN"], D.MAX_LEN)
        self.assertEqual((ns["CRZ_MAX_DAY_BYTES"], ns["CRZ_MAX_INDEX_BYTES"]), (D.MAX_DAY_BYTES, D.MAX_INDEX_BYTES))


class TJs(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node nie je dostupný")
    def test_filter_logic_in_node(self):
        p = subprocess.run(["node", os.path.join(HERE, "test_crz_filter.js")], capture_output=True, text=True); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
