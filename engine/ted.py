#!/usr/bin/env python3
# SKMON-PUBLIC (kód). Výstupy o subjektoch -> súkromná vrstva.
"""
engine/ted.py — klient TED (Tenders Electronic Daily) Search API v3.

Zdroj: EÚ databáza verejných obstarávaní (nadlimitné). Dokumentácia:
  https://docs.ted.europa.eu/api/latest/search.html
Endpoint: POST https://api.ted.europa.eu/v3/notices/search  — BEZ autentifikácie (pre reuserov).
Telo (expert query): {"query": "...", "fields": [...], "page": 1, "limit": N, "scope": "ALL"}.

CIEĽ: získať pre SK obstarávania — víťaz, IČO, počet uchádzačov, typ konania, predpokladaná/výsledná
hodnota, CPV, časti (lots), dátumy, zmeny. Prepojiť na CRZ zmluvy (cez IČO + predmet + hodnoty + dátumy).

ROBUSTNOSŤ: názvy eForms polí sú v Swaggeri; klient pri prvom behu uloží SUROVÚ odpoveď (ted_raw.json)
na overenie schémy a parsuje OBRANNE (skúša varianty názvov). HTTP 202/200 samo osebe nie je úspech —
úspech = reálne SK záznamy uložené a sparsované (merané v data_quality).

Použitie:
  python3 engine/ted.py --selftest
  python3 engine/ted.py <out_dir> [limit] [max_pages]   # (predvolené 250 / 20; env SKM_TED_LIMIT, SKM_TED_MAX_PAGES, SKM_TED_WINDOW_DAYS) stiahne SK oznámenia, uloží ted_notices.json + ted_raw.json
  python3 engine/ted.py --probe <dir mimo repozitára>   # 1 živý dopyt (limit 5, can-standard), bez retry
Schéma v2: legacy kľúče zachované (nejednoznačné skaláry = None), nové štruktúrované polia (*_norm, *_identifikatory,
*_hodnota_*, ponuky). total-value sa nepoužíva. Identifikátor organizácie nie je automaticky IČO.
"""
import json, sys, os, re, datetime, urllib.request, urllib.error
from decimal import Decimal, InvalidOperation

API = "https://api.ted.europa.eu/v3/notices/search"
UA = {"User-Agent": "sk-monitor/ted (public-interest research)", "Content-Type": "application/json", "Accept": "application/json"}

# POZN.: TED `fields` používa eForms BT kódy (napr. BT-821-Lot, organisation-email-tenderer) — náš
# predošlý zoznam bol neplatný (HTTP 400). Preto `fields` NEPOSIELAME → TED vráti default projekciu;
# reálnu schému zistíme z ted_raw.json a potom nastavíme správne BT polia. Query validáciou prešla.
def _query_sk(since, notice_type=None):
    # Expert query: SK oznámenia publikované od dátumu (RRRRMMDD). Country filter na úrovni kupujúceho.
    q = f'buyer-country="SVK" AND publication-date>={since}'
    if notice_type: q += f' AND notice-type={notice_type}'
    return q

# TED `fields` je POVINNÉ a nesmie byť prázdne (overené: 400 "must not be empty").
MIN_FIELDS = ["publication-number", "notice-title", "notice-type", "place-of-performance",
              "buyer-name", "buyer-country", "winner-name", "procedure-type"]
# Rozšírenie (SKM-INT-01B) — názvy z oficiálneho katalógu ODS field-list; živo overené 1 dopytom.
EXT_FIELDS = ["publication-date", "buyer-identifier", "winner-identifier", "procedure-identifier",
              "internal-identifier-proc", "identifier-lot", "classification-cpv",
              "estimated-value-proc", "estimated-value-cur-proc",
              "result-value-notice", "result-value-cur-notice",
              "received-submissions-type-code", "received-submissions-type-val"]
FIELDS = MIN_FIELDS + [f for f in EXT_FIELDS if f not in MIN_FIELDS]

# Limity zberu — konfigurovateľné bez zmeny kódu (poradie priorít: CLI argument > premenná prostredia > predvolené).
# TED v3: max 250 oznámení na stránku a 10 000 polí na stránku (limit × počet polí).
API_MAX_LIMIT, API_MAX_FIELDS_PER_PAGE = 250, 10000
DEFAULT_LIMIT, DEFAULT_MAX_PAGES, DEFAULT_WINDOW_DAYS = 250, 20, 120   # okno 120 dní je POHYBLIVÉ (dnes - 120 d)

