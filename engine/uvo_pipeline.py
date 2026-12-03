#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC (kód). Stav, záznamy a metriky patria VÝHRADNE do súkromného adresára (findings); nikdy do verejného repozitára.
"""
engine/uvo_pipeline.py — INKREMENTÁLNA pipeline ÚVO Vestníkov nad engine/uvo_ingest.py (PRÍPRAVA; neaktivovaná, bez produkčného workflowu).

  katalóg (SPARQL, stránkovaný, stabilné zoradenie) -> plán (nové / zmenené / opakovania; najnovšie prvé; limit na beh)
  -> stiahnutie 1 vestníka -> uvo_ingest.parse_bulletin -> zlúčenie do úložiska verzií -> atómický zápis (dáta, index, manifest AŽ NAKONIEC)

Úložisko (state_dir, súkromné):
  manifest.json            distribúcie: stav ok|failed, pokusy, trieda chyby, sha256, `upravene` z katalógu, počty podľa formátu
  index.json               rid -> {shard, sha, notice_id, verzia, druh, dist, vd, flags}; malý, stačí na dedup a metriky
  zaznamy/<RRRR-MM>.json   rid -> normalizovaný záznam (mesiac podľa dátumu vestníka)
  kvalita.json             metriky + Source Health záznam posledného behu
Zásady:
  * Limit katalógu NIE JE úplnosť: stránkuje sa (OFFSET + ORDER BY DESC(?iss) ?d); `katalog.uplny` je true len ak sa dosiahol koniec katalógu
    (krátka stránka) alebo záznamy starší než začiatok okna; inak je výsledok označený ako neúplný (limit_stranok / chyba stránky / nestabilné stránkovanie).
  * Jedna lokálna chyba (zlý formát, HTTP 403/404) NEzastaví ostatné vestníky; systémový výpadok (sieť, 5xx, 429) beh ukončí.
  * Verzie: rid = notice_id:verzia (formuláre) alebo sub:<submissionId>. Staršia verzia doručená neskôr sa uloží ako história, ale `aktualna` verzia
    sa určuje podľa čísla verzie (nie poradia príchodu). Rovnaký rid + iný obsah: z TEJ ISTEJ distribúcie (nová verzia súboru) = zmena (nahrádza,
    predošlý sha sa eviduje); z INEJ distribúcie = konflikt (ponechá sa prvý, eviduje sa). Dvojité započítanie: počíta sa podľa notice_id, nie rid.
  * Hypotetické väzby (ORG/LOT/TPA/TEN/CON) sa preberajú z uvo_ingest bezo zmeny (kľúče *_hypoteza); pipeline z nich nič nepovyšuje na potvrdené.
  * Rozlíšenie: zdroj nedostupný (siet/http) ≠ neznámy formát (UvoError) ≠ chýbajúca hodnota (vyplnenosť v metrikách).
  * Úplnosť má TRI nezávislé úrovne: (1) katalóg (`katalog_uplny`), (2) spracovanie nájdených vestníkov (`najdene_vestniky_spracovane`),
    (3) obsah položiek (odmietnuté/čiastočné/sporné). Počet vestníkov, ktoré katalóg nemá, je NEZNÁMY (`vsetky_vydane_vestniky: "nezname"`).
    Nespracované XML SppInfo sa eviduje samostatne (nie je chyba ani odmietnutie). Hranica okna: dct:issued sa porovnáva s rezervou 1 deň
    (UTC vs. Europe/Bratislava), bez dct:issued => katalóg sa nepovažuje za úplný.
  * Prerušenie procesu: poradie shardy -> index -> manifest. Nasledujúci beh robí obnovu (recover): index bez záznamu v shardoch sa zahodí a
    príslušné distribúcie sa vrátia na opätovné spracovanie; osirelé záznamy v shardoch (bez indexu) sa pri zápise odstránia.
  * Sporné verzie (rovnaký rid, iný obsah z inej distribúcie) sa NEvydávajú potichu za aktuálne: počítajú sa (`sporne_aktualne`) a zber nie je „bez medzier“.
  * Bez siete, pokiaľ sa nepoužije net_* (vstrekované fetchery => testy offline).
"""
import argparse, copy, datetime, hashlib, json, os, re, sys, time, importlib.util, urllib.error, urllib.parse, urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
U = sys.modules.get("uvo_ingest")
if U is None:
    _sp = importlib.util.spec_from_file_location("uvo_ingest", os.path.join(HERE, "uvo_ingest.py"))
    U = importlib.util.module_from_spec(_sp); sys.modules["uvo_ingest"] = U; _sp.loader.exec_module(U)

