#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SK monitor — bezpečnostná brána pred nasadením (ALLOWLIST / default-deny).

Filozofia: NIE "zakáž známe zlé", ale "povoľ len explicitne dovolené". Publikovať sa smú
VÝLUČNE súbory na allowliste ciest a dátové polia na allowliste polí. Čokoľvek nové (nový
súbor, nové pole v dátach — napr. budúce rizikové skóre či hypotéza) bránu ZASTAVÍ, kým to
niekto vedome nepridá na allowlist. Blokovanie tajomstiev/sentinelu je druhá vrstva.

Spúšťa sa v GitHub Actions PRED commitom a lokálne cez tools/pre_upload_check.sh.
Návratový kód 0 = čisté, 1 = porušenie (nasadenie sa musí zastaviť).
"""
import os, re, sys, json, fnmatch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---- 1) ALLOWLIST ciest: len tieto vzory sa smú publikovať ----
ALLOWED_PATH_GLOBS = [
    "CLAUDE.md", "PROGRAM.md", "SETUP.md", "README.md", ".gitignore",
    "requirements.txt", "daily.yml", "config.json", "feeds.json", "collect.py",
    "DEV_ENVIRONMENT.md", "DATA_SOURCES.md",
    "data/history/*.jsonl",
    ".github/workflows/*.yml",
    "tools/*.py", "tools/*.sh",
    "engine/*.py", "engine/**/*.py", "engine/**/*.yaml", "engine/**/*.yml",
    "engine/**/*.json", "engine/**/*.md",
    "docs/index.html", "docs/**/*.html", "docs/**/*.css", "docs/**/*.js",
    "docs/**/*.json", "docs/**/*.svg", "docs/**/*.ico", "docs/**/*.png",
    "data/*.json", "data/**/*.json", "data/*.md",
    "docs/crz_filter.js", "tools/test_crz_filter.js",     # SKM-P2-07B: presne tieto dva súbory (nie široký vzor *.js)
]
# Adresáre, ktoré preskakujeme pri obsahu (nie sú súčasťou uploadu):
SKIP_DIRS = {".git", ".gittrash", "__pycache__", "node_modules"}

# ---- 2) ALLOWLIST dátových polí vo verejných data/*.json ----
ALLOWED_TOP = {"items", "updated", "firmy"}
ALLOWED_ITEM_FIELDS = {
    # základné (každá položka)
    "id", "source", "title", "date", "category", "blok", "meta", "url",
    # obohatenie / podmienené
    "stav", "suma", "dod", "overit", "popis",
    "first_seen", "last_seen", "dod_vznik", "dod_krajina", "_changed",
    "druh", "cpv", "fondy", "dod_ico",    # ÚVO detail + IČO dodávateľa (verejné)
    "dod_ico_zdroj", "obj_ico", "suma_zmluvna",   # provenancia IČO + IČO objednávateľa + zmluvná suma (CRZ detail, verejné)
    "zml_typ", "zml_cislo", "zml_cislo_ref", "zml_dodatky",   # typ, číslo, ref + zoznam dodatkov (životný cyklus)
    # interné príznaky spracovania — TODO (#8): stripovať pred publikovaním store.json
    "_uvo_done", "_ai_tried", "_overit_checked",
}
ALLOWED_FIRMA_FIELDS = {"vznik", "krajina", "ico", "zdroj", "_v"}  # _v = interný marker verzie cache (neškodný)

# ---- 2b) SKM-P2-07B: verejné denné CRZ súbory (docs/crz/) — PRÍSNY whitelist; KAŽDÝ súbor v adresári sa overuje, nadlimitný súbor = porušenie (nie preskočenie) ----
CRZ_DIR = "docs/crz/"
CRZ_RECORD_FIELDS = {"i", "d", "t", "p", "o", "pi", "oi", "s", "k", "c", "e"}      # musí byť zhodné s engine/crz_public_days.py (kontroluje test)
CRZ_DAY_KEYS = {"v", "d", "r"}
CRZ_INDEX_KEYS = {"v", "okno_dni", "do", "dni"}
CRZ_INDEX_DAY_KEYS = {"d", "stav", "n", "chyba"}
CRZ_STAVY_DNA = {"ok", "prazdny", "chyba", "neuplny", "len_store", "preskoceny", "nespracovany"}
CRZ_MAX_LEN = {"t": 300, "p": 200, "o": 200, "c": 100}
CRZ_MAX_DAY_BYTES = 3_000_000
CRZ_MAX_INDEX_BYTES = 100_000
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CRZ_NAME = re.compile(r"^docs/crz/(\d{4}-\d{2}-\d{2}\.json|index\.json)$")


def crz_check(r, path):
    """Vráti zoznam porušení pre jeden súbor pod docs/crz/ (default-deny: názov, veľkosť, JSON, top-level kľúče, polia, typy)."""
    v = []
    m = _CRZ_NAME.match(r)
    if not m:
        return ["[CRZ SÚBOR MIMO POVOLENÝCH NÁZVOV] '%s' (povolené: docs/crz/index.json a docs/crz/YYYY-MM-DD.json)" % r]
    is_index = r.endswith("/index.json"); limit = CRZ_MAX_INDEX_BYTES if is_index else CRZ_MAX_DAY_BYTES
    if os.path.getsize(path) > limit:
        return ["[CRZ SÚBOR NAD LIMITOM] '%s' (%d B > %d B) — nadlimitný súbor sa nepreskakuje, nasadenie sa zastavuje" % (r, os.path.getsize(path), limit)]
    try:
        obj = json.load(open(path, "r", encoding="utf-8"))
    except Exception:
        return ["[CRZ DÁTA] '%s' nie je platný JSON" % r]
    if not isinstance(obj, dict):
        return ["[CRZ DÁTA] '%s' nie je objekt" % r]
    if is_index:
        if set(obj) != CRZ_INDEX_KEYS:
            return ["[CRZ POLE MIMO ALLOWLISTU] '%s' top-level: %s" % (r, sorted(set(obj) ^ CRZ_INDEX_KEYS))]
        for x in (obj["dni"] if isinstance(obj["dni"], list) else [None]):
            if not isinstance(x, dict) or not {"d", "stav", "n"} <= set(x) or not set(x) <= CRZ_INDEX_DAY_KEYS:
                v.append("[CRZ POLE MIMO ALLOWLISTU] '%s' deň indexu: %s" % (r, sorted(x) if isinstance(x, dict) else x)); break
            if not (isinstance(x["d"], str) and _ISO.match(x["d"])) or x["stav"] not in CRZ_STAVY_DNA or not isinstance(x["n"], int) or isinstance(x["n"], bool):
                v.append("[CRZ DÁTA] '%s' neplatný deň indexu %s" % (r, x.get("d"))); break
            if "chyba" in x and not (isinstance(x["chyba"], str) and re.fullmatch(r"[a-z0-9_]{1,40}", x["chyba"])):
                v.append("[CRZ DÁTA] '%s' neplatná trieda chyby" % r); break
        return v
    if set(obj) != CRZ_DAY_KEYS:
        return ["[CRZ POLE MIMO ALLOWLISTU] '%s' top-level: %s" % (r, sorted(set(obj) ^ CRZ_DAY_KEYS))]
    if obj["d"] != m.group(1)[:-5] or not isinstance(obj["r"], list):
        return ["[CRZ DÁTA] '%s' dátum súboru nesedí s názvom alebo r nie je zoznam" % r]
    seen = set()
    for it in obj["r"]:
        if not isinstance(it, dict):
            return ["[CRZ DÁTA] '%s' záznam nie je objekt" % r]
        extra = set(it) ^ CRZ_RECORD_FIELDS
        if extra:
            return ["[CRZ POLE MIMO ALLOWLISTU] '%s' záznam %s: %s" % (r, it.get("i", "?"), sorted(extra))]
        bad = (not isinstance(it["i"], int) or isinstance(it["i"], bool) or it["i"] in seen or it["d"] != obj["d"] or not _ISO.match(str(it["e"]))
               or any(not isinstance(it[k], str) or len(it[k]) > n for k, n in CRZ_MAX_LEN.items())
               or any(not isinstance(it[k], str) or not re.fullmatch(r"(\d{8})?", it[k]) for k in ("pi", "oi"))
               or it["k"] not in ("z", "n", "0", "x")
               or (it["k"] in ("z", "n")) != (isinstance(it["s"], str) and bool(re.fullmatch(r"\d{1,13}\.\d{2}", it["s"]))))
        if bad:
            return ["[CRZ DÁTA] '%s' neplatný záznam %s (typy/dĺžky/duplicita)" % (r, it.get("i", "?"))]
        seen.add(it["i"])
    return v


# ---- 3) Blocklist (druhá vrstva): tajomstvá + súkromný sentinel ----
PRIVATE_SENTINEL = "SKMON-PRIVATE-DO-NOT-PUBLISH"
SECRET_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), "Anthropic API kľúč"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "súkromný kľúč (PEM)"),
    (re.compile(r"ANTHROPIC_API_KEY\s*[:=]\s*['\"]?sk-ant-"), "zapísaný ANTHROPIC_API_KEY"),
    (re.compile(r"ghp_[A-Za-z0-9]{36}"), "GitHub token"),
]
SKIP_EXT = {".pyc"}
SELF = "tools/security_gate.py"
# Súbory, ktoré smú sentinel SPOMÍNAŤ ako dokumentáciu (nie sú súkromný obsah):
SENTINEL_DOC_WHITELIST = {"tools/security_gate.py", "tools/pre_upload_check.sh", "CLAUDE.md", "PROGRAM.md", "engine/score.py", "engine/links.py", "engine/ownership.py", "engine/score2.py", "engine/document.py", "engine/ruz.py", "engine/financial.py", "engine/uvo_link.py", "engine/radar.py", "tools/uvo_probe.py", "engine/contract_lifecycle.py", "engine/cases.py", "tools/crz_dodatky_probe.py", "engine/ted.py", "engine/graph.py"}

violations = []
def rel(p): return os.path.relpath(p, ROOT).replace(os.sep, "/")
def allowed_path(r):
    return any(fnmatch.fnmatch(r, g) for g in ALLOWED_PATH_GLOBS)

# --- Prejdi všetky súbory, ktoré by manuálny upload nahral ---
for base, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
    for f in files:
        p = os.path.join(base, f); r = rel(p)
        # a) cesta musí byť na allowliste
        if not allowed_path(r):
            violations.append(f"[MIMO ALLOWLISTU] '{r}' nie je medzi povolenými publikovateľnými súbormi")
            continue
        if os.path.splitext(f)[1].lower() in SKIP_EXT:
            continue
        if r.startswith(CRZ_DIR):                 # SKM-P2-07B: každý súbor pod docs/crz/ prejde prísnou kontrolou (aj nadlimitný) — nikdy sa nepreskakuje
            violations.extend(crz_check(r, p))
        try:
            if os.path.getsize(p) > 20_000_000:
                continue
            text = open(p, "r", encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        # b) sentinel + tajomstvá (okrem seba — pozná vzory z definície)
        if r not in SENTINEL_DOC_WHITELIST:
            if PRIVATE_SENTINEL in text:
                violations.append(f"[SÚKROMNÝ SENTINEL] '{r}' patrí do sk-monitor-intelligence/")
            for pat, label in SECRET_PATTERNS:
                if pat.search(text):
                    violations.append(f"[TAJOMSTVO] '{r}' obsahuje {label}")
        # c) field-level allowlist pre verejné dáta
        if os.path.basename(r) == "store.json":
            try:
                obj = json.loads(text)
            except Exception:
                violations.append(f"[DÁTA] '{r}' nie je platný JSON"); continue
            if isinstance(obj, dict):
                extra = set(obj.keys()) - ALLOWED_TOP
                if extra:
                    violations.append(f"[DÁTOVÉ POLE MIMO ALLOWLISTU] '{r}' top-level: {sorted(extra)}")
                for it in (obj.get("items") or []):
                    if isinstance(it, dict):
                        ex = set(it.keys()) - ALLOWED_ITEM_FIELDS
                        if ex:
                            violations.append(f"[DÁTOVÉ POLE MIMO ALLOWLISTU] '{r}' item {it.get('id','?')}: {sorted(ex)}")
                            break
                firmy = obj.get("firmy") or {}
                if isinstance(firmy, dict):
                    for name, val in firmy.items():
                        if isinstance(val, dict):
                            ex = set(val.keys()) - ALLOWED_FIRMA_FIELDS
                            if ex:
                                violations.append(f"[DÁTOVÉ POLE MIMO ALLOWLISTU] '{r}' firmy['{name}']: {sorted(ex)}")
                                break

if violations:
    print("BEZPEČNOSTNÁ BRÁNA (allowlist): NASADENIE ZASTAVENÉ — porušenia:")
    for v in violations[:50]:
        print("  - " + v)
    print(f"\nSpolu: {len(violations)}. Pridaj súbor/pole na allowlist VEDOME, alebo presuň do súkromnej vrstvy.")
    sys.exit(1)
print("Bezpečnostná brána (allowlist): OK — publikuje sa len explicitne povolené súbory a polia.")
sys.exit(0)
