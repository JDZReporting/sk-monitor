#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/ted.py. Bez siete, bez zápisu do repozitára. Fixtúry sú SYNTETICKÉ, ale kopírujú
reálnu štruktúru TED v3 odpovede (viacjazyčné dicty, zoznamy, opakované skupiny submissions).
Spustenie: python3 tools/test_ted.py"""
import os, sys, json, tempfile, unittest, importlib.util, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sp = importlib.util.spec_from_file_location("ted", os.path.join(ROOT, "engine", "ted.py"))
ted = importlib.util.module_from_spec(sp); sys.modules["ted"] = ted; sp.loader.exec_module(ted)

SUBM_CODES = ["tenders", "part-req", "t-esubm", "t-no-eea", "t-no-verif", "t-oth-eea", "t-sme", "t-verif-inad", "t-verif-inad-low"]

def notice(**kw):
    n = {"publication-number": "100001-2026", "notice-type": "can-standard", "procedure-type": "restricted",
         "publication-date": "2026-08-03+02:00", "buyer-country": ["SVK"], "place-of-performance": ["SVK", "SVK"],
         "buyer-name": {"slk": ["Obstarávateľ A"]}, "buyer-identifier": ["11111111", "2020000001"],
         "notice-title": {"eng": "Road works", "slk": "Cestné práce", "hun": "Útépítés"},
         "winner-name": {"slk": ["Víťaz Jedna s.r.o.", "Víťaz Dve s.r.o."]},
         "winner-identifier": ["22222222", "33333333", "4444444444"],
         "identifier-lot": ["LOT-0001"], "classification-cpv": ["45233120", "45233120"],
         "procedure-identifier": "aaaaaaaa-0000-0000-0000-000000000001", "internal-identifier-proc": "X-1",
         "estimated-value-proc": "5000.50", "estimated-value-cur-proc": "EUR",
         "result-value-notice": "7356.17", "result-value-cur-notice": "EUR",
         "received-submissions-type-code": SUBM_CODES * 2,
         "received-submissions-type-val": ["4", "4", "4", "0", "0", "0", "4", "0", "0"] * 2,
         "links": {"xml": {"MUL": "https://ted.europa.eu/en/notice/100001-2026/xml"}}}
    n.update(kw)
    return {k: v for k, v in n.items() if v is not None}

class Fields(unittest.TestCase):
    def test_fields_superset_and_unique(self):
        for f in ted.MIN_FIELDS: self.assertIn(f, ted.FIELDS)
        for f in ted.EXT_FIELDS: self.assertIn(f, ted.FIELDS)
        self.assertEqual(len(ted.FIELDS), len(set(ted.FIELDS)))
        self.assertNotIn("total-value", ted.FIELDS)

    def test_query_notice_type(self):
        self.assertEqual(ted._query_sk("20260801"), 'buyer-country="SVK" AND publication-date>=20260801')
        self.assertTrue(ted._query_sk("20260801", "can-standard").endswith("AND notice-type=can-standard"))

class Normalizacia(unittest.TestCase):
    def test_text_prefers_slovak_keeps_all(self):
        t = ted.norm_text({"eng": ["A"], "slk": ["B1", "B2"], "hun": ["C"]})
        self.assertEqual((t["jazyk"], t["hodnoty"]), ("slk", ["B1", "B2"])); self.assertIn("hun", t["dostupne_jazyky"])
        self.assertEqual(ted.norm_text({"deu": ["Z"], "eng": ["Y"]})["jazyk"], "eng")
        self.assertEqual(ted.norm_text({"aaa": ["Q"], "zzz": ["R"]})["jazyk"], "aaa")
        self.assertIsNone(ted.norm_text({})); self.assertIsNone(ted.norm_text({"slk": []})); self.assertIsNone(ted.norm_text(None))

    def test_date_keeps_original(self):
        p = ted.parse_notice(notice(**{"publication-date": "2026-08-03+02:00"}))
        self.assertEqual((p["datum"], p["datum_povodne"]), ("2026-08-03", "2026-08-03+02:00"))

    def test_dates(self):
        for raw in ("2026-08-03+02:00", "2026-08-03Z", "20260803", "2026-08-03T10:00:00Z", ["2026-08-03"]):
            self.assertEqual(ted.norm_date(raw), "2026-08-03", raw)
        for bad in (None, "", "2026-13-40", "neviem", ["2026-08-03", "2026-08-04"]): self.assertIsNone(ted.norm_date(bad), bad)

    def test_decimal_zero_vs_missing(self):
        self.assertEqual(ted.to_decimal("0").to_eng_string(), "0"); self.assertIsNone(ted.to_decimal(None))
        self.assertIsNone(ted.to_decimal("")); self.assertIsNone(ted.to_decimal("abc")); self.assertIsNone(ted.to_decimal("NaN"))
        self.assertIsNone(ted.to_decimal(True)); self.assertEqual(str(ted.to_decimal("1,5")), "1.5")
        m = ted.norm_money("0", "EUR", "result-value-notice", "result-value-cur-notice", "x")
        self.assertEqual(m[0]["hodnota"], "0")                        # skutočná nula zo zdroja ostáva
        self.assertEqual(ted.norm_money(None, "EUR", "a", "b", "x"), [])  # chýbajúce nie je nula

    def test_money_precision_and_currency(self):
        m = ted.norm_money("1250000.50", "EUR", "result-value-notice", "result-value-cur-notice", "k")[0]
        self.assertEqual((m["hodnota"], m["mena"], m["zdrojove_pole"]), ("1250000.50", "EUR", "result-value-notice"))
        m = ted.norm_money(["1", "2", "3"], ["EUR", "CZK"], "a", "b", "k")
        self.assertTrue(all(x["mena"] is None and x["neiste"] for x in m))   # počet mien nesedí -> neiste

    def test_ids_are_strings_not_ico(self):
        ids = ted.norm_ids(["00151866", 2020571520, "00151866", ""])
        self.assertEqual([i["hodnota"] for i in ids], ["00151866", "2020571520"])   # úvodné nuly, str, dedup
        self.assertTrue(all(i["typ"] == "neurceny" for i in ids))
        self.assertEqual([i["tvar_8_cifier"] for i in ids], [True, False])

class Parse(unittest.TestCase):
    def setUp(self): self.p = ted.parse_notice(notice())

    def test_legacy_keys_preserved(self):
        for k in ("ted_id", "nazov", "typ_oznamenia", "obstaravatel", "vitaz", "ico_subjektu", "cpv", "predpokladana_hodnota",
                  "vysledna_hodnota", "pocet_uchadzacov", "typ_konania", "datum", "url"):
            self.assertIn(k, self.p)
        self.assertEqual(self.p["ted_id"], "100001-2026"); self.assertEqual(self.p["datum"], "2026-08-03")
        self.assertEqual(self.p["obstaravatel"], {"slk": ["Obstarávateľ A"]})         # pôvodný tvar
        self.assertEqual(self.p["typ_konania"], "restricted")
        for k in ("ico_subjektu", "pocet_uchadzacov", "vysledna_hodnota", "predpokladana_hodnota", "cpv"):
            self.assertIsNone(self.p[k], k)      # legacy skaláry sú nejednoznačné -> None, nové polia nesú dáta

    def test_total_value_not_used(self):
        p = ted.parse_notice(notice(**{"total-value": "999", "result-value-notice": None, "result-value-cur-notice": None}))
        self.assertIsNone(p["vysledna_hodnota_oznamenia"]); self.assertIsNone(p["vysledna_hodnota"])

    def test_values_semantics_separated(self):
        self.assertEqual(self.p["predpokladana_hodnota_postupu"][0]["druh"], "predpokladana_postupu")
        r = self.p["vysledna_hodnota_oznamenia"][0]
        self.assertEqual((r["hodnota"], r["mena"]), ("7356.17", "EUR")); self.assertNotIn("zaplat", r["druh"].replace("nezaplat", ""))

    def test_multiple_winners_not_paired(self):
        self.assertEqual(self.p["vitaz_norm"]["hodnoty"], ["Víťaz Jedna s.r.o.", "Víťaz Dve s.r.o."])
        self.assertEqual(len(self.p["vitaz_identifikatory"]), 3)
        self.assertEqual(self.p["vitaz_par_nazov_id"], "nejednoznacne_neparovat")
        self.assertNotIn("vitaz_ico", self.p)
        one = ted.parse_notice(notice(**{"winner-name": {"slk": ["Iba Jeden"]}, "winner-identifier": ["55555555"]}))
        self.assertEqual(one["vitaz_par_nazov_id"], "jedna_dvojica_neoverena")
        self.assertEqual(self.p["obstaravatel_par_nazov_id"], "nejednoznacne_neparovat")  # 1 názov, 2 id (IČO + iné)

    def test_multilingual_title(self):
        self.assertEqual(self.p["nazov_norm"]["hodnoty"], ["Cestné práce"]); self.assertEqual(self.p["nazov_norm"]["jazyk"], "slk")

    def test_country_place_link_dedup(self):
        self.assertEqual(self.p["obstaravatel_krajina"], ["SVK"]); self.assertEqual(self.p["miesto_plnenia"], ["SVK"])
        self.assertEqual(self.p["odkaz_oznamenie"], "https://ted.europa.eu/en/notice/100001-2026/html")
        self.assertEqual(self.p["cpv_zoznam"], ["45233120"]); self.assertEqual(self.p["casti_identifikatory"], ["LOT-0001"])
        self.assertEqual(self.p["datum_povodne"], "2026-08-03+02:00")

    def test_missing_everything_is_none(self):
        p = ted.parse_notice({"publication-number": "1-2026", "notice-type": "cn-standard"})
        for k in ("datum", "vitaz_norm", "predpokladana_hodnota_postupu", "vysledna_hodnota_oznamenia", "ponuky",
                  "cpv_zoznam", "casti_identifikatory", "obstaravatel_krajina", "miesto_plnenia"):
            self.assertIsNone(p[k], k)
        self.assertEqual(p["vitaz_identifikatory"], []); self.assertEqual(p["vitaz_par_nazov_id"], "bez_udajov")

    def test_multiple_lots_flag(self):
        p = ted.parse_notice(notice(**{"identifier-lot": ["LOT-0001", "LOT-0002"]}))
        self.assertTrue(p["neiste_viac_casti"]); self.assertFalse(self.p["neiste_viac_casti"])

class Ponuky(unittest.TestCase):
    def test_two_groups_not_collapsed(self):
        s = ted.parse_notice(notice())["ponuky"]
        self.assertEqual(s["pocet_skupin"], 2); self.assertIsNone(s["pocet_ponuk"])
        self.assertEqual(s["neiste"], "viac_skupin_bez_vazby_na_cast")
        self.assertEqual(s["skupiny"][0]["tenders"], 4); self.assertEqual(s["skupiny"][0]["t-no-eea"], 0)  # nula zo zdroja
        self.assertNotIn("sum", json.dumps(s).replace("summary", ""))

    def test_single_group(self):
        s = ted.norm_submissions(SUBM_CODES, ["3", "0", "3", "0", "0", "0", "1", "0", "0"], 1)
        self.assertEqual(s["pocet_ponuk"], 3); self.assertEqual(s["skupiny"][0]["t-sme"], 1)   # t-sme je podmnožina, nie +1
        self.assertIn("uchadzacov", s["poznamka"])

    def test_length_mismatch_and_invalid(self):
        s = ted.norm_submissions(["tenders", "t-sme"], ["1"]); self.assertEqual(s["neiste"], "pocet_kodov_a_hodnot_sa_lisi"); self.assertIsNone(s["pocet_ponuk"])
        s = ted.norm_submissions(["tenders"], ["abc"]); self.assertIsNone(s["pocet_ponuk"]); self.assertEqual(s["neiste"], "neplatna_hodnota")
        s = ted.norm_submissions(["tenders"], ["-2"]); self.assertIsNone(s["pocet_ponuk"])
        self.assertIsNone(ted.norm_submissions(None, None))
        self.assertEqual(ted.norm_submissions(["tenders"], ["0"])["pocet_ponuk"], 0)          # skutočná nula

    def test_single_group_multiple_lots_not_total(self):
        v = ["3", "0", "3", "0", "0", "0", "1", "0", "0"]
        s = ted.norm_submissions(SUBM_CODES, v, 2)
        self.assertIsNone(s["pocet_ponuk"]); self.assertEqual(s["neiste"], "jedna_skupina_viac_casti"); self.assertEqual(s["skupiny"][0]["tenders"], 3)
        s = ted.norm_submissions(SUBM_CODES, v)                       # počet častí neznámy
        self.assertEqual(s["pocet_ponuk"], 3); self.assertEqual(s["neiste"], "pocet_casti_nezname")
        p = ted.parse_notice(notice(**{"identifier-lot": ["L1", "L2"], "received-submissions-type-code": SUBM_CODES,
                                       "received-submissions-type-val": v}))
        self.assertIsNone(p["ponuky"]["pocet_ponuk"])

    def test_no_tenders_code_means_unknown(self):
        self.assertIsNone(ted.norm_submissions(["t-sme"], ["2"])["pocet_ponuk"])

class Strankovanie(unittest.TestCase):
    @staticmethod
    def page(ids, tok, total=10, timed=False):
        return {"notices": [{"publication-number": i} for i in ids], "iterationNextToken": tok, "totalNoticeCount": total, "timedOut": timed}

    def fetcher(self, pages):
        calls = []
        def f(tok):
            calls.append(tok); return pages[min(len(calls) - 1, len(pages) - 1)]
        f.calls = calls; return f

    def test_page_limit_incomplete(self):
        f = self.fetcher([self.page(["a", "b"], "t1"), self.page(["c", "d"], "t2"), self.page(["e", "f"], "t3")])
        r = ted.iterate("20260801", 2, max_pages=2, fetch=f)
        self.assertEqual((r["stran"], len(r["items"]), r["stav"], r["dovod"], r["dalsi_token"]), (2, 4, "neuplne", "limit_stran", "t2"))
        self.assertEqual(f.calls, [None, "t1"])

    def test_repeated_token(self):
        f = self.fetcher([self.page(["a"], "t1"), self.page(["b"], "t1"), self.page(["c"], "t2")])
        r = ted.iterate("20260801", 1, max_pages=5, fetch=f)
        self.assertEqual((r["stav"], r["dovod"], r["stran"]), ("neuplne", "opakovany_token", 2))

    def test_duplicates_counted_and_dropped(self):
        f = self.fetcher([self.page(["a", "b"], "t1", total=3), self.page(["b", "c"], None, total=3)])
        r = ted.iterate("20260801", 2, max_pages=5, fetch=f)
        self.assertEqual(([x["publication-number"] for x in r["items"]], r["duplicity"], r["stav"]), (["a", "b", "c"], 1, "ok"))

    def test_complete_vs_short_of_total(self):
        r = ted.iterate("x", 2, max_pages=5, fetch=self.fetcher([self.page(["a", "b"], None, total=2)]))
        self.assertEqual((r["stav"], r["dalsi_token"]), ("ok", None))
        r = ted.iterate("x", 2, max_pages=5, fetch=self.fetcher([self.page(["a", "b"], None, total=9)]))
        self.assertEqual((r["stav"], r["dovod"]), ("neuplne", "menej_nez_total"))

    def test_timed_out(self):
        r = ted.iterate("x", 2, max_pages=5, fetch=self.fetcher([self.page(["a"], "t1", timed=True)]))
        self.assertEqual((r["stav"], r["dovod"]), ("neuplne", "timedOut"))

    def test_empty_page_stops(self):
        f = self.fetcher([self.page([], "t1", total=0)]); r = ted.iterate("x", 2, max_pages=5, fetch=f)
        self.assertEqual((r["stran"], len(r["items"])), (1, 0))

class Beh(unittest.TestCase):
    """run(): produkčný zber cez iterate() + označenie čiastočného výsledku + ochrana findings."""
    P = staticmethod(Strankovanie.page)

    def fx(self, pages, boom_at=None):
        calls = []
        def f(tok):
            calls.append(tok)
            if boom_at is not None and len(calls) == boom_at: raise urllib.error.URLError("timeout")
            return pages[min(len(calls) - 1, len(pages) - 1)]
        f.calls = calls; return f

    def test_run_uses_iteration_and_fields(self):
        captured = []
        orig = ted.search; ted.search = lambda *a, **k: (captured.append(k), {"notices": [], "totalNoticeCount": 0})[1]
        try: ted.run("20260801", 5, 2)
        finally: ted.search = orig
        self.assertTrue(captured[0].get("iteration")); self.assertNotIn("page", captured[0])

    def test_partial_by_page_limit_flagged(self):
        r, _ = ted.run("x", 2, 2, fetch=self.fx([self.P(["a", "b"], "t1", 9), self.P(["c", "d"], "t2", 9), self.P(["e"], None, 9)]))
        self.assertEqual((r["pocet"], r["neuplne"], r["dovod_neuplnosti"], r["dalsi_token"], r["celkovo_dostupnych"]), (4, True, "limit_stran", "t2", 9))

    def test_complete_not_flagged(self):
        r, _ = ted.run("x", 2, 5, fetch=self.fx([self.P(["a", "b"], "t1", 3), self.P(["c"], None, 3)]))
        self.assertEqual((r["pocet"], r["neuplne"], r["dovod_neuplnosti"], r["chyba"]), (3, False, None, None))

    def test_error_on_next_page_keeps_earlier_and_flags(self):
        r, _ = ted.run("x", 2, 5, fetch=self.fx([self.P(["a", "b"], "t1", 9), self.P(["c"], None, 9)], boom_at=2))
        self.assertEqual(r["pocet"], 2); self.assertTrue(r["neuplne"]); self.assertEqual(r["dovod_neuplnosti"], "chyba_na_stranke_2")
        self.assertEqual(r["chyba"]["error"], "URLError")

    def test_timeout_repeated_token_duplicates_in_run(self):
        r, _ = ted.run("x", 2, 5, fetch=self.fx([self.P(["a"], "t1", 9, timed=True)]))
        self.assertTrue(r["neuplne"]); self.assertEqual(r["dovod_neuplnosti"], "timedOut")
        r, _ = ted.run("x", 1, 5, fetch=self.fx([self.P(["a"], "t1", 9), self.P(["b"], "t1", 9)]))
        self.assertEqual(r["dovod_neuplnosti"], "opakovany_token")
        r, _ = ted.run("x", 2, 5, fetch=self.fx([self.P(["a", "b"], "t1", 3), self.P(["b", "c"], None, 3)]))
        self.assertEqual((r["pocet"], r["duplicity"], r["neuplne"]), (3, 1, False))

    def test_should_overwrite_rules(self):
        good = {"pocet": 200, "chyba": None, "neuplne": False, "dovod_neuplnosti": None}
        self.assertEqual(ted.should_overwrite(good, (200, 1)), (True, "ok"))
        self.assertEqual(ted.should_overwrite({"pocet": 0, "chyba": {"http": 400}}, (200, 1))[0], False)
        self.assertEqual(ted.should_overwrite({"pocet": 50, "chyba": {"error": "x"}}, (200, 1)), (False, "novy_zber_zlyhal"))
        self.assertEqual(ted.should_overwrite({"pocet": 0, "chyba": None}, (200, 1)), (False, "novy_zber_prazdny"))
        self.assertEqual(ted.should_overwrite({"pocet": 100, "chyba": None}, (200, 1)), (False, "novy_zber_ma_menej_zaznamov"))
        self.assertTrue(ted.should_overwrite(good, None)[0])

    def test_unexpected_incompleteness_never_overwrites(self):
        for dovod in ("timedOut", "opakovany_token", "chyba_na_stranke_2", "menej_nez_total", "nieco_ine", None):
            for pocet in (200, 500):                                  # rovnaký aj vyšší počet
                for prev in ((200, 2, False), (200, 2, True), (200, 1, None), (200, 1)):
                    r = {"pocet": pocet, "chyba": None, "neuplne": True, "dovod_neuplnosti": dovod}
                    ok, why = ted.should_overwrite(r, prev)
                    self.assertFalse(ok, (dovod, pocet, prev)); self.assertTrue(why.startswith("neuplny_zber_"), why)

    def test_limit_stran_is_bounded_dataset_only(self):
        r = {"pocet": 200, "chyba": None, "neuplne": True, "dovod_neuplnosti": "limit_stran"}
        self.assertEqual(ted.should_overwrite(r, (200, 2, False)), (False, "obmedzeny_dataset_nenahradi_kompletny"))
        self.assertEqual(ted.should_overwrite(dict(r, pocet=900), (200, 2, False))[0], False)   # ani vyšší počet
        self.assertEqual(ted.should_overwrite(r, (200, 2, True)), (True, "ok"))                 # nahradí obmedzený
        self.assertEqual(ted.should_overwrite(r, (200, 1, None)), (True, "ok"))                 # legacy v1 (bez príznaku)
        self.assertEqual(ted.should_overwrite(r, (200, 1)), (True, "ok"))
        self.assertEqual(ted.should_overwrite(dict(r, pocet=100), (200, 2, True)), (False, "novy_zber_ma_menej_zaznamov"))
        self.assertEqual(ted.should_overwrite(r, None), (True, "bez_predchadzajuceho"))

    def test_existing_count_reads_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "n.json")
            with open(p, "w") as f: json.dump({"schema_verzia": 2, "neuplne": False, "notices": [{}, {}]}, f)
            self.assertEqual(ted._existing_count(p), (2, 2, False))
            with open(p, "w") as f: json.dump({"notices": [{}]}, f)
            self.assertEqual(ted._existing_count(p), (1, 1, None))
            self.assertIsNone(ted._existing_count(os.path.join(d, "nie.json")))

    def _main_with(self, res, prev_doc):
        """Spustí main() s podvrhnutým run(); vráti (obsahy pred/po, status, existuje rejected, stderr)."""
        import contextlib, io
        orig = ted.run; ted.run = lambda *a, **k: (res, {"raw": "novy"})
        try:
            with tempfile.TemporaryDirectory() as d:
                P = lambda n: os.path.join(d, n)
                with open(P("ted_notices.json"), "w") as f: json.dump(prev_doc, f)
                with open(P("ted_raw.json"), "w") as f: f.write('{"povodny": true}')
                before = (open(P("ted_notices.json")).read(), open(P("ted_raw.json")).read())
                with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                    ted.main([d, "5"])
                after = (open(P("ted_notices.json")).read(), open(P("ted_raw.json")).read())
                st = json.load(open(P("ted_status.json")))
                return before, after, st, os.path.exists(P("ted_notices.rejected.json")), err.getvalue()
        finally: ted.run = orig

    def test_main_rejected_keeps_notices_and_raw_and_records_reason(self):
        base = {"pocet": 3, "chyba": None, "neuplne": True, "celkovo_dostupnych": 9, "stran": 1, "duplicity": 0, "notices": [{"ted_id": "x"}]}
        prev = {"schema_verzia": 2, "neuplne": False, "notices": [{"ted_id": "1"}, {"ted_id": "2"}, {"ted_id": "3"}]}
        for dovod, exp in (("timedOut", "neuplny_zber_timedOut"), ("opakovany_token", "neuplny_zber_opakovany_token"),
                           ("chyba_na_stranke_2", "neuplny_zber_chyba_na_stranke_2"), ("limit_stran", "obmedzeny_dataset_nenahradi_kompletny")):
            before, after, st, rej, err = self._main_with(dict(base, dovod_neuplnosti=dovod), prev)
            self.assertEqual(before, after, dovod)                    # notices AJ raw nedotknuté
            self.assertFalse(st["prepisane"]); self.assertEqual(st["dovod"], exp); self.assertEqual(st["dovod_neuplnosti"], dovod)
            self.assertTrue(rej); self.assertIn("NEPREPISAL", err)

    def test_main_accepted_bounded_replaces_bounded(self):
        res = {"pocet": 3, "chyba": None, "neuplne": True, "dovod_neuplnosti": "limit_stran", "celkovo_dostupnych": 9,
               "stran": 1, "duplicity": 0, "notices": [{"ted_id": "n"}]}
        before, after, st, rej, err = self._main_with(res, {"schema_verzia": 2, "neuplne": True, "notices": [{}, {}, {}]})
        self.assertTrue(st["prepisane"]); self.assertNotEqual(before[0], after[0]); self.assertNotEqual(before[1], after[1])
        self.assertFalse(rej); self.assertTrue(st["neuplne"]); self.assertEqual(st["dovod_neuplnosti"], "limit_stran")
        self.assertTrue(json.loads(after[0])["neuplne"])               # výstup je transparentne označený


class Limity(unittest.TestCase):
    ENV = ("SKM_TED_LIMIT", "SKM_TED_MAX_PAGES", "SKM_TED_WINDOW_DAYS")
    def setUp(self):
        self.old = {k: os.environ.pop(k, None) for k in self.ENV}
    def tearDown(self):
        for k, v in self.old.items():
            os.environ.pop(k, None)
            if v is not None: os.environ[k] = v

    def test_defaults_250_20_window120(self):
        self.assertEqual(ted.effective_limits(), (250, 20, 120))
        self.assertLessEqual(250 * len(ted.FIELDS), 10000)               # limit polí na stránku

    def test_env_cli_precedence_and_caps(self):
        os.environ["SKM_TED_LIMIT"] = "100"; os.environ["SKM_TED_MAX_PAGES"] = "7"; os.environ["SKM_TED_WINDOW_DAYS"] = "30"
        self.assertEqual(ted.effective_limits(), (100, 7, 30))
        self.assertEqual(ted.effective_limits("50", "3"), (50, 3, 30))   # CLI má prednosť pred env
        self.assertEqual(ted.effective_limits("99999", None)[0], 250)    # strop API
        os.environ["SKM_TED_LIMIT"] = "abc"; os.environ["SKM_TED_MAX_PAGES"] = "-5"
        self.assertEqual(ted.effective_limits(), (250, 1, 30))           # neplatné -> predvolené, záporné -> minimum

    def test_cli_backward_compat_limit_only(self):
        seen = {}
        orig = ted.run
        ted.run = lambda **k: (seen.update(k), ({"pocet": 0, "chyba": {"x": 1}, "neuplne": True, "dovod_neuplnosti": "x", "celkovo_dostupnych": None,
                                                  "stran": 0, "duplicity": 0, "zber_cas_utc": "t", "notices": []}, None))[1]
        try:
            import contextlib, io
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ted.main([d, "50"])
        finally: ted.run = orig
        self.assertEqual((seen["limit"], seen["max_pages"]), (50, 20))

    def test_window_is_moving(self):
        import datetime as dt
        seen = {}
        orig = ted.run
        ted.run = lambda **k: (seen.update(k), ({"pocet": 0, "chyba": {"x": 1}, "neuplne": True, "dovod_neuplnosti": "x", "celkovo_dostupnych": None,
                                                  "stran": 0, "duplicity": 0, "zber_cas_utc": "t", "notices": []}, None))[1]
        try:
            import contextlib, io
            with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ted.main([d])
        finally: ted.run = orig
        self.assertEqual(seen["since"], (dt.date.today() - dt.timedelta(days=120)).strftime("%Y%m%d"))

class Simulacia(unittest.TestCase):
    """Offline simulácia plného zberu 3466 oznámení (14 strán × 250), prekročenia limitu a prerušenia."""
    TOTAL, LIM = 3466, 250
    NOW = __import__("datetime").datetime(2026, 12, 2, 6, 0, tzinfo=__import__("datetime").timezone.utc)

    def pages(self, total=None, dup_page=None):
        total = total or self.TOTAL; ids = list(range(500000, 500000 + total)); out = []
        for i in range(0, total, self.LIM):
            chunk = ids[i:i + self.LIM]
            items = [{"publication-number": "%d-2026" % n, "publication-date": "2026-08-%02d+02:00" % (4 + (n % 20))} for n in chunk]
            out.append(items)
        return out

    def fetcher(self, pages, total=None, boom_at=None, same_token_from=None):
        total = total or self.TOTAL; calls = []
        def f(tok):
            calls.append(tok); k = len(calls)
            if boom_at == k: raise urllib.error.URLError("prerušené")
            i = k - 1
            nxt = None if i >= len(pages) - 1 else "tok%d" % (k if same_token_from is None or k < same_token_from else same_token_from)
            return {"notices": pages[i], "totalNoticeCount": total, "iterationNextToken": nxt, "timedOut": False}
        f.calls = calls; return f

    def test_full_collection_3466_in_14_pages(self):
        f = self.fetcher(self.pages())
        r, _ = ted.run("20260804", self.LIM, 20, fetch=f, now=self.NOW)
        self.assertEqual((r["pocet"], r["stran"], r["duplicity"], r["celkovo_dostupnych"], r["neuplne"], r["dovod_neuplnosti"], r["chyba"]),
                         (3466, 14, 0, 3466, False, None, None))
        self.assertEqual((r["najstarsi_datum"], r["najnovsi_datum"]), ("2026-08-04", "2026-08-23"))
        self.assertEqual((r["okno_od"], r["okno_do"], r["zber_cas_utc"]), ("2026-08-04", "2026-12-02", "2026-12-02T06:00:00+00:00"))
        self.assertEqual(len(f.calls), 14); self.assertEqual(r["limit_na_stranu"], 250)
        self.assertTrue(ted.should_overwrite(r, (200, 2, True))[0]); self.assertTrue(ted.should_overwrite(r, None)[0])

    def test_page_limit_exceeded_marked_incomplete_and_never_replaces_complete(self):
        r, _ = ted.run("20260804", self.LIM, 10, fetch=self.fetcher(self.pages()), now=self.NOW)
        self.assertEqual((r["pocet"], r["stran"], r["neuplne"], r["dovod_neuplnosti"]), (2500, 10, True, "limit_stran"))
        self.assertTrue(r["dalsi_token"])
        self.assertEqual(ted.should_overwrite(r, (3466, 2, False)), (False, "obmedzeny_dataset_nenahradi_kompletny"))
        self.assertEqual(ted.should_overwrite(r, (200, 2, True)), (True, "ok"))

    def test_interrupted_collection_flagged_and_rejected(self):
        r, _ = ted.run("20260804", self.LIM, 20, fetch=self.fetcher(self.pages(), boom_at=8), now=self.NOW)
        self.assertEqual((r["pocet"], r["neuplne"], r["dovod_neuplnosti"]), (1750, True, "chyba_na_stranke_8")); self.assertTrue(r["chyba"])
        self.assertEqual(ted.should_overwrite(r, (3466, 2, False)), (False, "novy_zber_zlyhal"))

    def test_repeated_token_in_long_run(self):
        r, _ = ted.run("20260804", self.LIM, 20, fetch=self.fetcher(self.pages(), same_token_from=5), now=self.NOW)
        self.assertEqual((r["neuplne"], r["dovod_neuplnosti"]), (True, "opakovany_token"))
        self.assertFalse(ted.should_overwrite(r, (3466, 2, False))[0]); self.assertFalse(ted.should_overwrite(r, (10, 2, True))[0])

    def test_complete_smaller_after_window_shift_is_accepted(self):
        pages = self.pages(total=3300)
        r, _ = ted.run("20260805", self.LIM, 20, fetch=self.fetcher(pages, total=3300), now=self.NOW)
        self.assertEqual((r["pocet"], r["neuplne"]), (3300, False))
        self.assertEqual(ted.should_overwrite(r, (3466, 2, False)), (True, "ok_kompletny"))       # staré dni vypadli z okna
        short = dict(r, pocet=3000, neuplne=True, dovod_neuplnosti="menej_nez_total")
        self.assertFalse(ted.should_overwrite(short, (3466, 2, False))[0])

    def test_data_quality_metrics(self):
        sp2 = importlib.util.spec_from_file_location("dq_t", os.path.join(ROOT, "tools", "data_quality.py"))
        dq = importlib.util.module_from_spec(sp2); sp2.loader.exec_module(dq)
        r, _ = ted.run("20260804", self.LIM, 10, fetch=self.fetcher(self.pages()), now=self.NOW)
        with tempfile.TemporaryDirectory() as d:
            for n, doc in (("ted_notices.json", r), ("ted_status.json", {"prepisane": True, "dovod": "ok", "cas_pokusu_utc": r["zber_cas_utc"]})):
                with open(os.path.join(d, n), "w") as f: json.dump(doc, f)
            m = dq.compute({"items": [], "updated": "2026-12-02", "firmy": {}}, d)["metriky"]
        self.assertEqual((m["ted_pokrytie"]["hodnota"], m["ted_pokrytie_dotazu_pct"]["hodnota"]), (2500, 72.1))
        self.assertEqual((m["ted_pokrytie_dotazu_pct"]["numerator"], m["ted_pokrytie_dotazu_pct"]["denominator"]), (2500, 3466))
        self.assertEqual(m["ted_uplnost"]["hodnota"], "neuplne"); self.assertIn("limit_stran", m["ted_uplnost"]["method"])
        self.assertEqual(m["ted_casove_pokrytie"]["hodnota"], "2026-08-04 – 2026-08-23"); self.assertIn("2026-08-04 – 2026-12-02", m["ted_casove_pokrytie"]["rozsah_dat"])
        self.assertEqual(m["ted_posledny_uspesny_zber"]["hodnota"], "2026-12-02T06:00:00+00:00")

    def test_data_quality_old_output_is_none_not_zero(self):
        sp2 = importlib.util.spec_from_file_location("dq_t2", os.path.join(ROOT, "tools", "data_quality.py"))
        dq = importlib.util.module_from_spec(sp2); sp2.loader.exec_module(dq)
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ted_notices.json"), "w") as f: json.dump({"pocet": 200, "chyba": None, "notices": []}, f)
            m = dq.compute({"items": [], "updated": "2026-12-02", "firmy": {}}, d)["metriky"]
        self.assertIsNone(m["ted_pokrytie_dotazu_pct"]["hodnota"]); self.assertIsNone(m["ted_uplnost"]["hodnota"])
        self.assertIsNone(m["ted_casove_pokrytie"]["hodnota"]); self.assertEqual(m["ted_pokrytie"]["hodnota"], 200)

class Probe(unittest.TestCase):
    def test_refuses_dir_inside_repos(self):
        called = []
        orig = ted.search; ted.search = lambda *a, **k: called.append(1)
        try:
            self.assertEqual(ted.probe(os.path.join(ROOT, "tmp_probe_nesmie_vzniknut")), 2)
        finally: ted.search = orig
        self.assertFalse(called); self.assertFalse(os.path.exists(os.path.join(ROOT, "tmp_probe_nesmie_vzniknut")))

    def test_http_error_single_attempt(self):
        calls = []
        def boom(*a, **k):
            calls.append(1); raise urllib.error.HTTPError("u", 400, "Bad Request", {}, None)
        orig = ted.search; ted.search = boom
        try:
            with tempfile.TemporaryDirectory() as d: self.assertEqual(ted.probe(d), 1)
        finally: ted.search = orig
        self.assertEqual(len(calls), 1)

    def test_payload_has_fields_and_pagination(self):
        captured = {}
        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s): return b'{"notices": []}'
        orig = ted.urllib.request.urlopen
        ted.urllib.request.urlopen = lambda req, timeout=0: (captured.clear(), captured.update(json.loads(req.data)), R())[2]
        try:
            ted.search("20260801", 5, 1, notice_type="can-standard"); a = dict(captured)
            ted.search("20260801", 5, token="TOK"); b = dict(captured)
            ted.search("20260801", 5, iteration=True); c = dict(captured)
        finally: ted.urllib.request.urlopen = orig
        self.assertEqual(a["fields"], ted.FIELDS); self.assertEqual(a["page"], 1); self.assertNotIn("iterationNextToken", a)
        self.assertEqual((b["paginationMode"], b["iterationNextToken"]), ("ITERATION", "TOK")); self.assertNotIn("page", b)
        self.assertEqual(c["paginationMode"], "ITERATION"); self.assertNotIn("iterationNextToken", c); self.assertNotIn("page", c)

class Json(unittest.TestCase):
    def test_output_json_serializable(self):
        s = json.dumps(ted.parse_notice(notice()), ensure_ascii=False); self.assertIn("7356.17", s)

if __name__ == "__main__":
    unittest.main(verbosity=1)