MANIFEST_VERSION = 1
# Odporúčané KONZERVATÍVNE limity pre budúcu aktiváciu (neaktivované): okno 14 dní, 3 stiahnutia/beh, 2 behy denne, 5 pokusov, stránky po 200 (max 5).
DEFAULTS = {"start_date": None, "window_days": 14, "max_downloads": 3, "max_attempts": 5, "page_size": 200, "max_catalog_pages": 5}
MIN_INTERVAL_S = 2.0
MAX_BULLETIN_BYTES = 50 * 1024 * 1024
SYSTEMIC = ("siet", "http_429")


class PipelineError(Exception):
    pass


class FetchError(Exception):
    """klasa: 'siet' | 'http_<kód>' | 'prilis_velke'."""
    def __init__(self, klasa): super().__init__(klasa); self.klasa = klasa


def _systemic(k): return k in SYSTEMIC or k.startswith("http_5")


def _err_group(k):
    return "neznamy_format" if k in ("format", "format_bez_zaznamov") else ("zdroj_nedostupny" if (k == "siet" or k.startswith("http_") or k == "prilis_velke") else "ine")


# ----------------------------------------------------------------------------- atómický zápis + manifest
def atomic_write_json(path, obj, indent=None):
    d = os.path.dirname(os.path.abspath(path)); os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".%s.tmp.%d" % (os.path.basename(path), os.getpid()))
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":")); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass


def empty_manifest(): return {"version": MANIFEST_VERSION, "zaciatok": None, "distribucie": {}, "posledny_pokus_utc": None, "posledny_uspech_utc": None, "posledny_zber_bez_medzier_utc": None}


def load_json(path, default, validate=None):
    """Chýbajúci súbor = prvý beh. POŠKODENÝ súbor sa potichu NErestartuje (hrozilo by nechcené preťahovanie) — chyba."""
    if not os.path.exists(path): return default
    try:
        with open(path, encoding="utf-8") as fh: o = json.load(fh)
        if validate and not validate(o): raise ValueError("štruktúra")
        return o
    except (OSError, ValueError, TypeError) as e:
        raise PipelineError("súbor %s sa nepodarilo načítať: %s" % (os.path.basename(path), type(e).__name__))


def _valid_manifest(m):
    return isinstance(m, dict) and m.get("version") == MANIFEST_VERSION and isinstance(m.get("distribucie"), dict) and all(
        isinstance(v, dict) and v.get("stav") in ("ok", "failed") for v in m["distribucie"].values())


def check_private_dir(path):
    """Stav/výstupy nesmú byť vnútri verejného repozitára (sk-monitor)."""
    root, p = os.path.realpath(os.path.dirname(HERE)), os.path.realpath(path)
    if p == root or p.startswith(root + os.sep): raise PipelineError("state_dir nesmie byť vnútri verejného repozitára")
    return p


# ----------------------------------------------------------------------------- katalóg (stránkovanie + úplnosť)
def _day(s): return (s or "")[:10]
BOUNDARY_MARGIN_DAYS = 1      # dct:issued je v UTC; rezerva pri hranici okna (Europe/Bratislava), radšej zahrnúť než stratiť


def _lo(start):
    return (datetime.date.fromisoformat(start) - datetime.timedelta(days=BOUNDARY_MARGIN_DAYS)).isoformat()


def in_window(e, start): return bool(e.get("katalogizovane")) and _day(e["katalogizovane"]) >= _lo(start)


