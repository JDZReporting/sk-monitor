#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC
"""Offline testy engine/crz_ingest.py. Bez siete (falošný opener), bez zápisu do data/ a docs/.
Spustenie: python3 tools/test_crz_ingest.py   alebo   python3 engine/crz_ingest.py --selftest"""
import os, sys, io, json, gc, struct, zipfile, tempfile, unittest, warnings, importlib.util
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sp = importlib.util.spec_from_file_location("crz_ingest", os.path.join(ROOT, "engine", "crz_ingest.py"))
ci = importlib.util.module_from_spec(sp); sys.modules["crz_ingest"] = ci; sp.loader.exec_module(ci)

ALLOWED = {"id", "source", "title", "date", "category", "blok", "meta", "url", "stav", "suma", "dod", "overit", "popis",
           "first_seen", "last_seen", "dod_ico", "dod_ico_zdroj", "obj_ico", "suma_zmluvna", "zml_typ", "zml_cislo",
           "zml_cislo_ref", "zml_dodatky"}   # podmnožina ALLOWED_ITEM_FIELDS z tools/security_gate.py


def z(ID="100", **kw):
    f = {"nazov": "C/1", "ID": ID, "zs1": "Mesto Test", "zs2": "Dodavatel s.r.o.", "predmet": "Dodávka testu",
         "datum_ucinnost": "2026-12-02", "datum_platnost_do": "0000-00-00", "suma_zmluva": "1000.5", "suma_spolu": "1000.5",
         "id": "5", "rezort": "1", "datum_zverejnene": "2026-12-01 10:00:00", "ico": "00123456", "stav": "2", "typ": "1",
         "datum": "2026-11-30", "druh": "1", "ref": "", "uvo": "", "crzid": ID, "changelog": "", "chan": "2026-12-01 10:00:00",
         "internapozn": "TAJNE-INTERNE"}
    f.update(kw); drop = f.pop("_drop", ())
    body = "".join("<%s>%s</%s>" % (k, v, k) for k, v in f.items() if k not in drop)
    return "<zmluva>%s<prilohy><priloha><ID>9</ID><nazov>a</nazov></priloha></prilohy></zmluva>" % body


def xml(*zs): return ("<?xml version='1.0' encoding='utf-8'?><zmluvy>%s</zmluvy>" % "".join(zs)).encode("utf-8")
def mkzip(data, name="2026-12-01.xml"):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as f: f.writestr(name, data)
    return b.getvalue()
def recs(*zs): return ci.parse_xml(xml(*zs))


class FakeResp:
    def __init__(self, data, status=200, clen=True):
        self._d, self.status = data, status; self.headers = {"Content-Length": str(len(data))} if clen else {}
    def read(self, n=-1): return self._d
    def __enter__(self): return self
    def __exit__(self, *a): return False


