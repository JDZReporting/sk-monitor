#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC (kód; surové vestníky ani výstupy sa do repozitára neukladajú)
"""
engine/uvo_ingest.py — PROTOTYP štruktúrovaného ingestu ÚVO Vestníka (data.slovensko.sk, distribúcia JSON).

OVERENÁ štruktúra (reálny Vestník 203/2026, 2026-10-06, 65 položiek; 2026-12-03):
  súbor = {bulletinPublishDate, year, number, bulletinItemList:[{iasProcessor, submissionId, itemData}]}
  itemData = RETAZEC (nie objekt). Troje druhy:
    (a) JSON strom formulára {name, id, components:[{key,label,lang,value?,components?}]}; `key` nesie kód eForms BT/OPT/OPP
        (napr. BT-701-notice, BT-262-Lot, OPT-300-Tenderer) alebo národné pole; hodnoty sú v `value`. Nie je to eForms XML.
    (b) 'Súhrnná správa' (nízke hodnoty) — rovnaký strom, ale s NÁRODNÝMI kľúčmi (ico, icoDodavatel, hodnotaKtoraSaBralaDoUvahyBezDph ...).
    (c) XML 'SppInfo' (informácie ÚVO o konaniach; bez submissionId) — neparsuje sa (neštruktúrovaná prevádzková informácia), len eviduje.
  Sumy sú reťazce s medzerou ako oddeľovačom tisícov ('656 748.80') alebo čísla; dátumy 'YYYY-MM-DDTHH:MM:SS'.
  NEOBSAHUJE: TED publication-number, dátum zverejnenia konkrétneho oznámenia (len dátum vestníka), explicitné uzly pre TEN/TPA/CON.

PRAVIDLÁ (kompatibilné s TED v2, bez nútenia cudzej štruktúry):
  * pôvodné identifikátory sa zachovávajú doslovne. POTVRDENÁ väzba = priradenie nesené uzlom zdroja (explicitné DL-Context-Org / DL-Context-Lot).
    Priradenie odvodené z POZÍCIE panela (ORG bez DL-Context-Org, TPA, TEN, CON) je len HYPOTÉZA (kľúče *_hypoteza, istota="hypoteza_poradie"),
    nikdy sa nezapisuje do potvrdených polí ani do potvrdených kľúčov prepojenia. LOT sa z poradia neodvodzuje vôbec (5/47 nezhôd).
    Číslovanie nie je vždy súvislé (TPA-0004 pri 2 paneloch) => ak odkaz vybočí z poradia, hypotézy danej rodiny sa v oznámení nevytvoria.
  * katalóg (data.slovensko.sk/api/sparql, poskytovateľ data.gov.sk/id/legal-subject/31797903 = IČO ÚVO): `issued/modified` = dátum KATALOGIZÁCIE,
    nie dátum vestníka; dátum vestníka je len `bulletinPublishDate` v súbore.
  * chýbajúca hodnota = None (nie 0); sumy sú Decimal reťazce + mena; neplatná suma sa nezačlení a eviduje sa;
  * žiadne nepotvrdené väzby (nezhoda odkazu => väzba sa nevytvorí, počíta sa v reporte); názov ≠ identita;
  * 'víťaz' sa neodvodzuje: eviduje sa BT-142 (stav výberu) a ponuky uvedené vo výsledku časti; interpretácia je predpoklad;
  * predpokladaná hodnota (BT-27) a výsledná hodnota (BT-720/BT-710/BT-711/BT-118/BT-161) sú rôzne polia; nie sú platby;
  * bez siete; vstup je nedôveryhodný (limity veľkosti, počtu položiek a hĺbky).
"""
import argparse, datetime, hashlib, json, os, re, sys, urllib.parse, urllib.request
from collections import Counter
from decimal import Decimal, InvalidOperation

SCHEMA = "uvo-eforms-1"
MAX_BYTES = 50 * 1024 * 1024
MAX_ITEMS = 5000
MAX_ITEM_CHARS = 5 * 1024 * 1024
MAX_DEPTH = 60
HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG_URL = "https://data.slovensko.sk/api/sparql"
UVO_PUBLISHER = "https://data.gov.sk/id/legal-subject/31797903"      # overené: dataset 'Vestník 203/2026' + IČO 31797903 v obsahu (Úrad pre verejné obstarávanie)
CATALOG_MAX_BYTES = 5 * 1024 * 1024
DL_RE = re.compile(r"https://data\.slovensko\.sk/download\?id=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")


class UvoError(Exception):
    pass


# ----------------------------------------------------------------------------- pomocné: strom formulára
def _kids(n):
    c = n.get("components") if isinstance(n, dict) else None
    return c if isinstance(c, list) else []


