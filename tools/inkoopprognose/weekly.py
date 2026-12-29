"""Wekelijkse 13-weken inkoop- en cashflowprognose: stappen voor de maandagrun.

Gebruik (zie workflows/inkoopprognose_weekly.md voor de volledige SOP):
  python tools/inkoopprognose/weekly.py plan [--date JJJJ-MM-DD]   maandag bepalen, SQL voor Q1-Q3 schrijven
  python tools/inkoopprognose/weekly.py prep-stock                SKU-batches voor Monta-voorraad maken
  python tools/inkoopprognose/weekly.py ingest-stock              voorraadbatches samenvoegen + controleren
  python tools/inkoopprognose/weekly.py prep-monta                lijsten voor aanmeldingen/productdata + laatste inbound-id
  python tools/inkoopprognose/weekly.py ingest-monta              aanmeldingen, productdata en ontvangsten verwerken in de state
  python tools/inkoopprognose/weekly.py build [--recalc]          Excel, snapshot en samenvatting maken
"""
import argparse
import datetime
import glob
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model  # noqa: E402

ROOT, DATA, TMP = model.ROOT, model.DATA, model.TMP
D, TD, key = model.D, model.TD, model.key
RAW = TMP / 'raw'
CATS_SQL = "('Barbecues','Accessoires','Houtskool & brandstof','Food','Buitenkeuken & tafels')"
TABLE = 'bbqxc.MARGE_all_orders_by_item_per_date'


def jdump(p, obj, compact=True):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(json.dumps(obj, ensure_ascii=False, separators=(',', ':')) if compact else json.dumps(obj, ensure_ascii=False, indent=1))


def load_plan():
    p = TMP / 'plan.json'
    if not p.exists():
        sys.exit('Geen plan: draai eerst `weekly.py plan`.')
    pl = json.loads(p.read_text())
    pl['M'] = D.fromisoformat(pl['monday'])
    return pl


def batches(items, n, prefix):
    for f in glob.glob(str(TMP / f'{prefix}_in_*.json')) + glob.glob(str(TMP / f'{prefix}_out_*.json')):
        Path(f).unlink()
    out = []
    for i in range(0, len(items), n):
        f = TMP / f'{prefix}_in_{i // n:02d}.json'
        jdump(f, items[i:i + n])
        out.append(f)
    return out


# --------------------------------------------------------------------------------------
def cmd_plan(a):
    d = D.fromisoformat(a.date) if a.date else datetime.date.today()
    M = model.wk_of(d)
    cfg = json.loads((DATA / 'config.json').read_text())
    NW = cfg['horizon_weeks']
    q1s = M - TD(days=364)
    lys = M - TD(days=364 + 7)
    lye = lys + TD(days=7 * (NW + 5))
    q3s = M - TD(days=7 * 60)
    plan = dict(monday=M.isoformat(), week=model.wlabel(M), q1_start=q1s.isoformat(), q2_start=lys.isoformat(), q2_end=lye.isoformat(),
                q3_start=q3s.isoformat(), end=M.isoformat())
    sql = {
        'q1': (f"SELECT sku, any(pn_) AS pn, any(br_) AS br, any(cat_) AS cat, any(cat2_) AS cat2, round(sum(r_), 2) AS rev, sum(qq) AS q, "
               f"round(sum(c_), 2) AS cogs, round(sum(cp_) / nullIf(sum(qp_), 0), 2) AS uc, groupArray((pi, qq)) AS pq FROM ("
               f"SELECT sku, any(product_name) AS pn_, any(item_brand) AS br_, any(item_category) AS cat_, any(item_category2) AS cat2_, "
               f"intDiv(dateDiff('day', toDate('{q1s}'), datum), 28) AS pi, sum(quantity) AS qq, sum(omzet_excl_btw) AS r_, "
               f"sum(cost_of_goods_sold) AS c_, sumIf(cost_of_goods_sold, cost_of_goods_sold > 0) AS cp_, sumIf(quantity, cost_of_goods_sold > 0) AS qp_ "
               f"FROM {TABLE} WHERE datum >= toDate('{q1s}') AND datum < toDate('{M}') AND item_category IN {CATS_SQL} "
               f"GROUP BY sku, pi) GROUP BY sku ORDER BY rev DESC"),
        'q2': (f"SELECT sku, groupArray((wi, qq)) AS wq FROM (SELECT sku, intDiv(dateDiff('day', toDate('{lys}'), datum), 7) AS wi, "
               f"sum(quantity) AS qq FROM {TABLE} WHERE datum >= toDate('{lys}') AND datum < toDate('{lye}') AND item_category IN {CATS_SQL} "
               f"GROUP BY sku, wi) GROUP BY sku"),
        'q3': (f"SELECT item_category AS cat, toString(datum) AS dag, round(sum(omzet_excl_btw), 2) AS omzet, "
               f"round(sum(cost_of_goods_sold), 2) AS kostprijs, sum(quantity) AS stuks FROM {TABLE} "
               f"WHERE datum >= toDate('{q3s}') AND datum < toDate('{M}') GROUP BY cat, dag ORDER BY dag, cat"),
    }
    TMP.mkdir(parents=True, exist_ok=True)
    RAW.mkdir(parents=True, exist_ok=True)
    jdump(TMP / 'plan.json', plan, compact=False)
    for k, v in sql.items():
        (TMP / f'{k}.sql').write_text(v)
    print(f"Run {plan['week']} (maandag {M:%d-%m-%Y}). Draai deze 3 queries met mcp__BreinXC__bedrijfsdata (maxRows 50000) en sla de JSON-rijen op als "
          f"{RAW}/q1.json, q2.json, q3.json:\n")
    for k, v in sql.items():
        print(f'--- {k} ---\n{v}\n')