def enumerate_catalog(fetch, start, page_size=200, max_pages=5):
    """Stránkuje katalóg (najnovšie katalogizované prvé). Vráti (vestniky, info). `info.uplny` = True LEN pri dosiahnutí konca katalógu (krátka
    stránka) alebo záznamov starších než `start`; limit stránok, chyba stránky alebo nestabilné stránkovanie => False (+ dôvod)."""
    out, seen, info = [], set(), {"uplny": False, "stranok": 0, "riadkov": 0, "neplatne_riadky": 0, "duplicity_medzi_strankami": 0, "dovod": None, "chyba": None}
    hdr = {"Accept": "application/sparql-results+json"}
    for page in range(max_pages):
        url = U.CATALOG_URL + "?" + urllib.parse.urlencode({"query": U.catalog_query(page_size, offset=page * page_size)})
        try:
            raw = fetch(url, hdr)
            if len(raw) > U.CATALOG_MAX_BYTES: raise U.UvoError("odpoveď katalógu presahuje limit")
            rows, bad = U.parse_catalog(json.loads(raw.decode("utf-8")))
        except FetchError as e: info.update(dovod="chyba_stranky", chyba=e.klasa); return out, info
        except (U.UvoError, ValueError, UnicodeDecodeError): info.update(dovod="chyba_stranky", chyba="format_katalogu"); return out, info
        info["stranok"] += 1; info["riadkov"] += len(rows) + bad; info["neplatne_riadky"] += bad
        info["bez_data_katalogizacie"] = info.get("bez_data_katalogizacie", 0) + sum(1 for r in rows if not r["katalogizovane"])
        new = 0
        for r in rows:
            if r["download_id"] in seen: info["duplicity_medzi_strankami"] += 1; continue
            seen.add(r["download_id"]); out.append(r); new += 1
        if len(rows) + bad < page_size: info.update(uplny=info.get("bez_data_katalogizacie", 0) == 0, dovod="koniec_katalogu"); return out, info
        if new == 0: info.update(dovod="nestabilne_strankovanie"); return out, info          # plná stránka bez nového záznamu
        dated = [_day(r["katalogizovane"]) for r in rows if r["katalogizovane"]]
        if start and dated and min(dated) < _lo(start): info.update(uplny=info.get("bez_data_katalogizacie", 0) == 0, dovod="starsie_ako_zaciatok"); return out, info
    info["dovod"] = "limit_stranok"; return out, info


# ----------------------------------------------------------------------------- plán
def plan(entries, manifest, today, cfg=None, max_downloads=None):
    """Vráti (todo, gaps, perm, start). Najnovšie katalogizované prvé; nové a opakovania/zmeny majú delené sloty (>=1 slot pre opakovania, ak limit >= 2)."""
    cfg = {**DEFAULTS, **(cfg or {})}; cap = int(max_downloads if max_downloads is not None else cfg["max_downloads"])
    start = cfg["start_date"] or manifest.get("zaciatok") or (today - datetime.timedelta(days=int(cfg["window_days"]))).isoformat()
    datetime.date.fromisoformat(start); dist = manifest["distribucie"]
    inwin = sorted((e for e in entries if in_window(e, start)), key=lambda e: (e["katalogizovane"] or "", e["cislo"]), reverse=True)
    st = lambda e: dist.get(e["download_id"], {})
    perm = [e for e in inwin if st(e).get("stav") == "failed" and st(e).get("pokusov", 0) >= cfg["max_attempts"]]
    pid = {e["download_id"] for e in perm}
    fresh = [dict(e, dovod="nova") for e in inwin if e["download_id"] not in dist]
    changed = [dict(e, dovod="zmenena") for e in inwin if st(e).get("stav") == "ok" and st(e).get("upravene") != e["upravene"] and st(e).get("pokusov_zmeny", 0) < cfg["max_attempts"]]
    retry = [dict(e, dovod="opakovanie") for e in inwin if st(e).get("stav") == "failed" and e["download_id"] not in pid]
    other = sorted(changed + retry, key=lambda e: (st(e).get("pokusov", 0), -ord(e["dovod"][0])))        # zmeny pred opakovaniami; najmenej skúšané prvé
    r_cap = min(len(other), 1 if cap >= 2 else 0)
    take = fresh[:cap - r_cap]; take += other[:cap - len(take)]
    todo = sorted(take, key=lambda e: (e["katalogizovane"] or "", e["cislo"]), reverse=True)
    gaps = [e for e in inwin if st(e).get("stav") != "ok"]
    return todo, gaps, perm, start


def missing_numbers(entries):
    """Medzery v číslovaní vestníkov v rámci roka (informatívne: chýbajúce čísla v katalógu, nie dôkaz straty)."""
    by = {}
    for e in entries: by.setdefault(e["rok"], set()).add(e["cislo"])
    return {str(y): [n for n in range(min(v), max(v) + 1) if n not in v][:50] for y, v in by.items() if len(v) > 1 and max(v) - min(v) + 1 != len(v)}


# ----------------------------------------------------------------------------- úložisko verzií
def rid_of(r):
    return "%s:%s" % (r["notice_id"], r.get("verzia") or "") if r.get("druh") == "oznamenie" and r.get("notice_id") else "sub:%s" % (r.get("submission_id") or r["proveniencia"]["polozka_sha256"][:16])