def _desc(n, key, depth=0):
    """Všetky uzly s daným `key` (DFS, v poradí dokumentu)."""
    if depth > MAX_DEPTH: raise UvoError("príliš hlboká štruktúra")
    for c in _kids(n):
        if isinstance(c, dict):
            if c.get("key") == key: yield c
            yield from _desc(c, key, depth + 1)


def _vals(n, key):
    out = []
    for c in _desc(n, key):
        v = c.get("value")
        if isinstance(v, list): out += [x for x in v if x not in (None, "")]
        elif v not in (None, ""): out.append(v)
    return out


def _val(n, key):
    v = _vals(n, key)
    return v[0] if v else None


def _s(v):
    return None if v is None else str(v).strip() or None


def _num(v):
    """Presná suma: čísla bez float chýb, reťazce len s '.' ako desatinnou čiarkou a medzerami (aj nbsp) ako tisícmi. Inak None."""
    if v is None or isinstance(v, bool): return None
    try:
        if isinstance(v, (int, float)): d = Decimal(str(v))
        else:
            t = re.sub(r"[\s  ]", "", str(v))
            if not re.fullmatch(r"-?\d+(\.\d+)?", t): return None
            d = Decimal(t)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _money(n, base):
    """{'hodnota': '656748.80', 'mena': 'EUR', 'hodnota_raw': ...} | None (chýba) | {'hodnota': None, 'neplatna': True, ...}."""
    raw, cur = _val(n, base + "_value"), _s(_val(n, base + "_currency"))
    if raw is None and cur is None: return None
    d = _num(raw)
    out: dict = {"hodnota": format(d, "f") if d is not None else None, "mena": cur, "hodnota_raw": _s(raw)}
    if d is None:                      # '***' = zdroj hodnotu NEZVEREJNIL (utajená/neuvedená) — nie nula a nie chyba parsovania
        if _s(raw) and re.fullmatch(r"\*+", str(raw).strip()): out["nezverejnene"] = True
        else: out["neplatna"] = True
    return out


def _date(v):
    s = _s(v)
    if not s or not re.match(r"\d{4}-\d{2}-\d{2}", s): return None
    try: return datetime.date.fromisoformat(s[:10]).isoformat()
    except ValueError: return None


def _cpv(v):
    s = _s(v); return s if s and re.fullmatch(r"\d{8}", s) else None


def _int(v):
    try: return int(str(v).strip())
    except (TypeError, ValueError): return None


def _ico_sk(raw, country):
    """Slovenské IČO len pre štát SVK a ≤ 8 číslic (doplnené nulami). Zahraničné registračné čísla sa NEprehlasujú za IČO."""
    s = _s(raw)
    if s and (country or "").upper() == "SVK" and re.fullmatch(r"\d{1,8}", s): return s.zfill(8)
    return None


def _crz_id(url):
    m = re.search(r"crz\.gov\.sk/zmluva/(\d+)", url or "")
    return m.group(1) if m else None


def _id_in_label(label):
    m = re.search(r"\(ID:\s*(\d+)\)\s*$", label or "")
    return m.group(1) if m else None


# ----------------------------------------------------------------------------- normalizácia jedného oznámenia (JSON strom)
def _orgs(root, rep):
    out = {}
    for pos, p in enumerate(_desc(root, "GR-Organisations_panel"), 1):
        pos_id = "ORG-%04d" % pos
        ex = _s(_val(p, "DL-Context-Org"))
        if ex and ex != pos_id: rep["org_id_nezhoda_s_poradim"] += 1
        oid, zdroj = (ex, "explicitne") if ex else (pos_id, "poradie")
        c = _s(_val(p, "BT-514-Organization-Company"))
        out[oid] = {"org_id": oid, "id_zdroj": zdroj, "nazov": _s(_val(p, "BT-500-Organization-Company")),
                    "ico_raw": _s(_val(p, "BT-501-Organization-Company-CIN")), "ico_sk": _ico_sk(_val(p, "BT-501-Organization-Company-CIN"), c),
                    "dic_raw": _s(_val(p, "BT-501-Organization-Company-TIN")), "krajina": c, "nuts": _s(_val(p, "BT-507-Organization-Company")),
                    "mesto": _s(_val(p, "BT-513-Organization-Company")), "psc": _s(_val(p, "BT-512-Organization-Company"))}
    return out


def _ref_org(oid, orgs, rep):
    """Vráti (org, potvrdene). potvrdene=True len ak panel organizácie sám nesie ID (explicitne); inak ide o hypotézu z poradia."""
    rep["ref_org_spolu"] += 1
    if oid in orgs:
        ok = orgs[oid]["id_zdroj"] == "explicitne"; rep["ref_org_explicitne" if ok else "ref_org_len_poradie"] += 1
        return orgs[oid], ok
    rep["nezistena_vazba_org"] += 1
    return None, False


