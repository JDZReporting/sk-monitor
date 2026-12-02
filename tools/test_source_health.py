#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline testy Source Health Monitoringu (collect.py + tools/data_quality.py). Bez siete, bez zápisu do data/ a docs/.
Spustenie: python3 tools/test_source_health.py"""
import os, sys, json, types, tempfile, datetime, importlib.util, contextlib, io, unittest

# --- Izolácia od siete: akýkoľvek pokus o spojenie je zablokovaný a spočítaný (ZZNoNetwork ho nesmie nájsť) ---
import socket as _socket
NET_ATTEMPTS = []
def _blocked(*a, **k):
    NET_ATTEMPTS.append(a[1:2] or a[:1]); raise OSError("SIEŤ ZABLOKOVANÁ testom (offline testy)")
for _n in ("connect", "connect_ex"): setattr(_socket.socket, _n, _blocked)
_socket.create_connection = _blocked; _socket.getaddrinfo = _blocked

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
def _load(name, path):
    sp = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m); return m
c = _load("collect_under_test", os.path.join(ROOT, "collect.py"))
# Izolácia od produkčného config.json: tieto testy overujú HTML zdrojový reťazec (podvrhnuté sú len HTML zdroje).
# Režim nesmie závisieť od aktuálneho `crz_mode` (produkčne xml). XML režim pokrýva tools/test_crz_pipeline.py.
c.CRZ_MODE = "html"
dq = _load("dq_under_test", os.path.join(HERE, "data_quality.py"))
REAL_REQ = c.requests
T = c.TODAY
def day(n): return (T - datetime.timedelta(days=n)).isoformat()

class R:
    def __init__(self, status=200, text=""): self.status_code, self.text, self.content = status, text, text.encode()

def mk(src, n, date, tag="a"):
    return [{"id": "%s-%s-%s-%d" % (src[:2], tag, date, i), "source": src, "title": "Položka %d" % i, "date": date,
             "category": "Ostatné", "blok": "", "meta": "", "url": "https://x.sk/%s/%d" % (src, i), "dod_ico": "12345678",
             "first_seen": date + "T05:00:00+00:00", "last_seen": date} for i in range(n)]

def prev(**kw):
    d = {"status": "ok_fresh", "fetched": 20, "fetched_hist": [20] * 5, "last_success": "2026-11-30T05:00:00+00:00",
         "consecutive_failures": 0}
    d.update(kw); return d

DEFAULT = {"vlada": lambda: mk("vlada", 8, day(3)), "uvo": lambda: mk("uvo", 20, day(1)),
           "mpk": lambda: mk("mpk", 20, day(1)), "kontrolne": lambda: mk("kontrolne", 5, day(2)),
           "zmluvy": lambda: mk("zmluvy", 20, day(1)), "parlament": lambda: mk("parlament", 20, day(1))}
HOST = {"parlament": "collect_nrsr", "vlada": "collect_vlada", "uvo": "collect_uvo", "mpk": "collect_mpk",
        "zmluvy": "collect_crz", "kontrolne": "collect_kontrolne"}

def run_main(store_items=(), prev_sources=None, items=None, net=None, real=(), summary=None):
    """Spustí c.main() v dočasnom adresári s falošnou sieťou a falošnými zberačmi; vráti dict s výstupmi."""
    tmp = tempfile.mkdtemp(prefix="skm_test_"); data = os.path.join(tmp, "data"); docs = os.path.join(tmp, "docs")
    os.makedirs(os.path.join(data, "history")); os.makedirs(docs)
    json.dump({"items": list(store_items), "updated": c.ISO, "firmy": {}}, open(os.path.join(data, "store.json"), "w"))
    if prev_sources is not None:
        json.dump({"generated": "2026-12-01", "sources": prev_sources}, open(os.path.join(data, "source_health.json"), "w"))
    for g in (c.LAST_STATUS, c.LAST_ERR, c.RUN_ERR, c.RUN_DUR, c.PARL_DEBUG): g.clear()
    def fake_get(url, **kw):
        beh = (net or {}).get(c.urllib.parse.urlparse(url).netloc)
        if beh == "raise": raise REAL_REQ.exceptions.ConnectionError("Failed to connect to %s token=abcdef1234567890 user@mail.sk" % url)
        return R(*beh) if isinstance(beh, tuple) else R(200, "")
    saved = {k: getattr(c, k) for k in list(HOST.values()) + ["DATA", "DOCS", "_CRZ_CACHE_PATH", "_CRZ_DETAIL_CACHE", "requests"]}
    c.DATA, c.DOCS, c._CRZ_CACHE_PATH, c._CRZ_DETAIL_CACHE = data, docs, os.path.join(tmp, "crz.json"), None
    c.requests = types.SimpleNamespace(get=fake_get, post=fake_get, exceptions=REAL_REQ.exceptions)
    for s, fn_name in HOST.items():
        if s in real: continue
        src_fn = (items or {}).get(s, DEFAULT[s])
        def f(src_fn=src_fn, s=s):
            c.get("https://%s/" % c._SRC_HOST[s]); return src_fn()
        setattr(c, fn_name, f)
    sm = summary or os.path.join(tmp, "summary.md"); old_env = os.environ.get("GITHUB_STEP_SUMMARY"); os.environ["GITHUB_STEP_SUMMARY"] = sm
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf): c.main()
    finally:
        for k, v in saved.items(): setattr(c, k, v)
        if old_env is None: os.environ.pop("GITHUB_STEP_SUMMARY", None)
        else: os.environ["GITHUB_STEP_SUMMARY"] = old_env
    L = lambda n: json.load(open(os.path.join(data, n), encoding="utf-8"))
    return {"health": L("health.json"), "sh": L("source_health.json"), "store": L("store.json"), "dq": L("data_quality.json"),
            "out": buf.getvalue(), "summary": open(sm, encoding="utf-8").read() if os.path.exists(sm) else "", "tmp": tmp}

def ids(r, src): return {i["id"] for i in r["store"]["items"] if i["source"] == src}
OLD = mk("zmluvy", 1, day(100), "old")          # položka staršia ako 30-dňové okno (bežne by sa prunovala)

class T_(unittest.TestCase):
    # --- 1. výpadok zdroja (sieťová chyba) ---
    def test1_outage_preserves_and_counts(self):
        r = run_main(OLD, {"zmluvy": prev(consecutive_failures=1)}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": "raise"})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["status"], z["error_class"], z["reason"]), ("down", "network_error", "http_ERR"))
        self.assertEqual(z["consecutive_failures"], 2)
        self.assertEqual(z["last_success"], "2026-11-30T05:00:00+00:00")           # nezmenený
        self.assertTrue(z["last_attempt"].endswith("+00:00"))                      # UTC
        self.assertEqual(ids(r, "zmluvy"), {OLD[0]["id"]})                         # zachované, neprunované
        self.assertIn("zmluvy", r["health"]["unexpected_down"]); self.assertFalse(r["health"]["ok"])
    # --- 2. prázdna odpoveď HTTP 200 ---
    def test2_empty_200(self):
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": (200, "<html></html>")})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["status"], z["error_class"], z["reason"]), ("down", "empty_response", "empty_or_parse"))
        self.assertIn(OLD[0]["id"], ids(r, "zmluvy"))
    def test2b_http_error(self):
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": (503, "")})
        z = r["sh"]["sources"]["zmluvy"]; self.assertEqual((z["error_class"], z["reason"]), ("http_error", "http_503"))
    # --- 3. chyba parsera + sanitizácia ---
    def test3_parser_error_sanitized(self):
        def boom(): raise ValueError("zlyhalo na https://www.crz.gov.sk/zmluva/1?api_key=SECRET123 /home/u/x.py")
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": boom})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual(z["error_class"], "parser_error"); self.assertIn("ValueError", z["last_error"])
        for bad in ("https://", "SECRET123", "/home/u"): self.assertNotIn(bad, z["last_error"])
        self.assertEqual(r["sh"]["sources"]["vlada"]["status"], "ok_fresh")           # ostatné zdroje bežia ďalej
        self.assertIn(OLD[0]["id"], ids(r, "zmluvy"))
    # --- 4. partial: medián, zachovanie, neposúva last_success ---
    def test4_partial(self):
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: mk("zmluvy", 3, day(1))})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["status"], z["baseline"], z["baseline_method"]), ("partial", 20, "median5"))
        self.assertEqual(z["last_success"], "2026-11-30T05:00:00+00:00"); self.assertEqual(z["fetched_hist"], [20] * 5)
        self.assertIn(OLD[0]["id"], ids(r, "zmluvy")); self.assertIn("zmluvy", r["health"]["degraded"])
    def test4b_median_is_robust_and_fallback_documented(self):
        b, m = c.partial_baseline({"fetched_hist": [100, 100, 2, 100, 100]}); self.assertEqual((b, m), (100, "median5"))
        self.assertEqual(c.partial_baseline({"fetched_hist": [30, 50]}), (50, "max_hist"))            # < 3 behy
        self.assertEqual(c.partial_baseline({"status": "ok_fresh", "fetched": 120}), (120, "legacy_prev"))
        self.assertEqual(c.partial_baseline({"status": "down", "fetched": 0})[0], 0)
        self.assertEqual(c.partial_baseline({"status": "partial", "fetched": 4})[0], 0)               # neúplný beh nie je referencia
    # --- 5. Bot Detection = expected_gap, nie úspech ---
    def test5_bot_detection(self):
        html = "<html><head><title>Bot Detection</title></head><body>" + "x" * 50 + "</body></html>"
        r = run_main((), None, None, {"www.nrsr.sk": (200, html)}, real=("parlament",))
        p = r["sh"]["sources"]["parlament"]
        self.assertEqual((p["status"], p["error_class"], p["reason"], p.get("expected_gap")), ("down", "bot_detection", "bot_detection", True))
        self.assertEqual(p["last_success"], ""); self.assertTrue(r["health"]["ok"])
        self.assertIn("::notice title=SK monitor zdroj parlament", r["out"]); self.assertNotIn("::warning title=SK monitor zdroj parlament", r["out"])
    # --- 6. zotavenie po zlyhaniach ---
    def test6_recovery_resets(self):
        r = run_main(OLD, {"zmluvy": prev(status="down", consecutive_failures=3)})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["status"], z["consecutive_failures"]), ("ok_fresh", 0)); self.assertGreater(z["last_success"], "2026-12-01")
        self.assertEqual(z["fetched_hist"], [20] * 5)
        self.assertNotIn(OLD[0]["id"], ids(r, "zmluvy"))      # kontrola testu: pri zdravom zdroji sa prune VYKONÁ
    # --- 7. data_quality číta časové značky ---
    def test7_data_quality_timestamps(self):
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": "raise"})
        h = r["dq"]["metriky"]["posledna_aktualizacia_zdrojov"]["hodnota"]
        self.assertTrue(h["uvo"]["aktualizovane"]); self.assertEqual(h["zmluvy"]["aktualizovane"], "2026-11-30T05:00:00+00:00")
        self.assertEqual((h["zmluvy"]["stav"], h["zmluvy"]["aktualnost"], h["zmluvy"]["trieda_chyby"]), ("down", "degraded", "network_error"))
    # --- 8. ÚVO: budúci dátum nie je aktuálnosť ---
    def test8_uvo_freshness_unknown(self):
        its = mk("uvo", 10, "2027-01-01") + mk("uvo", 10, day(5), "b")
        r = run_main((), None, {"uvo": lambda: its}); u = r["sh"]["sources"]["uvo"]
        self.assertEqual((u["status"], u["freshness"], u["newest_item"]), ("ok_freshness_unknown", "unknown", ""))
        self.assertEqual((u["future_dated_items"], u["date_semantics"]), (10, "termin_alebo_nezname")); self.assertTrue(u["newest_first_seen"])
        self.assertEqual(u["consecutive_failures"], 0); self.assertNotIn("uvo", r["health"]["degraded"])
    def test8b_future_dates_ignored_for_other_sources(self):
        r = run_main((), None, {"mpk": lambda: mk("mpk", 5, "2027-03-01") + mk("mpk", 5, day(40), "b")})
        m = r["sh"]["sources"]["mpk"]; self.assertEqual((m["status"], m["newest_item"]), ("ok_no_new", day(40)))
    # --- 9. verejné dáta neobsahujú citlivé údaje ---
    def test9_public_output_clean(self):
        for s in ("https://a.sk/x?token=abc", "mail me@x.sk", "ip 10.1.2.3", "/Users/jurdz/sk/collect.py", "k" * 40, "api_key=SECRET", "Bearer abcdef"):
            o = c.sanitize_error(s)
            for bad in ("https://", "@", "10.1.2.3", "/Users", "k" * 40, "SECRET", "abcdef"): self.assertNotIn(bad, o)
        self.assertLessEqual(len(c.sanitize_error("x " * 500)), 120)
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": "raise"})
        blob = json.dumps(r["sh"]) + json.dumps(r["health"])
        for bad in ("https://", "@", "abcdef1234567890", "/Users", "/sessions"): self.assertNotIn(bad, blob)
    # --- doplnkové ---
    def test_legit_no_new_records(self):
        r = run_main((), {"kontrolne": prev(fetched=131, fetched_hist=[131] * 5)}, {"kontrolne": lambda: mk("kontrolne", 131, day(70))})
        k = r["sh"]["sources"]["kontrolne"]
        self.assertEqual((k["status"], k["consecutive_failures"]), ("ok_no_new", 0)); self.assertNotIn("kontrolne", r["health"]["degraded"])
        self.assertNotIn("::warning", r["out"].replace("::warning title=SK monitor zdroj parlament", ""))
    def test_backward_compat_old_source_health(self):
        old = {"zmluvy": {"status": "down", "fetched": 0, "in_store": 286, "newest_item": "2026-11-27", "last_success": "2026-11-28",
                          "days_since_success": 3, "http": "ERR", "reason": "http_ERR"},
               "uvo": {"status": "ok_fresh", "fetched": 120, "in_store": 1792, "newest_item": "2027-01-01", "last_success": "2026-12-01",
                       "days_since_success": 0, "http": 200, "reason": ""}}
        r = run_main(OLD, old, {"zmluvy": lambda: [], "uvo": lambda: mk("uvo", 120, day(1))}, {"www.crz.gov.sk": "raise"})
        z = r["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["consecutive_failures"], z["last_success"]), (2, "2026-11-28"))
        legacy = {"status", "fetched", "in_store", "newest_item", "last_success", "days_since_success", "http", "reason"}
        for s, v in r["sh"]["sources"].items(): self.assertTrue(legacy <= set(v), s)
        self.assertEqual(r["sh"]["sources"]["uvo"]["baseline_method"], "legacy_prev")
        self.assertEqual(r["sh"]["sources"]["uvo"]["fetched_hist"], [120])
        self.assertEqual(dq.compute({"items": []}, health=old)["metriky"]["posledna_aktualizacia_zdrojov"]["hodnota"]["uvo"]["aktualizovane"], "2026-12-01")
        self.assertEqual(dq.compute({"items": []}, health=old)["metriky"]["posledna_aktualizacia_zdrojov"]["hodnota"]["uvo"]["aktualnost"], "fresh")
    def test_repeated_partial_does_not_erode_baseline(self):
        f = {"zmluvy": lambda: mk("zmluvy", 3, day(1))}
        r1 = run_main(OLD, {"zmluvy": prev()}, f)
        r2 = run_main(r1["store"]["items"], r1["sh"]["sources"], f)
        z = r2["sh"]["sources"]["zmluvy"]
        self.assertEqual((z["status"], z["consecutive_failures"], z["baseline"]), ("partial", 2, 20))
        self.assertEqual((z["last_success"], z["fetched_hist"]), ("2026-11-30T05:00:00+00:00", [20] * 5)); self.assertIn(OLD[0]["id"], ids(r2, "zmluvy"))
    def test_stale_after_long_outage(self):
        r = run_main((), {"zmluvy": prev(last_success=day(60) + "T05:00:00+00:00")}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": "raise"})
        self.assertEqual(r["sh"]["sources"]["zmluvy"]["status"], "stale")
    def test_actions_summary_and_exit(self):
        r = run_main(OLD, {"zmluvy": prev()}, {"zmluvy": lambda: []}, {"www.crz.gov.sk": "raise"})   # main() skončil bez výnimky (exit 0)
        self.assertIn("::warning title=SK monitor zdroj zmluvy::zmluvy=down (network_error;", r["out"])
        self.assertIn("| zmluvy | down | network_error |", r["summary"])
        r = run_main(); self.assertNotIn("::warning", r["out"]); self.assertEqual(r["summary"], "")


class ZZNoNetwork(unittest.TestCase):
    def test_no_network_attempts(self):
        self.assertEqual(NET_ATTEMPTS, [], "testy sa pokúsili o sieťové spojenie")

if __name__ == "__main__":
    unittest.main(verbosity=2)
