#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regresný test: zmluva s neznámou sumou (None) nezhodí ownership.py a neznáma suma sa nepovažuje za nulu. Spustenie: python tools/test_ownership_suma.py"""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))
import ownership as O


class T(unittest.TestCase):
    def test_suma_none_nezhodi_a_nie_je_nula(self):
        items = [{"source": "zmluvy", "dod": "Firma A s.r.o.", "suma": "1 000,50 €", "date": "2026-01-01"},
                 {"source": "zmluvy", "dod": "Firma A s.r.o.", "suma": None, "date": "2026-02-01"},
                 {"source": "zmluvy", "dod": "Firma A s.r.o.", "suma": "n/a", "date": "2026-03-01"},
                 {"source": "zmluvy", "dod": "Firma B s.r.o.", "suma": None},
                 {"source": "iny", "dod": "Firma C", "suma": "5"}]
        agg = O.agreguj_zmluvy(items)
        a = agg["Firma A s.r.o."]; self.assertEqual((a["n"], a["bez_sumy"]), (3, 2)); self.assertAlmostEqual(a["suma"], 1000.5)
        self.assertEqual((agg["Firma B s.r.o."]["n"], agg["Firma B s.r.o."]["bez_sumy"], agg["Firma B s.r.o."]["suma"]), (1, 1, 0.0)); self.assertNotIn("Firma C", agg)


if __name__ == "__main__":
    unittest.main()