def _flags(r):
    if r["druh"] == "oznamenie":
        pv = (r.get("postup") or {}).get("predpokladana_hodnota")
        vys = r.get("vysledok")
        return {"bt04": bool(r.get("postup_id")), "cpv": bool((r.get("postup") or {}).get("cpv_hlavny")), "crz": bool((r["kluce_prepojenia"] or {}).get("crz_id")),
                "hodnota": bool(pv and pv.get("hodnota")), "vysledok": bool(vys), "eforms": bool(r.get("typ_oznamenia"))}
    return {"bt04": False, "cpv": False, "crz": bool((r["kluce_prepojenia"] or {}).get("crz_id")), "hodnota": any(m.get("hodnota_bez_dph") for z in r["zakazky"] for m in z["zmluvy"]), "vysledok": False, "eforms": False}


def _vkey(e):
    v = e.get("verzia") or ""
    return (0, int(v), e.get("vd") or "") if v.isdigit() else (-1, 0, e.get("vd") or "")


def current_view(index):
    """Aktuálna verzia každého oznámenia (notice_id) podľa čísla verzie, nie poradia príchodu; súhrnné správy po jednej (rid)."""
    best = {}
    for rid, e in index.items():
        k = e["notice_id"] if e["druh"] == "oznamenie" and e.get("notice_id") else rid
        if k not in best or _vkey(e) > _vkey(index[best[k]]): best[k] = rid
    return best


def merge(recs, dist_id, index, shards, stats):
    """Zlúči záznamy jedného vestníka do (index, shards) v pamäti. shards: {mesiac: {rid: record}} (načítané lazy volajúcim cez shards.get)."""
    for r in recs:
        rid = rid_of(r); sha = r["proveniencia"]["polozka_sha256"]; r["proveniencia"]["download_id"] = dist_id
        month = (r.get("datum_vestnika") or "0000-00")[:7]
        old = index.get(rid)
        if old is None:
            index[rid] = {"shard": month, "sha": sha, "notice_id": r.get("notice_id"), "verzia": r.get("verzia"), "druh": r["druh"], "dist": dist_id, "vd": r.get("datum_vestnika"), "f": _flags(r)}
            shards.setdefault(month)[rid] = r; stats["nove_zaznamy"] += 1
        elif old["sha"] == sha: stats["nezmenene"] += 1
        elif old["dist"] == dist_id:                                  # nová verzia súboru TEJ ISTEJ distribúcie => nahradiť, eviduj predošlý sha
            old_sha = old["sha"]; prev = shards.setdefault(old["shard"]).get(rid)
            hist = (prev or {}).get("proveniencia", {}).get("predchadzajuce_sha", []); hist = hist if old_sha in hist else hist + [old_sha]
            r["proveniencia"]["predchadzajuce_sha"] = [h for h in hist if h != sha][-5:]
            shards.setdefault(old["shard"]).pop(rid, None)
            index[rid] = {**old, "sha": sha, "shard": month, "vd": r.get("datum_vestnika"), "f": _flags(r)}; shards.setdefault(month)[rid] = r; stats["zmenene_zaznamy"] += 1
        else:                                                         # iná distribúcia, iný obsah => konflikt, ponechaj prvý
            old["konflikty"] = (old.get("konflikty", []) + [{"dist": dist_id, "sha": sha}])[-5:]; stats["konflikty"] += 1


class Shards:
    """Lazy načítanie mesačných shardov; zapisujú sa len dotknuté. Pri zápise sa odstránia osirelé záznamy (bez indexu)."""
    def __init__(self, d): self.d, self.data, self.touched = os.path.join(d, "zaznamy"), {}, set()
    def load(self, month):
        if month not in self.data: self.data[month] = load_json(os.path.join(self.d, month + ".json"), {}, lambda o: isinstance(o, dict))
        return self.data[month]
    def setdefault(self, month): self.touched.add(month); return self.load(month)
    def write(self, index):
        for m in sorted(self.touched): atomic_write_json(os.path.join(self.d, m + ".json"), {r: v for r, v in self.data[m].items() if r in index})