def check_rows(name, req):
    p = RAW / f'{name}.json'
    if not p.exists():
        sys.exit(f'{p} ontbreekt.')
    rows = json.loads(p.read_text())
    if isinstance(rows, dict) and 'rows' in rows:
        rows = rows['rows']
        jdump(p, rows)
    if not isinstance(rows, list) or not rows or not all(k in rows[0] for k in req):
        sys.exit(f'{p} heeft niet de verwachte vorm (lijst met velden {req}).')
    return rows


def cmd_prep_stock(a):
    pl = load_plan()
    q1 = check_rows('q1', ['sku', 'pn', 'rev', 'q', 'pq'])
    q2 = check_rows('q2', ['sku', 'wq'])
    q3 = check_rows('q3', ['cat', 'dag', 'omzet', 'kostprijs'])
    last = max(r['dag'] for r in q3)
    if last < (pl['M'] - TD(days=1)).isoformat():
        print(f'LET OP: Q3 loopt maar t/m {last}; zondag {(pl["M"] - TD(days=1)).isoformat()} ontbreekt (data mogelijk nog niet geladen).')
    good = [r for r in q1 if r.get('sku') and not any(x in (r.get('pn') or '').lower() for x in ('giftcard', 'cadeaukaart', 'cadeaubon'))]
    tot = sum(max(r['rev'] or 0, 0) for r in good) or 1
    cum = 0
    codes = []
    for r in sorted(good, key=lambda r: -(r['rev'] or 0)):
        cum += max(r['rev'] or 0, 0)
        if cum / tot <= 0.95:
            codes.append(r['sku'])
    pre = json.loads((DATA / 'static' / 'preorders.json').read_text())
    seen = set(codes)
    for o in pre:
        if o['sku'] not in seen:
            codes.append(o['sku'])
            seen.add(o['sku'])
    fs = batches(codes, 100, 'stock')
    print(f'Q1 {len(q1)} SKU\'s, Q2 {len(q2)}, Q3 {len(q3)} rijen. Voorraad ophalen voor {len(codes)} codes in {len(fs)} batches: '
          f'{TMP}/stock_in_00.json … stock_in_{len(fs) - 1:02d}.json')


def cmd_ingest_stock(a):
    merged, missing = {}, []
    ins = sorted(glob.glob(str(TMP / 'stock_in_*.json')))
    for f in ins:
        codes = json.loads(Path(f).read_text())
        of = Path(f.replace('stock_in_', 'stock_out_'))
        out = json.loads(of.read_text()) if of.exists() else {}
        for c in codes:
            if c in out:
                merged[c] = out[c]
            else:
                missing.append(c)
    jdump(TMP / 'stock.json', merged)
    found = sum(1 for v in merged.values() if v and v[0])
    print(f'Voorraad: {len(merged)} codes verwerkt, {found} gevonden in Monta, {len(missing)} ontbreken in de output.')
    if missing:
        print('Ontbrekend (eerste 20):', missing[:20])
        if len(missing) > 0.05 * max(len(merged), 1):
            sys.exit('Meer dan 5% ontbreekt: haal die batches opnieuw op voordat je verdergaat.')


