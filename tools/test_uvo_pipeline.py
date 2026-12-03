#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/uvo_pipeline.py. Vstrekované fetchery (bez siete), dočasné adresáre mimo repozitára, syntetické vestníky.
Voliteľný test nad reálnymi vestníkmi: SKM_UVO_SAMPLE_DIR (predvolene /tmp/skm-uvo) — ak neexistuje, preskočí sa.
Spustenie: python3 tools/test_uvo_pipeline.py"""
import os, sys, io, json, copy, datetime, tempfile, unittest, importlib.util, contextlib, urllib.parse, re, glob
import socket as _socket
NET = []
def _blocked(*a, **k): NET.append(1); raise OSError("SIEŤ ZABLOKOVANÁ testom")
for _n in ("connect", "connect_ex"): setattr(_socket.socket, _n, _blocked)
_socket.create_connection = _blocked; _socket.getaddrinfo = _blocked
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
def _load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
_load("uvo_ingest", os.path.join(ROOT, "engine", "uvo_ingest.py"))
P = _load("uvo_pipeline_t", os.path.join(ROOT, "engine", "uvo_pipeline.py")); U = P.U
T = _load("test_uvo_ingest_h", os.path.join(HERE, "test_uvo_ingest.py"))
D = datetime.date
TODAY = D(2026, 12, 3)
FE = P.FetchError


def entry(n, iss="2026-12-01", rok=2026, mod=None, uuid=None):
    uid = uuid or "%08x-0000-4000-8000-%012x" % (n, rok)
    return {"d": "https://data.gov.sk/set/%08x" % n, "t": "Vestník %d/%d" % (n, rok), "iss": iss + "T08:00:00Z", "mod": (mod or iss + "T08:30:00Z"), "dl": "https://data.slovensko.sk/download?id=" + uid}


def dl_of(e): return e["dl"]


def catalog(rows, fail_page=None, same_page=False):
    """fetch(url, hdr) -> SPARQL JSON; respektuje LIMIT/OFFSET a ORDER BY DESC(?iss) ?d."""
    calls = []
    def fetch(url, hdr):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["query"][0]
        lim, off = int(re.search(r"LIMIT (\d+)", q).group(1)), int(re.search(r"OFFSET (\d+)", q).group(1)); calls.append((lim, off, hdr))
        if fail_page is not None and len(calls) - 1 == fail_page: raise FE("http_503")
        srt = sorted(rows, key=lambda r: (r.get("iss", ""), r["d"]))[::-1]
        page = srt[:lim] if same_page else srt[off:off + lim]
        return json.dumps({"results": {"bindings": [{k: {"type": "uri" if k in ("d", "dl") else "literal", "value": v} for k, v in r.items()} for r in page]}}).encode()
    fetch.calls = calls; return fetch


def nt(nid, ver="01", est="1 000", sub=None, **kw):
    t = T.notice(est=est, **kw)
    for c in t["components"][0]["components"]:
        if c["key"] == "BT-701-notice": c["value"] = nid
        if c["key"] == "BT-757-notice": c["value"] = ver
    return t, sub or ("s-%s-%s" % (nid, ver))


def bull(notices, date="2026-12-01", number=1, extra=()):
    items = [T.item(t, sub) for t, sub in notices] + list(extra)
    return json.dumps({"bulletinPublishDate": date + "T00:00:00", "year": 2026, "number": number, "bulletinItemList": items}, ensure_ascii=False).encode()


def bfetch(files):
    calls = []
    def f(url):
        calls.append(url); v = files[url]
        if isinstance(v, Exception): raise v
        return v
    f.calls = calls; return f


def rj(p):
    with open(p, encoding="utf-8") as fh: return json.load(fh)


class Base(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.TemporaryDirectory(); self.sd = os.path.join(self.tmp.name, "state")
    def tearDown(self): self.tmp.cleanup()
    def run_(self, rows, files, cfg=None, today=TODAY, now="2026-12-03T05:00:00+00:00", **ck):
        return P.run_once(self.sd, catalog(rows, **ck), bfetch(files), today, {"window_days": 14, **(cfg or {})}, now)
    def man(self): return rj(os.path.join(self.sd, "manifest.json"))
    def idx(self): return rj(os.path.join(self.sd, "index.json"))


class TCatalogPaging(unittest.TestCase):
    def rows(self, n): return [entry(i, iss="2026-12-%02d" % (1 + i % 3)) for i in range(1, n + 1)]

    def test_complete_when_end_of_catalog_reached(self):
        f = catalog(self.rows(450)); out, info = P.enumerate_catalog(f, "2026-01-01", page_size=200, max_pages=5)
        self.assertEqual((len(out), info["uplny"], info["dovod"], info["stranok"]), (450, True, "koniec_katalogu", 3))
        self.assertEqual([c[:2] for c in f.calls], [(200, 0), (200, 200), (200, 400)]); self.assertEqual(f.calls[0][2], {"Accept": "application/sparql-results+json"})

    def test_page_limit_is_incomplete_not_complete(self):
        out, info = P.enumerate_catalog(catalog(self.rows(450)), "2026-01-01", page_size=200, max_pages=2)
        self.assertEqual((len(out), info["uplny"], info["dovod"]), (400, False, "limit_stranok"))        # presne 400 záznamov NIE je úplný katalóg
        out, info = P.enumerate_catalog(catalog(self.rows(400)), "2026-01-01", page_size=400, max_pages=1); self.assertEqual((len(out), info["uplny"]), (400, False))
        out, info = P.enumerate_catalog(catalog(self.rows(400)), "2026-01-01", page_size=200, max_pages=5); self.assertEqual((len(out), info["uplny"]), (400, True))   # prázdna 3. stránka potvrdí koniec

    def test_unstable_paging_page_error_and_old_window(self):
        out, info = P.enumerate_catalog(catalog(self.rows(450), same_page=True), "2026-01-01", 200, 5)
        self.assertEqual((info["uplny"], info["dovod"], len(out)), (False, "nestabilne_strankovanie", 200))
        out, info = P.enumerate_catalog(catalog(self.rows(450), fail_page=1), "2026-01-01", 200, 5)
        self.assertEqual((len(out), info["uplny"], info["dovod"], info["chyba"]), (200, False, "chyba_stranky", "http_503"))
        rows = [entry(i, iss="2026-12-01") for i in range(1, 150)] + [entry(1000 + i, iss="2026-01-05") for i in range(1, 100)]
        out, info = P.enumerate_catalog(catalog(rows), "2026-06-01", 100, 5); self.assertEqual((info["uplny"], info["dovod"]), (True, "starsie_ako_zaciatok"))
        self.assertEqual(P.enumerate_catalog(lambda u, h: b"<html>SPA</html>", "2026-01-01")[1]["chyba"], "format_katalogu")

    def test_rows_with_same_issued_are_stably_ordered_by_dataset(self):
        rows = [entry(i, iss="2026-12-01") for i in range(1, 7)]; seen = [r["download_id"] for r in P.enumerate_catalog(catalog(rows), "2026-01-01", 4, 5)[0]]
        self.assertEqual(len(seen), len(set(seen)), "žiadne duplicity pri rovnakom issued"); self.assertEqual(len(seen), 6)
        self.assertIn("ORDER BY DESC(?iss) ?d", U.catalog_query(5))


class TPlan(unittest.TestCase):
    def ents(self, k=6): return P.U.parse_catalog({"results": {"bindings": [{kk: {"value": v} for kk, v in entry(i, iss="2026-12-%02d" % i).items()} for i in range(1, k + 1)]}})[0]

    def test_newest_first_cap_and_start_persisted(self):
        m = P.empty_manifest(); todo, gaps, perm, start = P.plan(self.ents(), m, TODAY, {"max_downloads": 3})
        self.assertEqual([e["cislo"] for e in todo], [6, 5, 4]); self.assertEqual((len(gaps), start), (6, "2026-11-19"))
        self.assertEqual(P.plan(self.ents(), m, TODAY, {"start_date": "2026-12-08"})[0], [])

    def test_retry_slot_is_reserved_and_changes_are_detected(self):
        es = self.ents(); m = P.empty_manifest(); d = m["distribucie"]
        for e in es[:4]: d[e["download_id"]] = {"stav": "ok", "upravene": e["upravene"], "pokusov": 1}
        d[es[0]["download_id"]]["upravene"] = "stara"                                                 # zmenená verzia v katalógu
        d[es[1]["download_id"]] = {"stav": "failed", "pokusov": 2}
        todo, _, _, _ = P.plan(es, m, TODAY, {"max_downloads": 3})
        self.assertEqual({(e["cislo"], e["dovod"]) for e in todo}, {(6, "nova"), (5, "nova"), (es[0]["cislo"], "zmenena")})
        d[es[2]["download_id"]] = {"stav": "failed", "pokusov": P.DEFAULTS["max_attempts"]}
        todo, gaps, perm, _ = P.plan(es, m, TODAY, {"max_downloads": 10}); self.assertEqual([e["cislo"] for e in perm], [es[2]["cislo"]]); self.assertNotIn(es[2]["cislo"], [e["cislo"] for e in todo])
        self.assertIn(es[2]["download_id"], [g["download_id"] for g in gaps])                     # medzera zostáva evidovaná

    def test_missing_numbers_informative(self):
        es = P.U.parse_catalog({"results": {"bindings": [{kk: {"value": v} for kk, v in entry(i).items()} for i in (1, 2, 4, 7)]}})[0]
        self.assertEqual(P.missing_numbers(es), {"2026": [3, 5, 6]})


class TRun(Base):
    def setup_two(self):
        e1, e2 = entry(1, "2026-12-01"), entry(2, "2026-12-02")
        b1, b2 = bull([nt("n1"), nt("n2")], "2026-11-30", 1), bull([nt("n3")], "2026-12-01", 2)
        return [e1, e2], {dl_of(e1): b1, dl_of(e2): b2}

    def test_happy_path_files_idempotent_rerun_and_hypotheses_kept(self):
        rows, files = self.setup_two(); r = self.run_(rows, files); m = r["metriky"]
        self.assertEqual((m["status"], m["vestniky"]["spracovane_ok"], m["zaznamy"]["verzie_celkom"], m["zaznamy"]["aktualne_oznamenia_a_spravy"], m["pokrytie"]["zber_bez_medzier_v_katalogu"]), ("ok_fresh", 2, 3, 3, True))
        self.assertEqual(sorted(os.listdir(self.sd)), ["index.json", "kvalita.json", "manifest.json", "zaznamy"]); self.assertEqual(sorted(os.listdir(os.path.join(self.sd, "zaznamy"))), ["2026-11.json", "2026-12.json"])
        rec = rj(os.path.join(self.sd, "zaznamy", "2026-11.json"))["n1:01"]
        self.assertEqual((rec["proveniencia"]["download_id"], len(rec["proveniencia"]["polozka_sha256"]), rec["submission_id"]), (rows[0]["dl"][-36:], 64, "s-n1-01"))
        self.assertIn("ponukatelia_hypoteza", rec["vysledok"]["ponuky"][0]); self.assertNotIn("ponukatelia", rec["vysledok"]["ponuky"][0])
        self.assertEqual(m["polozky_podla_formatu"]["formular"], 3)
        f2 = bfetch(files); before = {p: open(p, "rb").read() for p in glob.glob(self.sd + "/**/*.json", recursive=True) if not p.endswith(("kvalita.json", "manifest.json"))}
        r2 = P.run_once(self.sd, catalog(rows), f2, TODAY, {"window_days": 14}, "2026-12-03T17:00:00+00:00")
        self.assertEqual(f2.calls, []); self.assertEqual(r2["plan"], [])                                  # žiadne opakované sťahovanie
        self.assertEqual(before, {p: open(p, "rb").read() for p in before})
        self.assertEqual(r2["metriky"]["casy"]["posledny_uspesny_zber_utc"], "2026-12-03T05:00:00+00:00")  # nový pokus nepreklopí posledný úspech
        self.assertEqual(self.man()["posledny_pokus_utc"], "2026-12-03T17:00:00+00:00")

    def test_changed_bulletin_version_replaces_same_distribution_records(self):
        rows, files = self.setup_two(); self.run_(rows, files)
        rows2 = [dict(rows[0], mod="2026-12-02T09:00:00Z"), rows[1]]
        files[dl_of(rows[0])] = bull([nt("n1", est="2 000"), nt("n2")], "2026-11-30", 1)
        r = self.run_(rows2, files)
        self.assertEqual([(x["cislo"], x["dovod"]) for x in r["plan"]], [(1, "zmenena")]); d = self.man()["distribucie"][rows[0]["dl"][-36:]]
        self.assertEqual((d["zmenene_zaznamy"], d["nezmenene"], d["zmenena_verzia_suboru"], d["nove_zaznamy"]), (1, 1, True, 0))
        rec = rj(os.path.join(self.sd, "zaznamy", "2026-11.json"))["n1:01"]; self.assertEqual(rec["postup"]["predpokladana_hodnota"]["hodnota"], "2000"); self.assertEqual(len(rec["proveniencia"]["predchadzajuce_sha"]), 1)
        self.assertEqual(r["metriky"]["zaznamy"]["verzie_celkom"], 3)                                      # žiadne dvojité započítanie

    def test_older_notice_version_arriving_later_never_becomes_current(self):
        e1, e2 = entry(1, "2026-12-02"), entry(2, "2026-12-01")
        files = {dl_of(e1): bull([nt("N", "02", est="5 000")], "2026-12-02", 1), dl_of(e2): bull([nt("N", "01", est="1 000")], "2026-12-01", 2)}
        self.run_([e1], files); r = self.run_([e1, e2], files)
        idx = self.idx(); cur = P.current_view(idx); self.assertEqual((len(idx), len(cur), cur["N"]), (2, 1, "N:02"))
        self.assertEqual((r["metriky"]["zaznamy"]["verzie_celkom"], r["metriky"]["zaznamy"]["aktualne_oznamenia_a_spravy"], r["metriky"]["zaznamy"]["starsie_verzie"]), (2, 1, 1))
        self.assertEqual(P.current_view({k: v for k, v in reversed(list(idx.items()))})["N"], "N:02")          # nezávisle od poradia

    def test_same_rid_different_content_from_other_distribution_is_conflict(self):
        e1, e2 = entry(1, "2026-12-02"), entry(2, "2026-12-01")
        files = {dl_of(e1): bull([nt("N", "01", est="1 000", sub="a")], "2026-12-02", 1), dl_of(e2): bull([nt("N", "01", est="9 000", sub="b")], "2026-12-01", 2)}
        r = self.run_([e1, e2], files); self.assertEqual(r["metriky"]["zaznamy"]["konflikty"], 1)
        self.assertEqual(rj(os.path.join(self.sd, "zaznamy", "2026-12.json"))["N:01"]["postup"]["predpokladana_hodnota"]["hodnota"], "1000")      # prvý ponechaný

    def test_local_failure_does_not_block_others_and_is_retried(self):
        rows, files = self.setup_two(); good = files[dl_of(rows[1])]; files[dl_of(rows[1])] = FE("http_403")
        r = self.run_(rows, files); m = self.man()["distribucie"]
        self.assertEqual({v["cislo"]: v["stav"] for v in m.values()}, {1: "ok", 2: "failed"}); self.assertEqual(r["metriky"]["status"], "partial")
        self.assertEqual(r["metriky"]["vestniky"]["chyby_podla_skupiny"], {"zdroj_nedostupny": 1}); self.assertFalse(r["metriky"]["pokrytie"]["zber_bez_medzier_v_katalogu"])
        files[dl_of(rows[1])] = good; r2 = self.run_(rows, files); self.assertEqual([(x["cislo"], x["dovod"]) for x in r2["plan"]], [(2, "opakovanie")])
        self.assertEqual((r2["metriky"]["status"], r2["metriky"]["pokrytie"]["zber_bez_medzier_v_katalogu"], self.man()["distribucie"][rows[1]["dl"][-36:]]["pokusov"]), ("ok_fresh", True, 2))

    def test_failed_refetch_of_changed_bulletin_keeps_previous_good_data(self):
        rows, files = self.setup_two(); self.run_(rows, files); before = open(os.path.join(self.sd, "index.json"), "rb").read()
        rows2 = [dict(rows[0], mod="2026-12-02T09:00:00Z"), rows[1]]; files[dl_of(rows[0])] = FE("http_403")
        r = self.run_(rows2, files); d = self.man()["distribucie"][rows[0]["dl"][-36:]]
        self.assertEqual((d["stav"], d["zmena_chyba"], d["pokusov_zmeny"]), ("ok", "http_403", 1)); self.assertEqual(before, open(os.path.join(self.sd, "index.json"), "rb").read())
        self.assertEqual((r["metriky"]["vestniky"]["zmena_zlyhala"], r["metriky"]["status"]), (1, "partial"))

    def test_retry_exhaustion_stays_gap_and_new_bulletins_still_processed(self):
        e1 = entry(1, "2026-12-01"); files = {dl_of(e1): FE("http_404")}
        for i in range(P.DEFAULTS["max_attempts"]): r = self.run_([e1], files)
        self.assertEqual((r["metriky"]["vestniky"]["trvalo_zlyhane"], r["metriky"]["vestniky"]["nespracovane_v_okne"]), (1, 1))
        e2 = entry(2, "2026-12-02"); files[dl_of(e2)] = bull([nt("n9")], "2026-12-02", 2); f = bfetch(files)
        r = P.run_once(self.sd, catalog([e1, e2]), f, TODAY, {"window_days": 14}, "t"); self.assertEqual(f.calls, [dl_of(e2)]); self.assertEqual(r["metriky"]["status"], "partial")

    def test_systemic_error_stops_run(self):
        for err in ("siet", "http_503", "http_429"):
            with tempfile.TemporaryDirectory() as d:
                rows = [entry(1, "2026-12-01"), entry(2, "2026-12-02")]; f = bfetch({dl_of(rows[0]): bull([nt("a")], "2026-11-30", 1), dl_of(rows[1]): FE(err)})
                r = P.run_once(d, catalog(rows), f, TODAY, {"window_days": 14}, "t")
                self.assertEqual((r["zastavene_pre"], len(f.calls), r["metriky"]["status"]), (err, 1, "down")); self.assertEqual(r["metriky"]["vestniky"]["spracovane_ok"], 0)
        with tempfile.TemporaryDirectory() as d:        # 2 vestníky: najnovší zlyhá systémovo => starší sa už nesťahuje
            rows = [entry(1, "2026-12-01"), entry(2, "2026-12-02")]; f = bfetch({dl_of(rows[1]): FE("siet"), dl_of(rows[0]): bull([nt("a")], "2026-11-30", 1)})
            P.run_once(d, catalog(rows), f, TODAY, {"window_days": 14}, "t"); self.assertEqual(f.calls, [dl_of(rows[1])])

    def test_total_outage_is_down_and_previous_data_preserved(self):
        rows, files = self.setup_two(); self.run_(rows, files); before = {p: open(p, "rb").read() for p in glob.glob(self.sd + "/zaznamy/*.json") + [self.sd + "/index.json"]}
        r = P.run_once(self.sd, catalog(rows, fail_page=0), bfetch(files), TODAY, {"window_days": 14}, "2026-12-04T05:00:00+00:00")
        self.assertEqual((r["metriky"]["status"], r["metriky"]["error_class"], r["metriky"]["katalog"]["chyba"]), ("down", "zdroj_nedostupny", "http_503"))
        self.assertEqual(before, {p: open(p, "rb").read() for p in before}); mf = self.man()
        self.assertEqual((mf["posledny_pokus_utc"], mf["posledny_uspech_utc"]), ("2026-12-04T05:00:00+00:00", "2026-12-03T05:00:00+00:00")); self.assertEqual(len(mf["distribucie"]), 2)

    def test_unknown_format_vs_partial_vs_missing_value(self):
        e1, e2, e3 = entry(1, "2026-12-01"), entry(2, "2026-12-02"), entry(3, "2026-12-03")
        bad = json.dumps({"bulletinPublishDate": "2026-12-01T00:00:00", "year": 2026, "number": 2, "bulletinItemList": [{"submissionId": "1", "itemData": "{zle"}, {"submissionId": "2", "itemData": "[]"}]}).encode()
        part = bull([nt("ok1")], "2026-12-02", 3, extra=[{"submissionId": "9", "itemData": "{zle"}])
        files = {dl_of(e1): b"nie json", dl_of(e2): bad, dl_of(e3): part}
        r = self.run_([e1, e2, e3], files); d = self.man()["distribucie"]
        self.assertEqual({v["cislo"]: v.get("chyba_trieda") for v in d.values() if v["stav"] == "failed"}, {1: "format", 2: "format_bez_zaznamov"})
        self.assertEqual(r["metriky"]["vestniky"]["chyby_podla_skupiny"], {"neznamy_format": 2}); ok = [v for v in d.values() if v["stav"] == "ok"][0]
        self.assertEqual((ok["ciastocny"], ok["formaty"]["odmietnute"], ok["formaty"]["formular"]), (True, 1, 1)); self.assertEqual(r["metriky"]["vestniky"]["ciastocne_spracovane"], 1)

    def test_xml_only_bulletin_is_ok_not_failure(self):
        e = entry(1); xmlb = json.dumps({"bulletinPublishDate": "2026-12-01T00:00:00", "year": 2026, "number": 1, "bulletinItemList": [{"submissionId": None, "itemData": "<?xml version='1.0'?><x><typ>Info</typ></x>"}]}).encode()
        self.run_([e], {dl_of(e): xmlb}); d = list(self.man()["distribucie"].values())[0]; self.assertEqual((d["stav"], d["formaty"]["xml_sppinfo"], d["formaty"]["formular"]), ("ok", 1, 0))

    def test_crash_between_data_and_manifest_recovers_idempotently(self):
        rows, files = self.setup_two(); orig = P.atomic_write_json
        def boom(path, obj, indent=None):
            if path.endswith("manifest.json"): raise OSError("pád")
            return orig(path, obj, indent)
        P.atomic_write_json = boom
        try:
            with self.assertRaises(OSError): self.run_(rows, files)
        finally: P.atomic_write_json = orig
        self.assertFalse(os.path.exists(os.path.join(self.sd, "manifest.json"))); n1 = len(self.idx())
        r = self.run_(rows, files); self.assertEqual((len(self.idx()), n1, r["metriky"]["zaznamy"]["verzie_celkom"]), (3, 3, 3))
        self.assertEqual(sum(v["nezmenene"] for v in self.man()["distribucie"].values()), 3)             # druhý beh nič nezdvojil

    def test_corrupt_state_is_error_not_silent_reset_and_private_dir_guard(self):
        rows, files = self.setup_two(); self.run_(rows, files)
        open(os.path.join(self.sd, "manifest.json"), "w").write("{zle")
        with self.assertRaises(P.PipelineError): self.run_(rows, files)
        with self.assertRaises(P.PipelineError): P.run_once(os.path.join(ROOT, "data", "uvo_state"), catalog(rows), bfetch(files), TODAY, {}, "t")
        self.assertFalse(os.path.exists(os.path.join(ROOT, "data", "uvo_state")))

    def test_metrics_coverage_fill_rates_and_times(self):
        rows, files = self.setup_two(); m = self.run_(rows, files)["metriky"]
        self.assertEqual((m["pokrytie"]["pozadovane_od"], m["pokrytie"]["pozadovane_do"], m["pokrytie"]["skutocne_od"], m["pokrytie"]["skutocne_do"]), ("2026-11-19", "2026-12-03", "2026-11-30", "2026-12-01"))
        v = m["vyplnenost_aktualnych_formularov"]; self.assertEqual((v["bt04"], v["cpv"]["cislo"], v["crz_id_z_vysledkov"]["z"]), ({"cislo": 3, "z": 3, "podiel": 100.0}, 3, 3))
        self.assertEqual(m["casy"], {"posledny_pokus_utc": "2026-12-03T05:00:00+00:00", "posledny_uspesny_zber_utc": "2026-12-03T05:00:00+00:00", "posledny_zber_bez_medzier_utc": "2026-12-03T05:00:00+00:00"})
        self.assertEqual(m["limity"]["max_downloads"], 3); self.assertEqual(m["polozky_podla_formatu"]["polozok"], 3)

    def test_incomplete_catalog_marks_partial_even_if_all_known_processed(self):
        rows = [entry(i, "2026-12-0%d" % i) for i in range(1, 4)]; files = {dl_of(e): bull([nt("n%d" % i)], "2026-12-01", i) for i, e in enumerate(rows, 1)}
        r = self.run_(rows, files, cfg={"page_size": 2, "max_catalog_pages": 1, "max_downloads": 5})
        self.assertEqual((r["metriky"]["status"], r["metriky"]["katalog"]["dovod"], r["metriky"]["pokrytie"]["zber_bez_medzier_v_katalogu"]), ("partial", "limit_stranok", False))

    def test_missing_bulletin_number_reported(self):
        rows = [entry(1, "2026-12-01"), entry(2, "2026-12-01"), entry(4, "2026-12-02")]; files = {dl_of(e): bull([nt("x%d" % i)], "2026-12-01", i) for i, e in enumerate(rows, 1)}
        self.assertEqual(self.run_(rows, files, cfg={"max_downloads": 5})["metriky"]["pokrytie"]["mozne_chybajuce_cisla_v_okne"], {"2026": [3]})


class T01D(Base):
    def two(self):
        e1, e2 = entry(1, "2026-11-25"), entry(2, "2026-12-02")
        return [e1, e2], {dl_of(e1): bull([nt("n1"), nt("n2")], "2026-11-24", 1), dl_of(e2): bull([nt("n3"), nt("n4")], "2026-12-01", 2)}

    def snap(self, sd=None):
        sd = sd or self.sd; ix = rj(os.path.join(sd, "index.json")); sh = {os.path.basename(p): rj(p) for p in glob.glob(sd + "/zaznamy/*.json")}
        mf = rj(os.path.join(sd, "manifest.json"))
        return ({k: {a: b for a, b in v.items() if a != "konflikty"} for k, v in ix.items()}, sh, {d: (v["stav"], v.get("sha256"), v.get("nove_zaznamy", 0) + v.get("nezmenene", 0)) for d, v in mf["distribucie"].items()})

    def crash_at(self, match, nth=1):
        orig, seen = P.atomic_write_json, [0]
        def boom(path, obj, indent=None):
            if match in path:
                seen[0] += 1
                if seen[0] == nth: raise OSError("simulovaný pád")
            return orig(path, obj, indent)
        P.atomic_write_json = boom
        return orig

    def test_interruption_in_every_critical_phase_recovers_to_clean_state(self):
        rows, files = self.two()
        with tempfile.TemporaryDirectory() as ref: P.run_once(ref, catalog(rows), bfetch(files), TODAY, {"window_days": 14}, "t"); clean = self.snap(ref)
        for name, match, nth in (("shard 1", "zaznamy", 1), ("shard 2", "zaznamy", 2), ("index", "index.json", 1), ("manifest", "manifest.json", 1), ("kvalita", "kvalita.json", 1)):
            with self.subTest(phase=name):
                shutil_rmtree(self.sd); orig = self.crash_at(match, nth)
                try:
                    with self.assertRaises(OSError): self.run_(rows, files)
                finally: P.atomic_write_json = orig
                r = self.run_(rows, files)                         # nasledujúci beh bez pádu
                self.assertEqual(self.snap(), clean); self.assertEqual(r["metriky"]["zaznamy"]["verzie_celkom"], 4)
                self.assertEqual((r["metriky"]["zaznamy"]["aktualne_oznamenia_a_spravy"], r["metriky"]["stav_uloziska"]["index_bez_zaznamu"]), (4, 0))
                self.assertEqual(glob.glob(self.sd + "/**/.*.tmp.*", recursive=True), [])           # žiadne dočasné súbory
                r2 = self.run_(rows, files); self.assertEqual(self.snap(), clean)                    # a je to stabilné

    def test_interruption_during_replacement_of_changed_bulletin_does_not_duplicate_history(self):
        rows, files = self.two(); self.run_(rows, files)
        rows2 = [dict(rows[0], mod="2026-12-03T09:00:00Z"), rows[1]]; files2 = dict(files); files2[dl_of(rows[0])] = bull([nt("n1", est="7 000"), nt("n2")], "2026-11-24", 1)
        orig = self.crash_at("index.json")
        try:
            with self.assertRaises(OSError): self.run_(rows2, files2)
        finally: P.atomic_write_json = orig
        self.run_(rows2, files2); rec = rj(os.path.join(self.sd, "zaznamy", "2026-11.json"))["n1:01"]
        self.assertEqual((rec["postup"]["predpokladana_hodnota"]["hodnota"], len(rec["proveniencia"]["predchadzajuce_sha"])), ("7000", 1)); self.assertEqual(len(self.idx()), 4)

    def test_atomic_write_failure_leaves_original_and_no_tmp(self):
        p = os.path.join(self.sd, "x.json"); P.atomic_write_json(p, {"a": 1})
        class Bad:
            def __repr__(self): raise ValueError
        with self.assertRaises(TypeError): P.atomic_write_json(p, {"a": object()})
        self.assertEqual(rj(p), {"a": 1}); self.assertEqual([f for f in os.listdir(self.sd) if f.startswith(".")], [])

    def test_lost_shard_is_detected_and_distribution_reprocessed(self):
        rows, files = self.two(); self.run_(rows, files); clean = self.snap(); os.remove(os.path.join(self.sd, "zaznamy", "2026-11.json"))
        r = self.run_(rows, files); st = r["metriky"]["stav_uloziska"]
        self.assertEqual((st["index_bez_zaznamu"], st["distribucie_na_obnovu"]), (2, 1)); self.assertEqual(self.snap()[:2], clean[:2])
        self.assertEqual(self.man()["distribucie"][rows[0]["dl"][-36:]]["stav"], "ok")

    def test_orphan_records_are_pruned_on_next_write_and_never_counted(self):
        rows, files = self.two(); self.run_(rows, files); p = os.path.join(self.sd, "zaznamy", "2026-11.json"); d = rj(p); d["orphan:01"] = {"x": 1}; P.atomic_write_json(p, d)
        r = self.run_(rows, files); self.assertEqual(r["metriky"]["stav_uloziska"]["osirele_zaznamy"], 1); self.assertNotIn("orphan:01", rj(p)); self.assertEqual(r["metriky"]["zaznamy"]["verzie_celkom"], 4)

    def test_window_boundary_keeps_utc_local_ambiguity_and_does_not_stop_early(self):
        rows = [entry(1, "2026-11-25"), entry(2, "2026-11-19"), entry(3, "2026-11-18"), entry(4, "2026-11-10")]; rows[1]["iss"] = "2026-11-19T23:30:00Z"
        out, info = P.enumerate_catalog(catalog(rows), "2026-11-20", page_size=2, max_pages=5)
        self.assertEqual((len(out), info["stranok"], info["dovod"], info["uplny"]), (4, 2, "starsie_ako_zaciatok", True))            # stránka s 11-19 (v rezerve) nezastaví zber
        todo, gaps, _, _ = P.plan(out, P.empty_manifest(), TODAY, {"start_date": "2026-11-20", "max_downloads": 10})
        self.assertEqual(sorted(e["cislo"] for e in todo), [1, 2])                                                                      # 11-19T23:30Z (=11-20 lokálne) zahrnuté, 11-18 nie
        self.assertTrue(P.in_window({"katalogizovane": "2026-11-19T23:30:00Z"}, "2026-11-20")); self.assertFalse(P.in_window({"katalogizovane": "2026-11-18T23:59:00Z"}, "2026-11-20"))
        self.assertFalse(P.in_window({"katalogizovane": None}, "2026-11-20"))

    def test_missing_issued_makes_catalog_unverifiable(self):
        rows = [entry(1, "2026-12-01"), entry(2, "2026-12-01")]; del rows[1]["iss"]
        r = self.run_(rows, {dl_of(rows[0]): bull([nt("a")], "2026-12-01", 1)}); k = r["metriky"]["katalog"]
        self.assertEqual((k["bez_data_katalogizacie"], k["uplny"], r["metriky"]["pokrytie"]["katalog_uplny"], r["metriky"]["status"]), (1, False, False, "partial"))

    def test_conflicting_versions_are_never_silently_current(self):
        e1, e2 = entry(1, "2026-12-02"), entry(2, "2026-12-01")
        files = {dl_of(e1): bull([nt("N", "01", est="1 000", sub="a")], "2026-12-02", 1), dl_of(e2): bull([nt("N", "01", est="9 000", sub="b")], "2026-12-01", 2)}
        m = self.run_([e1, e2], files)["metriky"]
        self.assertEqual((m["zaznamy"]["sporne_verzie"], m["zaznamy"]["sporne_aktualne"], m["zaznamy"]["sporne_aktualne_ids"]), (1, 1, ["N:01"]))
        self.assertEqual((m["status"], m["pokrytie"]["obsah_bez_odmietnutych_a_sporov"], m["pokrytie"]["zber_bez_medzier_v_katalogu"]), ("partial", False, False))

    def test_three_levels_of_completeness_and_unknown_total(self):
        rows = [entry(i, "2026-12-0%d" % i) for i in range(1, 4)]; files = {dl_of(e): bull([nt("n%d" % i)], "2026-12-01", i) for i, e in enumerate(rows, 1)}
        p = self.run_(rows, files, cfg={"max_downloads": 5})["metriky"]["pokrytie"]
        self.assertEqual((p["katalog_uplny"], p["najdene_vestniky_spracovane"], p["obsah_bez_odmietnutych_a_sporov"], p["zber_bez_medzier_v_katalogu"], p["vsetky_vydane_vestniky"]), (True, True, True, True, "nezname"))
        with tempfile.TemporaryDirectory() as d:      # katalóg neúplný, nájdené spracované
            p = P.run_once(d, catalog(rows), bfetch(files), TODAY, {"window_days": 14, "max_downloads": 5, "page_size": 2, "max_catalog_pages": 1}, "t")["metriky"]["pokrytie"]
            self.assertEqual((p["katalog_uplny"], p["najdene_vestniky_spracovane"], p["zber_bez_medzier_v_katalogu"], p["vsetky_vydane_vestniky"]), (False, True, False, "nezname"))
        with tempfile.TemporaryDirectory() as d:      # katalóg úplný, jeden nájdený nespracovaný
            files2 = dict(files); files2[dl_of(rows[0])] = FE("http_403")
            p = P.run_once(d, catalog(rows), bfetch(files2), TODAY, {"window_days": 14, "max_downloads": 5}, "t")["metriky"]["pokrytie"]
            self.assertEqual((p["katalog_uplny"], p["najdene_vestniky_spracovane"], p["zber_bez_medzier_v_katalogu"]), (True, False, False))

    def test_xml_sppinfo_is_reported_separately_not_as_rejection(self):
        e = entry(1); b = json.loads(bull([nt("a")], "2026-12-01", 1)); b["bulletinItemList"] += [{"submissionId": None, "itemData": "<?xml version='1.0'?><x><typ>Info</typ></x>"}] * 3
        m = self.run_([e], {dl_of(e): json.dumps(b).encode()})["metriky"]; o = m["obsahove_pokrytie"]
        self.assertEqual((o["nespracovane_xml_sppinfo"], o["odmietnute"], o["spracovane_oznamenia_a_spravy"], o["polozok_bez_xml"], o["podiel_spracovanych"], m["status"]), (3, 0, 1, 1, 100.0, "ok_fresh"))

    def test_nothing_is_deleted_when_window_moves(self):
        rows, files = self.two(); self.run_(rows, files, cfg={"start_date": "2026-11-20"}); n = len(self.idx()); files_before = sorted(os.listdir(self.sd + "/zaznamy"))
        self.run_(rows, files, cfg={"start_date": "2026-12-02"}); self.assertEqual((len(self.idx()), sorted(os.listdir(self.sd + "/zaznamy"))), (n, files_before))

    def test_cli_production_command_cfg_failure_evidence_and_no_data_loss(self):
        rows, files = self.two(); self.run_(rows, files); before = self.snap()
        got = {}
        orig_run, orig_c = P.run_once, P.net_catalog_fetch
        P.run_once = lambda sd, cf, bf, today, cfg, now=None: got.update(cfg=cfg, sd=sd) or orig_run(sd, lambda u, h: (_ for _ in ()).throw(FE("http_503")), bfetch({}), today, cfg, now)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = P.main(["--live", "--state-dir", self.sd, "--start-date", "2026-11-20", "--max-downloads", "3", "--max-attempts", "5", "--page-size", "200", "--max-catalog-pages", "5"])
        finally: P.run_once = orig_run
        self.assertEqual((rc, got["cfg"]), (0, {"start_date": "2026-11-20", "max_downloads": 3, "max_attempts": 5, "page_size": 200, "max_catalog_pages": 5}))
        k = rj(os.path.join(self.sd, "kvalita.json")); self.assertEqual((k["status"], k["error_class"]), ("down", "zdroj_nedostupny")); self.assertEqual(self.snap(), before)       # výpadok = evidencia, dáta nedotknuté
        open(os.path.join(self.sd, "manifest.json"), "w").write("{zle"); idx_before = open(os.path.join(self.sd, "index.json"), "rb").read()
        with contextlib.redirect_stdout(io.StringIO()): rc = P.main(["--live", "--state-dir", self.sd, "--start-date", "2026-11-20"])
        self.assertEqual(rc, 2); self.assertEqual(rj(os.path.join(self.sd, "chyba.json"))["trieda"], "PipelineError"); self.assertEqual(idx_before, open(os.path.join(self.sd, "index.json"), "rb").read())
        for bad in (["--live", "--state-dir", self.sd, "--start-date", "2026-13-40"], ["--live", "--state-dir", self.sd, "--page-size", "0"], ["--live", "--state-dir", os.path.join(ROOT, "findings", "x")]):
            if "findings" in bad[-1]:
                with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(P.main(bad), 2)
            else:
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()): P.main(bad)


def shutil_rmtree(d):
    import shutil; shutil.rmtree(d, ignore_errors=True)


class TNetworkAndCli(unittest.TestCase):
    def test_main_requires_live_and_limiter_spaces_requests(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()): P.main(["--state-dir", "/tmp/x"])
        t = [0.0]; slept = []; L = P.Limiter(2.0, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
        L.wait(); t[0] += 0.5; L.wait(); self.assertEqual(slept, [1.5])
        with self.assertRaises(P.FetchError): P.net_bulletin_fetch()("http://evil.example/download?id=x")

    def test_no_state_written_inside_repo(self):
        with self.assertRaises(P.PipelineError): P.check_private_dir(os.path.join(ROOT, "findings"))


SDIR = os.environ.get("SKM_UVO_SAMPLE_DIR", "/tmp/skm-uvo")
@unittest.skipUnless(glob.glob(SDIR + "/v_*.json") and os.path.exists(SDIR + "/catalog.json"), "reálna vzorka nie je dostupná")
class TRealSample(Base):
    def test_six_real_bulletins_repeat_run_and_stability(self):
        rows = rj(os.path.join(SDIR, "catalog.json")); by = {}; files = {"vestnik.json": (2026, 203)}
        for f in glob.glob(SDIR + "/v_*.json"):
            m = re.match(r".*v_(\d+)_(\d+)\.json", f); files[os.path.basename(f)] = (int(m.group(1)), int(m.group(2)))
        sel = []
        for name, (rok, cis) in files.items():
            r = [x for x in rows if x["t"] == "Vestník %d/%d" % (cis, rok)][0]; sel.append(r); by[r["dl"]] = open(os.path.join(SDIR, name), "rb").read()
        cfg = {"start_date": "2025-01-01", "max_downloads": 10}
        r = self.run_(sel, by, cfg=cfg); m = r["metriky"]
        self.assertEqual((m["vestniky"]["spracovane_ok"], m["zaznamy"]["verzie_celkom"], m["zaznamy"]["konflikty"], m["status"]), (6, 406, 0, "ok_fresh"))
        self.assertEqual((m["polozky_podla_formatu"]["polozok"], m["polozky_podla_formatu"]["xml_sppinfo"]), (430, 24))
        f2 = bfetch(by); r2 = P.run_once(self.sd, catalog(sel), f2, TODAY, {"window_days": 14, "start_date": "2025-01-01"}, "t2")
        self.assertEqual((f2.calls, r2["metriky"]["zaznamy"]["verzie_celkom"]), ([], 406))


class ZZNoNetwork(unittest.TestCase):
    def test_no_network_attempts(self): self.assertEqual(NET, [])

if __name__ == "__main__":
    unittest.main(verbosity=1)