def _cfg_int(name, default, lo, hi, cli=None):
    """Celé číslo z CLI/env, orezané do [lo, hi]; neplatná hodnota -> default."""
    raw = cli if cli is not None else os.environ.get(name)
    try: v = int(str(raw).strip()) if raw not in (None, "") else default
    except ValueError: v = default
    return max(lo, min(hi, v))

def effective_limits(cli_limit=None, cli_max_pages=None, cli_window=None):
    """(limit, max_pages, window_days). Limit sa zníži tak, aby limit × len(FIELDS) <= 10 000."""
    cap = min(API_MAX_LIMIT, API_MAX_FIELDS_PER_PAGE // len(FIELDS))
    return (_cfg_int("SKM_TED_LIMIT", DEFAULT_LIMIT, 1, cap, cli_limit),
            _cfg_int("SKM_TED_MAX_PAGES", DEFAULT_MAX_PAGES, 1, 200, cli_max_pages),
            _cfg_int("SKM_TED_WINDOW_DAYS", DEFAULT_WINDOW_DAYS, 1, 3650, cli_window))

def search(since="20260101", limit=50, page=1, fields=None, notice_type=None, token=None, iteration=False):
    """Jeden POST dopyt. `iteration`/`token` -> iteračné stránkovanie (prvé volanie bez tokenu), inak číslované `page`."""
    payload = {"query": _query_sk(since, notice_type), "fields": fields or FIELDS,
               "limit": limit, "scope": "ALL"}
    if iteration or token is not None:
        payload["paginationMode"] = "ITERATION"
        if token is not None: payload["iterationNextToken"] = token
    else:
        payload["page"] = page
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(API, data=body, headers=UA, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))

# ───────────────────────────── normalizácia ─────────────────────────────
LANG_PREF = ("slk", "ces", "eng")          # preferencia slovenčiny; potom čeština, angličtina, potom abecedne
_EMPTY = (None, "", [], {})

def _g(d, *keys):
    """Vráti prvú neprázdnu hodnotu z viacerých možných názvov polí (obranne)."""
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in _EMPTY:
            return d[k]
    return None

def _as_list(v):
    if v in _EMPTY: return []
    return list(v) if isinstance(v, (list, tuple)) else [v]

def _uniq(seq):
    out = []
    for x in seq:
        if x not in out: out.append(x)
    return out

def norm_text(v):
    """Viacjazyčné pole {lang: [..]|str} -> {"hodnoty": [..], "jazyk": .., "dostupne_jazyky": [..]}.
    Zachová všetky hodnoty vo vybranom jazyku (viac subjektov). Plain str/list = jazyk neznámy. Prázdne -> None."""
    if v in _EMPTY: return None
    if isinstance(v, dict):
        langs = {k: [str(x) for x in _as_list(x_) if x not in _EMPTY] for k, x_ in v.items()}
        langs = {k: x for k, x in langs.items() if x}
        if not langs: return None
        order = [l for l in LANG_PREF if l in langs] + sorted(l for l in langs if l not in LANG_PREF)
        return {"hodnoty": _uniq(langs[order[0]]), "jazyk": order[0], "dostupne_jazyky": sorted(langs)}
    vals = [str(x) for x in _as_list(v) if x not in _EMPTY]
    return {"hodnoty": _uniq(vals), "jazyk": None, "dostupne_jazyky": []} if vals else None

def norm_date(v):
    """'2026-03-01+01:00' | '2026-03-01Z' | '20260301' | '2026-03-01T10:00:00Z' -> '2026-03-01'; inak None."""
    v = _as_list(v)
    if len(v) != 1 or not isinstance(v[0], str): return None
    m = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})(?:$|[T+Z\-])", v[0].strip())
    if not m: return None
    try: return datetime.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError: return None

def to_decimal(x):
    """Číslo/reťazec -> Decimal alebo None (chýbajúce ≠ 0; nečíselné/NaN -> None)."""
    if x is None or isinstance(x, bool) or x == "": return None
    try:
        d = Decimal(str(x).strip().replace(",", ".") if isinstance(x, str) else str(x))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None