def normalize_form(sub_id, tree, bulletin, rep):
    """Strom formulára -> záznam oznámenia. Väzby sa vytvoria LEN pri zhodujúcom sa odkaze, inak sa evidujú ako nezistené."""
    orgs = _orgs(tree, rep)
    name = _s(tree.get("name")) or ""
    rec = {"schema": SCHEMA, "druh": "oznamenie", "submission_id": sub_id, "nazov_formulara": name, "oprava": name.lower().startswith("oprava:"),
           "notice_id": _s(_val(tree, "BT-701-notice")), "postup_id": _s(_val(tree, "BT-04-notice")), "verzia": _s(_val(tree, "BT-757-notice")),
           "typ_oznamenia": _s(_val(tree, "BT-02-notice")), "typ_formulara": _s(_val(tree, "BT-03-notice")),
           "forma_kod": _s(_val(tree, "OPP-070-notice")), "pravny_zaklad": _s(_val(tree, "BT-01-notice")), "sdk": _s(_val(tree, "OPT-002-notice")),
           "zmena": {k: _s(_val(tree, k)) for k in ("BT-758-notice", "BT-13716-notice", "BT-140-notice", "BT-141(a)-notice") if _val(tree, k) is not None},
           "datum_vestnika": bulletin["datum"], "vestnik": {"rok": bulletin["rok"], "cislo": bulletin["cislo"]}}
    meta_p, meta_o = _s(_val(tree, "DL-Metadata-Partner")), _s(_val(tree, "DL-Metadata-Order"))
    rec["uvo_partner_id"], rec["uvo_zakazka_id"] = _id_in_label(meta_p), _id_in_label(meta_o)   # ID z popisku DL-Metadata (význam odvodený z popisku)
    buyer, b_ok = _ref_org(_s(_val(tree, "OPT-300-Procedure-Buyer")), orgs, rep) if _val(tree, "OPT-300-Procedure-Buyer") else (None, False)
    rec["obstaravatel"] = buyer if b_ok else None
    rec["obstaravatel_hypoteza"] = None if b_ok or buyer is None else dict(buyer, istota="hypoteza_poradie")
    rec["obstaravatel_typ"] = {"kod_pravnej_formy": _s(_val(tree, "BT-11-Procedure-Buyer")), "cinnost": _s(_val(tree, "BT-10-Procedure-Buyer")), "profil": _s(_val(tree, "BT-508-Procedure-Buyer"))}
    sp = _val(tree, "OPT-300-Procedure-SProvider"); sp_o, sp_ok = _ref_org(sp, orgs, rep) if sp else (None, False)
    rec["poskytovatel_sluzieb"] = sp_o if sp_ok else None
    rec["postup"] = {"nazov": _s(_val(tree, "BT-21-Procedure")), "interne_cislo": _s(_val(tree, "BT-22-Procedure")), "povaha": _s(_val(tree, "BT-23-Procedure")),
                     "druh_postupu": _s(_val(tree, "BT-105-Procedure")), "cpv_hlavny": _cpv(_val(tree, "BT-262-Procedure")),
                     "cpv_doplnkove": [c for c in map(_cpv, _vals(tree, "BT-263-Procedure")) if c],
                     "predpokladana_hodnota": _money(tree, "BT-27-Procedure"), "hodnota_ramca": _money(tree, "BT-271-Procedure")}
    lots, lot_ids = [], Counter()
    for pos, w in enumerate(_desc(tree, "GR-Lot_well"), 1):
        lid = _s(_val(w, "DL-Context-Lot"))
        if lid: lot_ids[lid] += 1
        if lid and lid != "LOT-%04d" % pos: rep["lot_id_nezhoda_s_poradim"] += 1
        lots.append({"lot_id": lid, "poradie": pos, "id_zdroj": "explicitne" if lid else None, "nazov": _s(_val(w, "BT-21-Lot")), "interne_cislo": _s(_val(w, "BT-22-Lot")),
                     "povaha": _s(_val(w, "BT-23-Lot")), "cpv_hlavny": _cpv(_val(w, "BT-262-Lot")), "cpv_doplnkove": [c for c in map(_cpv, _vals(w, "BT-263-Lot")) if c],
                     "predpokladana_hodnota": _money(w, "BT-27-Lot"), "hodnota_ramca": _money(w, "BT-271-Lot"), "nuts": _s(_val(w, "BT-5071-Lot"))})
    rec["casti"] = lots
    # výsledok (len ak formulár obsahuje sekciu výsledku)
    tpa = {}
    for pos, p in enumerate(_desc(tree, "GR-TenderingParty_panel"), 1):
        refs = [r for r in _vals(p, "OPT-300-Tenderer")]
        tpa["TPA-%04d" % pos] = {"tpa_id": "TPA-%04d" % pos, "id_zdroj": "poradie", "nazov_uvedeny": _s(_val(p, "OPT-211-Tenderer")), "org_refs": refs}
    warn = []
    # Poradové ID (TPA/TEN) sa použijú LEN ak sa VŠETKY odkazy v oznámení do poradia zmestia (reálne: TPA-0004 pri 2 paneloch => číslovanie
    # nie je súvislé a poradie by viazalo nesprávne). Inak sa celá rodina väzieb vypne (žiadna nepotvrdená väzba).
    tpa_refs = [r for r in _vals(tree, "OPT-310-Tender")]
    tpa_ok = all(r in tpa for r in tpa_refs)
    if not tpa_ok: rep["poradove_tpa_nespolahlive"] += 1; warn.append("TPA: odkazy mimo poradia, väzba ponuka->ponukateľ vypnutá")
    n_ten = len(list(_desc(tree, "GR-LotTender_panel")))
    ten_refs = _vals(tree, "OPT-320-LotResult") + _vals(tree, "BT-3202-Contract")
    ten_ok = all(re.fullmatch(r"TEN-\d{4}", str(r)) and 1 <= int(str(r)[4:]) <= n_ten for r in ten_refs)
    if not ten_ok: rep["poradove_ten_nespolahlive"] += 1; warn.append("TEN: odkazy mimo poradia, väzby výsledok/zmluva->ponuka vypnuté")
    tenders = {}
    for pos, p in enumerate(_desc(tree, "GR-LotTender_panel"), 1):
        tid, tref = "TEN-%04d" % pos, _s(_val(p, "OPT-310-Tender"))
        party = tpa.get(tref) if (tref and tpa_ok) else None
        if tref:
            rep["ref_tpa_spolu"] += 1
            if party is not None: rep["ref_tpa_v_rozsahu_poradia"] += 1
            elif tpa_ok: rep["nezistena_vazba_tpa"] += 1
        pon = []                       # HYPOTÉZA: priradenie ponuky k ponukateľovi vzniká len z poradia panelov TPA/ORG (zdroj ho nepotvrdzuje uzlom)
        for r in (party or {}).get("org_refs", []):
            o, _ = _ref_org(r, orgs, rep)
            if o: pon.append(dict(o, istota="hypoteza_poradie"))
        lref = _s(_val(p, "BT-13714-Tender"))
        if lref:
            rep["ref_cast_spolu"] += 1
            if lref in lot_ids: rep["ref_cast_ok"] += 1
            else: rep["nezistena_vazba_cast"] += 1
        tenders[tid] = {"tender_id": tid, "id_zdroj": "poradie", "oznacenie": _s(_val(p, "BT-3201-Tender")), "cast_ref": lref, "tpa_ref": tref,
                        "hodnota": _money(p, "BT-720-Tender"), "poradie_ponuky": _s(_val(p, "BT-171-Tender")), "subdodavky": _s(_val(p, "BT-773-Tender")),
                        "ponukatelia_hypoteza": pon}
    contracts = []
    for pos, p in enumerate(_desc(tree, "GR-SettledContract_panel"), 1):
        url = _s(_val(p, "BT-151-Contract")); trefs = _vals(p, "BT-3202-Contract")
        rep["ref_ten_spolu"] += len(trefs); rep["ref_ten_v_rozsahu_poradia"] += sum(1 for t in trefs if ten_ok and t in tenders)
        raw_trefs, trefs = trefs, [t for t in trefs if ten_ok and t in tenders]
        contracts.append({"contract_id": "CON-%04d" % pos, "id_zdroj": "poradie", "oznacenie": _s(_val(p, "BT-150-Contract")), "nazov": _s(_val(p, "BT-721-Contract")),
                          "datum_uzavretia": _date(_val(p, "BT-145-Contract")), "datum_uzavretia_raw": _s(_val(p, "BT-145-Contract")), "url": url, "crz_id": _crz_id(url),
                          "tender_refs_raw": raw_trefs, "tender_refs_hypoteza": trefs})
    lot_results = []
    for p in _desc(tree, "GR-LotResult_panel"):
        subs = [{"typ": _s(_val(sp, "BT-760-LotResult")), "pocet": _int(_val(sp, "BT-759-LotResult"))} for sp in _desc(p, "GR-LotResult-ReceivedSubmissions_panel")]
        tp = [s for s in subs if s["typ"] == "tenders" and s["pocet"] is not None]
        lref = _s(_val(p, "BT-13713-LotResult"))
        if lref:
            rep["ref_cast_spolu"] += 1
            if lref in lot_ids: rep["ref_cast_ok"] += 1
            else: rep["nezistena_vazba_cast"] += 1
        raw_trefs = _vals(p, "OPT-320-LotResult"); trefs = [t for t in raw_trefs if ten_ok and t in tenders]
        rep["ref_ten_spolu"] += len(raw_trefs); rep["ref_ten_v_rozsahu_poradia"] += len(trefs)
        lot_results.append({"cast_ref": lref, "vyber_stav": _s(_val(p, "BT-142-LotResult")), "ponuky_ref_raw": raw_trefs, "ponuky_hypoteza": trefs,
                            "pocet_ponuk": tp[0]["pocet"] if tp else None, "prijate_ponuky": subs,
                            "hodnota_najnizsia_ponuka": _money(p, "BT-710-LotResult"), "hodnota_najvyssia_ponuka": _money(p, "BT-711-LotResult"),
                            "hodnota_vysledku": _money(p, "BT-660-LotResult"), "max_hodnota_ramca": _money(p, "BT-709-LotResult")})
    rec["vysledok"] = {"casti": lot_results, "ponuky": list(tenders.values()), "zmluvy": contracts,
                       "celkova_hodnota_vysledku": _money(tree, "BT-161-NoticeResult"), "max_hodnota_ramca": _money(tree, "BT-118-NoticeResult"),
                       "hodnota_ramca_vysledok": _money(tree, "BT-1118-NoticeResult")} if (lot_results or tenders or contracts) else None
    rec["upozornenia"] = warn
    rec["kluce_prepojenia"] = {"postup_id": rec["postup_id"], "notice_id": rec["notice_id"],
                               "obstaravatel_ico": (rec["obstaravatel"] or {}).get("ico_sk"),
                               "obstaravatel_ico_hypoteza": (rec["obstaravatel_hypoteza"] or {}).get("ico_sk"),
                               "ponukatelia_ico_hypoteza": sorted({o["ico_sk"] for t in tenders.values() for o in t["ponukatelia_hypoteza"] if o["ico_sk"]}),
                               "crz_id": sorted({c["crz_id"] for c in contracts if c["crz_id"]})}
    for m in _walk_money(rec):
        if m.get("neplatna"): rep["neplatna_suma"] += 1
        elif m.get("nezverejnene"): rep["nezverejnena_hodnota"] += 1
    return rec


