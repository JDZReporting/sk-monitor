#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC (len oficiálne verejné dáta CRZ; žiadne súkromné hypotézy ani skóre)
"""
engine/crz_ingest.py — PROTOTYP klienta denného XML exportu CRZ (https://www.crz.gov.sk/export/YYYY-MM-DD.zip).
Dáta CRZ: licencia CC BY 4.0 (pri publikovaní uvádzať zdroj: Centrálny register zmlúv, Úrad vlády SR).

Zatiaľ NIE JE napojený na collect.py ani na workflowy a NEPREPÍNA automaticky na HTML scraping.
Nič nezapisuje do data/ — výstup ide len do pamäte, alebo do adresára zadaného cez --out (mimo verejného repa!).

MAPOVANIE POLÍ (overené porovnaním s HTML detailom CRZ a so store.json; oficiálnu schému sme neštudovali):
  OVERENÉ   ID == crzid (stabilný CRZ identifikátor; pri rozpore je záznam KONFLIKTNÝ a nespracuje sa)
  OVERENÉ   zs1 = objednávateľ, zs2 = dodávateľ; ico = IČO dodávateľa (zs2), ico1 = IČO objednávateľa (zs1)  (skrížené)
  OVERENÉ   nazov = číslo zmluvy, predmet = predmet; typ: 1='Zmluva', 2='Informácia o zmluve' (nie dodatok)
  OVERENÉ   suma_zmluva = 'Zmluvne dohodnutá čiastka' (pôvodná), suma_spolu = 'Celková čiastka' (vrátane dodatkov)
  PRAVDEPODOBNÉ druh=2 = dodatok (iba 'dodatok_kandidat')
  NEZNÁME   stav (2/3), druh, ref, chan (pravdepodobne čas poslednej zmeny), rezort, zdroj, potv_*, časové pásmo.
            Neznáme významy sa NEPOUŽÍVAJÚ na rozhodnutie "aktívna/neaktívna zmluva": žiadny stav nie je overený
            (STAV_OVERENE je prázdne) => záznam je 'neoverena_aktivita' a do agregátov sa nezapočíta, kým to
            niekto vedome nepovolí cez agreguj_hodnoty(povolene_stavy=...).
  SUMY      sú ZMLUVNÉ HODNOTY, nie skutočné platby. '0' je nerozlíšiteľná od 'neuvedená' => nikdy sa nemení na 0 €.
            suma_spolu dodatku (druh=2) je kumulatív celej zmluvy => pri dodatku sa suma do položky NEZAPISUJE
            (zabránenie dvojitému započítaniu); ostáva len v sidecari.
  IČO       'formálne platné' (6–8 číslic, vedúce nuly zachované) != 'potvrdená identita subjektu'
            (tá vzniká až porovnaním s RPO/RÚZ mimo tohto modulu).

Použitie:
  python3 engine/crz_ingest.py --selftest
  python3 engine/crz_ingest.py --date 2026-12-01 [--store data/store.json] [--out /cesta/mimo/repa]   (1 HTTP dopyt)
  python3 engine/crz_ingest.py --zip subor.zip --date 2026-12-01 [--store ...]                        (bez siete)
"""
import argparse, datetime, hashlib, io, json, os, re, sys, time, urllib.parse, urllib.request, urllib.error, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import Counter
from decimal import Decimal, InvalidOperation

EXPORT_URL = "https://www.crz.gov.sk/export/%s.zip"
DETAIL_URL = "https://www.crz.gov.sk/zmluva/%s/"
UA = {"User-Agent": "sk-monitor/1.0 (verejny monitoring; oficialny export CRZ)"}
MIN_INTERVAL_S = 2.0            # konzervatívne: max. 1 dopyt / 2 s (celoprocesový limit)
HTTP_TIMEOUT_S = 90
# --- pevné limity spracovania (reálny export: ~0,5 MB ZIP, ~5 MB XML, pomer ~10) ---
MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_XML_BYTES = 100 * 1024 * 1024
MAX_RATIO = 100                 # deklarovaný pomer rozbalené/komprimované
MAX_ZIP_MEMBERS = 4             # počet všetkých členov archívu
MAX_RECORDS = 200000
ZERO_DATES = {"", "0000-00-00", "0000-00-00 00:00:00"}
TYP_LABEL = {"1": "Zmluva", "2": "Informácia o zmluve"}   # overené na HTML detaile
STAV_OVERENE = frozenset()      # žiadny kód 'stav' nemá overený význam
KNOWN_FIELDS = {"nazov", "ID", "zs1", "zs2", "predmet", "datum_ucinnost", "datum_platnost_do", "suma_zmluva",
                "suma_spolu", "id", "poznamka", "rezort", "datum_zverejnene", "ico", "stav", "potv_ziadost",
                "potv_datum", "zdroj", "text_ucinnost", "sidlo", "ico1", "sidlo1", "potvrdenie", "typ", "datum",
                "popis", "druh", "ref", "internapozn", "popis_predmetu", "poznamka_zmena", "uvo", "crzid",
                "changelog", "chan", "prilohy"}