def norm_money(val, cur, pole_hodnota, pole_mena, druh):
    """Zoznam hodnôt + mien -> zoznam {hodnota(str Decimal), mena, zdrojove_pole, druh, [neiste]}.
    Menu párujeme len pri 1 mene (platí pre všetky) alebo rovnakom počte; inak mena=None + neiste."""
    vals = [to_decimal(x) for x in _as_list(val)]
    curs = [str(c) for c in _as_list(cur) if c not in _EMPTY]
    out = []
    for i, d in enumerate(vals):
        if d is None: continue
        if len(curs) == 1: mena, neiste = curs[0], False
        elif len(curs) == len(vals): mena, neiste = curs[i], False
        else: mena, neiste = None, True
        rec = {"hodnota": format(d, "f"), "mena": mena, "zdrojove_pole": pole_hodnota,
               "zdrojove_pole_meny": pole_mena, "druh": druh}
        if neiste: rec["neiste"] = "mena_nepriradena"
        out.append(rec)
    if len(vals) > 1 and out:
        for r in out: r.setdefault("neiste", "viac_hodnot_bez_vazby_na_cast")
    return out

def norm_ids(v):
    """Identifikátory ako reťazce; NIE sú automaticky IČO (typ/schéma TED nedodáva)."""
    ids = _uniq([str(x).strip() for x in _as_list(v) if x not in _EMPTY and str(x).strip()])
    return [{"hodnota": i, "typ": "neurceny", "tvar_8_cifier": bool(re.fullmatch(r"\d{8}", i))} for i in ids]

def norm_submissions(codes, vals, pocet_casti=None):
    """received-submissions-type-code/-val. Reálna štruktúra: opakované skupiny kódov (napr. 9 kódov x N skupín),
    počet skupín NIE JE zhodný s počtom častí (overené: 1 časť = 2 skupiny). Kódy sa párujú s hodnotami len pri
    rovnakej dĺžke; nová skupina začína pri opakovaní kódu. `tenders` = všetky ponuky; t-sme, t-esubm, ... sú
    PREKRÝVAJÚCE sa podkategórie — nesčítavať. Ide o počet ponúk, nie unikátnych uchádzačov. Hodnota "0" zo
    zdroja je skutočná nula; chýbajúce pole = None. Pri viac skupinách sa `pocet_ponuk` neurčuje."""
    c = [str(x) for x in _as_list(codes)]; v = _as_list(vals)
    if not c and not v: return None
    out = {"skupiny": None, "pocet_skupin": None, "pocet_ponuk": None, "poznamka":
           "pocet ponuk != pocet uchadzacov; kategorie sa prekryvaju, nescitavat"}
    if len(c) != len(v) or not c:
        out["neiste"] = "pocet_kodov_a_hodnot_sa_lisi"
        out["kody_surove"] = c; out["hodnoty_surove"] = [str(x) for x in v]
        return out
    skupiny, cur = [], {}
    for k, x in zip(c, v):
        if k in cur: skupiny.append(cur); cur = {}
        d = to_decimal(x)
        if d is None or d != d.to_integral_value() or d < 0:
            cur[k] = None; out["neiste"] = "neplatna_hodnota"
        else: cur[k] = int(d)
    if cur: skupiny.append(cur)
    out["skupiny"] = skupiny; out["pocet_skupin"] = len(skupiny)
    if len(skupiny) == 1 and (pocet_casti or 0) > 1:
        out["neiste"] = out.get("neiste") or "jedna_skupina_viac_casti"       # skupina nemusí platiť za všetky časti
    elif len(skupiny) == 1:
        # jediná skupina + jediná (alebo neuvedená) časť; význam potvrdzuje len kód `tenders` (všetky ponuky)
        out["pocet_ponuk"] = skupiny[0].get("tenders")
        if pocet_casti is None: out["neiste"] = out.get("neiste") or "pocet_casti_nezname"
    else:
        out["neiste"] = out.get("neiste") or "viac_skupin_bez_vazby_na_cast"
    return out

def _unambiguous_pair(names, ids):
    # 1:1 je len zhoda počtov v jednom oznámení — NIE potvrdená identita ani overené IČO.
    return "jedna_dvojica_neoverena" if len(names) == 1 and len(ids) == 1 else (
        "nejednoznacne_neparovat" if names or ids else "bez_udajov")