def _walk_money(o):
    if isinstance(o, dict):
        if "hodnota_raw" in o and "mena" in o: yield o
        else:
            for v in o.values(): yield from _walk_money(v)
    elif isinstance(o, list):
        for v in o: yield from _walk_money(v)


# ----------------------------------------------------------------------------- Súhrnná správa (národné kľúče)
def normalize_summary(sub_id, tree, bulletin, rep):
    h = lambda k: _val(tree, k)
    zakazky = []
    for z in _desc(tree, "zadanieZakazky"):
        zm = []
        for c in _desc(z, "zmluva"):
            dods = []
            for d in _desc(c, "identifikaciaDodavatela"):
                st = _s(_val(d, "statDodavatel"))
                dods.append({"nazov": _s(_val(d, "uradnyNazovDodavatel")), "ico_raw": _s(_val(d, "icoDodavatel")), "ico_sk": _ico_sk(_val(d, "icoDodavatel"), st), "krajina": st})
            hv = _num(_val(c, "hodnotaKtoraSaBralaDoUvahyBezDph")); mena = _s(_val(c, "mena"))
            if hv is None and _val(c, "hodnotaKtoraSaBralaDoUvahyBezDph") is not None: rep["neplatna_suma"] += 1
            url = _s(_val(c, "odkazNaZverejnenuZmluvu"))
            zm.append({"identifikator": _s(_val(c, "identifikatorZmluvy")), "nazov": _s(_val(c, "nazovZmluvy")), "datum_uzavretia": _date(_val(c, "datumUzavretiaZmluvy")),
                       "url": url, "crz_id": _crz_id(url), "hodnota_bez_dph": {"hodnota": format(hv, "f") if hv is not None else None, "mena": mena, "hodnota_raw": _s(_val(c, "hodnotaKtoraSaBralaDoUvahyBezDph"))} if _val(c, "hodnotaKtoraSaBralaDoUvahyBezDph") is not None else None,
                       "dodavatelia": dods})
        zakazky.append({"externe_id": _s(_val(z, "externeIdZakazky")), "nazov": _s(_val(z, "nazovZakazky")), "pocet_ponuk": _int(_val(z, "pocetPrijatychPonuk")), "zmluvy": zm})
    st = _s(h("stat"))
    return {"schema": SCHEMA, "druh": "suhrnna_sprava", "submission_id": sub_id, "nazov_formulara": _s(tree.get("name")), "oprava": (tree.get("name") or "").lower().startswith("oprava:"),
            "evidencne_cislo": _s(h("evidencneCisloZnackaOznamenia")), "verzia": _s(h("verziaSubmission")), "obdobie": {"rok": _s(h("rok")), "polrok": _s(h("polrok"))},
            "datum_odoslania_raw": _s(h("datumOdoslania")), "datum_vestnika": bulletin["datum"], "vestnik": {"rok": bulletin["rok"], "cislo": bulletin["cislo"]},
            "obstaravatel": {"nazov": _s(h("uradnyNazov")), "ico_raw": _s(h("ico")), "ico_sk": _ico_sk(h("ico"), st), "krajina": st}, "zakazky": zakazky,
            "kluce_prepojenia": {"obstaravatel_ico": _ico_sk(h("ico"), st), "crz_id": sorted({m["crz_id"] for z in zakazky for m in z["zmluvy"] if m["crz_id"]})}}


