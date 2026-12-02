#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC (prevádzkový manifest = len technické metadáta; žiadne súkromné polia ani analytické závery)
"""
engine/crz_pipeline.py — PREVÁDZKOVÁ VRSTVA nad engine/crz_ingest.py (denný XML export CRZ).

Zodpovednosti:
  * manifest spracovaných exportov (data/crz_manifest.json — VEREJNÝ, len bezpečné technické metadáta):
    dátum exportu, SHA-256, počty, stav (ok|empty|failed), čas, počet pokusov, trieda chyby. Nič o subjektoch/sumách.
  * plánovanie: ktoré exporty spracovať (obmedzený počet na beh, opakovanie neúspešných, detekcia medzier,
    žiadne opakované sťahovanie úspešných exportov, žiadny historický backfill — začiatok = prvý spracovaný deň),
  * spracovanie exportov v chronologickom poradí do pamäte (fetch je vstrekovaný => testovateľné bez siete),
  * verejný filter (prah sumy, kód stavu) so započítanými dôvodmi vyradenia; analytická množina (BEZ prahu) sa vracia osobitne,
  * atomický zápis (tmp + fsync + replace) a poradie "dáta najprv, manifest ako potvrdenie na konci",
  * záznam pre Source Health (úspešný / neúspešný / už spracovaný / legitímne prázdny export; medzery).

Súkromný analytický sidecar sa NIKDY nezapisuje do verejného repozitára (pozri collect.py / dokumentáciu).
Žiadny automatický prechod na HTML scraping. Žiadne sieťové volania, ak sa nepoužije fetch_network().
"""
import argparse, copy, datetime, hashlib, json, os, re, sys, importlib.util
from collections import Counter
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
ci = sys.modules.get("crz_ingest")           # zdieľaná inštancia (rovnaké triedy výnimiek pri viacnásobnom načítaní)
if ci is None:
    _spec = importlib.util.spec_from_file_location("crz_ingest", os.path.join(HERE, "crz_ingest.py"))
    ci = importlib.util.module_from_spec(_spec); sys.modules["crz_ingest"] = ci; _spec.loader.exec_module(ci)

MANIFEST_VERSION = 1
MAX_ATTEMPTS = 5          # po tomto počte neúspešných pokusov sa export už automaticky neopakuje (ostáva ako medzera)
WINDOW_DAYS = 14          # plánuje sa najviac toľko dní dozadu od včerajška (žiadny historický backfill)
DONE = ("ok", "empty")
RESOLVED = DONE + ("skipped",)      # skipped = medzera vedome uzavretá človekom (zostáva evidovaná v manifeste)


class ManifestError(Exception):
    pass