def parse_notice(n):
    """Z jedného TED záznamu vytiahni kanonické polia. Legacy kľúče (v1) zachované; nové polia pribudli.
    Legacy hodnoty/ID/počty zostávajú None — nie sú jednoznačné (viď štruktúrované polia nižšie)."""
    buyer_t, winner_t = norm_text(_g(n, "buyer-name", "AA", "OL")), norm_text(_g(n, "winner-name", "winner"))
    buyer_ids, win_ids = norm_ids(n.get("buyer-identifier")), norm_ids(n.get("winner-identifier"))
    pn = _g(n, "publication-number", "publicationNumber", "ND")
    datum_raw = _g(n, "publication-date", "PD", "publicationDate")
    est = norm_money(n.get("estimated-value-proc"), n.get("estimated-value-cur-proc"),
                     "estimated-value-proc", "estimated-value-cur-proc", "predpokladana_postupu")
    res = norm_money(n.get("result-value-notice"), n.get("result-value-cur-notice"),
                     "result-value-notice", "result-value-cur-notice", "vysledna_oznamenia_neurcene_ci_ramcova")
    return {
        # --- legacy (v1) ---
        "ted_id": pn,
        "nazov": _g(n, "notice-title", "title", "TI"),
        "typ_oznamenia": _g(n, "notice-type", "TD"),
        "obstaravatel": _g(n, "buyer-name", "AA", "OL"),
        "vitaz": _g(n, "winner-name", "winner"),
        "ico_subjektu": None, "cpv": None, "predpokladana_hodnota": None, "vysledna_hodnota": None,
        "pocet_uchadzacov": None,
        "typ_konania": _g(n, "procedure-type", "PR"),
        "datum": norm_date(datum_raw),
        "url": _g(n, "links", "URI"),
        # --- v2 ---
        "schema_verzia": 2,
        "odkaz_oznamenie": (f"https://ted.europa.eu/en/notice/{pn}/html" if pn else None),
        "datum_povodne": datum_raw,
        "nazov_norm": norm_text(_g(n, "notice-title", "title", "TI")),
        "obstaravatel_norm": buyer_t, "vitaz_norm": winner_t,
        "obstaravatel_identifikatory": buyer_ids, "vitaz_identifikatory": win_ids,
        "obstaravatel_par_nazov_id": _unambiguous_pair(buyer_t["hodnoty"] if buyer_t else [], buyer_ids),
        "vitaz_par_nazov_id": _unambiguous_pair(winner_t["hodnoty"] if winner_t else [], win_ids),
        "obstaravatel_krajina": _uniq([str(x) for x in _as_list(n.get("buyer-country"))]) or None,
        "miesto_plnenia": _uniq([str(x) for x in _as_list(n.get("place-of-performance"))]) or None,
        "postup_identifikator": norm_ids(n.get("procedure-identifier")) or None,
        "postup_interny_identifikator": norm_ids(n.get("internal-identifier-proc")) or None,
        "casti_identifikatory": [i["hodnota"] for i in norm_ids(n.get("identifier-lot"))] or None,
        "cpv_zoznam": _uniq([str(x) for x in _as_list(n.get("classification-cpv"))]) or None,
        "predpokladana_hodnota_postupu": est or None,
        "vysledna_hodnota_oznamenia": res or None,
        "ponuky": norm_submissions(n.get("received-submissions-type-code"), n.get("received-submissions-type-val"),
                         len(_as_list(n.get("identifier-lot"))) or None),
        "neiste_viac_casti": len(_as_list(n.get("identifier-lot"))) > 1,
    }

# ───────────────────────────── sťahovanie ─────────────────────────────
def _items(d):
    return (d.get("notices") or d.get("results") or d.get("content") or []) if isinstance(d, dict) else []

