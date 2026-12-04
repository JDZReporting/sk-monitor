// SKMON-PUBLIC — offline test filtračnej logiky docs/crz_filter.js (node, bez knižníc). Spustenie: node tools/test_crz_filter.js
const assert = require('assert'), path = require('path'); const F = require(path.join(__dirname, '..', 'docs', 'crz_filter.js'));
const R = (i, d, t, p, o, pi, oi, s, k, c = '', e = d) => ({ i, d, t, p, o, pi, oi, s, k, c, e });
const rows = F.prepare([
  R(1, '2026-12-01', 'Dodávka papiera', 'Papier s.r.o.', 'Mesto Žilina', '11111111', '22222222', '99.99', 'z'),
  R(2, '2026-12-01', 'Rekonštrukcia cesty', 'Stavby a.s.', 'Slovenská správa ciest', '33333333', '00003328', '1000000.00', 'z'),
  R(3, '2026-12-02', 'Poistenie', 'Poisťovňa', 'Ministerstvo financií', '44444444', '55555555', '10000.00', 'z'),
  R(4, '2026-12-02', 'Zmluva bez ceny', 'Firma', 'Obec Test', '', '', null, '0'),
  R(5, '2026-12-03', 'Nejednoznačná suma', 'Firma 2', 'Obec Test', '', '', '500.00', 'n'),
  R(6, '2026-12-03', 'Služby', 'Papier s.r.o.', 'Ministerstvo financií', '11111111', '55555555', '9999.99', 'z'),
  R(7, '2026-12-03', 'Veľká zmluva', 'Banka', 'Štát', '66666666', '77777777', '123456789012.34', 'z'),
]);
const ids = (o) => { const r = F.filter(rows, o); assert(!r.error, JSON.stringify(r)); return r.rows.map(x => x.i); };
// hranice OD–DO, obe nepovinné, hranica je vrátane
assert.deepStrictEqual(ids({}), [7, 2, 3, 6, 1]);                                    // bez hraníc: všetky zadané hodnoty; nula a nejednoznačné samostatne
assert.deepStrictEqual(ids({ min: '10 000' }), [7, 2, 3]);                           // predvolené zobrazenie: 9 999,99 ešte nie, 10 000,00 áno
assert.deepStrictEqual(ids({ max: '9999,99' }), [6, 1]);                             // len horná hranica, vrátane
assert.deepStrictEqual(ids({ min: '100', max: '10000' }), [3, 6]);                   // 99,99 pod, 10 000 vrátane
assert.deepStrictEqual(ids({ min: '0,01' }), [7, 2, 3, 6, 1]);
// samostatné voľby pre nejednoznačné a neuvedené (hranice sa na ne neuplatňujú)
assert.deepStrictEqual(ids({ min: '1000000', nejednoznacne: true }), [7, 2, 5]);
assert.deepStrictEqual(ids({ neuvedene: true }), [7, 2, 3, 6, 1, 4]);                // neuvedené na konci pri zostupnom zoradení
assert.deepStrictEqual(ids({ neuvedene: true, nejednoznacne: true, sort: 'suma_asc' }), [1, 5, 6, 3, 2, 7, 4]);               // neuvedené vždy na konci
const h = F.filter(rows, { min: '10000' }).hidden; assert.deepStrictEqual(h, { nejednoznacne: 1, neuvedene: 1, mimo_rozpatia: 2 });
// číselné zoradenie (nie textové): 9 999,99 < 10 000,00 < 1 000 000,00 < 123 456 789 012,34
assert.deepStrictEqual(ids({ sort: 'suma_asc' }), [1, 6, 3, 2, 7]); assert.deepStrictEqual(ids({ sort: 'suma_desc' }), [7, 2, 3, 6, 1]);
// dátumové zoradenie, deterministický tie-break podľa ID
assert.deepStrictEqual(ids({ sort: 'datum_desc', neuvedene: true, nejednoznacne: true }), [5, 6, 7, 3, 4, 1, 2]);
const dd = ids({ sort: 'datum_asc', neuvedene: true, nejednoznacne: true }); assert.deepStrictEqual(dd, [1, 2, 3, 4, 5, 6, 7]);
assert.deepStrictEqual(ids({ sort: 'datum_desc', neuvedene: true, nejednoznacne: true }), [5, 6, 7, 3, 4, 1, 2]);
// dátumové rozpätie
assert.deepStrictEqual(ids({ from: '2026-12-02', to: '2026-12-02', neuvedene: true }).sort(), [3, 4]); assert.deepStrictEqual(ids({ from: '2026-12-03' }).sort(), [6, 7]);
// vyhľadávanie: názov / dodávateľ / objednávateľ bez diakritiky a veľkosti písmen; viac slov = AND; IČO presne (8 číslic) u ktorejkoľvek strany
assert.deepStrictEqual(ids({ q: 'zilina' }), [1]); assert.deepStrictEqual(ids({ q: 'ministerstvo FINANCII' }), [3, 6]); assert.deepStrictEqual(ids({ q: 'papier mesto' }), [1]);
assert.deepStrictEqual(ids({ q: '11111111' }), [6, 1]); assert.deepStrictEqual(ids({ q: '55555555' }), [3, 6]); assert.deepStrictEqual(ids({ q: '1111111' }), []);   // 7 číslic = text, nie IČO
// validácia vstupov
for (const bad of [{ min: 'abc' }, { max: '1e5' }, { min: '-5' }, { min: '1,234' }, { min: '100', max: '10' }, { sort: 'nieco' }]) assert(F.filter(rows, bad).error, JSON.stringify(bad));
assert.strictEqual(F.parseEur('1 234 567,5'), 123456750); assert.strictEqual(F.parseEur('0,1'), 10); assert.strictEqual(F.parseEur(''), null); assert.strictEqual(F.parseEur('€ 10 000'), 1000000);
assert.strictEqual(F.parseEur('123456789012,34'), 12345678901234);                                                    // presné (centy < 2^53)
// stránkovanie
const all = F.filter(rows, { neuvedene: true, nejednoznacne: true }); assert.strictEqual(all.total, 7);
let p = F.page(all, 1, 3); assert.deepStrictEqual([p.page, p.pages, p.rows.length], [1, 3, 3]); p = F.page(all, 99, 3); assert.deepStrictEqual([p.page, p.rows.length], [3, 1]); p = F.page(all, -5, 3); assert.strictEqual(p.page, 1);
assert.strictEqual(F.page({ rows: [], total: 0 }, 1, 50).pages, 1);
// zlúčenie dní: žiadne duplicity, novší export vyhrá
const m = F.mergeDays([[R(1, '2026-12-01', 'a', '', '', '', '', '1.00', 'z', '', '2026-12-01')], [R(1, '2026-12-01', 'a', '', '', '', '', '2.00', 'z', '', '2026-12-02'), R(2, '2026-12-02', 'b', '', '', '', '', '3.00', 'z')]]);
assert.strictEqual(m.length, 2); assert.strictEqual(m.find(x => x.i === 1).s, '2.00');
// pokrytie: úprimné správy o medzerách
const c = F.coverage({ okno_dni: 30, do: '2026-12-03', dni: [{ d: '2026-11-30', stav: 'chyba', n: 0, chyba: 'http_403' }, { d: '2026-12-01', stav: 'ok', n: 5 }, { d: '2026-11-29', stav: 'len_store', n: 1 }, { d: '2026-11-01', stav: 'nespracovany', n: 0 }] });
assert(c.includes('http_403') && c.includes('nie je dôkazom') && c.includes('čiastočne') && c.includes('<b>1</b> dní úplne'));
console.log('test_crz_filter.js OK');