class T(unittest.TestCase):
    def test_valid_export_mapping(self):
        items, sc, rep = ci.ingest(recs(z()), "2026-12-01")
        it = items[0]
        self.assertEqual((it["id"], it["source"], it["url"]), ("z-100", "zmluvy", "https://www.crz.gov.sk/zmluva/100/"))
        self.assertEqual((it["dod"], it["dod_ico"], it["zml_cislo"], it["zml_typ"]), ("Dodavatel s.r.o.", "00123456", "C/1", "Zmluva"))
        self.assertIn("Objednávateľ: Mesto Test", it["meta"]); self.assertEqual(it["date"], "2026-12-01")
        self.assertEqual(it["suma_zmluvna"], 1000.5); self.assertEqual(it["suma"], "1 000,50 €")
        self.assertEqual(rep["nove"], 1)

    def test_schema_compat_and_no_private_fields(self):
        items, sc, _ = ci.ingest(recs(z(uvo="https://www.uvo.gov.sk/vyhladavanie/vyhladavanie-zakaziek/detail/42")), "2026-12-01")
        self.assertTrue(set(items[0]) <= ALLOWED, set(items[0]) - ALLOWED)
        self.assertNotIn("TAJNE", json.dumps(items) + json.dumps(sc))       # internapozn sa nikam neukladá
        self.assertEqual(sc["100"]["uvo_id"], "42")
        # voči reálnej bráne: allowlist polí sa číta cez ast (security_gate.py sa pri importe sám spúšťa)
        import ast
        with open(os.path.join(HERE, "security_gate.py"), encoding="utf-8") as fh: src = fh.read()
        node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "ALLOWED_ITEM_FIELDS")
        gate = ast.literal_eval(node.value)
        self.assertTrue(set(items[0]) <= gate, set(items[0]) - gate)

    def test_corrupt_zip(self):
        with self.assertRaises(ci.IngestError): ci.extract_xml(b"PK\x03\x04garbage-not-a-zip")
        good = mkzip(xml(z())); bad = good[:len(good) // 2]
        with self.assertRaises(ci.IngestError): ci.extract_xml(bad)

    def test_zip_must_have_one_xml(self):
        with self.assertRaises(ci.IngestError): ci.extract_xml(mkzip(b"x", name="a.txt"))

    def test_invalid_xml_and_dtd(self):
        with self.assertRaises(ci.IngestError): ci.parse_xml(b"<zmluvy><zmluva></zmluvy>")
        with self.assertRaises(ci.IngestError): ci.parse_xml(b"<?xml version='1.0'?><!DOCTYPE zmluvy [<!ENTITY x SYSTEM 'file:///etc/passwd'>]><zmluvy>&x;</zmluvy>")
        with self.assertRaises(ci.IngestError): ci.parse_xml(b"<iny></iny>")

    def test_missing_fields(self):
        items, sc, rep = ci.ingest(recs(z("7", _drop=("ico", "ico1", "suma_spolu", "suma_zmluva", "ref", "uvo", "predmet"))), "2026-12-01")
        it = items[0]
        for f in ("dod_ico", "obj_ico", "suma_zmluvna", "zml_cislo_ref", "dod_ico_zdroj"): self.assertNotIn(f, it)
        self.assertEqual((it["suma"], it["title"]), ("", "C/1"))
        self.assertEqual(sc["7"]["dod_ico_stav"], "chyba"); self.assertEqual(sc["7"]["suma_celkom_stav"], "chyba")

    def test_zero_vs_missing_amount(self):
        items, sc, _ = ci.ingest(recs(z("1", suma_zmluva="0", suma_spolu="0"), z("2", _drop=("suma_spolu",)), z("3", suma_spolu="abc")), "2026-12-01")
        for it in items: self.assertNotIn("suma_zmluvna", it)       # nikdy 0 € ani vymyslená suma
        self.assertEqual([sc[i]["suma_celkom_stav"] for i in "123"], ["nula_v_exporte", "chyba", "neplatna"])

    def test_total_vs_original_amount(self):
        items, sc, _ = ci.ingest(recs(z("1", suma_zmluva="100", suma_spolu="250.25")), "2026-12-01")
        self.assertEqual(items[0]["suma_zmluvna"], 250.25); self.assertEqual(sc["1"]["suma_povodna"], "100")

    def test_ico_leading_zeros_and_validity(self):
        items, sc, _ = ci.ingest(recs(z("1", ico="00686832", ico1="00 316 733"), z("2", ico="1", ico1="SK12345678"), z("3", ico="123456")), "2026-12-01")
        self.assertEqual((items[0]["dod_ico"], items[0]["obj_ico"]), ("00686832", "00316733"))
        self.assertNotIn("dod_ico", items[1]); self.assertEqual(sc["2"]["dod_ico_stav"], "neplatne")
        self.assertEqual(items[2]["dod_ico"], "123456")                   # 6 číslic je platné, nepadduje sa

    def test_party_mapping(self):
        it = ci.ingest(recs(z(zs1="Kupujuci", zs2="Predavajuci", ico="11111111", ico1="22222222")), "2026-12-01")[0][0]
        self.assertEqual((it["dod"], it["dod_ico"], it["obj_ico"]), ("Predavajuci", "11111111", "22222222"))

    def test_zero_dates(self):
        _, sc, _ = ci.ingest(recs(z(datum_ucinnost="0000-00-00", datum_zverejnene="0000-00-00 00:00:00")), "2026-12-01")
        self.assertIsNone(sc["100"]["datum_ucinnost"])
        items, _, _ = ci.ingest(recs(z(datum_zverejnene="0000-00-00")), "2026-12-01"); self.assertEqual(items[0]["date"], "")

    def test_duplicates_within_export(self):
        items, sc, rep = ci.ingest(recs(z("5", predmet="prvy", chan="2026-12-01 09:00:00"), z("5", predmet="druhy", chan="2026-12-01 11:00:00"),
                                        z("6"), z("6")), "2026-12-01")
        self.assertEqual(len(items), 2); self.assertEqual(items[0]["title"], "prvy")      # deterministicky prvý výskyt
        self.assertEqual((rep["duplicity_v_exporte"], rep["konfliktne_duplicity"]), (2, 1))   # odlišná duplicita je evidovaná
        self.assertEqual(sc["5"]["konflikty"][0]["druh"], "odlisna_duplicita_v_exporte"); self.assertEqual(sc["6"]["konflikty"], [])

    def test_idempotent_rerun(self):
        r = recs(z("1"), z("2", druh="2"))
        a, sa, ra = ci.ingest(r, "2026-12-01", now_iso="T0")
        b, sb, rb = ci.ingest(r, "2026-12-01", existing_items=a, sidecar=sa, now_iso="T1")
        self.assertEqual(a, b); self.assertEqual(sa, sb)
        self.assertEqual((ra["nove"], rb["nove"], rb["nezmenene"], rb["aktualizacie"]), (2, 0, 2, 0))

    def test_update_existing_preserves_ids_and_first_seen(self):
        a, sa, _ = ci.ingest(recs(z("1", predmet="v1")), "2026-12-01", now_iso="2026-12-01T05:00:00+00:00")
        a[0]["zml_dodatky"] = [{"datum": "2026-12-01", "cislo": "Dodatok č.1", "cena": 5.0}]   # pole z HTML detailu
        b, sb, rb = ci.ingest(recs(z("1", predmet="v2", chan="2026-12-02 08:00:00")), "2026-12-02", existing_items=a, sidecar=sa, now_iso="X")
        self.assertEqual(rb["aktualizacie"], 1); self.assertEqual(len(b), 1)
        self.assertEqual((b[0]["id"], b[0]["title"], b[0]["first_seen"], b[0]["last_seen"]), ("z-1", "v2", "2026-12-01T05:00:00+00:00", "2026-12-02"))
        self.assertIn("zml_dodatky", b[0])

    def test_existing_unrelated_items_untouched(self):
        old = [{"id": "z-999", "source": "zmluvy", "title": "x", "dod_ico": "00000001", "first_seen": "A", "last_seen": "B"}]
        b, _, _ = ci.ingest(recs(z("1")), "2026-12-01", existing_items=old, now_iso="N")
        self.assertEqual(b[0], old[0]); self.assertEqual(len(b), 2)

    def test_dodatok_candidate_flag(self):
        _, sc, rep = ci.ingest(recs(z("1", druh="2"), z("2", typ="2")), "2026-12-01")
        self.assertTrue(sc["1"]["dodatok_kandidat"]); self.assertFalse(sc["2"]["dodatok_kandidat"])   # typ=2 NIE je dodatok
        self.assertEqual(ci.ingest(recs(z("2", typ="2")), "2026-12-01")[0][0]["zml_typ"], "Informácia o zmluve")

    def test_uvo_only_reliable_detail(self):
        _, sc, _ = ci.ingest(recs(z("1", uvo="Nepodlieha VO"), z("2", uvo="https://www.uvo.gov.sk/vyhladavanie-profilov/zakazky/1045")), "2026-12-01")
        self.assertIsNone(sc["1"]["uvo_id"]); self.assertIsNone(sc["2"]["uvo_id"])
        self.assertTrue(sc["1"]["uvo_raw_neprazdne"])

    def test_metrics(self):
        r = recs(z("1"), z("2", _drop=("ico",)), z("3", suma_spolu="0"))
        _, sc, _ = ci.ingest(r, "2026-12-01"); m = ci.quality_metrics(r, sc, "2026-12-01")
        self.assertEqual((m["unikatnych_id"], m["dod_ico_formalne_platne"]["numerator"], m["dod_ico_chyba"]["numerator"], m["suma_celkom_nula"]["numerator"]), (3, 2, 1, 1))

    def test_download_checks(self):
        lim = ci.RateLimiter(0, sleep=lambda s: None)
        good = mkzip(xml(z()))
        self.assertEqual(ci.download_export("2026-12-01", lim, lambda req, timeout: FakeResp(good)), good)
        with self.assertRaises(ci.IngestError): ci.download_export("2026-12-01", lim, lambda req, timeout: FakeResp(b"<html>", 200))
        with self.assertRaises(ci.IngestError): ci.download_export("2026-12-01", lim, lambda req, timeout: FakeResp(good, 503))
        def boom(req, timeout): raise TimeoutError()
        with self.assertRaises(ci.IngestError): ci.download_export("2026-12-01", lim, boom)
        with self.assertRaises(ValueError): ci.export_url("2026-13-40")

    def test_rate_limiter(self):
        t = [0.0]; slept = []
        lim = ci.RateLimiter(2.0, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
        lim.wait(); t[0] += 0.5; lim.wait(); lim.wait()
        self.assertEqual(slept, [1.5, 2.0])

    def test_run_end_to_end_offline(self):
        zb = mkzip(xml(z("1"), z("2")))
        with tempfile.TemporaryDirectory() as d:
            items, sc, rep = ci.run("2026-12-01", zip_bytes=zb, out_dir=d)
            self.assertEqual((len(items), rep["nove"], rep["metriky"]["unikatnych_id"]), (2, 2, 2))
            self.assertEqual(sorted(os.listdir(d)), ["crz_items_2026-12-01.json", "crz_sidecar_2026-12-01.json"])


    # ------------------------------------------------------------------ 02E: spevnenie
    def test_zip_member_count_limit(self):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as f:
            for i in range(ci.MAX_ZIP_MEMBERS + 1): f.writestr("f%d.txt" % i, "x")
            f.writestr("a.xml", xml(z()))
        with self.assertRaisesRegex(ci.IngestError, "členov"): ci.extract_xml(b.getvalue())

    def test_zip_declared_size_and_ratio_checked_before_decompression(self):
        old = ci.MAX_RATIO
        try:
            ci.MAX_RATIO = 2        # pomer reálneho XML je > 2 -> odmietnuté metaúdajmi, bez čítania obsahu
            with self.assertRaisesRegex(ci.IngestError, "kompresný pomer"): ci.extract_xml(mkzip(xml(z() * 50)))
        finally: ci.MAX_RATIO = old
        old = ci.MAX_XML_BYTES
        try:
            ci.MAX_XML_BYTES = 10
            with self.assertRaises(ci.IngestError): ci.extract_xml(mkzip(xml(z())))
        finally: ci.MAX_XML_BYTES = old
        calls = []
        real = zipfile.ZipFile.testzip
        zipfile.ZipFile.testzip = lambda self: calls.append(1) or real(self)
        try:
            ci.MAX_RATIO = 1
            with self.assertRaises(ci.IngestError): ci.extract_xml(mkzip(xml(z())))
        finally: zipfile.ZipFile.testzip = real; ci.MAX_RATIO = 100
        self.assertEqual(calls, [])        # testzip() sa nespustil pred kontrolou limitov

    def test_zip_path_traversal_and_encrypted(self):
        with self.assertRaises(ci.IngestError): ci.extract_xml(mkzip(xml(z()), name="../x.xml"))
        raw = bytearray(mkzip(xml(z())))
        i = raw.find(b"PK\x03\x04"); raw[i + 6] |= 1                      # príznak šifrovania v lokálnej hlavičke
        j = raw.find(b"PK\x01\x02"); raw[j + 8] |= 1                      # a v centrálnom adresári
        with self.assertRaises(ci.IngestError): ci.extract_xml(bytes(raw))

    def test_dtd_anywhere_and_case(self):
        pad = "<!-- " + "x" * 300000 + " -->"
        for bad in (pad + "<!DOCTYPE a>", "<!doctype a>", "<!ENTITY x 'y'>", "<!  ENTITY x 'y'>"):
            data = ("<?xml version='1.0' encoding='utf-8'?><zmluvy>%s</zmluvy>" % bad).encode()
            with self.assertRaisesRegex(ci.IngestError, "DTD"): ci.parse_xml(data)
        late = xml(z()).replace(b"</zmluvy>", b"<!DOCTYPE x [<!ENTITY a 'b'>]></zmluvy>")
        late = late.replace(b"<zmluva>", b"<!-- " + b"y" * 20000 + b" --><zmluva>", 1)
        with self.assertRaises(ci.IngestError): ci.parse_xml(late)

    def test_only_utf8_allowed(self):
        body = "<?xml version='1.0' encoding='%s'?><zmluvy></zmluvy>"
        with self.assertRaisesRegex(ci.IngestError, "UTF-8"): ci.parse_xml((body % "windows-1250").encode())
        with self.assertRaisesRegex(ci.IngestError, "UTF-8"): ci.parse_xml((body % "utf-16").encode("utf-16"))
        with self.assertRaises(ci.IngestError): ci.parse_xml(b"<zmluvy>\xff\xfe\xfd</zmluvy>")      # neplatné UTF-8
        self.assertEqual(ci.parse_xml((body % "UTF-8").encode()), [])
        self.assertEqual(ci.parse_xml(b"\xef\xbb\xbf" + (body % "utf-8").encode()), [])               # BOM je v poriadku

    def test_id_crzid_conflict(self):
        items, sc, rep = ci.ingest(recs(z("1", crzid="2"), z("3"), z("4", _drop=("crzid",))), "2026-12-01")
        self.assertEqual(rep["konflikt_id"], 1); self.assertEqual(rep["konflikty_id"], ["1 != 2"])
        self.assertEqual(sorted(i["id"] for i in items), ["z-3", "z-4"]); self.assertNotIn("1", sc)
        self.assertTrue(sc["4"]["crzid_chyba"]); self.assertFalse(sc["3"]["crzid_chyba"])

    def test_ico_formal_validity_is_not_identity(self):
        _, sc, _ = ci.ingest(recs(z("1", ico="00686832"), z("2", ico="12345678")), "2026-12-01")
        self.assertEqual(sc["1"]["dod_ico_identita"], "nepotvrdena"); self.assertEqual(sc["2"]["dod_ico_identita"], "nepotvrdena")
        self.assertEqual((sc["1"]["dod_ico_stav"], sc["1"]["dod_ico_ks"]), ("ok", True))
        self.assertIs(sc["2"]["dod_ico_ks"], False)                       # formálne platné, ale kontrolný súčet nesedí
        self.assertIsNone(ci.ico_checksum_ok("123456"))
        self.assertTrue(ci.ico_checksum_ok("00686832") and ci.ico_checksum_ok("35919001"))

    def test_older_export_cannot_overwrite_newer(self):
        a, sa, _ = ci.ingest(recs(z("1", predmet="nova", suma_spolu="500", chan="2026-12-05 08:00:00")), "2026-12-05", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("1", predmet="stara", suma_spolu="100", chan="2026-12-01 08:00:00")), "2026-12-01", existing_items=a, sidecar=sa)
        self.assertEqual(rb["odmietnute_starsie"], 1); self.assertEqual(b, a); self.assertEqual(sb["1"]["fp"], sa["1"]["fp"])   # obsah ostal, konflikt je evidovaný
        self.assertEqual(b[0]["last_seen"], "2026-12-05")
        # rovnaký chan, starší export -> tiež odmietnuté
        c, sc_, rc = ci.ingest(recs(z("1", predmet="x", chan="2026-12-05 08:00:00")), "2026-12-03", existing_items=a, sidecar=sa)
        self.assertEqual(rc["odmietnute_starsie"], 1); self.assertEqual(c[0]["title"], "nova")

    def test_older_export_vs_html_origin_newer_last_seen(self):
        html = [{"id": "z-1", "source": "zmluvy", "title": "html", "date": "2026-12-01", "suma": "", "dod": "", "meta": "", "url": "u",
                 "dod_ico": "00000001", "dod_ico_zdroj": "crz", "first_seen": "F", "last_seen": "2026-12-10"}]
        b, _, r = ci.ingest(recs(z("1")), "2026-12-01", existing_items=html)
        self.assertEqual((r["odmietnute_starsie"], b[0]["title"]), (1, "html"))

    def test_merge_changed_amount_ico_and_removed_value(self):
        a, sa, _ = ci.ingest(recs(z("1", suma_spolu="100", ico="00111111", ico1="00222222")), "2026-12-01", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("1", suma_spolu="250.5", ico="00333333", ico1="", chan="2026-12-02 09:00:00")), "2026-12-02",
                              existing_items=a, sidecar=sa)
        it = b[0]
        self.assertEqual((it["suma_zmluvna"], it["dod_ico"]), (250.5, "00333333"))
        self.assertNotIn("obj_ico", it)                                   # odstránená hodnota sa nezachová potichu
        pol = {zm["pole"]: zm for zm in sb["1"]["zmeny"]}
        self.assertEqual(pol["obj_ico"]["stara"], "00222222"); self.assertIsNone(pol["obj_ico"]["nova"])
        self.assertEqual(pol["dod_ico"]["nova"], "00333333"); self.assertIn("suma_zmluvna", pol)
        self.assertEqual((it["first_seen"], sb["1"]["export_prvy"], sb["1"]["export_posledny"]), ("F", "2026-12-01", "2026-12-02"))
        self.assertEqual(sb["1"]["povod"]["zdroj"], "crz_xml_export"); self.assertEqual(sb["1"]["povod_pred_importom"], "export")

    def test_merge_amount_removed_and_zero(self):
        a, sa, _ = ci.ingest(recs(z("1", suma_spolu="100")), "2026-12-01", now_iso="F")
        b, sb, _ = ci.ingest(recs(z("1", suma_spolu="0", chan="2026-12-02 09:00:00")), "2026-12-02", existing_items=a, sidecar=sa)
        self.assertNotIn("suma_zmluvna", b[0]); self.assertEqual(b[0]["suma"], "")      # nie 0 €, ani stará suma
        self.assertEqual(sb["1"]["suma_celkom_stav"], "nula_v_exporte")

    def test_html_origin_value_kept_but_reported(self):
        html = [{"id": "z-1", "source": "zmluvy", "title": "t", "date": "2026-11-01", "suma": "", "dod": "", "meta": "", "url": "u",
                 "dod_ico": "00000001", "dod_ico_zdroj": "crz", "first_seen": "F", "last_seen": "2026-11-01"}]
        b, sb, r = ci.ingest(recs(z("1", _drop=("ico",))), "2026-12-01", existing_items=html)
        self.assertEqual(b[0]["dod_ico"], "00000001"); self.assertGreaterEqual(r["html_hodnota_bez_exportu"], 1)
        self.assertEqual(sb["1"]["povod_pred_importom"], "html_alebo_neznamy")

    def test_money_semantics(self):
        _, sc, _ = ci.ingest(recs(z("1", suma_zmluva="100", suma_spolu="250.25"), z("2", suma_zmluva="-5", suma_spolu="-1"),
                                  z("3", suma_zmluva="1e3", suma_spolu="NaN"), z("4", suma_zmluva="300", suma_spolu="100"),
                                  z("5", suma_zmluva="", suma_spolu="")), "2026-12-01")
        self.assertEqual((sc["1"]["suma_povodna"], sc["1"]["suma_celkom"]), ("100", "250.25"))
        self.assertEqual((sc["2"]["suma_povodna_stav"], sc["2"]["suma_celkom_stav"]), ("zaporna", "zaporna"))
        self.assertEqual((sc["3"]["suma_povodna_stav"], sc["3"]["suma_celkom_stav"]), ("neplatna", "neplatna"))
        self.assertTrue(sc["4"]["celkom_mensia_ako_povodna"]); self.assertEqual(sc["5"]["suma_celkom_stav"], "chyba")
        self.assertTrue(all(e["suma_je_hodnota_zmluvy_nie_platba"] for e in sc.values()))
        self.assertEqual(ci.norm_suma("0.10")[0] + ci.norm_suma("0.20")[0], Decimal("0.30"))   # Decimal, nie float

    def test_no_double_counting_of_addenda(self):
        r = recs(z("1", suma_spolu="1000", stav="2"), z("2", druh="2", suma_spolu="1000", stav="2"), z("3", suma_spolu="200", stav="2"))
        items, sc, _ = ci.ingest(r, "2026-12-01")
        self.assertNotIn("suma_zmluvna", next(i for i in items if i["id"] == "z-2"))   # kumulatív dodatku sa do položky nezapíše
        ag = ci.agreguj_hodnoty(sc, povolene_stavy={"2"})
        self.assertEqual((ag["pocet"], ag["hodnota_zmluv_eur_nie_platby"], ag["vynechane"]), (2, "1200", {"dodatok": 1}))

    def test_unverified_status_not_counted_as_active(self):
        _, sc, rep = ci.ingest(recs(z("1", stav="2"), z("2", stav="3"), z("3", stav="9")), "2026-12-01")
        self.assertTrue(all(e["klasifikacia"] == "neoverena_aktivita" and not e["stav_overeny"] for e in sc.values()))
        ag = ci.agreguj_hodnoty(sc)                                       # predvolene sa nezapočíta nič
        self.assertEqual((ag["pocet"], ag["vynechane"]), (0, {"stav_neovereny": 3}))
        self.assertEqual(ci.quality_metrics([], sc, "2026-12-01")["neoverena_aktivita"], 3)

    def test_uvo_official_urls_only(self):
        good = ["https://www.uvo.gov.sk/vyhladavanie-zakaziek/detail/442683",
                "https://www.uvo.gov.sk/vyhladavanie/vyhladavanie-zakaziek/detail/555535?cHash=abc"]
        bad = ["https://evil.example/vyhladavanie-zakaziek/detail/1", "http://www.uvo.gov.sk/vyhladavanie-zakaziek/detail/1",
               "https://www.uvo.gov.sk.evil.example/vyhladavanie-zakaziek/detail/1", "https://user@www.uvo.gov.sk/vyhladavanie-zakaziek/detail/1",
               "https://www.uvo.gov.sk/vyhladavanie-profilov/zakazky/1045", "https://www.uvo.gov.sk/vyhladavanie-zakaziek/detail/abc",
               "https://evo.isepvo.sk/evo/Pages/Privates/ZakazkaDetail.aspx?id=566252", "Nepodlieha VO", "Vyhľadávanie zákaziek - ÚVO"]
        self.assertEqual([ci.uvo_id(u) for u in good], [("442683", "overitelny_odkaz"), ("555535", "overitelny_odkaz")])
        for u in bad: self.assertEqual(ci.uvo_id(u), (None, "neoveritelny"), u)
        self.assertEqual(ci.uvo_id(""), (None, "ziadny"))
        _, sc, _ = ci.ingest(recs(z("1", uvo=good[0])), "2026-12-01")
        self.assertEqual((sc["1"]["uvo_id"], sc["1"]["uvo_prepojenie"]), ("442683", "nepotvrdene"))   # odkaz != potvrdené prepojenie

    def test_no_resource_warnings_and_files_closed(self):
        zb = mkzip(xml(z("1")))
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "x.zip"); open(zp, "wb").close()
            with open(zp, "wb") as fh: fh.write(zb)
            sp_ = os.path.join(d, "store.json")
            with open(sp_, "w") as fh: json.dump({"items": []}, fh)
            with warnings.catch_warnings():
                warnings.simplefilter("error", ResourceWarning)
                ci.run("2026-12-01", zip_bytes=zb, store_path=sp_, out_dir=os.path.join(d, "o")); gc.collect()
                with open(os.devnull, "w") as dn:
                    old, sys.stdout = sys.stdout, dn
                    try: rc = ci.main(["--zip", zp, "--date", "2026-12-01"])
                    finally: sys.stdout = old
                gc.collect()
            self.assertEqual(rc, 0)


    # ------------------------------------------------------------------ 02F: poradie verzií
    def test_older_export_with_newer_chan_cannot_overwrite(self):
        a, sa, _ = ci.ingest(recs(z("1", predmet="novy", chan="2026-12-01 08:00:00")), "2026-12-05", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("1", predmet="stary-export", chan="2027-01-01 00:00:00")), "2026-12-01", existing_items=a, sidecar=sa)
        self.assertEqual((rb["odmietnute_starsie"], b[0]["title"]), (1, "novy")); self.assertEqual(b[0]["last_seen"], "2026-12-05")
        self.assertEqual(sb["1"]["konflikty"][-1]["druh"], "starsi_export_odmietnuty")      # konflikt je evidovaný

    def test_newer_export_wins_even_if_chan_regresses(self):
        a, sa, _ = ci.ingest(recs(z("1", predmet="v1", chan="2026-12-09 08:00:00")), "2026-12-01", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("1", predmet="v2", chan="2026-12-02 08:00:00")), "2026-12-03", existing_items=a, sidecar=sa)
        self.assertEqual((rb["aktualizacie"], b[0]["title"]), (1, "v2"))
        self.assertIn("chan_klesol_pri_novsom_exporte", [k["druh"] for k in sb["1"]["konflikty"]])

    def test_same_export_date_different_content_is_conflict(self):
        a, sa, _ = ci.ingest(recs(z("1", predmet="v1")), "2026-12-01", now_iso="F", zip_sha256="aaa")
        b, sb, rb = ci.ingest(recs(z("1", predmet="v2")), "2026-12-01", existing_items=a, sidecar=sa, zip_sha256="bbb")
        self.assertEqual((rb["konfliktne_verzie"], b[0]["title"]), (1, "v1"))
        self.assertEqual(sb["1"]["konflikty"][-1]["zip_sha256"], "bbb")

    def test_chan_only_change_is_not_an_update(self):
        a, sa, _ = ci.ingest(recs(z("1", chan="2026-12-01 08:00:00")), "2026-12-01", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("1", chan="2026-12-02 08:00:00")), "2026-12-02", existing_items=a, sidecar=sa)
        self.assertEqual((rb["nezmenene"], rb["aktualizacie"]), (1, 0)); self.assertEqual(b[0]["last_seen"], "2026-12-02")

    def test_absent_in_later_export_is_not_removed(self):
        a, sa, _ = ci.ingest(recs(z("1"), z("2")), "2026-12-01", now_iso="F")
        b, sb, rb = ci.ingest(recs(z("3")), "2026-12-02", existing_items=a, sidecar=sa)
        self.assertEqual(sorted(i["id"] for i in b), ["z-1", "z-2", "z-3"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