def iterate(since, limit=50, max_pages=3, notice_type=None, fetch=None):
    """Iteračné stránkovanie (iterationNextToken) s pevným limitom strán, detekciou opakovaného tokenu,
    duplicít a neúplného výsledku. `fetch(token)` je injektovateľný (testy bez siete). Nikdy nestiahne všetko:
    po `max_pages` skončí a vráti `neuplne=True` + token na pokračovanie."""
    fetch = fetch or (lambda tok: search(since, limit, token=tok, notice_type=notice_type, iteration=True))
    seen_tokens, seen_ids, items, dups = set(), set(), [], 0
    token, pages, stav, dovod, total = None, 0, "ok", None, None
    while True:
        if pages >= max_pages: stav, dovod = "neuplne", "limit_stran"; break
        d = fetch(token); pages += 1
        if isinstance(d, dict):
            total = d.get("totalNoticeCount", total)
            if d.get("timedOut"): stav, dovod = "neuplne", "timedOut"
        for x in _items(d):
            pid = x.get("publication-number") if isinstance(x, dict) else None
            if pid is not None and pid in seen_ids: dups += 1; continue
            if pid is not None: seen_ids.add(pid)
            items.append(x)
        nxt = d.get("iterationNextToken") if isinstance(d, dict) else None
        if dovod == "timedOut": token = nxt; break
        if not nxt or not _items(d): token = None; break
        if nxt in seen_tokens or nxt == token: stav, dovod, token = "neuplne", "opakovany_token", nxt; break
        seen_tokens.add(nxt); token = nxt
    if stav == "ok" and total is not None and len(items) + dups < total and token is None and dovod is None:
        stav, dovod = "neuplne", "menej_nez_total"
    return {"items": items, "stran": pages, "stav": stav, "dovod": dovod, "duplicity": dups,
            "celkovo_dostupnych": total, "dalsi_token": token}

def run(since="20260101", limit=DEFAULT_LIMIT, max_pages=DEFAULT_MAX_PAGES, notice_type=None, fetch=None, now=None):
    """Produkčný zber: iteračné stránkovanie (iterationNextToken) s limitom strán. Čiastočný výsledok je
    VŽDY označený (`neuplne`, `dovod_neuplnosti`); chyba na ďalšej strane zachová už získané záznamy + `chyba`."""
    raw_first = [None]; err = None; it = {"items": [], "stran": 0, "stav": "neuplne", "dovod": "chyba",
                                          "duplicity": 0, "celkovo_dostupnych": None, "dalsi_token": None}
    base = fetch or (lambda tok: search(since, limit, token=tok, notice_type=notice_type, iteration=True))
    got = []                                      # záznamy sa priebežne zbierajú, aby chyba na strane N nestratila 1..N-1
    def spy(tok):
        d = base(tok)
        if raw_first[0] is None: raw_first[0] = d
        got.append(d); return d
    try:
        it = iterate(since, limit, max_pages, notice_type, fetch=spy)
    except urllib.error.HTTPError as e:
        # väčší náhľad tela — pri 400 TED vypíše ZOZNAM platných polí
        try: err = {"http": e.code, "body": e.read()[:6000].decode("utf-8", "ignore")}
        except Exception: err = {"http": e.code}
    except Exception as e:
        err = {"error": type(e).__name__, "msg": str(e)[:300]}
    if err is not None:                           # rekonštrukcia z doteraz získaných strán (s deduplikáciou)
        seen, items, dups = set(), [], 0
        for d in got:
            for x in _items(d):
                pid = x.get("publication-number") if isinstance(x, dict) else None
                if pid is not None and pid in seen: dups += 1; continue
                if pid is not None: seen.add(pid)
                items.append(x)
        tot = next((d.get("totalNoticeCount") for d in got if isinstance(d, dict) and d.get("totalNoticeCount") is not None), None)
        it = {"items": items, "stran": len(got), "stav": "neuplne", "dovod": "chyba_na_stranke_%d" % (len(got) + 1),
              "duplicity": dups, "celkovo_dostupnych": tot, "dalsi_token": None}
    notices = [parse_notice(x) for x in it["items"]]
    neuplne = it["stav"] != "ok" or (it["celkovo_dostupnych"] is not None and len(notices) < it["celkovo_dostupnych"])
    dovod = it["dovod"] or ("menej_nez_total" if neuplne else None)
    raw = raw_first[0]
    now = now or datetime.datetime.now(datetime.timezone.utc)
    dates = sorted(x["datum"] for x in notices if x.get("datum"))
    return {"SKMON-PRIVATE-DO-NOT-PUBLISH": True, "zdroj": "TED Search API v3", "since": since,
            "okno_od": norm_date(since), "okno_do": now.date().isoformat(), "zber_cas_utc": now.isoformat(timespec="seconds"),
            "limit_na_stranu": limit, "max_stran": max_pages,
            "najstarsi_datum": dates[0] if dates else None, "najnovsi_datum": dates[-1] if dates else None,
            "schema_verzia": 2, "pocet": len(notices), "chyba": err,
            "stranokovanie": "iteration", "stran": it["stran"], "duplicity": it["duplicity"],
            "celkovo_dostupnych": it["celkovo_dostupnych"], "neuplne": bool(neuplne),
            "dovod_neuplnosti": dovod if neuplne else None, "dalsi_token": it["dalsi_token"],
            "raw_prva_strana_kluce": (list(raw.keys()) if isinstance(raw, dict) else None),
            "notices": notices}, raw