def recover(manifest, index, shards):
    """Obnova konzistencie po prerušení: (a) index bez záznamu v shardoch (stratený/neúplný shard) sa zahodí a distribúcie sa vrátia na spracovanie,
    (b) osirelé záznamy v shardoch (zápis shardov prebehol, index nie) sa označia na odstránenie pri najbližšom zápise (shard sa dotkne)."""
    out = {"index_bez_zaznamu": 0, "osirele_zaznamy": 0, "distribucie_na_obnovu": 0}; redo = set()
    for rid in [r for r, e in index.items() if r not in shards.load(e["shard"])]:
        redo.add(index.pop(rid)["dist"]); out["index_bez_zaznamu"] += 1
    for did in redo:
        if did in manifest["distribucie"]:
            manifest["distribucie"][did] = {**manifest["distribucie"][did], "stav": "failed", "pokusov": 0, "chyba_trieda": "obnova_po_neuplnych_datach", "chyba_skupina": "ine"}; out["distribucie_na_obnovu"] += 1
    for m in sorted({e["shard"] for e in index.values()} | set(shards.data)):
        if any(r not in index for r in shards.load(m)): out["osirele_zaznamy"] += sum(1 for r in shards.load(m) if r not in index); shards.touched.add(m)
    return out


# ----------------------------------------------------------------------------- spracovanie
def _fail(prev, base, k, grp, pokusov, now):
    """Zlyhanie pri ZMENENEJ verzii už spracovaného vestníka nepreklopí stav na failed (dáta ostávajú platné); eviduje sa len pokus zmeny."""
    if prev.get("stav") == "ok": return {**prev, "pokusov_zmeny": prev.get("pokusov_zmeny", 0) + 1, "zmena_chyba": k, "zmena_pokus_utc": now}
    return {**base, "stav": "failed", "pokusov": pokusov, "chyba_trieda": k, "chyba_skupina": grp, "pokus_utc": now}


def process(todo, fetch, manifest, index, shards, now_iso):
    """Spracuje vestníky `todo`. Jedna lokálna chyba nezastaví ostatné; systémový výpadok beh ukončí. Mení manifest a index IBA v pamäti."""
    man = manifest; rep, stop = [], None
    for e in todo:
        did = e["download_id"]; prev = man["distribucie"].get(did, {}); pokusov = prev.get("pokusov", 0) + 1
        base = {"rok": e["rok"], "cislo": e["cislo"], "katalogizovane": e["katalogizovane"], "upravene": e["upravene"]}
        try:
            raw = fetch(e["download_url"])
            if len(raw) > MAX_BULLETIN_BYTES: raise FetchError("prilis_velke")
            recs, prep = U.parse_bulletin(raw, did, e)
            if prep["polozok"] and not recs and not prep.get("xml_sppinfo_nespracovane"): raise U.UvoError("format_bez_zaznamov")
        except FetchError as x:
            man["distribucie"][did] = _fail(prev, base, x.klasa, _err_group(x.klasa), pokusov, now_iso)
            rep.append({"cislo": e["cislo"], "rok": e["rok"], "stav": "failed", "chyba_trieda": x.klasa})
            if _systemic(x.klasa): stop = x.klasa; break
            continue
        except U.UvoError as x:
            k = "format_bez_zaznamov" if "format_bez" in str(x) else "format"
            man["distribucie"][did] = _fail(prev, base, k, "neznamy_format", pokusov, now_iso)
            rep.append({"cislo": e["cislo"], "rok": e["rok"], "stav": "failed", "chyba_trieda": k}); continue
        except Exception as x:
            man["distribucie"][did] = _fail(prev, base, "vynimka_" + type(x).__name__, "ine", pokusov, now_iso)
            rep.append({"cislo": e["cislo"], "rok": e["rok"], "stav": "failed", "chyba_trieda": "vynimka"}); continue
        stats = Counter(); merge(recs, did, index, shards, stats)
        odm = sum(prep.get(k, 0) for k in ("odmietnute_neplatne", "odmietnute_neplatny_json", "odmietnute_neznama_struktura", "odmietnute_hlbka"))
        druhy = Counter(r["druh"] for r in recs)
        man["distribucie"][did] = {**base, "stav": "ok", "pokusov": pokusov, "sha256": prep["vestnik"]["sha256"], "bajtov": prep["vestnik"]["bajtov"], "vestnik_datum": prep["vestnik"]["datum"],
                                   "polozok": prep["polozok"], "formaty": {"formular": druhy.get("oznamenie", 0), "suhrnna_sprava": druhy.get("suhrnna_sprava", 0),
                                   "xml_sppinfo": prep.get("xml_sppinfo_nespracovane", 0), "odmietnute": odm},
                                   "ciastocny": odm > 0, "zmenena_verzia_suboru": bool(prev.get("sha256") and prev["sha256"] != prep["vestnik"]["sha256"]),
                                   "duplicity": prep.get("duplicity_submission_id", 0), "konflikty": stats["konflikty"] + prep.get("konfliktne_duplicity", 0),
                                   "nove_zaznamy": stats["nove_zaznamy"], "zmenene_zaznamy": stats["zmenene_zaznamy"], "nezmenene": stats["nezmenene"], "spracovane_utc": now_iso}
        rep.append({"cislo": e["cislo"], "rok": e["rok"], "stav": "ok", "dovod": e.get("dovod"), **{k: man["distribucie"][did][k] for k in ("nove_zaznamy", "zmenene_zaznamy", "nezmenene", "ciastocny")}})
    return rep, stop


