// SK monitor — záložka „Zmluvy CRZ – všetky“ (SKM-P2-07B). Čistý JS bez knižníc; dáta: docs/crz/index.json + docs/crz/YYYY-MM-DD.json (verejný whitelist polí).
// Filtre bežia v prehliadači. Predvolených 10 000 € je len nastavenie ZOBRAZENIA, nie prah zberu: dátový základ obsahuje všetky oprávnené zmluvy.
// Zmluvná hodnota nie je platba. Nula v exporte nemusí znamenať nulovú hodnotu (nikdy sa nezobrazuje ako 0 €).
(function(g){
'use strict';
const DEFAULT_MIN='10 000';
const fold=s=>(s||'').normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase();
function parseEur(v){                                    // "10 000", "10000,5", "1 234 567.89" -> centy (celé číslo) | null (prázdne) | NaN (neplatné)
  const t=(v==null?'':String(v)).replace(/[\s €]/g,'').replace(',','.'); if(t==='')return null;
  if(!/^\d{1,13}(\.\d{1,2})?$/.test(t))return NaN; const p=t.split('.'); return Number(p[0])*100+Number(((p[1]||'')+'00').slice(0,2));
}
function prepare(rows){ for(const r of rows){ r._c=(r.s==null)?null:parseEur(r.s); r._q=fold(r.t+' '+r.p+' '+r.o+' '+(r.c||'')); } return rows; }
function filter(rows,o){
  const lo=parseEur(o.min), hi=parseEur(o.max); if(Number.isNaN(lo)||Number.isNaN(hi))return {error:'Neplatná suma (povolené: číslo, najviac 2 desatinné miesta).'};
  if(lo!=null&&hi!=null&&lo>hi)return {error:'Dolná hranica je vyššia ako horná.'};
  const q=fold((o.q||'').trim()), ico=/^\d{8}$/.test(q), words=ico?[]:q.split(/\s+/).filter(Boolean);
  const dfrom=o.from||'', dto=o.to||'', hidden={nejednoznacne:0,neuvedene:0,mimo_rozpatia:0};
  const out=rows.filter(r=>{
    if(dfrom&&r.d<dfrom)return false; if(dto&&r.d>dto)return false;
    if(ico){ if(r.pi!==q&&r.oi!==q)return false; } else if(words.length&&!words.every(w=>r._q.includes(w)))return false;
    if(r.k==='n'){ if(!o.nejednoznacne){hidden.nejednoznacne++;return false;} return true; }               // samostatná voľba; hranice sa na ne neuplatňujú
    if(r.k==='z'){ if((lo!=null&&r._c<lo)||(hi!=null&&r._c>hi)){hidden.mimo_rozpatia++;return false;} return true; }
    if(!o.neuvedene){hidden.neuvedene++;return false;} return true;                                        // nula v exporte / neuvedená / neplatná
  });
  const id=(a,b)=>a.i-b.i;
  const key={suma_desc:(a,b)=>((b._c==null?-1:b._c)-(a._c==null?-1:a._c))||id(a,b), suma_asc:(a,b)=>((a._c==null?Infinity:a._c)-(b._c==null?Infinity:b._c))||id(a,b),
             datum_desc:(a,b)=>(a.d<b.d?1:a.d>b.d?-1:0)||id(a,b), datum_asc:(a,b)=>(a.d<b.d?-1:a.d>b.d?1:0)||id(a,b)}[o.sort||'suma_desc'];
  if(!key)return {error:'Neznáme zoradenie.'}; out.sort(key);
  return {rows:out,total:out.length,hidden:hidden};
}
function page(res,n,size){ const pages=Math.max(1,Math.ceil(res.total/size)); const p=Math.min(Math.max(1,n),pages); return {page:p,pages:pages,rows:res.rows.slice((p-1)*size,p*size)}; }
// zlúčenie dní: ID je kľúč; pri duplicite (záznam presunutý medzi súbormi počas behu) vyhrá novší export `e`
function mergeDays(parts){ const m=new Map(); for(const p of parts)for(const r of p){const c=m.get(r.i); if(!c||r.e>=c.e)m.set(r.i,r);} return [...m.values()]; }
function coverage(idx){
  const d=idx.dni, c=s=>d.filter(x=>x.stav===s), full=c('ok').length+c('prazdny').length, part=c('neuplny').length+c('len_store').length, bad=c('chyba'), skip=c('preskoceny'), none=c('nespracovany').length;
  let t=`Pokrytie okna ${idx.okno_dni} dní (do ${idx.do}): <b>${full}</b> dní úplne spracovaných`+(part?`, <b>${part}</b> čiastočne`:'')+`, <b>${none}</b> bez spracovania.`;
  if(c('len_store').length)t+=' „Čiastočne“ = export spracovaný pred zavedením denných súborov (sú len zmluvy, ktoré videl verejný prehľad, t. j. významné) alebo neskoro doručený export.';
  if(bad.length)t+=' Chýba export: '+bad.map(x=>x.d+(x.chyba?' ('+x.chyba+')':'')).join(', ')+' — chýbajúci export nie je dôkazom, že register v ten deň nič nezverejnil.';
  if(skip.length)t+=' Vedome uzavreté medzery: '+skip.map(x=>x.d).join(', ')+'.';
  return t;
}
const api={fold:fold,parseEur:parseEur,prepare:prepare,filter:filter,page:page,mergeDays:mergeDays,coverage:coverage,DEFAULT_MIN:DEFAULT_MIN};
if(typeof module!=='undefined'&&module.exports){module.exports=api;return;}
g.CRZF=api;

// ---------------------------------------------------------------------------------------- UI (len v prehliadači)
const $=id=>document.getElementById(id); const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const KL={z:'',n:'nejednoznačná hodnota','0':'nula alebo neuvedená v exporte',x:'neplatná alebo chýbajúca hodnota'};
const eur=s=>s==null?'neuvedená':Number(s).toLocaleString('sk-SK',{minimumFractionDigits:2,maximumFractionDigits:2})+' €';
let ROWS=null, IDX=null, PAGE=1, LOADP=null, ERR='';
function load(){                                           // jednorazové načítanie index.json + denných súborov; vracia Promise (pre testy: CRZUI.ready())
  if(LOADP)return LOADP;
  LOADP=(async()=>{
    try{
      IDX=await (await fetch('crz/index.json',{cache:'no-cache'})).json();
      const days=IDX.dni.filter(d=>d.n>0), bad=[];
      const parts=await Promise.all(days.map(d=>fetch('crz/'+d.d+'.json').then(r=>{if(!r.ok)throw 0;return r.json();}).then(o=>o.r).catch(()=>{bad.push(d.d);return [];})));
      ROWS=prepare(mergeDays(parts)); ERR=bad.length?'Nepodarilo sa načítať dni: '+bad.join(', ')+' (zobrazené údaje sú neúplné).':'';
    }catch(e){ ROWS=[]; ERR='Denné CRZ súbory sa nepodarilo načítať.'; }
    if(typeof TAB!=='undefined'&&TAB==='crz'&&typeof render==='function')render();      // TAB je `let` v hlavnom skripte (nie vlastnosť window)
  })();
  return LOADP;
}
function opts(){return {q:$('crzq').value,min:$('crzmin').value,max:$('crzmax').value,from:$('crzfrom').value,to:$('crzto').value,sort:$('crzsort').value,nejednoznacne:$('crznej').checked,neuvedene:$('crzneu').checked};}
function results(){
  if(!ROWS){ $('stat').textContent='Načítavam…'; $('crzres').innerHTML=''; return; }
  const res=filter(ROWS,opts());
  if(res.error){ $('stat').innerHTML='⚠️ '+esc(res.error); $('crzres').innerHTML=''; $('crzpager').style.display='none'; return; }
  const size=+$('crzsize').value, p=page(res,PAGE,size), h=res.hidden; PAGE=p.page;
  $('stat').innerHTML=`Výsledkov: <b>${res.total}</b> z ${ROWS.length} oprávnených zmlúv · skryté: mimo rozpätia ${h.mimo_rozpatia}, neuvedené/nula ${h.neuvedene}, nejednoznačné ${h.nejednoznacne}`;
  $('crzres').innerHTML=p.rows.map(r=>`<div class="card"><div class="h"><a href="https://www.crz.gov.sk/zmluva/${r.i}/" target="_blank" rel="noopener">${esc(r.t)}</a></div><div class="small">${esc(r.d)} · Dodávateľ: ${esc(r.p)}${r.pi?' ('+r.pi+')':''} → Objednávateľ: ${esc(r.o)}${r.oi?' ('+r.oi+')':''}${r.c?' · č. '+esc(r.c):''}</div><span class="badge b-suma">💶 ${eur(r.s)}</span> <span class="small">${KL[r.k]} · zmluvná hodnota, nie platba</span></div>`).join('')||'<p class="small">Nič nezodpovedá filtru.</p>';
  $('crzpager').style.display=res.total?'flex':'none'; $('crzpg').textContent=`${p.page} / ${p.pages}`; $('crzprev').disabled=p.page<=1; $('crznext').disabled=p.page>=p.pages;
}
function reset(){ for(const i of ['crzq','crzmax','crzfrom','crzto'])$(i).value=''; $('crzmin').value=DEFAULT_MIN; $('crzsort').value='suma_desc'; $('crznej').checked=$('crzneu').checked=false; PAGE=1; results(); }
function allEligible(){ $('crzmin').value=''; $('crzmax').value=''; PAGE=1; results(); }
function show(){
  const L=$('list'); if(!$('crzres')){
    L.innerHTML=`<div class="controls" style="position:static"><input type="text" id="crzq" placeholder="🔎 názov, dodávateľ, objednávateľ alebo IČO (8 číslic)…">
 <div class="crz-grid"><div><label>Suma od (€)</label><input id="crzmin" inputmode="decimal" value="${DEFAULT_MIN}"></div><div><label>Suma do (€)</label><input id="crzmax" inputmode="decimal" placeholder="bez hornej hranice"></div>
  <div><label>Zverejnené od</label><input id="crzfrom" type="date"></div><div><label>Zverejnené do</label><input id="crzto" type="date"></div>
  <div><label>Zoradiť</label><select id="crzsort"><option value="suma_desc">Hodnota ↓</option><option value="suma_asc">Hodnota ↑</option><option value="datum_desc">Dátum ↓</option><option value="datum_asc">Dátum ↑</option></select></div>
  <div><label>Na stranu</label><select id="crzsize"><option>25</option><option selected>50</option><option>100</option></select></div></div>
 <div class="row"><label class="chip"><input type="checkbox" id="crznej"> nejednoznačné hodnoty</label><label class="chip"><input type="checkbox" id="crzneu"> neuvedené / nula v exporte</label>
  <button class="mini" id="crzall">Všetky oprávnené zmluvy</button><button class="mini" id="crzreset">↺ Zrušiť filtre</button></div>
 <div class="small">Predvolené „od 10 000 €“ je len nastavenie zobrazenia, nie prah zberu: dátový základ obsahuje všetky oprávnené zmluvy (stav „zverejnená“; bez dodatkov a „informácií o zmluve“). Zmluvná hodnota nie je platba; nula v exporte nemusí znamenať nulovú hodnotu.</div>
 <div class="small" id="crzcov"></div><div class="small" id="crzerr" style="color:#C0392B"></div></div><div id="crzres"></div>
 <div class="pager" id="crzpager"><button class="mini" id="crzprev">‹</button><span id="crzpg"></span><button class="mini" id="crznext">›</button></div>`;
    for(const id of ['crzq','crzmin','crzmax','crzfrom','crzto','crzsort','crzsize','crznej','crzneu'])$(id).addEventListener('input',()=>{PAGE=1;results();});
    $('crzprev').onclick=()=>{PAGE--;results();}; $('crznext').onclick=()=>{PAGE++;results();}; $('crzall').onclick=allEligible; $('crzreset').onclick=reset;
  }
  if(IDX)$('crzcov').innerHTML=coverage(IDX); $('crzerr').textContent=ERR; results(); load();
}
g.CRZUI={show:show,ready:load};
})(typeof window!=='undefined'?window:this);
