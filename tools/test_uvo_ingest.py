#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/uvo_ingest.py. Syntetická vzorka podľa OVERENEJ štruktúry Vestníka (žiadne reálne dáta v repozitári).
Spustenie: python3 tools/test_uvo_ingest.py"""
import os, sys, io, json, unittest, importlib.util, contextlib
import socket as _socket
NET = []
def _blocked(*a, **k): NET.append(1); raise OSError("SIEŤ ZABLOKOVANÁ testom")
for _n in ("connect", "connect_ex"): setattr(_socket.socket, _n, _blocked)
_socket.create_connection = _blocked; _socket.getaddrinfo = _blocked
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
_sp = importlib.util.spec_from_file_location("uvo_ingest_t", os.path.join(ROOT, "engine", "uvo_ingest.py"))
U = importlib.util.module_from_spec(_sp); sys.modules["uvo_ingest_t"] = U; _sp.loader.exec_module(U)


def N(key, value=None, *kids):
    d = {"key": key, "label": key, "lang": {}}
    if value is not None: d["value"] = value
    if kids: d["components"] = list(kids)
    return d


def org(oid, name, cin, country="SVK", tin="2020000000"):
    kids = ([N("DL-Context-Org", oid)] if oid else []) + [N("GR-Company", None, N("BT-500-Organization-Company", name), N("BT-501-Organization-Company-CIN", cin), N("BT-501-Organization-Company-TIN", tin)),
                                                           N("GR-Company-Address", None, N("BT-514-Organization-Company", country), N("BT-507-Organization-Company", "SK010"))]
    return N("GR-Organisations_panel", None, *kids)


def money(base, v, cur="EUR"): return N(base + "_currencyWrapper", None, N(base + "_value", v), N(base + "_currency", cur))


def notice(tenders=1, orgs=None, lots=None, tpa_orgs=("ORG-0003",), tender_tpa=None, ten_refs=None, crz="https://www.crz.gov.sk/zmluva/12835779/", est="656 748.80", extra_meta=()):
    orgs = orgs if orgs is not None else [org("ORG-0001", "Úrad", "31797903"), org("ORG-0002", "Kupujúci a.s.", "36603350"), org(None, "Dodávateľ s.r.o.", "46410759")]
    lots = lots if lots is not None else [N("GR-Lot_well", None, N("DL-Context-Lot", "LOT-0001"), N("BT-21-Lot", "Časť 1"), N("BT-262-Lot", "33161000"), N("BT-263-Lot", ["33169000", "33140000"]), money("BT-27-Lot", est))]
    tender_tpa = tender_tpa or ["TPA-%04d" % (i + 1) for i in range(tenders)]
    ten_refs = ten_refs or ["TEN-%04d" % (i + 1) for i in range(tenders)]
    meta = [N("DL-Metadata-Partner", "Kupujúci a.s. (ID: 45425)"), N("DL-Metadata-Order", "Zákazka (ID: 55883)"), N("BT-02-notice", "can-standard"), N("BT-03-notice", "result"),
            N("BT-04-notice", "25bb4fee-60c1-4210-8d73-852139992cb4"), N("BT-701-notice", "58573ffc-ef84-47c7-8a05-815ce17015f0"), N("BT-757-notice", "01")] + list(extra_meta)
    return {"name": "Oznámenie o výsledku verejného obstarávania (D24)", "id": 1, "components": [
        N("metadataWrapper", None, *meta),
        N("tabs", None,
          N("GR-Organisations-Section", None, N("GR-Organisations", None, *orgs)),
          N("GR-Buyer", None, N("OPT-300-Procedure-Buyer", "ORG-0002")),
          N("GR-Procedure", None, N("BT-21-Procedure", "Zákazka"), N("BT-105-Procedure", "open"), N("BT-262-Procedure", "33161000"), money("BT-27-Procedure", est)),
          N("groupsAndLots_well", None, *lots),
          N("GR-Result", None,
            N("GR-LotResult-Section", None, N("GR-LotResult_panel", None, N("BT-142-LotResult", "selec-w"), N("BT-13713-LotResult", "LOT-0001"),
                                              *[N("OPT-320-LotResult", r) for r in ten_refs],
                                              N("GR-LotResult-ReceivedSubmissions_panel", None, N("BT-760-LotResult", "tenders"), N("BT-759-LotResult", "4")),
                                              money("BT-710-LotResult", "***", "***"))),
            N("GR-TenderingParty-Section", None, *[N("GR-TenderingParty_panel", None, N("OPT-300-Tenderer", o)) for o in tpa_orgs]),
            N("GR-LotTender-Section", None, *[N("GR-LotTender_panel", None, N("BT-3201-Tender", "Ponuka %d" % (i + 1)), N("BT-13714-Tender", "LOT-0001"),
                                                N("OPT-310-Tender", tender_tpa[i]), money("BT-720-Tender", "274 256.00")) for i in range(tenders)]),
            N("GR-SettledContract-Section", None, *[N("GR-SettledContract_panel", None, N("BT-150-Contract", "Zmluva č. 1"), N("BT-145-Contract", "2026-10-01T00:00:00"),
                                                      N("BT-151-Contract", crz), N("BT-3202-Contract", "TEN-%04d" % (i + 1))) for i in range(tenders)])))]}


def item(tree, sub="1420037"): return {"iasProcessor": None, "submissionId": sub, "itemData": json.dumps(tree, ensure_ascii=False)}
def bulletin(*items, **kw): return json.dumps({"bulletinPublishDate": "2026-10-06T00:27:38.045682", "year": 2026, "number": 203, "bulletinItemList": list(items)}, ensure_ascii=False)
def one(tree=None, **kw):
    recs, rep = U.parse_bulletin(bulletin(item(tree or notice(**kw)))); return recs[0], rep


class TStructure(unittest.TestCase):
    def test_identifiers_provenance_and_exact_values(self):
        r, rep = one(); self.assertEqual(rep["zaznamov"], 1)
        self.assertEqual((r["notice_id"], r["postup_id"], r["verzia"], r["typ_oznamenia"], r["typ_formulara"]), ("58573ffc-ef84-47c7-8a05-815ce17015f0", "25bb4fee-60c1-4210-8d73-852139992cb4", "01", "can-standard", "result"))
        self.assertEqual((r["uvo_partner_id"], r["uvo_zakazka_id"], r["submission_id"], r["datum_vestnika"]), ("45425", "55883", "1420037", "2026-10-06"))
        self.assertEqual(r["postup"]["predpokladana_hodnota"], {"hodnota": "656748.80", "mena": "EUR", "hodnota_raw": "656 748.80"})
        self.assertEqual(r["postup"]["druh_postupu"], "open"); self.assertEqual(r["casti"][0]["cpv_doplnkove"], ["33169000", "33140000"])
        p = r["proveniencia"]; self.assertEqual((len(p["vestnik_sha256"]), len(p["polozka_sha256"]), p["vestnik_cislo"]), (64, 64, 203))
        self.assertIsNone(p["vestnik_url"])      # bez download id sa URL nevymýšľa
        recs, rep = U.parse_bulletin(bulletin(item(notice())), download_id="5e3e5c20-7713-4225-8b81-47c236e37c11")
        self.assertTrue(rep["vestnik"]["url"].endswith("5e3e5c20-7713-4225-8b81-47c236e37c11"))
        self.assertIsNone(U.parse_bulletin(bulletin(item(notice())), download_id="../x")[1]["vestnik"]["url"])
        self.assertNotIn("tender_id_publikovane_zdrojom", json.dumps(r))     # TED publication-number a dátum zverejnenia oznámenia zdroj neposkytuje
        self.assertNotIn("publication-number", json.dumps(r))

    def test_money_missing_masked_invalid_never_zero(self):
        n = U._num
        self.assertEqual(n("656 748.80"), U.Decimal("656748.80")); self.assertEqual(n("1 000"), U.Decimal("1000")); self.assertEqual(n(274256), U.Decimal("274256"))
        self.assertEqual(n(0.1), U.Decimal("0.1")); self.assertIsNone(n(True)); self.assertIsNone(n("***")); self.assertIsNone(n("1,5")); self.assertIsNone(n("")); self.assertIsNone(n(None))
        self.assertIsNone(U._money({"components": []}, "BT-27-Lot"))                      # chýba != 0
        m = U._money(N("x", None, N("a_value", "***"), N("a_currency", "***")), "a"); self.assertEqual((m["hodnota"], m.get("nezverejnene"), m.get("neplatna")), (None, True, None))
        m = U._money(N("x", None, N("a_value", "1,5"), N("a_currency", "EUR")), "a"); self.assertEqual((m["hodnota"], m.get("neplatna")), (None, True))
        r, rep = one(); self.assertEqual(rep["nezverejnena_hodnota"], 1); self.assertNotIn("neplatna_suma", rep)

    def test_org_ids_explicit_vs_positional_and_roles(self):
        r, rep = one(); self.assertEqual((r["obstaravatel"]["nazov"], r["obstaravatel"]["id_zdroj"], r["obstaravatel"]["ico_sk"]), ("Kupujúci a.s.", "explicitne", "36603350"))
        t = r["vysledok"]["ponuky"][0]; h = t["ponukatelia_hypoteza"][0]
        self.assertEqual((h["nazov"], h["id_zdroj"], h["ico_sk"], h["istota"]), ("Dodávateľ s.r.o.", "poradie", "46410759", "hypoteza_poradie"))
        self.assertNotIn("ponukatelia", t)                                      # potvrdené pole 'ponukatelia' neexistuje: žiadna väzba nie je potvrdená uzlom
        self.assertEqual(r["poskytovatel_sluzieb"], None); self.assertIsNone(r["obstaravatel_hypoteza"])
        self.assertEqual((r["kluce_prepojenia"]["obstaravatel_ico"], r["kluce_prepojenia"]["obstaravatel_ico_hypoteza"], r["kluce_prepojenia"]["ponukatelia_ico_hypoteza"]), ("36603350", None, ["46410759"]))
        self.assertNotIn("ponukatelia_ico", r["kluce_prepojenia"])
        r2, _ = one(orgs=[org(None, "Úrad", "31797903"), org(None, "Kupujúci a.s.", "36603350"), org(None, "Dodávateľ s.r.o.", "46410759")])    # bez explicitných ID
        self.assertIsNone(r2["obstaravatel"]); self.assertEqual((r2["obstaravatel_hypoteza"]["nazov"], r2["obstaravatel_hypoteza"]["istota"]), ("Kupujúci a.s.", "hypoteza_poradie"))
        self.assertEqual((r2["kluce_prepojenia"]["obstaravatel_ico"], r2["kluce_prepojenia"]["obstaravatel_ico_hypoteza"]), (None, "36603350"))
        _, rep = one(orgs=[org("ORG-0009", "A", "1"), org("ORG-0002", "B", "2"), org(None, "C", "3")]); self.assertEqual(rep["org_id_nezhoda_s_poradim"], 1)

    def test_lot_ids_not_inferred_from_position(self):
        r, rep = one(lots=[N("GR-Lot_well", None, N("BT-21-Lot", "bez id")), N("GR-Lot_well", None, N("DL-Context-Lot", "LOT-0001"), N("BT-21-Lot", "ex"))])
        self.assertEqual([(l["lot_id"], l["id_zdroj"]) for l in r["casti"]], [(None, None), ("LOT-0001", "explicitne")]); self.assertEqual(rep["lot_id_nezhoda_s_poradim"], 1)

    def test_foreign_registration_number_is_not_slovak_ico(self):
        self.assertEqual((U._ico_sk("123", "SVK"), U._ico_sk("04402618", "CZE"), U._ico_sk("abc", "SVK"), U._ico_sk(None, "SVK"), U._ico_sk("123456789", "SVK")), ("00000123", None, None, None, None))

    def test_tender_party_links_and_contract_crz_id(self):
        r, _ = one(tenders=2, tpa_orgs=("ORG-0003", "ORG-0003"), tender_tpa=["TPA-0001", "TPA-0002"])
        v = r["vysledok"]; self.assertEqual([t["tpa_ref"] for t in v["ponuky"]], ["TPA-0001", "TPA-0002"])
        self.assertEqual(v["casti"][0]["ponuky_ref_raw"], ["TEN-0001", "TEN-0002"]); self.assertEqual(v["casti"][0]["ponuky_hypoteza"], ["TEN-0001", "TEN-0002"])
        self.assertEqual(v["zmluvy"][0]["tender_refs_raw"], ["TEN-0001"]); self.assertEqual(v["zmluvy"][0]["tender_refs_hypoteza"], ["TEN-0001"]); self.assertNotIn("tender_refs", v["zmluvy"][0]); self.assertEqual(v["zmluvy"][0]["crz_id"], "12835779"); self.assertEqual(v["zmluvy"][0]["datum_uzavretia"], "2026-10-01")
        self.assertEqual((v["casti"][0]["pocet_ponuk"], v["casti"][0]["vyber_stav"]), (4, "selec-w")); self.assertEqual(r["kluce_prepojenia"]["crz_id"], ["12835779"])
        self.assertEqual(U._crz_id("https://example.com/crz.gov.sk.evil/zmluva/1"), None)

    def test_non_contiguous_party_numbering_disables_links_no_false_link(self):
        r, rep = one(tenders=2, tpa_orgs=("ORG-0003", "ORG-0004"), tender_tpa=["TPA-0001", "TPA-0004"], orgs=[org("ORG-0001", "U", "1"), org("ORG-0002", "K", "2"), org(None, "D1", "3"), org(None, "D2", "4")])
        self.assertEqual(rep["poradove_tpa_nespolahlive"], 1); self.assertTrue(all(t["ponukatelia_hypoteza"] == [] for t in r["vysledok"]["ponuky"])); self.assertTrue(r["upozornenia"])
        self.assertEqual(r["kluce_prepojenia"]["ponukatelia_ico_hypoteza"], [])             # ani TPA-0001 sa nespojí (rodina väzieb je vypnutá)

    def test_ten_refs_outside_range_disable_result_links(self):
        r, rep = one(tenders=1, ten_refs=["TEN-0005"]); self.assertEqual(rep["poradove_ten_nespolahlive"], 1)
        c = r["vysledok"]["casti"][0]; self.assertEqual((c["ponuky_ref_raw"], c["ponuky_hypoteza"]), (["TEN-0005"], []))        # surová referencia ostáva, väzba sa nevytvorí

    def test_summary_report_national_keys(self):
        tree = {"name": "Súhrnná správa", "id": 2, "components": [N("metadataWrapper", None, N("verziaSubmission", "01")), N("hlavickaFormulara", None, N("evidencneCisloZnackaOznamenia", "SS6-2026"), N("obdobie", None, N("polrok", "2Polrok"), N("rok", 2025))),
            N("identifikacneUdajeVerejnehoObstaravatela", None, N("uradnyNazov", "Obec"), N("ico", "306100"), N("stat", "SVK")),
            N("informacieOZakazkach", None, N("zadanieZakazkyDatagrid", None, N("zadanieZakazky", None, N("externeIdZakazky", "DF/1"), N("nazovZakazky", "Koše"), N("pocetPrijatychPonuk", "3"),
              N("zmluvyDatagrid", None, N("zmluva", None, N("identifikatorZmluvy", "DF/1"), N("datumUzavretiaZmluvy", "2025-08-27T00:00:00"), N("odkazNaZverejnenuZmluvu", "https://www.crz.gov.sk/zmluva/777/"),
                N("hodnotaKtoraSaBralaDoUvahyBezDph", "891.46"), N("mena", "EUR"),
                N("identifikaciaDodavatelaDodavatelov", None, N("identifikaciaDodavatela", None, N("uradnyNazovDodavatel", "Petona"), N("icoDodavatel", "04402618"), N("statDodavatel", "CZE"))))))))]}
        recs, _ = U.parse_bulletin(bulletin(item(tree, "9"))); r = recs[0]
        self.assertEqual((r["druh"], r["obstaravatel"]["ico_sk"], r["obdobie"]), ("suhrnna_sprava", "00306100", {"rok": "2025", "polrok": "2Polrok"}))
        z = r["zakazky"][0]; self.assertEqual((z["pocet_ponuk"], z["zmluvy"][0]["crz_id"], z["zmluvy"][0]["hodnota_bez_dph"]["hodnota"]), (3, "777", "891.46"))
        self.assertEqual((z["zmluvy"][0]["dodavatelia"][0]["ico_sk"], z["zmluvy"][0]["dodavatelia"][0]["ico_raw"]), (None, "04402618"))


class TRobustness(unittest.TestCase):
    def test_xml_items_counted_not_parsed(self):
        xml = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "boom">]><SetData><typ>Informácia o lehote</typ></SetData>'
        recs, rep = U.parse_bulletin(bulletin({"iasProcessor": None, "submissionId": None, "itemData": xml}, item(notice())))
        self.assertEqual((len(recs), rep["xml_sppinfo_nespracovane"], rep["polozok"]), (1, 1, 2)); self.assertIn("XML SppInfo: Informácia o lehote", rep["typy"])

    def test_bad_items_never_crash_and_are_counted(self):
        bad = [{"submissionId": "1", "itemData": "{nie json"}, {"submissionId": "2", "itemData": {"as": "object"}}, {"submissionId": "3", "itemData": "[1,2]"}, "text", {"submissionId": "4", "itemData": json.dumps({"components": "x"})}]
        recs, rep = U.parse_bulletin(json.dumps({"bulletinPublishDate": "2026-10-06T00:00:00", "year": 2026, "number": 1, "bulletinItemList": bad + [item(notice(), "5")]}))
        self.assertEqual(len(recs), 1); self.assertEqual(rep["polozok"], 6); self.assertEqual(rep["odmietnute_neplatny_json"], 1)
        self.assertEqual(rep["odmietnute_neplatne"] + rep["odmietnute_neplatny_json"] + rep["odmietnute_neznama_struktura"], 5)

    def test_limits_and_depth(self):
        with self.assertRaises(U.UvoError): U.parse_bulletin("not json")
        with self.assertRaises(U.UvoError): U.parse_bulletin(json.dumps({"x": 1}))
        old = U.MAX_BYTES; U.MAX_BYTES = 10
        try:
            with self.assertRaises(U.UvoError): U.parse_bulletin(bulletin(item(notice())))
        finally: U.MAX_BYTES = old
        deep = N("a"); cur = deep
        for _ in range(U.MAX_DEPTH + 5): nxt = N("a"); cur["components"] = [nxt]; cur = nxt
        recs, rep = U.parse_bulletin(bulletin(item({"name": "x", "components": [deep]}, "7")))
        self.assertEqual((len(recs), rep.get("odmietnute_hlbka")), (0, 1))

    def test_duplicates_and_conflicts_are_counted_first_kept(self):
        a, b = notice(), notice(est="1 000")
        recs, rep = U.parse_bulletin(bulletin(item(a, "1"), item(a, "1"), item(b, "1")))
        self.assertEqual((len(recs), rep["duplicity_submission_id"], rep["konfliktne_duplicity"]), (1, 2, 1))
        self.assertEqual(recs[0]["postup"]["predpokladana_hodnota"]["hodnota"], "656748.80")
        _, rep = U.parse_bulletin(bulletin(item(a, "1"), item(a, "2"))); self.assertEqual(rep["duplicity_notice_id_verzia"], 1)

    def test_idempotent_and_deterministic(self):
        raw = bulletin(item(notice(tenders=2, tpa_orgs=("ORG-0003",) * 2, tender_tpa=["TPA-0001", "TPA-0002"])))
        self.assertEqual(U.parse_bulletin(raw), U.parse_bulletin(raw))

    def test_cli_refuses_output_inside_repo_and_writes_outside(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            src = os.path.join(d, "v.json"); open(src, "w", encoding="utf-8").write(bulletin(item(notice())))
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()): U.main([src, "--out", os.path.join(ROOT, "x.json")])
            self.assertEqual(U.main([src, "--out", os.path.join(d, "o.json")]), 0); self.assertEqual(len(json.load(open(os.path.join(d, "o.json"), encoding="utf-8"))), 1)


class TQuality(unittest.TestCase):
    def test_fill_rates_have_explicit_denominators_and_linking_potential(self):
        n2 = notice(); n2["components"][0]["components"] = [c for c in n2["components"][0]["components"] if c["key"] != "BT-04-notice"]
        n2["components"][0]["components"] = [c if c["key"] != "BT-701-notice" else N("BT-701-notice", "other-uuid") for c in n2["components"][0]["components"]]
        recs, rep = U.parse_bulletin(bulletin(item(notice(), "1"), item(n2, "2"), item({"name": "Oznámenie o vyhlásení verejného obstarávania (D24)", "components": [N("metadataWrapper", None, N("BT-701-notice", "u3"))]}, "3")))
        q = U.quality(recs, rep); f = q["vyplnenost"]
        self.assertEqual((q["zaznamov"], q["oznamenia_eforms"], q["s_vysledkom"], q["unikatne_notice_id"], q["unikatne_postup_id"]), (3, 3, 2, 3, 1))
        self.assertEqual((f["postup_id"]["cislo"], f["postup_id"]["z"]), (1, 3))
        self.assertEqual((f["obstaravatel_ico_sk_potvrdene"]["cislo"], f["zmluvy_s_crz_id"]["cislo"], f["zmluvy_s_crz_id"]["z"]), (2, 2, 2))
        self.assertEqual((q["prepojenie"]["unikatnych_crz_id"], q["prepojenie"]["postup_id_pre_ted"]["cislo"]), (1, 1))
        self.assertEqual(q["integrita"]["meny"], {"EUR": 6}); self.assertEqual(q["integrita"]["hodnoty"]["nezverejnene"], 2); self.assertNotIn("zaporne", q["integrita"]["hodnoty"])
        self.assertIsNone(U.quality([])["vyplnenost"]["notice_id"]["podiel"])         # prázdne = None, nie 0 %

    def test_missing_value_is_not_zero_in_record(self):
        r, _ = one(est="***"); self.assertIsNone(r["postup"]["predpokladana_hodnota"]["hodnota"]); self.assertTrue(r["postup"]["predpokladana_hodnota"]["nezverejnene"])


class TCatalog(unittest.TestCase):
    ROW = lambda self, t="Vestník 203/2026", dl="https://data.slovensko.sk/download?id=5e3e5c20-7713-4225-8b81-47c236e37c11", d="https://data.gov.sk/set/ffcacd8c-8eb8-4d31-909f-92bc3d6b9b54", iss="2026-10-08T08:22:22Z": {
        "d": {"type": "uri", "value": d}, "t": {"type": "literal", "value": t}, "iss": {"value": iss}, "mod": {"value": "2026-10-08T08:28:11Z"}, "dl": {"type": "uri", "value": dl}}

    def test_query_uses_verified_publisher_and_is_bounded(self):
        q = U.catalog_query(10 ** 9); self.assertIn("<https://data.gov.sk/id/legal-subject/31797903>", q); self.assertIn("LIMIT 2000", q)
        for k in ("dcat:Dataset", "dct:title", "dct:publisher", "dct:issued", "dct:modified", "dcat:distribution", "dcat:downloadURL"): self.assertIn(k, q)
        with self.assertRaises(U.UvoError): U.catalog_query(5, publisher="https://evil.example/x> } DROP")

    def test_parse_catalog_validates_rows_and_separates_catalog_date(self):
        rows = [self.ROW(), self.ROW(t="Iný dataset"), self.ROW(dl="https://evil.example/download?id=5e3e5c20-7713-4225-8b81-47c236e37c11"), self.ROW(d="https://evil.example/set/1"),
                self.ROW(), self.ROW(t="Vestník 5/2026", dl="https://data.slovensko.sk/download?id=11111111-2222-3333-4444-555555555555")]
        out, bad = U.parse_catalog({"results": {"bindings": rows}})
        self.assertEqual((len(out), bad), (2, 4)); self.assertEqual((out[0]["rok"], out[0]["cislo"], out[0]["katalogizovane"], out[0]["download_id"]), (2026, 203, "2026-10-08T08:22:22Z", "5e3e5c20-7713-4225-8b81-47c236e37c11"))
        with self.assertRaises(U.UvoError): U.parse_catalog({"x": 1})

    def test_list_bulletins_single_get_with_query_param_and_accept_header(self):
        calls = []
        def fetch(url, hdr): calls.append((url, hdr)); return json.dumps({"results": {"bindings": [self.ROW()]}}).encode()
        out, bad = U.list_bulletins(fetch=fetch)
        self.assertEqual((len(calls), len(out), bad), (1, 1, 0)); self.assertTrue(calls[0][0].startswith("https://data.slovensko.sk/api/sparql?query="))
        self.assertEqual(calls[0][1], {"Accept": "application/sparql-results+json"})
        with self.assertRaises(U.UvoError): U.list_bulletins(fetch=lambda u, h: b"<html>SPA</html>")             # /sparql (web aplikácia) nie je strojové rozhranie
        with self.assertRaises(U.UvoError): U.list_bulletins(fetch=lambda u, h: b"x" * (U.CATALOG_MAX_BYTES + 1))

    def test_bulletin_date_vs_catalog_date_in_provenance(self):
        k = {"katalogizovane": "2026-10-08T08:22:22Z", "upravene": "2026-10-08T08:28:11Z"}
        _, rep = U.parse_bulletin(bulletin(item(notice())), katalog=k)
        self.assertEqual((rep["vestnik"]["datum"], rep["vestnik"]["katalogizovane"]), ("2026-10-06", "2026-10-08T08:22:22Z"))

    def test_referential_integrity_counters_and_zero_values(self):
        _, rep = one(tenders=2, tpa_orgs=("ORG-0003", "ORG-0003"), tender_tpa=["TPA-0001", "TPA-0002"])
        self.assertEqual((rep["ref_cast_spolu"], rep["ref_cast_ok"], rep["ref_ten_spolu"], rep["ref_ten_v_rozsahu_poradia"]), (3, 3, 4, 4))
        self.assertEqual((rep["ref_org_explicitne"], rep["ref_org_len_poradie"]), (1, 2))       # kupujúci explicitne; 2 odkazy na ponukateľa len podľa poradia
        _, rep = one(lots=[N("GR-Lot_well", None, N("BT-21-Lot", "bez id"))]); self.assertEqual((rep["ref_cast_spolu"], rep.get("ref_cast_ok", 0), rep["nezistena_vazba_cast"]), (2, 0, 2))
        r, _ = one(est="0"); self.assertEqual(r["postup"]["predpokladana_hodnota"]["hodnota"], "0"); self.assertEqual(U.quality([r])["integrita"]["hodnoty"]["nulove"], 2)


class ZZNoNetwork(unittest.TestCase):
    def test_no_network_attempts(self): self.assertEqual(NET, [])

if __name__ == "__main__":
    unittest.main(verbosity=1)