def cmd_prep_monta(a):
    pl = load_plan()
    M = pl['M']
    stock = json.loads((TMP / 'stock.json').read_text())
    cache = json.loads((DATA / 'state' / 'inbound_lines.json').read_text()) if (DATA / 'state' / 'inbound_lines.json').exists() else {}
    ck = {key(k): (k, v) for k, v in cache.items()}
    moq = {key(k) for k in json.loads((DATA / 'static' / 'moq.json').read_text())}
    cfg = json.loads((DATA / 'config.json').read_text())
    nobuy = set(cfg['nobuy_suppliers']) | set(cfg['preorder_suppliers']) | set(cfg['nonpo_suppliers']) | {None, ''}
    refresh, prodl = [], []
    seen = set()
    for code, st in stock.items():
        if not (st and st[0]):
            continue
        ms, inbF, sup = st[1], st[3] or 0, st[4]
        k = key(ms)
        if k in seen:
            continue
        seen.add(k)
        if inbF > 0:
            c = ck.get(k, (None, None))[1]
            stale = c is None or c.get('lines') is None or c.get('inbF') != inbF or any(
                (q or 0) - (qr or 0) > 0 and M - TD(days=14) <= D.fromisoformat(d) < M for d, q, qr, ap in c.get('lines') or [])
            if stale:
                refresh.append(ms)
        if k not in moq and sup not in nobuy:
            prodl.append(ms)
    fi = batches(refresh, 60, 'inb')
    fp = batches(prodl, 80, 'prod')
    hist = json.loads((DATA / 'state' / 'inbounds_history.json').read_text())
    jdump(TMP / 'prep_monta.json', dict(refresh=refresh, prod=prodl, last_id=hist['last_id']))
    print(f'Aanmeldingen opnieuw ophalen voor {len(refresh)} SKU\'s ({len(fi)} batches inb_in_XX.json); '
          f'productdata voor {len(prodl)} nieuwe SKU\'s ({len(fp)} batches prod_in_XX.json).')
    print(f"Ontvangsten: monta_inbounds vanaf sinceid {hist['last_id']} → {TMP}/inbounds_new.json")


def cmd_ingest_monta(a):
    pl = load_plan()
    M = pl['M']
    stock = json.loads((TMP / 'stock.json').read_text())
    inbF = {key(st[1]): (st[3] or 0) for st in stock.values() if st and st[0]}
    cp = DATA / 'state' / 'inbound_lines.json'
    cache = json.loads(cp.read_text()) if cp.exists() else {}
    n_upd, miss = 0, []
    for f in sorted(glob.glob(str(TMP / 'inb_in_*.json'))):
        codes = json.loads(Path(f).read_text())
        of = Path(f.replace('inb_in_', 'inb_out_'))
        out = json.loads(of.read_text()) if of.exists() else {}
        for c in codes:
            if c in out and out[c] is not None:
                cache[c] = dict(inbF=inbF.get(key(c)), fetched=datetime.date.today().isoformat(), lines=out[c])
                n_upd += 1
            else:
                miss.append(c)
    for k, v in cache.items():           # geen aanmelding meer in Monta → regels leeg
        if inbF.get(key(k), None) == 0 and v.get('inbF'):
            v.update(inbF=0, lines=[], fetched=datetime.date.today().isoformat())
    jdump(cp, cache)
    mp = DATA / 'static' / 'moq.json'
    moq = json.loads(mp.read_text())
    n_p = 0
    for f in sorted(glob.glob(str(TMP / 'prod_out_*.json'))):
        for k, v in json.loads(Path(f).read_text()).items():
            if v:
                moq[k] = v
                n_p += 1
    jdump(mp, moq)
    hp = DATA / 'state' / 'inbounds_history.json'
    hist = json.loads(hp.read_text())
    newf = TMP / 'inbounds_new.json'
    n_new = 0
    if newf.exists():
        ids = {r[0] for r in hist['rows']}
        for r in json.loads(newf.read_text()):
            if r[0] not in ids:
                hist['rows'].append(r)
                ids.add(r[0])
                n_new += 1
        hist['rows'].sort(key=lambda r: r[0])
        hist['last_id'] = max(ids) if ids else hist['last_id']
        jdump(hp, hist)
    else:
        print('LET OP: geen inbounds_new.json gevonden; ontvangsthistorie niet bijgewerkt.')
    print(f'Aanmeldingen bijgewerkt voor {n_upd} SKU\'s ({len(miss)} niet opgehaald, oude regels blijven staan); '
          f'productdata {n_p} SKU\'s; {n_new} nieuwe ontvangstregels (last_id {hist["last_id"]}).')
    if miss:
        print('Niet opgehaald (eerste 20):', miss[:20])


def cmd_build(a):
    pl = load_plan()
    out, snap, md, totals = model.build(pl['M'])
    if a.recalc:
        rc = Path('/mnt/skills/public/xlsx/scripts/recalc.py')
        if rc.exists():
            r = subprocess.run([sys.executable, str(rc), str(out), '120'], capture_output=True, text=True)
            print(r.stdout.strip()[-400:])
        else:
            print('recalc.py niet gevonden: formules worden berekend bij openen in Excel.')
    print(f'Excel: {out}')
    print(f"Snapshot: {DATA / 'state' / 'snapshots' / (snap['run'] + '.json')}")
    print(md)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest='cmd', required=True)
    p = sp.add_parser('plan')
    p.add_argument('--date')
    sp.add_parser('prep-stock')
    sp.add_parser('ingest-stock')
    sp.add_parser('prep-monta')
    sp.add_parser('ingest-monta')
    p = sp.add_parser('build')
    p.add_argument('--recalc', action='store_true')
    a = ap.parse_args()
    {'plan': cmd_plan, 'prep-stock': cmd_prep_stock, 'ingest-stock': cmd_ingest_stock, 'prep-monta': cmd_prep_monta,
     'ingest-monta': cmd_ingest_monta, 'build': cmd_build}[a.cmd](a)


if __name__ == '__main__':
    main()