# polia položky, ktoré riadi export (nová verzia je autoritatívna); ostatné (category, zml_dodatky, overit, ...) sa zachovajú
MANAGED = ("title", "date", "suma", "dod", "meta", "url", "dod_ico", "dod_ico_zdroj", "obj_ico", "suma_zmluvna",
           "zml_typ", "zml_cislo", "zml_cislo_ref")
ALWAYS_PRESENT = ("title", "date", "suma", "dod", "meta", "url")   # prázdna hodnota nahradí starú (nezostane zastaraná)
MAX_ZMENY = 20
STAV_MARK = " · ⚠ stav CRZ %s neoverený%s — suma neoverená"
# SEKUNDÁRNA dokumentácia (Slovensko.Digital, status_id): 1 rozpracovaná, 2 zverejnená, 3 doplnená, 4 zrušená, 5 stiahnutá.
# Špecifikácia XML exportu CRZ to samotná nepotvrdzuje; stav zverejnenia != potvrdenie právnej účinnosti.
STAV_POPIS = {"1": "rozpracovaná", "2": "zverejnená", "3": "doplnená", "4": "zrušená", "5": "stiahnutá"}
NBSP_EUR = " €"


class IngestError(Exception):
    """Chyba stiahnutia/integrity/parsovania exportu (zrozumiteľná správa, bez citlivých údajov)."""


class IdConflict(IngestError):
    """ID a crzid sa v jednom zázname nezhodujú — záznam sa nespracuje."""


# ----------------------------------------------------------------------------- sieť
class RateLimiter:
    def __init__(self, interval=MIN_INTERVAL_S, clock=time.monotonic, sleep=time.sleep):
        self.interval, self.clock, self.sleep, self.last = interval, clock, sleep, None

    def wait(self):
        if self.last is not None:
            d = self.interval - (self.clock() - self.last)
            if d > 0: self.sleep(d)
        self.last = self.clock()


_LIMITER = RateLimiter()


def export_url(date):
    d = datetime.date.fromisoformat(date)     # validácia (ValueError pri nesprávnom vstupe)
    return EXPORT_URL % d.isoformat()