def _existing_count(path):
    """(pocet, schema_verzia, neuplne) z existujúceho výstupu; None ak súbor chýba/je nečitateľný.
    `neuplne` je None, ak starý výstup (v1) príznak nemá."""
    try:
        d = json.load(open(path, encoding="utf-8"))
        return (len(d.get("notices") or []), d.get("schema_verzia", 1), d.get("neuplne")) if isinstance(d, dict) else None
    except Exception:
        return None

def should_overwrite(res, previous):
    """Neprepíš existujúce findings horším/neúplným/chybným zberom. -> (bool, dôvod)
    Povolené je len: bezchybný zber, ktorý je buď kompletný, alebo ZÁMERNE obmedzený (`limit_stran`) a
    nenahrádza predchádzajúci kompletný dataset. Akýkoľvek iný dôvod neúplnosti (timedOut, opakovaný token,
    chyba strany, menej_nez_total, neznámy) existujúci súbor neprepíše ani pri rovnakom/vyššom počte."""
    if previous is None: return (res["pocet"] > 0 or res["chyba"] is None, "bez_predchadzajuceho")
    if res["chyba"] is not None: return (False, "novy_zber_zlyhal")
    if res["pocet"] == 0: return (False, "novy_zber_prazdny")
    if not res.get("neuplne") and res.get("celkovo_dostupnych") is not None:
        # KOMPLETNÝ zber overený proti totalNoticeCount (iterate() inak vráti neuplne). Pohyblivé okno môže
        # legitímne znížiť počet (staré dni vypadnú), preto sa tu nepoužíva porovnanie s predchádzajúcim počtom.
        return (True, "ok_kompletny")
    if res.get("neuplne"):
        dovod = res.get("dovod_neuplnosti")
        if dovod != "limit_stran": return (False, "neuplny_zber_%s" % (dovod or "neznamy"))
        if len(previous) > 2 and previous[2] is False: return (False, "obmedzeny_dataset_nenahradi_kompletny")
    if res["pocet"] < previous[0]: return (False, "novy_zber_ma_menej_zaznamov")
    return (True, "ok")