# ----------------------------------------------------------------------------- bulletin
def parse_bulletin(raw, download_id=None, katalog=None):
    """raw = bytes | str celého súboru Vestníka. Vráti (záznamy, report). Nikdy nespadne na jednej zlej položke."""
    if isinstance(raw, str): raw = raw.encode("utf-8")
    if len(raw) > MAX_BYTES: raise UvoError("súbor presahuje limit %d B" % MAX_BYTES)
    try: obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError): raise UvoError("neplatný JSON")
    if not isinstance(obj, dict) or not isinstance(obj.get("bulletinItemList"), list): raise UvoError("neočakávaná štruktúra vestníka")
    items = obj["bulletinItemList"]
    if len(items) > MAX_ITEMS: raise UvoError("príliš veľa položiek")
    bulletin = {"datum": _date(obj.get("bulletinPublishDate")), "datum_raw": _s(obj.get("bulletinPublishDate")), "rok": _int(obj.get("year")), "cislo": _int(obj.get("number")),
                "sha256": hashlib.sha256(raw).hexdigest(), "bajtov": len(raw),
                "url": ("https://data.slovensko.sk/download?id=%s" % download_id) if download_id and re.fullmatch(r"[0-9a-fA-F-]{36}", download_id) else None,
                "katalogizovane": _s((katalog or {}).get("katalogizovane")), "upravene_v_katalogu": _s((katalog or {}).get("upravene"))}
    rep = Counter(); typy = Counter(); recs, seen_sub, seen_notice = [], {}, {}
    for it in items:
        rep["polozok"] += 1
        data = it.get("itemData") if isinstance(it, dict) else None
        sub = _s(it.get("submissionId")) if isinstance(it, dict) else None
        if not isinstance(data, str) or len(data) > MAX_ITEM_CHARS: rep["odmietnute_neplatne"] += 1; continue
        if data.lstrip().startswith("<"):                       # (c) XML SppInfo: len evidencia typu (bez XML parsera)
            m = re.search(r"<typ>([^<]{0,200})</typ>", data); rep["xml_sppinfo_nespracovane"] += 1; typy["XML SppInfo: " + (m.group(1) if m else "?")] += 1; continue
        try: tree = json.loads(data)
        except ValueError: rep["odmietnute_neplatny_json"] += 1; continue
        if not isinstance(tree, dict) or not isinstance(tree.get("components"), list): rep["odmietnute_neznama_struktura"] += 1; continue
        if not sub: rep["bez_submission_id"] += 1
        try:
            name = tree.get("name") or ""
            r = (normalize_summary if "súhrnná správa" in name.lower() else normalize_form)(sub, tree, bulletin, rep)
        except UvoError: rep["odmietnute_hlbka"] += 1; continue
        r["proveniencia"] = {"zdroj": "uvo_vestnik_json", "vestnik_sha256": bulletin["sha256"], "vestnik_url": bulletin["url"], "vestnik_rok": bulletin["rok"],
                             "vestnik_cislo": bulletin["cislo"], "polozka_sha256": hashlib.sha256(data.encode("utf-8")).hexdigest(), "iasProcessor": _s(it.get("iasProcessor"))}
        typy[name] += 1
        if sub and sub in seen_sub:                              # duplicitné submissionId
            rep["duplicity_submission_id"] += 1
            if seen_sub[sub] != r["proveniencia"]["polozka_sha256"]: rep["konfliktne_duplicity"] += 1
            continue
        if sub: seen_sub[sub] = r["proveniencia"]["polozka_sha256"]
        nk = (r.get("notice_id"), r.get("verzia"))
        if nk[0]:
            if nk in seen_notice: rep["duplicity_notice_id_verzia"] += 1
            seen_notice[nk] = sub
        recs.append(r)
    out: dict = dict(rep); out["typy"] = dict(typy); out["vestnik"] = {k: bulletin[k] for k in ("datum", "rok", "cislo", "sha256", "bajtov", "url", "katalogizovane", "upravene_v_katalogu")}
    out["zaznamov"] = len(recs)
    return recs, out


