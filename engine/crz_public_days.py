#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SKMON-PUBLIC (verejné CRZ dáta: len explicitne povolené polia; žiadne súkromné analytické polia)
"""
engine/crz_public_days.py — VEREJNÝ denný dataset CRZ (SKM-P2-07B) pre dashboard s používateľskými finančnými filtrami.

Výstup (GitHub Pages, adresár docs/crz/):
  docs/crz/YYYY-MM-DD.json   zmluvy zverejnené v daný deň (podľa dátumu zverejnenia, nie podľa dátumu stiahnutia exportu),
                             {"v":1,"d":"YYYY-MM-DD","r":[záznam, ...]} — záznamy zoradené podľa ID (deterministický výstup)
  docs/crz/index.json        skutočné pokrytie: stav každého dňa okna (ok | prazdny | chyba | neuplny | len_store | preskoceny | nespracovany)

Zásady:
  * BEZ finančného prahu (prah `crz_suma_od` platí len pre data/store.json; používateľ filtruje v prehliadači).
  * Oprávnené sú len zmluvy v stave 2 (zverejnená), nie dodatky (druh 2) a nie „informácia o zmluve“ (typ 2) — rovnaké pravidlá ako verejný store.
  * Hodnota je zmluvná hodnota, NIE platba. Nula v exporte = 'neuvedená/nula' (k='0'), nikdy 0 €; k: z zadaná | n nejednoznačná | 0 nula v exporte | x neplatná/záporná/chýba.
  * Poradie verzií rozhoduje dátum exportu `e` (nie čas sťahovania): starší export nikdy neprepíše novší; neskoro doručený záznam sa zaradí do dňa svojho
    zverejnenia; záznam, ktorý sa stal zrušeným/stiahnutým/doplneným alebo nie je oprávnený, sa zo súboru odstráni (nikdy nezostane duplicitne).
  * Zápis je idempotentný a deterministický (nezmenený deň = bajt po bajte rovnaký súbor => žiadny zbytočný diff); atomický (tmp + fsync + replace).
  * Povolené polia sú explicitný whitelist (RECORD_FIELDS); tools/security_gate.py ich overuje pre KAŽDÝ súbor v docs/crz/ (nadlimitný súbor = porušenie).
Žiadne sieťové volania, žiadne nové závislosti.
"""
import datetime, json, os, re
from decimal import Decimal, InvalidOperation

SCHEMA_V = 1
RECORD_FIELDS = ("i", "d", "t", "p", "o", "pi", "oi", "s", "k", "c", "e")        # explicitný whitelist verejných polí záznamu
DAY_KEYS = ("v", "d", "r")
INDEX_KEYS = ("v", "okno_dni", "do", "dni")
INDEX_DAY_KEYS = ("d", "stav", "n", "chyba")
STAVY_DNA = ("ok", "prazdny", "chyba", "neuplny", "len_store", "preskoceny", "nespracovany")
KATEGORIE = ("z", "n", "0", "x")
MAX_LEN = {"t": 300, "p": 200, "o": 200, "c": 100}
MAX_DAY_BYTES = 3_000_000          # jeden deň ≈ 0,5–1 MB; prekročenie = chyba (nie potichu preskočené)
MAX_INDEX_BYTES = 100_000
OKNO_DNI = 30
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SUMA_RE = re.compile(r"^\d{1,13}\.\d{2}$")
_ICO_RE = re.compile(r"^(\d{8})?$")
_OBJ_RE = re.compile(r"Objednávate[ľl]:\s*([^·]+)")
_CHYBA_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class DaysError(Exception):
    pass


def _iso(s):
    try: return datetime.date.fromisoformat(s).isoformat() == s
    except (TypeError, ValueError): return False