# ----------------------------------------------------------------------------- metriky + Source Health
def metrics(manifest, index, entries, info, todo, gaps, perm, start, today, rep, stop, now_iso, cfg, recovery=None):
    dist = manifest["distribucie"]; ok = {k: v for k, v in dist.items() if v["stav"] == "ok"}; failed = {k: v for k, v in dist.items() if v["stav"] == "failed"}
    fm = Counter()
    for v in ok.values(): fm.update(v["formaty"])
    cur = current_view(index); cf = [index[r] for r in cur.values()]; forms = [e for e in cf if e["druh"] == "oznamenie"]
    f = lambda n, d: {"cislo": n, "z": d, "podiel": round(100.0 * n / d, 1) if d else None}
    vd = sorted(v["vestnik_datum"] for v in ok.values() if v.get("vestnik_datum"))
    had_fail = any(r["stav"] == "failed" for r in rep); ok_run = any(r["stav"] == "ok" for r in rep)
    disputed = {r for r, e in index.items() if e.get("konflikty")}; sporne_akt = sorted(disputed & set(cur.values()))
    obsah_ok = fm.get("odmietnute", 0) == 0 and not sporne_akt and not any(v.get("zmena_chyba") for v in ok.values())
    naj_ok = not gaps; kat_ok = bool(info.get("uplny"))
    zber = kat_ok and naj_ok and obsah_ok and not had_fail and not stop
    chyby = Counter(v["chyba_skupina"] for v in failed.values() if v.get("chyba_skupina"))
    if not entries and info.get("chyba"): status, ec = "down", "zdroj_nedostupny"
    elif stop and not ok_run: status, ec = "down", "zdroj_nedostupny"
    elif not zber: status, ec = "partial", "partial_response"
    else: status, ec = ("ok_fresh" if ok_run or ok else "ok_no_new"), ""
    inwin = [e for e in entries if in_window(e, start)]; spracovane_formaty = fm.get("formular", 0) + fm.get("suhrnna_sprava", 0)
    obsah_den = sum(v["polozok"] for v in ok.values()) - fm.get("xml_sppinfo", 0)
    return {"vygenerovane_utc": now_iso, "status": status, "error_class": ec,
            "katalog": info, "stav_uloziska": recovery or {},
            "vestniky": {"dostupne_v_okne": len(inwin), "spracovane_ok": len(ok), "zlyhane": len(failed), "zmena_zlyhala": sum(1 for v in ok.values() if v.get("zmena_chyba")), "trvalo_zlyhane": len(perm),
                         "nespracovane_v_okne": len(gaps), "nespracovane_ids": [g["download_id"] for g in gaps][:20], "spracovane_v_tomto_behu": sum(1 for r in rep if r["stav"] == "ok"),
                         "chyby_podla_skupiny": dict(chyby), "ciastocne_spracovane": sum(1 for v in ok.values() if v.get("ciastocny"))},
            "pokrytie": {"pozadovane_od": start, "pozadovane_do": today.isoformat(), "skutocne_od": vd[0] if vd else None, "skutocne_do": vd[-1] if vd else None,
                         "katalog_uplny": kat_ok, "najdene_vestniky_spracovane": naj_ok, "obsah_bez_odmietnutych_a_sporov": obsah_ok, "zber_bez_medzier_v_katalogu": bool(zber),
                         "vsetky_vydane_vestniky": "nezname", "mozne_chybajuce_cisla_v_okne": missing_numbers(inwin),
                         "poznamka": "Úplnosť platí len voči vestníkom v katalógu; vestníky mimo katalógu (napr. ešte nekatalogizované) sú neznáme. Dátumy podľa bulletinPublishDate."},
            "polozky_podla_formatu": {"polozok": sum(v["polozok"] for v in ok.values()), **dict(fm)},
            "obsahove_pokrytie": {"spracovane_oznamenia_a_spravy": spracovane_formaty, "odmietnute": fm.get("odmietnute", 0), "polozok_bez_xml": obsah_den,
                                  "podiel_spracovanych": f(spracovane_formaty, obsah_den)["podiel"], "nespracovane_xml_sppinfo": fm.get("xml_sppinfo", 0)},
            "zaznamy": {"verzie_celkom": len(index), "aktualne_oznamenia_a_spravy": len(cur), "starsie_verzie": len(index) - len(cur), "duplicity_vestnikov": sum(v.get("duplicity", 0) for v in ok.values()),
                        "konflikty": sum(v.get("konflikty", 0) for v in ok.values()), "sporne_verzie": len(disputed), "sporne_aktualne": len(sporne_akt), "sporne_aktualne_ids": sporne_akt[:20]},
            "vyplnenost_aktualnych_formularov": {"bt04": f(sum(1 for e in forms if e["f"]["bt04"]), len(forms)), "cpv": f(sum(1 for e in forms if e["f"]["cpv"]), len(forms)),
                                                 "predpokladana_hodnota": f(sum(1 for e in forms if e["f"]["hodnota"]), len(forms)),
                                                 "crz_id_z_vysledkov": f(sum(1 for e in forms if e["f"]["crz"] and e["f"]["vysledok"]), sum(1 for e in forms if e["f"]["vysledok"]))},
            "casy": {"posledny_pokus_utc": manifest["posledny_pokus_utc"], "posledny_uspesny_zber_utc": manifest["posledny_uspech_utc"], "posledny_zber_bez_medzier_utc": manifest["posledny_zber_bez_medzier_utc"]},
            "limity": {k: cfg[k] for k in ("window_days", "max_downloads", "max_attempts", "page_size", "max_catalog_pages")}}