def quality(recs, rep=None):
    """Vyplnenosť polí s EXPLICITNÝMI menovateľmi (len relevantné oznámenia) + potenciál priameho prepojenia."""
    forms = [r for r in recs if r["druh"] == "oznamenie"]; res = [r for r in forms if r["vysledok"]]; summ = [r for r in recs if r["druh"] == "suhrnna_sprava"]
    f = lambda num, den: {"cislo": num, "z": den, "podiel": round(100.0 * num / den, 1) if den else None}
    tenders = [t for r in res for t in r["vysledok"]["ponuky"]]
    lots = [l for r in forms for l in r["casti"]]
    q = {"zaznamov": len(recs), "oznamenia_eforms": len(forms), "suhrnne_spravy": len(summ), "s_vysledkom": len(res),
         "unikatne_submission_id": len({r["submission_id"] for r in recs if r["submission_id"]}), "unikatne_notice_id": len({r["notice_id"] for r in forms if r["notice_id"]}),
         "unikatne_postup_id": len({r["postup_id"] for r in forms if r["postup_id"]}),
         "vyplnenost": {"notice_id": f(sum(1 for r in forms if r["notice_id"]), len(forms)), "postup_id": f(sum(1 for r in forms if r["postup_id"]), len(forms)),
                        "obstaravatel_ico_sk_potvrdene": f(sum(1 for r in forms if (r["obstaravatel"] or {}).get("ico_sk")), len(forms)),
                        "obstaravatel_ico_sk_hypoteza": f(sum(1 for r in forms if (r["obstaravatel_hypoteza"] or {}).get("ico_sk")), len(forms)),
                        "cpv_hlavny_postup": f(sum(1 for r in forms if r["postup"]["cpv_hlavny"]), len(forms)),
                        "predpokladana_hodnota_postup": f(sum(1 for r in forms if r["postup"]["predpokladana_hodnota"] and r["postup"]["predpokladana_hodnota"]["hodnota"]), len(forms)),
                        "druh_postupu": f(sum(1 for r in forms if r["postup"]["druh_postupu"]), len(forms)),
                        "casti_s_explicitnym_id": f(sum(1 for l in lots if l["lot_id"]), len(lots)),
                        "ponuky_s_hodnotou": f(sum(1 for t in tenders if t["hodnota"] and t["hodnota"]["hodnota"]), len(tenders)),
                        "ponuky_s_ponukatelom_ico_sk_hypoteza": f(sum(1 for t in tenders if any(o["ico_sk"] for o in t["ponukatelia_hypoteza"])), len(tenders)),
                        "vysledky_s_poctom_ponuk": f(sum(1 for r in res for c in r["vysledok"]["casti"] if c["pocet_ponuk"] is not None), sum(len(r["vysledok"]["casti"]) for r in res)),
                        "vysledky_s_odkazom_na_zmluvu": f(sum(1 for r in res if r["vysledok"]["zmluvy"]), len(res)),
                        "zmluvy_s_crz_id": f(sum(1 for r in res for c in r["vysledok"]["zmluvy"] if c["crz_id"]), sum(len(r["vysledok"]["zmluvy"]) for r in res))},
         "prepojenie": {"postup_id_pre_ted": f(sum(1 for r in forms if r["postup_id"]), len(forms)), "unikatnych_crz_id": len({c for r in recs for c in r["kluce_prepojenia"]["crz_id"]}),
                        "unikatnych_ico_sk_potvrdene_obstaravatel": len({r["kluce_prepojenia"].get("obstaravatel_ico") for r in recs if r["kluce_prepojenia"].get("obstaravatel_ico")}),
                        "unikatnych_ico_sk_hypoteza": len({i for r in recs for i in ([r["kluce_prepojenia"].get("obstaravatel_ico_hypoteza")] + r["kluce_prepojenia"].get("ponukatelia_ico_hypoteza", [])) if i})},
         "integrita": _integrity(recs)}
    if rep:
        q["duplicity"] = {k: rep.get(k, 0) for k in ("duplicity_submission_id", "konfliktne_duplicity", "duplicity_notice_id_verzia")}
        q["nezistene_vazby"] = {k: rep.get(k, 0) for k in ("nezistena_vazba_org", "nezistena_vazba_tpa", "nezistena_vazba_cast", "poradove_tpa_nespolahlive", "poradove_ten_nespolahlive")}
    return q