def probe(outdir, since="20260801", limit=5):
    """JEDEN živý dopyt (bez retry). Preferuje oznámenia o výsledku (can-standard). Surová odpoveď ide
    do `outdir` (MIMO repozitárov). Pri chybe vypíše príčinu a skončí."""
    real = os.path.realpath(outdir); here = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    if os.path.commonpath([real, os.path.dirname(here)]) == os.path.dirname(here):
        print("ODMIETNUTÉ: outdir musí byť mimo repozitára", file=sys.stderr); return 2
    os.makedirs(real, exist_ok=True)
    try:
        d = search(since, limit, 1, notice_type="can-standard")
    except urllib.error.HTTPError as e:
        try: body = e.read()[:3000].decode("utf-8", "ignore")
        except Exception: body = ""
        print(f"TED PROBE CHYBA: HTTP {e.code} {e.reason}\n{body}", file=sys.stderr); return 1
    except Exception as e:
        print(f"TED PROBE CHYBA: {type(e).__name__}: {str(e)[:300]}", file=sys.stderr); return 1
    json.dump(d, open(os.path.join(real, "ted_probe_raw.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    parsed = [parse_notice(x) for x in _items(d)]
    json.dump(parsed, open(os.path.join(real, "ted_probe_parsed.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"TED PROBE OK: {len(parsed)} oznámení, totalNoticeCount={d.get('totalNoticeCount')}, uložené v {real}")
    return 0

def _selftest():
    sample = {"notices": [
        {"publication-number": "123456-2026", "notice-title": {"eng": "Road", "slk": "Rekonštrukcia cesty"},
         "buyer-name": {"slk": ["Mesto X"]}, "buyer-country": ["SVK"], "winner-name": {"slk": ["Stavba s.r.o."]},
         "winner-identifier": ["12345678"], "procedure-type": "open",
         "estimated-value-proc": "1000000", "estimated-value-cur-proc": "EUR",
         "result-value-notice": "1250000.50", "result-value-cur-notice": "EUR",
         "received-submissions-type-code": ["tenders", "t-sme"], "received-submissions-type-val": ["1", "1"],
         "classification-cpv": ["45233120"], "publication-date": "2026-03-01+01:00"}]}
    p = parse_notice(sample["notices"][0]); ok = True
    exp = {"ted_id": "123456-2026", "datum": "2026-03-01", "pocet_uchadzacov": None, "vysledna_hodnota": None,
           "vitaz_par_nazov_id": "jedna_dvojica_neoverena"}
    for k, v in exp.items():
        if p.get(k) != v: ok = False; print("  !!", k, p.get(k), "exp", v)
    if p["nazov_norm"]["hodnoty"] != ["Rekonštrukcia cesty"]: ok = False; print("  !! nazov_norm")
    if p["vysledna_hodnota_oznamenia"][0]["hodnota"] != "1250000.50": ok = False; print("  !! result value")
    if p["ponuky"]["pocet_ponuk"] != 1: ok = False; print("  !! ponuky")
    print("SELFTEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1

def main(argv):
    if not argv or argv[0] in ("-h", "--help"): print(__doc__); return 0
    if argv[0] == "--selftest": return _selftest()
    if argv[0] == "--probe":
        if len(argv) < 2: print("použitie: ted.py --probe <outdir mimo repozitára>"); return 2
        return probe(argv[1])
    outdir = argv[0]
    # CLI zostáva spätne kompatibilné: <out_dir> [limit] [max_pages]; chýbajúce hodnoty ide z env / predvolených.
    def _arg(i): return argv[i] if len(argv) > i else None
    limit, max_pages, window = effective_limits(_arg(1), _arg(2))
    since = (datetime.date.today() - datetime.timedelta(days=window)).strftime("%Y%m%d")
    res, raw = run(since=since, limit=limit, max_pages=max_pages)
    os.makedirs(outdir, exist_ok=True)
    target = os.path.join(outdir, "ted_notices.json")
    ok, why = should_overwrite(res, _existing_count(target))
    status = {"SKMON-PRIVATE-DO-NOT-PUBLISH": True, "prepisane": ok, "dovod": why, "pocet": res["pocet"],
              "chyba": res["chyba"], "neuplne": res["neuplne"], "dovod_neuplnosti": res["dovod_neuplnosti"],
              "celkovo_dostupnych": res["celkovo_dostupnych"], "stran": res["stran"], "duplicity": res["duplicity"],
              "limit_na_stranu": limit, "max_stran": max_pages, "okno_dni": window, "cas_pokusu_utc": res.get("zber_cas_utc"),
              "datum_behu": datetime.date.today().isoformat()}
    if ok:
        json.dump(res, open(target, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        # surová prvá strana (malá) na overenie reálnej schémy; len pri prijatom výsledku
        if raw is not None:
            try:
                json.dump({"SKMON-PRIVATE-DO-NOT-PUBLISH": True, "sample": raw},
                          open(os.path.join(outdir, "ted_raw.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            except Exception: pass
    else:
        json.dump(res, open(os.path.join(outdir, "ted_notices.rejected.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print(f"VAROVANIE: TED zber NEPREPISAL ted_notices.json ({why}); odmietnutý výsledok -> ted_notices.rejected.json", file=sys.stderr)
    json.dump(status, open(os.path.join(outdir, "ted_status.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"TED: {res['pocet']} SK oznámení | neúplné: {res['neuplne']} ({res['dovod_neuplnosti']}) | chyba: {res['chyba']} | prepísané: {ok}")
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