# ----------------------------------------------------------------------------- beh
def run_once(state_dir, catalog_fetch, bulletin_fetch, today, cfg=None, now_iso=None):
    """Jeden inkrementálny beh. Poradie zápisu: shardy -> index -> manifest (potvrdenie) -> kvalita. Pád medzi krokmi => manifest ukazuje starý stav,
    nasledujúci beh urobí obnovu (recover) a vestník spracuje znova; zlúčenie je idempotentné. Pri nedostupnom katalógu sa predchádzajúce dáta nemenia
    (zapíše sa len manifest pokusu + kvalita). Nikdy sa nič nemaže (okrem osirelých záznamov bez indexu v dotknutých shardoch)."""
    cfg = {**DEFAULTS, **(cfg or {})}; sd = check_private_dir(state_dir)
    now_iso = now_iso or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    manifest = load_json(os.path.join(sd, "manifest.json"), empty_manifest(), _valid_manifest)
    index = load_json(os.path.join(sd, "index.json"), {}, lambda o: isinstance(o, dict))
    shards = Shards(sd); recovery = recover(manifest, index, shards); dirty = bool(recovery["index_bez_zaznamu"] or recovery["osirele_zaznamy"])
    start0 = cfg["start_date"] or manifest.get("zaciatok") or (today - datetime.timedelta(days=int(cfg["window_days"]))).isoformat()
    entries, info = enumerate_catalog(catalog_fetch, start0, int(cfg["page_size"]), int(cfg["max_catalog_pages"]))
    manifest["posledny_pokus_utc"] = now_iso
    if not manifest.get("zaciatok"): manifest["zaciatok"] = start0
    todo, gaps, perm, start = plan(entries, manifest, today, cfg)
    rep, stop = process(todo, bulletin_fetch, manifest, index, shards, now_iso)
    if any(r["stav"] == "ok" for r in rep): manifest["posledny_uspech_utc"] = now_iso
    gaps = [g for g in gaps if manifest["distribucie"].get(g["download_id"], {}).get("stav") != "ok"]
    perm = [g for g in gaps if manifest["distribucie"].get(g["download_id"], {}).get("stav") == "failed" and manifest["distribucie"][g["download_id"]].get("pokusov", 0) >= cfg["max_attempts"]]
    m = metrics(manifest, index, entries, info, todo, gaps, perm, start, today, rep, stop, now_iso, cfg, recovery)
    if m["pokrytie"]["zber_bez_medzier_v_katalogu"]: manifest["posledny_zber_bez_medzier_utc"] = now_iso; m["casy"]["posledny_zber_bez_medzier_utc"] = now_iso
    if any(r["stav"] == "ok" for r in rep) or dirty:
        shards.write(index); atomic_write_json(os.path.join(sd, "index.json"), index)
    atomic_write_json(os.path.join(sd, "manifest.json"), manifest, indent=1)
    atomic_write_json(os.path.join(sd, "kvalita.json"), {**m, "beh": rep, "zastavene_pre": stop}, indent=1)
    err = os.path.join(sd, "chyba.json")
    if os.path.exists(err): os.remove(err)
    return {"metriky": m, "beh": rep, "zastavene_pre": stop, "plan": [{"cislo": e["cislo"], "rok": e["rok"], "dovod": e["dovod"]} for e in todo]}