def _integrity(recs):
    """Meny, nezverejnené/neplatné/nulové/záporné hodnoty (nula je OZNAČENÁ, nie vyhlásená za chýbajúcu)."""
    mena, st = Counter(), Counter()
    for r in recs:
        for m in _walk_money(r):
            st["hodnot"] += 1
            if m.get("nezverejnene"): st["nezverejnene"] += 1
            elif m.get("neplatna"): st["neplatne"] += 1
            else:
                d = Decimal(m["hodnota"]); mena[m.get("mena") or "(bez meny)"] += 1
                if not m.get("mena"): st["bez_meny"] += 1
                if d == 0: st["nulove"] += 1
                if d < 0: st["zaporne"] += 1
    return {"hodnoty": dict(st), "meny": dict(mena)}


# ----------------------------------------------------------------------------- katalóg (enumerácia vestníkov)
def catalog_query(limit=400, publisher=UVO_PUBLISHER, offset=0):
    if not re.fullmatch(r"https://data\.gov\.sk/id/legal-subject/\d{1,10}", publisher): raise UvoError("neplatný poskytovateľ")
    return ("PREFIX dcat:<http://www.w3.org/ns/dcat#> PREFIX dct:<http://purl.org/dc/terms/> SELECT ?d ?t ?iss ?mod ?dl WHERE { "
            "?d a dcat:Dataset; dct:publisher <%s>; dct:title ?t; dcat:distribution ?x. ?x dcat:downloadURL ?dl. FILTER(STRSTARTS(STR(?t),\"Vestník\")) "
            "OPTIONAL{?d dct:issued ?iss} OPTIONAL{?d dct:modified ?mod} } ORDER BY DESC(?iss) ?d LIMIT %d OFFSET %d" % (publisher, max(1, min(int(limit), 2000)), max(0, int(offset))))   # ?d = stabilné zoradenie pri rovnakom 'issued' (stránkovanie)