# ----------------------------------------------------------------------------- atomický zápis + manifest
def atomic_write_json(path, obj, indent=None):
    """Zápis cez dočasný súbor v tom istom adresári + fsync + os.replace. Pri páde ostane pôvodný súbor nedotknutý."""
    d = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(d, ".%s.tmp.%d" % (os.path.basename(path), os.getpid()))
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=indent)
            fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass
    try:                                       # fsync adresára (best-effort)
        fd = os.open(d, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    except OSError:
        pass


def empty_manifest():
    return {"version": MANIFEST_VERSION, "zaciatok": None, "exports": {}}


def validate_manifest(m):
    if not isinstance(m, dict) or m.get("version") != MANIFEST_VERSION or not isinstance(m.get("exports"), dict):
        raise ManifestError("neplatná štruktúra manifestu")
    for d, e in m["exports"].items():
        datetime.date.fromisoformat(d)
        if not isinstance(e, dict) or e.get("stav") not in ("ok", "empty", "failed", "skipped"): raise ManifestError("neplatný záznam %s" % d)
    return m


def load_manifest(path):
    """Chýbajúci súbor = prvý beh. POŠKODENÝ manifest sa potichu NErestartuje (hrozilo by nechcené preťahovanie) — chyba."""
    if not os.path.exists(path): return empty_manifest()
    try:
        with open(path, encoding="utf-8") as fh: return validate_manifest(json.load(fh))
    except (OSError, ValueError, TypeError) as e:
        raise ManifestError("manifest sa nepodarilo načítať: %s" % type(e).__name__)


# ----------------------------------------------------------------------------- čas (Europe/Bratislava)
TZ_NAME = "Europe/Bratislava"
EXPORT_READY_HOUR = 2     # oficiálna dokumentácia CRZ: export za predchádzajúci deň sa generuje približne o 02:00


def _tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo(TZ_NAME)


def effective_today(now_utc, reserve_min=60):
    """'Dnes' pre plánovanie = deň po poslednom exporte, ktorý by už mal existovať: export za D je pripravený
    D+1 o 02:00 (Europe/Bratislava, vrátane letného času) + rezerva. plan() berie najnovší export = effective_today - 1."""
    local = now_utc.astimezone(_tz())
    return (local - datetime.timedelta(hours=EXPORT_READY_HOUR, minutes=reserve_min)).date()


def early_dates(now_utc, today_eff, grace_h=6, reserve_min=60):
    """Dni, pri ktorých je HTTP 404 ešte 'predčasný' (prvých `grace_h` hodín po očakávanej dostupnosti)."""
    latest = today_eff - datetime.timedelta(days=1)
    ready = datetime.datetime.combine(latest + datetime.timedelta(days=1), datetime.time(EXPORT_READY_HOUR), tzinfo=_tz()) \
        + datetime.timedelta(minutes=reserve_min)
    return {latest.isoformat()} if (now_utc.astimezone(_tz()) - ready) < datetime.timedelta(hours=grace_h) else set()


# ----------------------------------------------------------------------------- plánovanie
def plan(manifest, today, max_exports=3, max_attempts=MAX_ATTEMPTS, window_days=WINDOW_DAYS):
    """Vráti (todo, gaps, trvalo_zlyhane). Export za deň D je kompletný až po skončení D => najnovší je včerajší.
    Už spracované (ok/empty) sa nikdy neplánujú. Neúspešné sa opakujú (najstaršie prvé), kým nedosiahnu max_attempts."""
    latest = today - datetime.timedelta(days=1)
    ex = manifest["exports"]
    begin = datetime.date.fromisoformat(manifest["zaciatok"]) if manifest.get("zaciatok") else latest
    wstart = (latest - datetime.timedelta(days=window_days - 1)).isoformat()
    days = [(begin + datetime.timedelta(days=i)).isoformat() for i in range(max(0, (latest - begin).days + 1))]
    st = lambda d: ex.get(d, {}).get("stav")
    perm = sorted(d for d in days if st(d) == "failed" and ex[d].get("pokusov", 0) >= max_attempts and not ex[d].get("obnovit"))
    # automaticky sa sťahuje len v okne; mimo okna iba po ručnom reopen() (príznak 'obnovit')
    todo = [d for d in days if st(d) not in RESOLVED and d not in perm and (d >= wstart or ex.get(d, {}).get("obnovit"))][:max_exports]
    gaps = [d for d in days if st(d) not in RESOLVED]       # nevyriešené medzery nikdy potichu nezmiznú (ani mimo okna)
    return todo, gaps, perm


def init_manifest(manifest, start):
    """Prvý produkčný import: začiatok (vrátane). Nastaví sa len ak ešte nie je; žiadny backfill pred týmto dňom."""
    datetime.date.fromisoformat(start)
    if not manifest.get("zaciatok"): manifest["zaciatok"] = start
    return manifest


def reopen(manifest, dates, now_iso=None):
    """RUČNÁ obnova: neúspešný/vyčerpaný/nespracovaný deň sa znova sprístupní (pokusy od 0, aj mimo 14-dňového okna)."""
    m = copy.deepcopy(manifest)
    for d in dates:
        datetime.date.fromisoformat(d)
        if m["exports"].get(d, {}).get("stav") in DONE: raise ValueError("%s je už spracovaný" % d)
        m["exports"][d] = {"stav": "failed", "pokusov": 0, "obnovit": True, "chyba_trieda": m["exports"].get(d, {}).get("chyba_trieda", "ruzne"),
                           "spracovane_utc": now_iso}
    return m


def accept_gap(manifest, date, dovod, now_iso=None):
    """RUČNÉ uzavretie medzery (napr. CRZ export neexistuje). Ostáva evidované so stavom 'skipped' a dôvodom."""
    datetime.date.fromisoformat(date)
    if not re.fullmatch(r"[a-z0-9_]{3,40}", dovod): raise ValueError("dôvod: [a-z0-9_]{3,40}")
    m = copy.deepcopy(manifest); m["exports"][date] = {"stav": "skipped", "dovod": dovod, "spracovane_utc": now_iso}
    return m


def _klasa(msg):
    m = str(msg)
    if m.startswith("HTTP "): return "http_" + (re.match(r"HTTP (\d+)", m).group(1) if re.match(r"HTTP (\d+)", m) else "err")
    if m.startswith("sieťová"): return "siet"
    if "ZIP" in m or "člen" in m or "kompres" in m or "veľk" in m: return "zip"
    if "XML" in m or "DTD" in m or "koreň" in m: return "xml"
    return "ine"


def _err_class(klasa):
    """Mapovanie na triedy Source Health (collect.classify_failure)."""
    if klasa == "siet": return "network_error"
    if klasa.startswith("http_"): return "http_error"
    return "parser_error"


# ----------------------------------------------------------------------------- fetch (vstrekované)
def fetch_from_dir(dirpath):
    """Lokálne už stiahnuté exporty <dir>/<YYYY-MM-DD>.zip — bez siete."""
    def fetch(date):
        p = os.path.join(dirpath, "%s.zip" % date)
        if not os.path.isfile(p): raise ci.IngestError("HTTP 404 (lokálny export chýba)")
        with open(p, "rb") as fh: return fh.read()
    return fetch


def fetch_network(limiter=None):
    """Jediný sieťový variant: ci.download_export (1 dopyt, limit 1 dopyt / 2 s, bez opakovania)."""
    return lambda date: ci.download_export(date, limiter=limiter)


# ----------------------------------------------------------------------------- filter pre verejný store
def _below(e, thr):
    return e.get("suma_celkom_stav") != "zadana" or Decimal(e["suma_celkom"]) < Decimal(str(thr))


def split_public(items, sidecar, store_ids, thr=100000, public_stavy=("2",)):
    """Rozdelí pracovnú množinu na verejnú (existujúce položky store + nové, ktoré prejdú filtrom) a dôvody vyradenia.
    Položky, ktoré UŽ sú vo store, sa nikdy neodstraňujú (história) — ani keď po aktualizácii klesnú pod prah."""
    pub, vyr, st = [], Counter(), Counter()
    for it in items:
        e = sidecar.get(it["id"][2:])
        if it["id"] in store_ids:
            pub.append(it); st["vo_store_ponechane"] += 1
            if e and e.get("export_posledny") and not e.get("dodatok_kandidat") and _below(e, thr): st["vo_store_pod_prahom_po_aktualizacii"] += 1
            continue
        if e is None: vyr["bez_sidecaru"] += 1; continue
        if e.get("dodatok_kandidat"): vyr["dodatok_kandidat_nepublikovany"] += 1
        elif e.get("typ_kod") == "2":        # 'Informácia o zmluve': vzťah k zmluve neoverený (riziko dvojitého započítania)
            vyr["typ_informacia_o_zmluve_nepublikovany"] += 1
        elif e.get("stav") not in public_stavy:     # evidencia podľa kódu (popis = sekundárna dokumentácia, nie špecifikácia exportu)
            vyr[{"3": "stav_3_kandidat_na_buduce_rozsirenie", "4": "stav_4_zrusena_nepublikovana",
                 "5": "stav_5_stiahnuta_nepublikovana"}.get(e.get("stav"), "stav_neznamy_nepublikovany")] += 1
        elif e.get("suma_celkom_stav") != "zadana": vyr["suma_nula_chyba_alebo_neplatna"] += 1
        elif _below(e, thr): vyr["pod_prahom"] += 1
        else:
            pub.append(it); st["nove_publikovane"] += 1
            if e.get("export_prvy") != e.get("export_posledny"): st["nove_po_aktualizacii_nad_prah"] += 1
    return pub, dict(vyr), dict(st)


# ----------------------------------------------------------------------------- spracovanie
def process(todo, fetch, manifest, store_items, thr=100000, public_stavy=("2",), now_iso=None, sidecar=None, early_dates=()):
    """Spracuje exporty `todo` chronologicky. Pri prvom zlyhaní SKONČÍ (zachová poradie). Nič nezapisuje na disk.
    Vráti dict: manifest (nový), public_items (celé zmluvy pre store), items_all + sidecar (analytická množina bez prahu),
    reports, report (agregát pred/po filtrácii), failed (bool)."""
    now_iso = now_iso or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    man = copy.deepcopy(manifest); ex = man["exports"]
    items = [dict(i) for i in store_items]; store_ids = {i["id"] for i in items}
    sc = {k: dict(v) for k, v in (sidecar or {}).items()}
    reports, failed, agg, not_ready, html_ids = [], False, Counter(), [], []
    for d in sorted(todo):
        pokusov = ex.get(d, {}).get("pokusov", 0) + 1
        try:
            zb = fetch(d)
            sha = hashlib.sha256(zb).hexdigest()
            recs = ci.parse_xml(ci.extract_xml(zb))
            items2, sc2, rep = ci.ingest(recs, d, existing_items=items, sidecar=sc, now_iso=now_iso, zip_sha256=sha, stav_ok=public_stavy)
        except ci.IngestError as e:
            kl = _klasa(e)
            if kl == "http_404" and d in early_dates:      # predčasný pokus: export ešte nemusí existovať -> NEspáli retry limit
                reports.append({"export": d, "stav": "not_ready"}); not_ready.append(d); break
            ex[d] = {"stav": "failed", "pokusov": pokusov, "chyba_trieda": kl, "spracovane_utc": now_iso, **({"obnovit": True} if ex.get(d, {}).get("obnovit") else {})}
            reports.append({"export": d, "stav": "failed", "chyba_trieda": kl}); failed = True; break
        except Exception as e:                      # neočakávané: nikdy nespadnúť, ale nespracovať ani potvrdiť
            ex[d] = {"stav": "failed", "pokusov": pokusov, "chyba_trieda": "vynimka_" + type(e).__name__, "spracovane_utc": now_iso}
            reports.append({"export": d, "stav": "failed", "chyba_trieda": "vynimka"}); failed = True; break
        items, sc = items2, sc2
        konflikty = rep["konflikt_id"] + rep["konfliktne_duplicity"] + rep["konfliktne_verzie"]
        ex[d] = {"stav": "ok" if recs else "empty", "sha256": sha, "zip_bytes": len(zb), "zaznamov": rep["zaznamov_v_xml"],
                 "nove": rep["nove"], "aktualizacie": rep["aktualizacie"], "nezmenene": rep["nezmenene"],
                 "odmietnute_starsie": rep["odmietnute_starsie"], "odmietnute_html": rep["odmietnute_html_last_seen"], "konflikty": konflikty, "pokusov": pokusov,
                 "spracovane_utc": now_iso}
        if not man.get("zaciatok"): man["zaciatok"] = d
        reports.append({"export": d, **{k: ex[d][k] for k in ("stav", "zaznamov", "nove", "aktualizacie", "nezmenene", "odmietnute_starsie", "konflikty")}})
        for k in ("zaznamov_v_xml", "nove", "aktualizacie", "nezmenene", "odmietnute_starsie", "konflikt_id", "konfliktne_duplicity",
                  "konfliktne_verzie", "duplicity_v_exporte", "dodatok_kandidat", "html_hodnota_bez_exportu", "zmena_len_sidecar",
                  "odmietnute_html_last_seen"):
            agg[k] += rep[k]
        html_ids += rep["odmietnute_html_ids"]
    pub, vyr, st = split_public(items, sc, store_ids, thr, public_stavy)
    cats = ("nove", "aktualizacie", "zmena_len_sidecar", "nezmenene", "odmietnute_starsie", "konfliktne_verzie", "duplicity_v_exporte")
    bil = {"zaznamov_v_xml": agg["zaznamov_v_xml"], "sucet_kategorii": sum(agg[k] for k in cats), "kategorie": {k: agg[k] for k in cats}}
    bil["zhoda"] = bil["zaznamov_v_xml"] == bil["sucet_kategorii"]
    report = {"pred_filtraciou": {"zaznamov_v_xml": agg["zaznamov_v_xml"], "analyticka_mnozina_celkom": len(items),
                                  "z_toho_nove_mimo_store": len(items) - len(store_ids), **{k: v for k, v in agg.items() if k != "zaznamov_v_xml"}},
              "po_filtracii": {"verejny_store_zmluvy": len(pub), **st}, "dovody_vyradenia": vyr,
              "bilancia": bil, "prah_eur": thr, "verejne_kody_stavu": list(public_stavy)}
    return {"manifest": man, "public_items": pub, "items_all": items, "sidecar": sc, "reports": reports,
            "report": report, "failed": failed, "not_ready": not_ready, "odmietnute_html_ids": html_ids[:200]}


def commit(write_data, manifest_path, manifest, _after_data=None):
    """Poradie: 1) dáta (atomicky) 2) manifest ako POTVRDENIE. Pád medzi 1) a 2) => manifest stále ukazuje starý stav,
    export sa spracuje znova a vďaka idempotentnému merge-u vznikne rovnaký výsledok (bez duplicít)."""
    write_data()
    if _after_data: _after_data()
    atomic_write_json(manifest_path, manifest, indent=1)


# ----------------------------------------------------------------------------- Source Health
def _days(a, b):
    try: return (datetime.date.fromisoformat(b[:10]) - datetime.date.fromisoformat(a[:10])).days
    except (TypeError, ValueError): return None


def export_health(base, manifest, reports, gaps, perm, today, prev=None, cfg=None, now_ts=None, error_class=None):
    """Záznam Source Health pre 'zmluvy' v režime XML. `base` = záznam z compute_source_health (zachová in_store, newest_item...).
    NEporovnáva počty rozdielových exportov s HTML baseline (baseline=None). Neprítomnosť zmluvy v exporte nie je signál."""
    cfg = cfg or {}; prev = prev or {}; now_ts = now_ts or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    fresh_d, stale_d = int(cfg.get("fresh_dni", 14)), int(cfg.get("stale_dni", 45))
    e = dict(base or {})
    ex = manifest["exports"]
    done = sorted(d for d, v in ex.items() if v["stav"] in DONE)
    last_ok = done[-1] if done else ""
    prev_fail = prev.get("consecutive_failures") or 0
    prev_succ = prev.get("last_success", "") or ""
    failed = [r for r in reports if r["stav"] == "failed"]
    this_ok = [r for r in reports if r["stav"] in DONE]
    e.update(baseline=None, baseline_method="export_diff", fetched=sum(r.get("zaznamov", 0) for r in this_ok),
             last_attempt=now_ts, posledny_export=last_ok, medzery=gaps[:10], medzery_pocet=len(gaps),
             trvalo_zlyhane=perm[:10], reason="", error_class="", last_error="")
    if failed or error_class:
        kl = failed[0]["chyba_trieda"] if failed else error_class
        dss = _days(prev_succ, today.isoformat()) if prev_succ else None
        e.update(status="stale" if (dss is not None and dss > stale_d) else "down", export_stav="neuspesny",
                 error_class=_err_class(kl), reason="export_" + kl, last_error="export %s: %s" % (failed[0]["export"] if failed else "?", kl),
                 freshness="degraded", consecutive_failures=prev_fail + 1, last_success=prev_succ)
    elif gaps:
        e.update(status="partial", export_stav="medzera", error_class="partial_response", reason="medzera_v_exportoch",
                 last_error="chýbajúce exporty: %d (najstarší %s)" % (len(gaps), gaps[0]), freshness="degraded",
                 consecutive_failures=prev_fail + 1, last_success=prev_succ)
    else:
        if this_ok and any(r["zaznamov"] for r in this_ok): stav = "uspesny"
        elif this_ok: stav = "legitimne_prazdny"
        else: stav = "uz_spracovany"
        recent = last_ok and (_days(last_ok, today.isoformat()) or 0) <= fresh_d
        e.update(status="ok_fresh" if recent else "ok_no_new", export_stav=stav, freshness="fresh" if recent else "no_new",
                 consecutive_failures=0, last_success=now_ts)
    e["days_since_success"] = _days(e["last_success"], today.isoformat()) if e.get("last_success") else None
    return e


# ----------------------------------------------------------------------------- dry-run (bez produkčného zápisu)
def dryrun(store_path, exports_dir, workdir, dates, today=None, thr=100000, public_stavy=("2",), repo_root=None):
    """Integračný dry-run: store sa len ČÍTA, výsledok sa zapíše výhradne do `workdir` (nesmie byť v repozitári)."""
    repo_root = os.path.realpath(repo_root or os.path.dirname(HERE)); wd = os.path.realpath(workdir)
    if wd == repo_root or wd.startswith(repo_root + os.sep): raise ValueError("workdir nesmie byť vnútri repozitára")
    os.makedirs(wd, exist_ok=True)
    with open(store_path, encoding="utf-8") as fh: store = json.load(fh)
    zm = [i for i in store["items"] if i.get("source") == "zmluvy"]
    res = process(dates, fetch_from_dir(exports_dir), empty_manifest(), zm, thr=thr, public_stavy=public_stavy)
    other = [i for i in store["items"] if i.get("source") != "zmluvy"]
    out_store = {**store, "items": other + res["public_items"]}
    commit(lambda: atomic_write_json(os.path.join(wd, "store.json"), out_store), os.path.join(wd, "crz_manifest.json"), res["manifest"])
    return res, out_store


def main(argv=None):
    ap = argparse.ArgumentParser(description="CRZ pipeline: dry-run (bez siete) a ručné operácie nad manifestom (bez siete)")
    ap.add_argument("--dryrun", action="store_true"); ap.add_argument("--store"); ap.add_argument("--exports")
    ap.add_argument("--workdir"); ap.add_argument("--dates", help="YYYY-MM-DD,YYYY-MM-DD")
    ap.add_argument("--manifest"); ap.add_argument("--reopen", help="YYYY-MM-DD[,..] znovu sprístupniť neúspešný/nevyriešený deň")
    ap.add_argument("--accept-gap", help="YYYY-MM-DD uzavrieť medzeru ručne (stav skipped)"); ap.add_argument("--dovod")
    a = ap.parse_args(argv)
    if a.manifest and (a.reopen or a.accept_gap):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"); m = load_manifest(a.manifest)
        m = reopen(m, a.reopen.split(","), now) if a.reopen else accept_gap(m, a.accept_gap, a.dovod or "", now)
        atomic_write_json(a.manifest, m, indent=1); print("manifest aktualizovaný"); return 0
    if not (a.dryrun and a.store and a.exports and a.workdir and a.dates): ap.error("--dryrun --store --exports --workdir --dates, alebo --manifest s --reopen/--accept-gap")
    res, _ = dryrun(a.store, a.exports, a.workdir, a.dates.split(","))
    print(json.dumps({"reports": res["reports"], **res["report"]}, ensure_ascii=False, indent=1))
    return 1 if res["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