def download_export(date, limiter=None, opener=urllib.request.urlopen):
    """Stiahne denný ZIP (JEDEN dopyt, bez opakovania). Kontroluje HTTP stav, veľkosť a podpis ZIP."""
    (limiter or _LIMITER).wait()
    req = urllib.request.Request(export_url(date), headers=UA)
    try:
        with opener(req, timeout=HTTP_TIMEOUT_S) as r:
            status = getattr(r, "status", 200)
            if status != 200: raise IngestError("HTTP %s" % status)
            clen = r.headers.get("Content-Length")
            if clen and clen.isdigit() and int(clen) > MAX_ZIP_BYTES: raise IngestError("export je príliš veľký")
            data = r.read(MAX_ZIP_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise IngestError("HTTP %s" % e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise IngestError("sieťová chyba: %s" % type(e).__name__)
    if len(data) > MAX_ZIP_BYTES: raise IngestError("export je príliš veľký")
    if not data.startswith(b"PK"): raise IngestError("odpoveď nie je ZIP")
    return data


# ----------------------------------------------------------------------------- ZIP + XML
def _precheck_zip(infos):
    """Kontrola metaúdajov PRED akoukoľvek dekompresiou (aj pred testzip())."""
    if len(infos) > MAX_ZIP_MEMBERS: raise IngestError("príliš veľa členov ZIPu (%d)" % len(infos))
    total = 0
    for i in infos:
        n = i.filename
        if n.startswith(("/", "\\")) or ".." in re.split(r"[/\\]", n) or ":" in n: raise IngestError("nebezpečný názov člena")
        if i.flag_bits & 0x1: raise IngestError("šifrovaný člen ZIPu")
        if i.is_dir(): continue
        if i.file_size > MAX_XML_BYTES: raise IngestError("člen ZIPu je príliš veľký")
        if i.file_size > 0 and i.compress_size <= 0: raise IngestError("neplatná deklarovaná veľkosť člena")
        if i.compress_size > 0 and i.file_size / i.compress_size > MAX_RATIO: raise IngestError("podozrivý kompresný pomer")
        total += i.file_size
    if total > MAX_XML_BYTES: raise IngestError("celková deklarovaná veľkosť je príliš veľká")


def extract_xml(zip_bytes):
    """Overí ZIP a vráti bajty jediného XML. Nič sa nezapisuje na disk."""
    if len(zip_bytes) > MAX_ZIP_BYTES: raise IngestError("ZIP je príliš veľký")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            infos = zf.infolist()
            _precheck_zip(infos)                                    # 1) metaúdaje, 2) až potom dekompresia
            xmls = [i for i in infos if i.filename.lower().endswith(".xml") and not i.is_dir()]
            if len(xmls) != 1: raise IngestError("ZIP musí obsahovať presne 1 XML (nájdených %d)" % len(xmls))
            bad = zf.testzip()
            if bad: raise IngestError("poškodený ZIP (člen %s)" % os.path.basename(bad))
            with zf.open(xmls[0]) as fh:                            # čítanie ohraničené limitom (CRC sa overí na konci)
                data = fh.read(MAX_XML_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError):
        raise IngestError("poškodený alebo nepodporovaný ZIP")
    if len(data) > MAX_XML_BYTES: raise IngestError("XML je príliš veľké")
    return data


_DTD_RE = re.compile(rb"<!\s*(?:doctype|entity)", re.I)
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")


def check_xml_safe(b):
    """Povolené je výhradne UTF-8. DTD/ENTITY sa hľadajú v CELOM dokumente (bez ohľadu na veľkosť písmen)."""
    if b.startswith(_UTF16_BOMS) or b[:4] in (b"\x00<\x00?", b"<\x00?\x00", b"\x00\x00\x00<", b"<\x00\x00\x00"):
        raise IngestError("nepodporované kódovanie XML (len UTF-8)")
    body = b[3:] if b.startswith(b"\xef\xbb\xbf") else b
    m = re.match(rb"\s*<\?xml[^>]*?encoding\s*=\s*['\"]([^'\"]+)['\"]", body[:400], re.I)
    if m and m.group(1).strip().lower() not in (b"utf-8", b"utf8"):
        raise IngestError("nepodporované kódovanie XML (len UTF-8)")
    try:
        b.decode("utf-8")
    except UnicodeDecodeError:
        raise IngestError("XML nie je platné UTF-8")
    if _DTD_RE.search(b): raise IngestError("XML obsahuje DTD/ENTITY — odmietnuté")


def parse_xml(xml_bytes):
    check_xml_safe(xml_bytes)
    try:
        root = ET.fromstring(xml_bytes, parser=ET.XMLParser(encoding="utf-8"))
    except ET.ParseError as e:
        raise IngestError("neplatné XML: %s" % str(e)[:80])
    if root.tag != "zmluvy": raise IngestError("neočakávaný koreň <%s>" % root.tag[:30])
    zs = root.findall("zmluva")
    if len(zs) > MAX_RECORDS: raise IngestError("príliš veľa záznamov")
    out = []
    for z in zs:
        r = {c.tag: (c.text or "").strip() for c in z if c.tag != "prilohy"}
        r["_prilohy"] = [{c.tag: (c.text or "").strip() for c in p} for p in z.findall("prilohy/priloha")]
        r["_polia"] = sorted(c.tag for c in z)
        out.append(r)
    return out


# ----------------------------------------------------------------------------- normalizácia
def ico_checksum_ok(v):
    """Formálny kontrolný súčet 8-miestneho IČO (informatívne; nepotvrdzuje identitu). None = nie je 8-miestne."""
    if not re.fullmatch(r"\d{8}", v or ""): return None
    r = sum(int(c) * w for c, w in zip(v[:7], range(8, 1, -1))) % 11
    c = 1 if r == 0 else 0 if r == 1 else 11 - r
    return c == int(v[7])


def norm_ico(v):
    """IČO ako reťazec (zachová vedúce nuly, nepadduje). FORMÁLNA platnosť: 6–8 číslic.
    Vráti (hodnota|None, stav) kde stav in {'ok','chyba','neplatne'}. Identita sa tu NEPOTVRDZUJE."""
    v = re.sub(r"\s", "", v or "")
    if not v: return None, "chyba"
    if re.fullmatch(r"\d{6,8}", v): return v, "ok"
    return None, "neplatne"


def norm_datum(v):
    """'YYYY-MM-DD[ HH:MM:SS]' -> 'YYYY-MM-DD'; '0000-00-00' a prázdne -> None (chýba, nie dátum)."""
    v = (v or "").strip()
    if v in ZERO_DATES: return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if not m: return None
    try:
        return datetime.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def norm_chan(v):
    """Čas poslednej zmeny (význam NEPOTVRDENÝ) — iba ako kľúč poradia verzií; neplatné/nulové -> ''."""
    v = (v or "").strip()
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", v) and not v.startswith("0000") else ""


_AMT_RE = re.compile(r"-?\d{1,13}(?:\.\d+)?")


def norm_suma(v):
    """Vráti (Decimal|None, stav); stav: 'zadana' (>0) | 'nula_v_exporte' (0; nerozlíšiteľné od 'neuvedená')
    | 'chyba' (prázdne) | 'zaporna' | 'neplatna'. Nula/chýbajúca/záporná/neplatná hodnota -> None (nikdy 0 €)."""
    v = (v or "").strip()
    if v == "": return None, "chyba"
    if not _AMT_RE.fullmatch(v): return None, "neplatna"
    try:
        d = Decimal(v)
    except InvalidOperation:
        return None, "neplatna"
    if d < 0: return None, "zaporna"
    return (d, "zadana") if d > 0 else (None, "nula_v_exporte")


def fmt_suma(d):
    """Rovnaký formát ako collect.py zo stránky CRZ: '796 904,93\\xa0€'."""
    return "{:,.2f}".format(d).replace(",", " ").replace(".", ",") + NBSP_EUR


_UVO_PATH = re.compile(r"/(?:vyhladavanie/)?vyhladavanie-zakaziek/detail/(\d{1,9})/?")


def uvo_id(v):
    """ID zákazky len z OFICIÁLNEHO URL ÚVO (https, www.uvo.gov.sk, tvar .../vyhladavanie-zakaziek/detail/<ID>).
    Dotaz/fragment sa ignoruje. Vráti (id|None, stav). Samotný odkaz NIE JE potvrdené prepojenie s našou databázou."""
    v = (v or "").strip()
    if not v: return None, "ziadny"
    try:
        u = urllib.parse.urlsplit(v)
        ok = u.scheme == "https" and u.hostname == "www.uvo.gov.sk" and u.port in (None, 443) and not u.username
    except ValueError:
        return None, "neoveritelny"
    if ok:
        m = _UVO_PATH.fullmatch(u.path)
        if m: return m.group(1), "overitelny_odkaz"
    return None, "neoveritelny"


def normalize(rec, export_date):
    """Jeden XML záznam -> (item v schéme store.json, ext = rozšírené/neschválené polia, NIKDY nie do verejného store)."""
    zid, cz = rec.get("ID", ""), rec.get("crzid", "")
    if not re.fullmatch(r"\d+", zid): raise IngestError("záznam bez platného ID")
    if cz and cz != zid: raise IdConflict("%s != %s" % (zid, cz))
    dod_ico, dod_st = norm_ico(rec.get("ico"))      # ico  = IČO dodávateľa (overené)
    obj_ico, obj_st = norm_ico(rec.get("ico1"))     # ico1 = IČO objednávateľa (overené)
    sz, sz_st = norm_suma(rec.get("suma_zmluva"))   # pôvodná zmluvná čiastka
    ss, ss_st = norm_suma(rec.get("suma_spolu"))    # celková čiastka (vrátane dodatkov)
    dod, obj = rec.get("zs2", ""), rec.get("zs1", "")   # zs2 = dodávateľ, zs1 = objednávateľ (overené)
    cislo = rec.get("nazov", "")
    pub = norm_datum(rec.get("datum_zverejnene"))
    dodatok = rec.get("druh") == "2"                 # NEPOTVRDENÉ oficiálne
    uid, ust = uvo_id(rec.get("uvo"))
    stav = rec.get("stav", "")
    item = {"id": "z-" + zid, "source": "zmluvy", "title": rec.get("predmet") or cislo, "date": pub or "",
            "category": "Ostatné", "blok": "",   # kategóriu dopočíta existujúci krok v collect.py
            "suma": "", "dod": dod,
            "meta": "Dodávateľ: %s → Objednávateľ: %s%s" % (dod, obj, " · č. " + cislo if cislo else ""),
            "url": DETAIL_URL % zid}
    if ss is not None and not dodatok:               # pri dodatku je suma_spolu kumulatív zmluvy -> nezapisovať (dvojité započítanie)
        item["suma"] = fmt_suma(ss); item["suma_zmluvna"] = float(ss)
    if dod_ico: item["dod_ico"] = dod_ico; item["dod_ico_zdroj"] = "crz"
    if obj_ico: item["obj_ico"] = obj_ico
    if rec.get("typ") in TYP_LABEL: item["zml_typ"] = TYP_LABEL[rec["typ"]]
    if cislo: item["zml_cislo"] = cislo
    if rec.get("ref"): item["zml_cislo_ref"] = rec["ref"]
    ext = {"crz_id": zid, "export": export_date, "crzid_chyba": not cz,
           "druh": rec.get("druh", ""), "typ_kod": rec.get("typ", ""), "stav": stav,
           "stav_overeny": stav in STAV_OVERENE, "klasifikacia": "overena" if stav in STAV_OVERENE else "neoverena_aktivita",
           "chan": norm_chan(rec.get("chan")), "chan_raw": rec.get("chan", ""), "datum_zverejnene_raw": rec.get("datum_zverejnene", ""),
           "datum_podpisu": norm_datum(rec.get("datum")), "datum_ucinnost": norm_datum(rec.get("datum_ucinnost")),
           "datum_platnost_do": norm_datum(rec.get("datum_platnost_do")),
           "suma_povodna": str(sz) if sz is not None else None, "suma_povodna_stav": sz_st,
           "suma_celkom": str(ss) if ss is not None else None, "suma_celkom_stav": ss_st,
           "celkom_mensia_ako_povodna": bool(sz is not None and ss is not None and ss < sz),
           "suma_je_hodnota_zmluvy_nie_platba": True,
           "dod_ico_stav": dod_st, "dod_ico_ks": ico_checksum_ok(dod_ico), "dod_ico_identita": "nepotvrdena",
           "obj_ico_stav": obj_st, "obj_ico_ks": ico_checksum_ok(obj_ico), "obj_ico_identita": "nepotvrdena",
           "uvo_id": uid, "uvo_stav": ust, "uvo_prepojenie": "nepotvrdene", "uvo_raw_neprazdne": bool(rec.get("uvo")),
           "prilohy_n": len(rec.get("_prilohy", [])), "dodatok_kandidat": dodatok,
           "nezname_polia": sorted(set(rec.get("_polia", [])) - KNOWN_FIELDS)}
    return item, ext


def fingerprint(item, ext):
    """Odtlačok obsahu záznamu. 'chan' sa do odtlačku NEzahŕňa (význam nepotvrdený, nie je autoritatívny čas zmeny)."""
    skip = {"export", "fp", "export_prvy", "export_posledny", "zip_sha256", "zmeny", "povod", "povod_pred_importom",
            "chan", "chan_raw", "konflikty"}
    blob = json.dumps([item, {k: v for k, v in ext.items() if k not in skip}], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------------------- ingest (merge do pamäte)
def _s(v):
    return None if v is None else str(v)


def _merge(old, new, has_sidecar, rep):
    """Aplikuje novú verziu na existujúcu položku. Vráti (merged, zmeny). Nová hodnota prepíše starú; chýbajúca hodnota
    v novej verzii odstráni starú (ak pochádzala z exportu), inak sa stará ponechá, ale hlási sa v reporte."""
    merged, zmeny = dict(old), []
    for f in MANAGED:
        ov, nv = old.get(f), new.get(f)
        if f in ALWAYS_PRESENT or nv is not None:
            if nv is None: nv = ""
            if ov != nv:
                if ov not in (None, ""): zmeny.append({"pole": f, "stara": _s(ov), "nova": _s(nv)})
                merged[f] = nv
        elif ov is not None:                      # nová verzia hodnotu nemá
            if has_sidecar:                       # predchádzajúca verzia z exportu -> odstrániť, nie potichu ponechať
                zmeny.append({"pole": f, "stara": _s(ov), "nova": None}); merged.pop(f)
            elif not (f == "dod_ico_zdroj" and "dod_ico" in merged):
                rep["html_hodnota_bez_exportu"] += 1   # hodnota z HTML detailu export nepotvrdzuje — ponechaná, ale nahlásená
    return merged, zmeny


def ingest(records, export_date, existing_items=None, sidecar=None, now_iso=None, zip_sha256=None, stav_ok=None, nove_povolene=True):
    """Spracuje záznamy exportu voči existujúcim položkám. Vráti (items, sidecar, report). Idempotentné.
    sidecar = {crz_id: {...}} — SÚKROMNÉ/neschválené polia a dôkaz pôvodu, nie do verejného repozitára.
    nove_povolene=False (dodatočne obnovený export staršieho dňa, keď už je spracovaný novší): záznam, ktorý vo store ešte nie je,
    sa NEpridá — nemožno overiť, či novší export nemal novšiu verziu (napr. vyradenú filtrom); eviduje sa ako 'nove_preskocene'."""
    now_iso = now_iso or datetime.datetime.now(datetime.timezone.utc).isoformat()
    items = [dict(i) for i in (existing_items or [])]
    by_id = {i["id"]: n for n, i in enumerate(items)}
    sidecar = {k: dict(v) for k, v in (sidecar or {}).items()}
    keys = ("zaznamov_v_xml", "nove", "aktualizacie", "nezmenene", "duplicity_v_exporte", "konfliktne_duplicity",
            "zahodene_bez_id", "konflikt_id", "odmietnute_starsie", "konfliktne_verzie", "zmena_len_sidecar",
            "html_hodnota_bez_exportu", "dodatok_kandidat", "zmeny_poli", "odmietnute_html_last_seen", "nove_preskocene")
    rep = Counter({k: 0 for k in keys}); chyby, konflikty, dup_konf = [], [], set()
    best, degraded, html_rej = {}, set(), []
    for r in records:
        try:
            item, ext = normalize(r, export_date)
        except IdConflict as e:
            rep["konflikt_id"] += 1; konflikty.append(str(e)); continue
        except IngestError as e:
            rep["zahodene_bez_id"] += 1; chyby.append(str(e)); continue
        rep["zaznamov_v_xml"] += 1
        if stav_ok is not None and ext["stav"] not in stav_ok:     # neoverený stav: sumy sa NEpovažujú za aktuálne, upozornenie v meta
            ext["suma_neaktualna"] = True
            item["suma"] = ""; item.pop("suma_zmluvna", None); item["meta"] += STAV_MARK % (ext["stav"] or "?", " (sek. dokumentácia: %s)" % STAV_POPIS[ext["stav"]] if ext["stav"] in STAV_POPIS else "")
            degraded.add(item["id"])
        k = item["id"]; fp = fingerprint(item, ext)
        if k in best:
            rep["duplicity_v_exporte"] += 1
            if best[k][2] != fp:       # rovnaké ID, odlišný obsah: poradie nemožno určiť ('chan' nie je autoritatívny)
                rep["konfliktne_duplicity"] += 1; dup_konf.add(k)
            continue                   # ponechá sa PRVÝ výskyt (deterministicky); konflikt je evidovaný
        best[k] = (item, ext, fp)
    for k in sorted(best):
        item, ext, fp = best[k]
        ext["fp"] = fp; ext["zip_sha256"] = zip_sha256; ext["konflikty"] = []
        if k in dup_konf: ext["konflikty"].append({"export": export_date, "druh": "odlisna_duplicita_v_exporte"})
        old_sc = sidecar.get(ext["crz_id"])
        if k in by_id:
            old = items[by_id[k]]
            ref = ((old_sc or {}).get("export_posledny") or old.get("last_seen") or "")[:10]
            if export_date < ref:       # PORADIE VERZIÍ: rozhoduje dátum exportu, nikdy 'chan'
                rep["odmietnute_starsie"] += 1
                if not old_sc:           # referenčný čas je HTML/neznámy last_seen -> eviduj (posúdenie pokrytia výpadku)
                    rep["odmietnute_html_last_seen"] += 1; html_rej.append(item["id"])
                if old_sc: old_sc["konflikty"] = (old_sc.get("konflikty", []) + [{"export": export_date, "druh": "starsi_export_odmietnuty", "novsi": ref}])[-MAX_ZMENY:]
                continue
            if old_sc and export_date == old_sc.get("export_posledny") and old_sc.get("fp") != fp:
                rep["konfliktne_verzie"] += 1       # ten istý deň exportu, iný obsah — ktorá verzia je správna, nevieme
                old_sc["konflikty"] = (old_sc.get("konflikty", []) + [{"export": export_date, "druh": "rovnaky_export_iny_obsah", "zip_sha256": zip_sha256}])[-MAX_ZMENY:]
                continue
            if ext["dodatok_kandidat"]:      # suma_spolu dodatku je kumulatív zmluvy: existujúce sumy sa NEmenia (ani nemažú)
                for f in ("suma", "suma_zmluvna"):
                    if f in old: item[f] = old[f]
                    else: item.pop(f, None)
            merged, zmeny = _merge(old, item, bool(old_sc), rep)
            if k in degraded and "suma_zmluvna" in merged:           # stará suma sa nesmie ostať ako aktuálna
                zmeny.append({"pole": "suma_zmluvna", "stara": _s(merged["suma_zmluvna"]), "nova": None}); merged.pop("suma_zmluvna")
            item_changed, side_changed = merged != old, bool(old_sc) and old_sc.get("fp") != fp
            if old_sc and old_sc.get("chan") and ext["chan"] and ext["chan"] < old_sc["chan"]:
                ext["konflikty"].append({"export": export_date, "druh": "chan_klesol_pri_novsom_exporte"})   # vyhráva novší export
            if not item_changed and not side_changed:
                rep["nezmenene"] += 1
                old["last_seen"] = max(old.get("last_seen") or "", export_date)
                if old_sc: old_sc["export_posledny"] = max(old_sc.get("export_posledny") or "", export_date)
                continue
            if item_changed:
                merged["first_seen"] = old.get("first_seen") or now_iso
                items[by_id[k]] = merged
                rep["aktualizacie"] += 1; rep["zmeny_poli"] += len(zmeny)
            else:
                rep["zmena_len_sidecar"] += 1
            cur = items[by_id[k]]; cur["last_seen"] = max(cur.get("last_seen") or "", export_date)
            ext["zmeny"] = ((old_sc or {}).get("zmeny", []) + [{"export": export_date, **z} for z in zmeny])[-MAX_ZMENY:]
            ext["export_prvy"] = (old_sc or {}).get("export_prvy") or export_date
            ext["povod_pred_importom"] = "export" if old_sc else "html_alebo_neznamy"
            ext["konflikty"] = ((old_sc or {}).get("konflikty", []) + ext["konflikty"])[-MAX_ZMENY:]
        else:
            if not nove_povolene:
                rep["nove_preskocene"] += 1; continue
            rep["nove"] += 1
            item["first_seen"], item["last_seen"] = now_iso, export_date
            items.append(item); by_id[k] = len(items) - 1
            ext["zmeny"] = []; ext["export_prvy"] = export_date
        ext["export_posledny"] = export_date
        ext["povod"] = {"zdroj": "crz_xml_export", "url": export_url(export_date), "licencia": "CC BY 4.0"}
        if ext["dodatok_kandidat"]: rep["dodatok_kandidat"] += 1
        sidecar[ext["crz_id"]] = ext
    rep = dict(rep); rep["chyby"] = chyby[:5]; rep["konflikty_id"] = konflikty[:20]; rep["odmietnute_html_ids"] = html_rej[:200]
    return items, sidecar, rep


def agreguj_hodnoty(sidecar, povolene_stavy=frozenset()):
    """Súčet ZMLUVNÝCH hodnôt (suma_celkom; NIE platieb). Bez dvojitého započítania: dodatky (druh=2) sa vynechajú,
    lebo ich suma_spolu je kumulatív zmluvy. Zahrnuté sú len záznamy s výslovne povoleným kódom 'stav'
    (predvolene žiadny — význam stavu nie je overený)."""
    tot, n, vyn = Decimal(0), 0, Counter()
    for e in sidecar.values():
        if e.get("dodatok_kandidat"): vyn["dodatok"] += 1
        elif e.get("stav") not in povolene_stavy: vyn["stav_neovereny"] += 1
        elif e.get("suma_celkom_stav") != "zadana": vyn["bez_sumy"] += 1
        else: tot += Decimal(e["suma_celkom"]); n += 1
    return {"pocet": n, "hodnota_zmluv_eur_nie_platby": str(tot), "vynechane": dict(vyn)}


# ----------------------------------------------------------------------------- metriky kvality
def quality_metrics(records, sidecar_new, export_date):
    """Kompaktné metriky (hodnota, numerator, denominator, method) — v štýle tools/data_quality.py."""
    ex = list(sidecar_new.values()); u = len(ex)
    def M(num, den, method): return {"hodnota": round(100.0 * num / den, 1) if den else None, "numerator": num,
                                     "denominator": den, "method": method}
    c = lambda key, val: sum(e[key] == val for e in ex)
    ks = [e["dod_ico_ks"] for e in ex if e["dod_ico_stav"] == "ok" and e["dod_ico_ks"] is not None]
    bad = ("zaporna", "neplatna")
    return {
        "export_datum": export_date, "zaznamov_xml": len(records), "unikatnych_id": u,
        "dod_ico_formalne_platne": M(c("dod_ico_stav", "ok"), u, "ico (dodávateľ) 6–8 číslic / unikátne; identita NEpotvrdená"),
        "dod_ico_chyba": M(c("dod_ico_stav", "chyba"), u, "ico prázdne / unikátne (chýba ≠ 0)"),
        "dod_ico_neplatne": M(c("dod_ico_stav", "neplatne"), u, "ico neprázdne, ale nie 6–8 číslic"),
        "dod_ico_kontrolny_sucet_ok": M(sum(ks), len(ks), "8-miestne ico s platným kontrolným súčtom (informatívne)"),
        "obj_ico_formalne_platne": M(c("obj_ico_stav", "ok"), u, "ico1 (objednávateľ) 6–8 číslic / unikátne"),
        "suma_celkom_zadana": M(c("suma_celkom_stav", "zadana"), u, "suma_spolu > 0 / unikátne (hodnota zmluvy, nie platba)"),
        "suma_celkom_nula": M(c("suma_celkom_stav", "nula_v_exporte"), u, "suma_spolu == 0 (nerozlíšiteľné od 'neuvedená')"),
        "suma_zaporna_alebo_neplatna": sum(e["suma_celkom_stav"] in bad or e["suma_povodna_stav"] in bad for e in ex),
        "celkom_mensia_ako_povodna": sum(e["celkom_mensia_ako_povodna"] for e in ex),
        "uvo_overitelny_odkaz": M(c("uvo_stav", "overitelny_odkaz"), u, "oficiálny URL ÚVO s ID / unikátne (nie potvrdené prepojenie)"),
        "uvo_neoveritelny": c("uvo_stav", "neoveritelny"),
        "stavy": dict(Counter(e["stav"] for e in ex)), "druhy": dict(Counter(e["druh"] for e in ex)),
        "dodatok_kandidat_druh2": sum(e["dodatok_kandidat"] for e in ex),
        "neoverena_aktivita": c("klasifikacia", "neoverena_aktivita"),
        "zverejnene_ine_ako_export": sum((e["datum_zverejnene_raw"] or "")[:10] != export_date for e in ex),
        "chan_neplatny": sum(not e["chan"] for e in ex), "crzid_chyba": sum(e["crzid_chyba"] for e in ex),
        "nezname_polia": sorted({f for e in ex for f in e["nezname_polia"]}),
    }


# ----------------------------------------------------------------------------- vysoká úroveň
def run(date, zip_bytes=None, store_path=None, out_dir=None, limiter=None, opener=urllib.request.urlopen):
    zb = zip_bytes if zip_bytes is not None else download_export(date, limiter=limiter, opener=opener)
    sha = hashlib.sha256(zb).hexdigest()
    records = parse_xml(extract_xml(zb))
    existing = []
    if store_path:
        try:
            with open(store_path, encoding="utf-8") as fh: existing = json.load(fh).get("items", [])
        except (OSError, ValueError, AttributeError): raise IngestError("store sa nepodarilo načítať")
    items, sidecar, rep = ingest(records, date, existing_items=[i for i in existing if i.get("source") == "zmluvy"], zip_sha256=sha)
    rep["metriky"] = quality_metrics(records, sidecar, date)
    rep["export_zip_b"] = len(zb); rep["export_zip_sha256"] = sha
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        for name, obj in (("crz_items_%s.json" % date, items), ("crz_sidecar_%s.json" % date, sidecar)):
            with open(os.path.join(out_dir, name), "w", encoding="utf-8") as fh: json.dump(obj, fh, ensure_ascii=False)
    return items, sidecar, rep


def _selftest():
    import unittest, importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(os.path.dirname(here), "tools", "test_crz_ingest.py")
    sp = importlib.util.spec_from_file_location("test_crz_ingest", p); m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)
    r = unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.loadTestsFromModule(m))
    return 0 if r.wasSuccessful() else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="CRZ XML ingest (prototyp)")
    ap.add_argument("--selftest", action="store_true"); ap.add_argument("--date"); ap.add_argument("--zip")
    ap.add_argument("--store"); ap.add_argument("--out")
    a = ap.parse_args(argv)
    if a.selftest: return _selftest()
    if not a.date: ap.error("--date je povinný")
    zb = None
    if a.zip:
        with open(a.zip, "rb") as fh: zb = fh.read()
    try:
        _, _, rep = run(a.date, zip_bytes=zb, store_path=a.store, out_dir=a.out)
    except IngestError as e:
        print("CHYBA:", e); return 2
    print(json.dumps(rep, ensure_ascii=False, indent=1)); return 0


if __name__ == "__main__":
    sys.exit(main())