def parse_catalog(obj):
    """SPARQL JSON -> zoznam vestníkov (najnovšie katalogizované prvé). Neplatné riadky sa počítajú, nie interpretujú.
    'katalogizovane' (dct:issued) je dátum zverejnenia v KATALÓGU, nie dátum vestníka."""
    try: bind = obj["results"]["bindings"]
    except (KeyError, TypeError): raise UvoError("neočakávaná odpoveď katalógu")
    out, seen, bad = [], set(), 0
    for b in bind if isinstance(bind, list) else []:
        g = lambda k: (b.get(k) or {}).get("value") if isinstance(b, dict) else None
        m, dl = re.fullmatch(r"Vestník (\d{1,4})/(\d{4})", g("t") or ""), DL_RE.match(g("dl") or "")
        if not (m and dl) or not (g("d") or "").startswith("https://data.gov.sk/set/"): bad += 1; continue
        if dl.group(1) in seen: bad += 1; continue
        seen.add(dl.group(1))
        out.append({"dataset": g("d"), "cislo": int(m.group(1)), "rok": int(m.group(2)), "katalogizovane": g("iss"), "upravene": g("mod"),
                    "download_id": dl.group(1), "download_url": g("dl")})
    return out, bad


def list_bulletins(fetch=None, limit=400):
    """JEDEN katalógový dopyt (GET ?query=, Accept: sparql-results+json). `fetch(url, headers)` -> bytes je vstrekované (testy bez siete)."""
    url = CATALOG_URL + "?" + urllib.parse.urlencode({"query": catalog_query(limit)}); hdr = {"Accept": "application/sparql-results+json"}
    if fetch is None:
        def fetch(u, h):
            with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=60) as r: return r.read(CATALOG_MAX_BYTES + 1)
    raw = fetch(url, hdr)
    if len(raw) > CATALOG_MAX_BYTES: raise UvoError("odpoveď katalógu presahuje limit")
    try: return parse_catalog(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError): raise UvoError("neplatný JSON katalógu")


def main(argv=None):
    ap = argparse.ArgumentParser(description="ÚVO Vestník: offline parser + kvalita (bez siete). Výstup len mimo repozitára.")
    ap.add_argument("bulletin", nargs="?"); ap.add_argument("--download-id"); ap.add_argument("--enumerate", action="store_true", help="JEDEN katalógový dopyt (sieť); vypíše zoznam vestníkov"); ap.add_argument("--out", help="JSON so záznamami (cesta MIMO repozitára)")
    a = ap.parse_args(argv)
    if a.enumerate:
        lst, bad = list_bulletins(); print(json.dumps({"vestnikov": len(lst), "odmietnute_riadky": bad, "najnovsie": lst[:5]}, ensure_ascii=False, indent=1)); return 0
    if not a.bulletin: ap.error("bulletin alebo --enumerate")
    if a.out:
        root = os.path.realpath(os.path.dirname(HERE)); o = os.path.realpath(a.out)
        if o == root or o.startswith(root + os.sep): ap.error("--out nesmie byť vnútri repozitára")
    with open(a.bulletin, "rb") as fh: raw = fh.read(MAX_BYTES + 1)
    recs, rep = parse_bulletin(raw, a.download_id)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh: json.dump(recs, fh, ensure_ascii=False)
    print(json.dumps({"report": rep, "kvalita": quality(recs, rep)}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