# ----------------------------------------------------------------------------- validácia (rovnaké pravidlá používa bezpečnostná brána)
def validate_record(r):
    """Vráti zoznam problémov (prázdny = OK). Presný whitelist polí + typy + dĺžky."""
    if not isinstance(r, dict): return ["záznam nie je objekt"]
    pr = []
    extra = set(r) - set(RECORD_FIELDS)
    if extra: pr.append("pole mimo whitelistu: %s" % sorted(extra))
    miss = set(RECORD_FIELDS) - set(r)
    if miss: pr.append("chýbajúce pole: %s" % sorted(miss))
    if pr: return pr
    if not (isinstance(r["i"], int) and not isinstance(r["i"], bool) and r["i"] > 0): pr.append("i")
    if not (_iso(r["d"]) and _iso(r["e"])): pr.append("d/e")
    for k, n in MAX_LEN.items():
        if not isinstance(r[k], str) or len(r[k]) > n: pr.append(k)
    for k in ("pi", "oi"):
        if not (isinstance(r[k], str) and _ICO_RE.match(r[k])): pr.append(k)
    if r["k"] not in KATEGORIE: pr.append("k")
    if r["k"] in ("z", "n"):
        if not (isinstance(r["s"], str) and _SUMA_RE.match(r["s"])): pr.append("s")
    elif r["s"] is not None: pr.append("s (neuvedená hodnota nesmie mať sumu)")
    return pr


def validate_day(obj, name=None):
    pr = []
    if not isinstance(obj, dict) or set(obj) != set(DAY_KEYS): return ["top-level kľúče denného súboru"]
    if obj["v"] != SCHEMA_V: pr.append("verzia")
    if not _iso(obj["d"]) or (name and name != obj["d"]): pr.append("dátum súboru")
    if not isinstance(obj["r"], list): return pr + ["r nie je zoznam"]
    seen = set()
    for r in obj["r"]:
        p = validate_record(r)
        if p: pr.append("záznam %s: %s" % (r.get("i") if isinstance(r, dict) else "?", "; ".join(p))); break
        if r["i"] in seen: pr.append("duplicitné ID %s" % r["i"]); break
        seen.add(r["i"])
        if r["d"] != obj["d"]: pr.append("záznam %s je v súbore nesprávneho dňa" % r["i"]); break
    return pr


def validate_index(obj):
    if not isinstance(obj, dict) or set(obj) != set(INDEX_KEYS): return ["top-level kľúče indexu"]
    pr = []
    if obj["v"] != SCHEMA_V: pr.append("verzia")
    if not (isinstance(obj["okno_dni"], int) and 1 <= obj["okno_dni"] <= 400): pr.append("okno_dni")
    if not _iso(obj["do"]): pr.append("do")
    if not isinstance(obj["dni"], list): return pr + ["dni nie je zoznam"]
    for x in obj["dni"]:
        if not isinstance(x, dict) or not set(x) <= set(INDEX_DAY_KEYS) or not {"d", "stav", "n"} <= set(x): pr.append("deň indexu"); break
        if not _iso(x["d"]) or x["stav"] not in STAVY_DNA or not (isinstance(x["n"], int) and x["n"] >= 0): pr.append("deň indexu %s" % x.get("d")); break
        if "chyba" in x and not (isinstance(x["chyba"], str) and _CHYBA_RE.match(x["chyba"])): pr.append("chyba %s" % x["d"]); break
    return pr


# ----------------------------------------------------------------------------- projekcia (len verejné polia)
def _kategoria(ext):
    st = ext.get("suma_celkom_stav")
    if st == "zadana": return "n" if ext.get("celkom_mensia_ako_povodna") else "z"      # rovnaká definícia ako analytická vrstva
    return "0" if st == "nula_v_exporte" else "x"


def eligible(ext):
    return ext.get("stav") == "2" and not ext.get("dodatok_kandidat") and ext.get("typ_kod") != "2"


def project(item, ext, export_date=None):
    """(záznam|None, dôvod). None = záznam nie je oprávnený (alebo nemá dátum). Do výstupu idú LEN polia z RECORD_FIELDS."""
    if not eligible(ext): return None, "neopravnena_zmluva"
    d = item.get("date") or ""
    if not _iso(d): return None, "bez_datumu"
    m = _OBJ_RE.search(item.get("meta") or "")
    k = _kategoria(ext); s = None
    if k in ("z", "n"):
        try: s = "{:.2f}".format(Decimal(ext["suma_celkom"]).quantize(Decimal("0.01")))
        except (InvalidOperation, TypeError, KeyError): k, s = "x", None
    ico = lambda v: v if isinstance(v, str) and re.fullmatch(r"\d{8}", v) else ""
    rec = {"i": int(ext["crz_id"]), "d": d, "t": (item.get("title") or "")[:MAX_LEN["t"]], "p": (item.get("dod") or "")[:MAX_LEN["p"]],
           "o": (m.group(1).strip() if m else "")[:MAX_LEN["o"]], "pi": ico(item.get("dod_ico")), "oi": ico(item.get("obj_ico")), "s": s, "k": k,
           "c": (item.get("zml_cislo") or "")[:MAX_LEN["c"]], "e": export_date or ext.get("export_posledny") or ext.get("export") or d}
    return rec, None