# ----------------------------------------------------------------------------- sieť (nepoužité v testoch; vyžaduje explicitné --live)
class Limiter:
    def __init__(self, interval=MIN_INTERVAL_S, clock=time.monotonic, sleep=time.sleep): self.i, self.c, self.s, self.last = interval, clock, sleep, None
    def wait(self):
        if self.last is not None:
            d = self.i - (self.c() - self.last)
            if d > 0: self.s(d)
        self.last = self.c()


def _net(url, headers, limit, limiter):
    if limiter: limiter.wait()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90) as r:
            raw = r.read(limit + 1)
    except urllib.error.HTTPError as e: raise FetchError("http_%d" % e.code)
    except (urllib.error.URLError, OSError, TimeoutError): raise FetchError("siet")
    if len(raw) > limit: raise FetchError("prilis_velke")
    return raw


def net_catalog_fetch(limiter=None): return lambda url, hdr: _net(url, hdr, U.CATALOG_MAX_BYTES, limiter)
def net_bulletin_fetch(limiter=None):
    def f(url):
        if not U.DL_RE.match(url): raise FetchError("format")
        return _net(url, {"Accept": "application/json"}, MAX_BULLETIN_BYTES, limiter)
    return f


def write_error(state_dir, exc, now_iso=None):
    """Evidencia zlyhania BEZ zásahu do dát: samostatný chyba.json (len trieda výnimky; správa len pre PipelineError). Nikdy nemaže predchádzajúce dáta."""
    try:
        sd = check_private_dir(state_dir)
        atomic_write_json(os.path.join(sd, "chyba.json"), {"cas_utc": now_iso or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                          "trieda": type(exc).__name__, "sprava": str(exc)[:200] if isinstance(exc, PipelineError) else None}, indent=1)
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="ÚVO pipeline (PRÍPRAVA, neaktivovaná). Sieť len s --live.")
    ap.add_argument("--state-dir", required=True, help="súkromný adresár (nie vo verejnom repozitári)"); ap.add_argument("--live", action="store_true")
    ap.add_argument("--start-date"); ap.add_argument("--max-downloads", type=int); ap.add_argument("--max-attempts", type=int)
    ap.add_argument("--page-size", type=int); ap.add_argument("--max-catalog-pages", type=int)
    a = ap.parse_args(argv)
    if not a.live: ap.error("bez --live nie je čo spustiť (offline sa používa run_once s vstrekovanými fetchermi)")
    if a.start_date:
        try: datetime.date.fromisoformat(a.start_date)
        except ValueError: ap.error("--start-date: YYYY-MM-DD")
    cfg = {k: v for k, v in (("start_date", a.start_date), ("max_downloads", a.max_downloads), ("max_attempts", a.max_attempts), ("page_size", a.page_size), ("max_catalog_pages", a.max_catalog_pages)) if v is not None}
    if cfg.get("max_downloads", 1) < 1 or cfg.get("page_size", 1) < 1 or cfg.get("max_catalog_pages", 1) < 1: ap.error("limity musia byť >= 1")
    try:
        lim = Limiter(); out = run_once(a.state_dir, net_catalog_fetch(lim), net_bulletin_fetch(lim), datetime.date.today(), cfg)
    except Exception as e:
        write_error(a.state_dir, e); print("ÚVO pipeline zlyhala:", type(e).__name__); return 2
    print(json.dumps({"status": out["metriky"]["status"], "beh": out["beh"], "zastavene_pre": out["zastavene_pre"]}, ensure_ascii=False)); return 0


if __name__ == "__main__":
    sys.exit(main())