# ----------------------------------------------------------------------------- súbory
def _dump(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n").encode("utf-8")


def _atomic_write(path, data):
    d = os.path.dirname(os.path.abspath(path)); os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".%s.tmp.%d" % (os.path.basename(path), os.getpid()))
    try:
        with open(tmp, "wb") as fh:
            fh.write(data); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass


def load_days(crz_dir):
    """{deň: {id: záznam}} zo všetkých platných denných súborov. Poškodený/nevalidný súbor = DaysError (nikdy ticho neprepísať ani nepoužiť)."""
    out = {}
    if not os.path.isdir(crz_dir): return out
    for f in sorted(os.listdir(crz_dir)):
        if f == "index.json" or f.startswith("."): continue
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", f)
        if not m: raise DaysError("neočakávaný súbor v docs/crz: %s" % f)
        p = os.path.join(crz_dir, f)
        if os.path.getsize(p) > MAX_DAY_BYTES: raise DaysError("denný súbor %s je nad limitom" % f)
        try: obj = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError) as e: raise DaysError("denný súbor %s nie je čitateľný: %s" % (f, type(e).__name__))
        pr = validate_day(obj, m.group(1))
        if pr: raise DaysError("denný súbor %s: %s" % (f, pr[0]))
        out[m.group(1)] = {r["i"]: r for r in obj["r"]}
    return out


def apply(days, incoming):
    """Čistá funkcia: zlúči `incoming` = [(id:int, záznam|None, export_date)] do `days` ({deň: {id: rec}}).
    Vráti (nové days, štatistika). Pravidlá: starší export neprepíše novší; neoprávnený záznam odstráni existujúci; zmena dátumu presunie záznam."""
    days = {d: dict(v) for d, v in days.items()}
    where = {i: d for d, v in days.items() for i in v}
    st = {"pridane": 0, "aktualizovane": 0, "nezmenene": 0, "odstranene": 0, "odmietnute_starsie": 0}
    for i, rec, e in sorted(incoming, key=lambda t: (t[2], t[0])):                   # chronologicky podľa exportu, potom podľa ID
        cur_d = where.get(i); cur = days[cur_d][i] if cur_d else None
        if cur is not None and cur["e"] > e: st["odmietnute_starsie"] += 1; continue
        if rec is None:
            if cur is not None: del days[cur_d][i]; del where[i]; st["odstranene"] += 1
            continue
        if cur is not None and cur == rec: st["nezmenene"] += 1; continue
        if cur is not None:
            del days[cur_d][i]; st["aktualizovane"] += 1
        else: st["pridane"] += 1
        days.setdefault(rec["d"], {})[i] = rec; where[i] = rec["d"]
    return days, st


def build_index(manifest, days, today, okno=OKNO_DNI):
    """Skutočné pokrytie okna: stav každého dňa podľa manifestu exportov (nie podľa toho, či v ňom sú záznamy)."""
    latest = today - datetime.timedelta(days=1)
    ex = manifest.get("exports", {}); dni = []
    for k in range(okno - 1, -1, -1):
        d = (latest - datetime.timedelta(days=k)).isoformat(); e = ex.get(d); n = len(days.get(d, {})); row = {"d": d, "n": n}
        if e is None: row["stav"] = "nespracovany"
        elif e.get("stav") == "failed":
            row["stav"] = "chyba"
            kl = str(e.get("chyba_trieda") or "")
            if _CHYBA_RE.match(kl): row["chyba"] = kl
        elif e.get("stav") == "skipped": row["stav"] = "preskoceny"
        elif e.get("nove_preskocene", 0) > 0: row["stav"] = "neuplny"                # neskoro obnovený export: niektoré nové záznamy sa nemohli bezpečne pridať
        elif not e.get("den_subor"): row["stav"] = "len_store"                       # spracovaný pred zavedením denných súborov: sú len záznamy, ktoré videl verejný store
        else: row["stav"] = "prazdny" if e.get("stav") == "empty" else "ok"
        dni.append(row)
    return {"v": SCHEMA_V, "okno_dni": okno, "do": latest.isoformat(), "dni": dni}


def mark_processed(manifest, reports):
    """Do (kópie) manifestu zapíše `den_subor` pre exporty, ktoré tento beh úspešne spracoval (technické metadáta, nič o subjektoch)."""
    import copy
    m = copy.deepcopy(manifest)
    for r in reports or []:
        d = r.get("export")
        if r.get("stav") in ("ok", "empty") and d in m["exports"] and m["exports"][d].get("stav") in ("ok", "empty"): m["exports"][d]["den_subor"] = True
    return m


def write(crz_dir, days, index, okno=OKNO_DNI):
    """Zapíše zmenené denné súbory a index (atómovo, deterministicky), odstráni súbory starších dní mimo okna. Vráti štatistiku."""
    latest = datetime.date.fromisoformat(index["do"]); wstart = (latest - datetime.timedelta(days=okno - 1)).isoformat()
    st = {"zapisane": 0, "nezmenene": 0, "odstranene_mimo_okna": 0, "zahodene_mimo_okna": 0}
    for d in sorted(days):
        if d < wstart or d > index["do"]: st["zahodene_mimo_okna"] += len(days[d]); continue          # mimo okna / dátum v budúcnosti (chyba zdroja)
        obj = {"v": SCHEMA_V, "d": d, "r": [days[d][i] for i in sorted(days[d])]}
        pr = validate_day(obj, d)
        if pr: raise DaysError("výstup denného súboru %s nie je platný: %s" % (d, pr[0]))
        data = _dump(obj)
        if len(data) > MAX_DAY_BYTES: raise DaysError("denný súbor %s presiahol limit %d B" % (d, MAX_DAY_BYTES))
        p = os.path.join(crz_dir, d + ".json")
        if os.path.exists(p) and open(p, "rb").read() == data: st["nezmenene"] += 1
        elif not obj["r"] and not os.path.exists(p): continue
        else: _atomic_write(p, data); st["zapisane"] += 1
    pr = validate_index(index)
    if pr: raise DaysError("index nie je platný: %s" % pr[0])
    idata = _dump(index)
    if len(idata) > MAX_INDEX_BYTES: raise DaysError("index presiahol limit")
    ip = os.path.join(crz_dir, "index.json")
    if not (os.path.exists(ip) and open(ip, "rb").read() == idata): _atomic_write(ip, idata)
    if os.path.isdir(crz_dir):
        for f in os.listdir(crz_dir):
            m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", f)
            if m and m.group(1) < wstart: os.remove(os.path.join(crz_dir, f)); st["odstranene_mimo_okna"] += 1
    return st


def update(crz_dir, manifest, items_all, sidecar, reports, today, okno=OKNO_DNI):
    """Celý krok behu: zo spracovaných záznamov (sidecar = záznamy exportov TOHTO behu) aktualizuje denné súbory a index.
    Vráti (nový manifest s `den_subor`, štatistika). Pri chybe vyhodí DaysError a nič sa nezmení v manifeste (volajúci manifest nezapíše => beh sa zopakuje)."""
    by_id = {it["id"]: it for it in items_all}; incoming, bez = [], 0
    for cid, ext in sidecar.items():
        it = by_id.get("z-" + cid)
        if it is None: continue
        rec, why = project(it, ext); e = ext.get("export_posledny") or ext.get("export") or ""
        if why == "bez_datumu": bez += 1; continue
        incoming.append((int(cid), rec, e))
    days = load_days(crz_dir)
    days, st = apply(days, incoming)
    man2 = mark_processed(manifest, reports)
    index = build_index(man2, days, today, okno)
    w = write(crz_dir, days, index, okno)
    return man2, {**st, **w, "bez_datumu": bez, "dni_v_okne": sum(1 for x in index["dni"] if x["stav"] in ("ok", "prazdny", "neuplny"))}
