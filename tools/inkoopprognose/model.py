"""Rekenmodel voor de wekelijkse 13-weken inkoop- en cashflowprognose.

Wordt aangeroepen via `python tools/inkoopprognose/weekly.py build`. Leest:
  .tmp/inkoopprognose/plan.json            run-maandag en vensters
  .tmp/inkoopprognose/raw/q1.json          verkoop per SKU, 52 weken (13 perioden van 4 weken)
  .tmp/inkoopprognose/raw/q2.json          verkoop per SKU per week, zelfde weken vorig jaar
  .tmp/inkoopprognose/raw/q3.json          verkoop per categorie per week, laatste 60 weken
  .tmp/inkoopprognose/stock.json           Monta-voorraad per verkoop-SKU
  data/inkoopprognose/...                  config, pre-orders, MOQ, inbound-cache, ontvangsthistorie
Schrijft de Excel, een snapshot (voor de vergelijking volgende week) en een samenvatting.
"""
import collections
import datetime
import json
import math
from pathlib import Path

import openpyxl
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'data' / 'inkoopprognose'
TMP = ROOT / '.tmp' / 'inkoopprognose'
OUTD = ROOT / 'output' / 'inkoopprognose'
D = datetime.date
TD = datetime.timedelta


def key(s):
    return str(s).replace('\u200b', '').strip().lstrip('0')


def wk_of(d):
    return d - TD(days=d.weekday())


def wlabel(d):
    y, w, _ = d.isocalendar()
    return f'{y}-W{w:02d}'


def jload(p, default=None):
    p = Path(p)
    if not p.exists():
        if default is not None:
            return default
        raise FileNotFoundError(p)
    return json.loads(p.read_text())


def nl(v):
    return f'{v:,.0f}'.replace(',', '.')


# ======================================================================================
def compute(M):
    cfg = jload(DATA / 'config.json')
    NW = cfg['horizon_weeks']
    WEEKS = [M + TD(weeks=i) for i in range(NW)]
    END = WEEKS[-1] + TD(days=6)
    PRE_SUP = set(cfg['preorder_suppliers'])
    NOBUY = set(cfg['nobuy_suppliers']) | {None, ''}
    POLICY = {k: tuple(v) for k, v in cfg['policy'].items()}
    CATS = cfg['categories']
    STALE_BEFORE = M - TD(days=cfg['stale_days'])
    DEF_LEAD = cfg['default_lead_days']

    Q1 = jload(TMP / 'raw' / 'q1.json')
    Q2 = jload(TMP / 'raw' / 'q2.json')
    Q3 = jload(TMP / 'raw' / 'q3.json')
    STOCK = jload(TMP / 'stock.json')
    PRE = jload(DATA / 'static' / 'preorders.json')
    MOQ_M = {key(k): v for k, v in jload(DATA / 'static' / 'moq.json', {}).items()}
    FORMS = jload(DATA / 'static' / 'moq_forms.json', {'kj': {}, 'nap': {}})
    FORMS = {src: {key(k): v for k, v in d.items()} for src, d in FORMS.items()}
    INBC = jload(DATA / 'state' / 'inbound_lines.json', {})
    INBC = {key(k): v for k, v in INBC.items()}
    HISTF = jload(DATA / 'state' / 'inbounds_history.json', {'last_id': 0, 'rows': []})

    junk = lambda r: (not r.get('sku')) or any(x in (r.get('pn') or '').lower() for x in ('giftcard', 'cadeaukaart', 'cadeaubon'))

    # ---------------- producten (verkoop-SKU's samengevoegd per Monta-SKU) ----------------
    WLY = {r['sku']: dict((int(w), q) for w, q in r['wq']) for r in Q2 if r.get('sku')}
    prod = {}
    for r in Q1:
        if junk(r):
            continue
        st = STOCK.get(r['sku'])
        if st and st[0]:
            mk, sup, avail, inb, desc = st[1], st[4], st[2] or 0, st[3] or 0, (st[6] if len(st) > 6 else None)
        else:
            mk, sup, avail, inb, desc = None, None, None, None, None
        k = key(mk) if mk else ('~' + key(r['sku']))
        p = prod.setdefault(k, dict(k=k, sku=mk or r['sku'], naam=desc or r['pn'], merk=r['br'], cat=r['cat'], cat2=r['cat2'], sup=sup,
                                    avail=avail, inb=inb, looked=bool(st and st[0]), rev=0, q=0, cogs=0, pq=collections.Counter(),
                                    wly=collections.Counter(), salesskus=[], uc_src=None))
        p['rev'] += r['rev'] or 0
        p['q'] += r['q'] or 0
        p['cogs'] += r['cogs'] or 0
        p['salesskus'].append(r['sku'])
        for i, q in r['pq']:
            p['pq'][int(i)] += q
        for w, q in WLY.get(r['sku'], {}).items():
            p['wly'][w] += q
        p['uc_src'] = p['uc_src'] or r.get('uc')

    plist = sorted(prod.values(), key=lambda p: -p['rev'])
    tot = sum(max(p['rev'], 0) for p in plist) or 1
    cum = 0
    nlc = cfg['lifecycle']['recent_periods']
    for p in plist:
        cum += max(p['rev'], 0)
        p['abc'] = 'A' if cum / tot <= cfg['abc']['A'] else ('B' if cum / tot <= cfg['abc']['B'] else 'C')
        v = [max(p['pq'].get(i, 0), 0) for i in range(13)]
        mu = sum(v) / 13
        sd = (sum((x - mu) ** 2 for x in v) / 13) ** 0.5
        p['cv'] = sd / mu if mu > 0 else 9.99
        p['xyz'] = 'X' if p['cv'] <= cfg['xyz']['X'] else ('Y' if p['cv'] <= cfg['xyz']['Y'] else 'Z')
        p['cls'] = p['abc'] + p['xyz']
        m = MOQ_M.get(key(p['sku']))
        p['uc'] = p['uc_src'] or (m[3] if m and m[3] else None) or (round(p['rev'] / p['q'] * 0.55, 2) if p['q'] > 0 else 0)
        # LY-vraag: wi = t+1 is horizonweek t; 3-weeks voortschrijdend gemiddelde
        raw = [max(p['wly'].get(i, 0), 0) for i in range(NW + 5)]
        p['dem_ly'] = [(raw[t] + raw[t + 1] + raw[t + 2]) / 3 for t in range(NW + 3)]
        p['price'] = p['rev'] / p['q'] if p['q'] > 0 else p['uc']
        p['rec'] = sum(v[13 - nlc:])
        p['tot12'] = sum(v)

    # levenscyclusfactor, per categorie genormaliseerd
    lc = cfg['lifecycle']
    catv = collections.defaultdict(lambda: [0.0, 0.0])
    for p in plist:
        catv[p['cat']][0] += p['rec'] * p['price']
        catv[p['cat']][1] += p['tot12'] * p['price']
    for p in plist:
        c0, c1 = catv[p['cat']]
        cr = c0 / c1 if c1 else 0
        p['lc'] = min(max((p['rec'] / p['tot12']) / cr, lc['min']), lc['max']) if (p['tot12'] >= lc['min_units'] and cr > 0) else 1.0
    norm = collections.defaultdict(lambda: [0.0, 0.0])
    for p in plist:
        base = sum(p['dem_ly'][:NW]) * p['uc']
        norm[p['cat']][0] += base
        norm[p['cat']][1] += base * p['lc']
    for p in plist:
        n0, n1 = norm[p['cat']]
        p['lcf'] = p['lc'] * (n0 / n1 if n1 else 1)

    # ---------------- trend uit de weekverkopen (Q3) ----------------
    # Q3: wi 0..59 = 60 weken vóór M. wi 59 = vorige week. LY van horizonweek t = wi 8+t.
    q3 = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0.0]))
    q3s = M - TD(days=7 * 60)
    for r in Q3:
        wi = (D.fromisoformat(r['dag'][:10]) - q3s).days // 7
        cell = q3[r['cat'] or '(leeg)'][wi]
        cell[0] += r['omzet'] or 0
        cell[1] += r['kostprijs'] or 0
        cell[2] += r['stuks'] or 0
    tw = cfg['trend']
    n = tw['weeks']
    trend = {}
    for cat, wk in q3.items():
        act = sum(wk[i][1] for i in range(60 - n, 60))
        ly = sum(wk[i][1] for i in range(8 - n, 8))
        acto = sum(wk[i][0] for i in range(60 - n, 60))
        lyo = sum(wk[i][0] for i in range(8 - n, 8))
        if ly > 1000:
            idx = act / ly
            basis = 'kostprijs'
        elif lyo > 1000:
            idx = acto / lyo
            basis = 'omzet'
        else:
            idx, basis = 1.0, 'te weinig data'
        f = min(max(1 + tw['weight'] * (idx - 1), tw['min']), tw['max']) * cfg['base_growth']
        trend[cat] = dict(act=act, ly=ly, acto=acto, lyo=lyo, idx=idx, f=f, basis=basis,
                          last_wk=wk[59], prev_wk=wk[58], ly_last_wk=wk[7])
    tot_act = sum(t['act'] for t in trend.values())
    tot_ly = sum(t['ly'] for t in trend.values())
    tot_idx = tot_act / tot_ly if tot_ly else 1
    for p in plist:
        p['tf'] = trend.get(p['cat'], {}).get('f', cfg['base_growth'])
        p['dem'] = [x * p['lcf'] * p['tf'] for x in p['dem_ly']]

    # waarschuwing: is de laatste week volledig geladen?
    last_tot = sum(t['last_wk'][0] for t in trend.values())
    prev_tot = sum(t['prev_wk'][0] for t in trend.values())
    ly_last = sum(t['ly_last_wk'][0] for t in trend.values())
    warn = []
    if prev_tot and last_tot < 0.5 * prev_tot and (not ly_last or last_tot < 0.5 * ly_last):
        warn.append(f'Omzet vorige week (€ {nl(last_tot)}) is < 50% van de week ervoor (€ {nl(prev_tot)}): mogelijk nog niet volledig geladen.')

    # ---------------- ontvangsten: Monta-aanmeldingen + pre-orders ----------------
    pre_by = collections.defaultdict(list)
    for o in PRE:
        pre_by[key(o['sku'])].append(o)
    stock_by = {}
    for sk, st in STOCK.items():
        if st and st[0]:
            stock_by[key(st[1])] = st
    receipts = []          # dict(bron, ref, lev, k, sku, naam, datum, q, prijs, toel, pre)
    stale_rows = []
    assumed_received = []
    later = collections.Counter()
    pkeys = {p['k']: p for p in plist}
    allk = set(pre_by) | {k for k, st in stock_by.items() if (st[3] or 0) > 0}
    for k in allk:
        p = pkeys.get(k)
        st = stock_by.get(k)
        sup = (st[4] if st else None) or (pre_by[k][0]['lev'] if pre_by.get(k) else None)
        naam = (st[6] if st and len(st) > 6 else None) or (p['naam'] if p else None) or (pre_by[k][0]['naam'] if pre_by.get(k) else '')
        msku = (st[1] if st else None) or (p['sku'] if p else None) or (pre_by[k][0]['sku'] if pre_by.get(k) else k)
        uc = p['uc'] if p else ((MOQ_M.get(k) or [None] * 4)[3] or 0)
        inbF = (st[3] or 0) if st else 0
        c = INBC.get(k)
        pls = sorted(pre_by.get(k, []), key=lambda o: o['datum'])
        if c and c.get('lines') is not None and inbF > 0:
            op = [[D.fromisoformat(d), max(0, q - (qr or 0))] for d, q, qr, ap in c['lines'] if q and q - (qr or 0) > 0]
            cur = [x for x in op if x[0] >= STALE_BEFORE]
            stl = [x for x in op if x[0] < STALE_BEFORE]
            for o in pls:
                rest = o['q']
                od = D.fromisoformat(o['datum'])
                for pool, kind in ((cur, 'cur'), (stl, 'stale')):
                    for x in sorted(pool, key=lambda x: abs((x[0] - od).days)):
                        if rest <= 0:
                            break
                        if abs((x[0] - od).days) <= cfg['match_days'] and x[1] > 0:
                            t_ = min(rest, x[1])
                            x[1] -= t_
                            rest -= t_
                            if kind == 'cur':
                                receipts.append(dict(bron='Pre-order', ref=o['ref'], lev=o['lev'], k=k, sku=msku, naam=o['naam'], datum=max(x[0], M),
                                                     q=t_, prijs=o['p'] or 0, toel=o['bron'] + ' (aangemeld in Monta)', pre=True))
                            else:
                                stale_rows.append([msku, naam, o['lev'], p['cls'] if p else '', x[0], t_, o['p'] or 0, 'Pre-order ' + o['ref']])
                if rest > 0:
                    if od >= M:
                        receipts.append(dict(bron='Pre-order', ref=o['ref'], lev=o['lev'], k=k, sku=msku, naam=o['naam'], datum=od,
                                             q=rest, prijs=o['p'] or 0, toel=o['bron'] + ' (nog niet aangemeld in Monta)', pre=True))
                    else:
                        assumed_received.append([o['ref'], msku, o['naam'], o['datum'], rest])
            for d_, q_ in cur:
                if q_ > 0:
                    receipts.append(dict(bron='Openstaande inkoop (Monta)', ref='Monta inbound', lev=sup, k=k, sku=msku, naam=naam,
                                         datum=max(d_, M), q=q_, prijs=uc, toel='Openstaand, geen pre-order', pre=False))
            for d_, q_ in stl:
                if q_ > 0:
                    stale_rows.append([msku, naam, sup, p['cls'] if p else '', d_, q_, uc, 'Monta-aanmelding'])
        else:
            fut_pre = 0
            for o in pls:
                od = D.fromisoformat(o['datum'])
                if od >= M:
                    fut_pre += o['q']
                    receipts.append(dict(bron='Pre-order', ref=o['ref'], lev=o['lev'], k=k, sku=msku, naam=o['naam'], datum=od,
                                         q=o['q'], prijs=o['p'] or 0, toel=o['bron'], pre=True))
                elif inbF <= 0:
                    assumed_received.append([o['ref'], msku, o['naam'], o['datum'], o['q']])
            rest = inbF - fut_pre
            if rest > 0:
                receipts.append(dict(bron='Openstaande inkoop (Monta)', ref='Monta inbound', lev=sup, k=k, sku=msku, naam=naam,
                                     datum=M + TD(days=9), q=rest, prijs=uc, toel='Openstaand, leverdatum onbekend (geen Monta-regels)', pre=False))
    # buiten horizon
    inh = []
    for r in receipts:
        if r['datum'] > END:
            later[r['bron']] += r['q'] * r['prijs']
        else:
            inh.append(r)
    receipts = inh
    sched_by = collections.defaultdict(lambda: [0.0] * NW)
    pre_q = collections.Counter()
    open_q = collections.Counter()
    for r in receipts:
        i = (wk_of(r['datum']) - M).days // 7
        sched_by[r['k']][i] += r['q']
        (pre_q if r['pre'] else open_q)[r['k']] += r['q']
    pre_all = set(pre_by)

    # ---------------- MOQ ----------------
    HIST = collections.defaultdict(list)
    for k_, c in INBC.items():
        for d_, q_, qr_, ap_ in c.get('lines') or []:
            if q_ and q_ > 0:
                HIST[k_].append(q_)
    po = collections.defaultdict(float)
    for row in HISTF['rows']:
        if row[4] == 'Inbound' and row[2] and row[2] > 0:
            po[(key(row[1]), row[5] or row[3][:10])] += row[2]
    for (k_, ref_), q_ in po.items():
        HIST[k_].append(q_)

    def moq_info(p):
        k_ = key(p['sku'])
        m = MOQ_M.get(k_)
        if m and m[0] and m[0] > 1:
            return int(m[0]), int(m[0]), 'Monta bestelstap (PurchaseStepQty)'
        for src, nm in (('kj', 'KJ-formulier MOQ'), ('nap', 'Napoleon VE')):
            v = FORMS.get(src, {}).get(k_)
            if v and v > 1:
                return int(v), int(v), nm
        h = HIST.get(k_, [])
        if h and min(h) > 1:
            return int(min(h)), 1, f'Kleinste ordergrootte in Monta-historie ({len(h)} orders)'
        return 1, 1, 'Geen MOQ bekend'

    def lot(p, q):
        moq, step, _ = p['moqi']
        q = max(q, moq)
        return int(math.ceil(q / step) * step) if step > 1 else int(q)

    def lead_weeks(p):
        m = MOQ_M.get(key(p['sku']))
        d = m[2] if (m and m[2]) else DEF_LEAD
        return max(1, math.ceil(d / 7))

    # ---------------- simulatie A/B ----------------
    detail = []
    for r in receipts:
        p = pkeys.get(r['k'])
        detail.append([r['bron'], r['ref'], r['lev'], r['sku'], r['naam'], p['cls'] if p else 'nieuw/geen verkoop',
                       r['datum'], r['q'], r['prijs'], r['toel']])
    n_ord_raw = 0
    for p in plist:
        k = p['k']
        pol = POLICY[p['cls']]
        buyable = p['looked'] and p['sup'] not in NOBUY
        p.update(repl=[0] * NW, repl_raw=0, end=None, end_raw=None, stockout_wk=None, gap=0, note='', moqi=moq_info(p),
                 pre=pre_q.get(k, 0), open=open_q.get(k, 0), lead=lead_weeks(p))
        p['frozen'] = p['sup'] in PRE_SUP and (k in pre_all or p['cat'] == 'Barbecues')
        if p['abc'] in 'AB' and p['looked']:
            if not buyable:
                p['note'] = f"Niet ingekocht: leverancier '{p['sup']}' (bundel/uitlopend)"
                continue
            sched = sched_by.get(k, [0.0] * NW)
            ssw, R, _ = pol
            tfirst = p['lead']
            for use_moq in (False, True):
                p['repl'] = [0] * NW
                p['gap'] = 0
                p['stockout_wk'] = None
                s = p['avail']
                dem = p['dem']
                for t in range(NW):
                    ss = ssw * sum(dem[t:t + 4]) / 4
                    if t >= tfirst:
                        end = s
                        worst = 0
                        for j in range(t, min(t + R, NW + 3)):
                            end = end + (sched[j] if j < NW else 0) - dem[j]
                            worst = max(worst, ss - end)
                        q = math.ceil(worst - 1e-9) if worst > 0.5 else 0
                        if q > 0 and use_moq:
                            q = lot(p, q)
                        if q > 0 and not p['frozen']:
                            p['repl'][t] = q
                    s = s + sched[t] + p['repl'][t] - dem[t]
                    if p['frozen']:
                        p['gap'] = max(p['gap'], -s)
                    if s < -0.5 and p['stockout_wk'] is None:
                        p['stockout_wk'] = WEEKS[t]
                if not use_moq:
                    p['repl_raw'] = sum(p['repl'])
                    p['end_raw'] = s
                    n_ord_raw += sum(1 for x in p['repl'] if x)
            p['end'] = s
            for t, q in enumerate(p['repl']):
                if q:
                    detail.append(['Aanvulling (prognose)', f"PROG-{p['cls']}", p['sup'], p['sku'], p['naam'], p['cls'],
                                   WEEKS[t] + TD(days=2), q, p['uc'], f"Aanvulling {p['cls']} (levertijd {p['lead']} wk)"])

    # C-X/Y steady state
    TFD = max(1, math.ceil(DEF_LEAD / 7))
    c_week = [0.0] * NW
    cz_dem = 0.0
    for p in plist:
        if p['abc'] != 'C':
            continue
        for t in range(NW):
            v = p['dem'][t] * p['uc']
            if p['xyz'] == 'Z':
                cz_dem += v
            elif t >= TFD:
                c_week[t] += v
    for t in range(TFD, NW):
        if c_week[t] > 0:
            detail.append(['Aanvulling C (geaggregeerd)', 'PROG-C', 'Overig', '(C-X/Y artikelen)', 'C-artikelen X/Y: vervanging verkochte voorraad',
                           'CX/CY', WEEKS[t] + TD(days=2), 1, round(c_week[t], 2), 'Aanvulling C'])

    # bundels
    brand_rev = collections.defaultdict(collections.Counter)
    for p in plist:
        if p['looked'] and p['sup'] not in NOBUY:
            brand_rev[p['merk']][p['sup']] += p['rev']
    bund_frozen = 0.0
    bund = collections.defaultdict(lambda: [0.0] * NW)
    for p in plist:
        if p['abc'] not in 'AB' or not p['looked'] or p['sup'] != 'Samengesteld product':
            continue
        sup_ = brand_rev[p['merk']].most_common(1)[0][0] if brand_rev.get(p['merk']) else None
        v = sum(p['dem'][TFD:NW]) * p['uc']
        if sup_ is None:
            p['note'] = 'Bundel: merk onbekend, componentvraag niet ingepland'
        elif sup_ in PRE_SUP:
            bund_frozen += v
            p['note'] = f'Bundel: componenten vallen onder pre-orderreeks {sup_}'
        else:
            p['note'] = f'Bundel: componentvraag ingepland bij {sup_} (geaggregeerd)'
            for t in range(TFD, NW):
                bund[sup_][t] += p['dem'][t] * p['uc']
    for sup_, arr in bund.items():
        for t in range(TFD, NW):
            if arr[t] > 0:
                detail.append(['Aanvulling bundelcomponenten', 'PROG-BUNDEL', sup_, '(componenten van bundels)', f'Componenten voor bundels/sets ({sup_})',
                               'bundel', WEEKS[t] + TD(days=2), 1, round(arr[t], 2), 'Aanvulling bundelcomponenten'])
    detail.sort(key=lambda r: (r[6], r[0], str(r[2])))

    # ---------------- reeds ontvangen, nog te betalen (Monta-ontvangsten) ----------------
    nonpo_sup = set(cfg['nonpo_suppliers'])
    nonpo_ref = tuple(cfg['nonpo_refs'])
    ucm = {p['k']: p['uc'] for p in plist}
    for k_, m in MOQ_M.items():
        if m and m[3] and k_ not in ucm:
            ucm[k_] = m[3]
    payables = []
    recw = collections.defaultdict(float)
    recs = collections.defaultdict(float)
    novalue = 0
    since = M - TD(days=cfg['payables_lookback_days'])
    for row in HISTF['rows']:
        if row[4] not in ('Inbound', 'InboundRevert') or row[6] in nonpo_sup or any(x in str(row[5]).lower() for x in nonpo_ref):
            continue
        d_ = D.fromisoformat(row[3][:10])
        k_ = key(row[1])
        price = None
        tkey = row[6]
        for o in pre_by.get(k_, []):
            if abs((D.fromisoformat(o['datum']) - d_).days) <= 21:
                price = o['p'] or 0
                if o['lev'] == 'Kamadojoe':
                    tkey = 'Kamadojoe pre-order'
                break
        if price is None:
            price = ucm.get(k_)
        if price is None:
            novalue += row[2]
            continue
        v = row[2] * price
        recw[wk_of(d_)] += v
        if d_ >= M - TD(weeks=5):
            recs[row[6]] += v
        if d_ >= since and d_ < M:
            payables.append([row[6] or '(onbekend)', tkey or 'Overig', str(row[5]), row[1], d_, row[2], round(price, 2)])
    payables.sort(key=lambda r: (r[4], r[0]))

    # ---------------- referentie en omzetprognose per week ----------------
    ref = []
    for t in range(NW):
        wi = 8 + t
        row = dict(prod_omzet=0.0, prod_kost=0.0, ovr_omzet=0.0, ly_omzet=0.0, ly_kost=0.0)
        for cat, wk in q3.items():
            o, c, _ = wk.get(wi, [0, 0, 0])
            f = trend.get(cat, {}).get('f', 1)
            row['ly_omzet'] += o
            row['ly_kost'] += c
            if cat in CATS:
                row['prod_omzet'] += o * f
                row['prod_kost'] += c * f
            else:
                row['ovr_omzet'] += o * f
        ref.append(row)
    last_week = dict(omzet=last_tot, kost=sum(t['last_wk'][1] for c, t in trend.items() if c in CATS), monday=M - TD(weeks=1),
                     per_cat={c: t['last_wk'] for c, t in trend.items()})

    return dict(cfg=cfg, M=M, NW=NW, WEEKS=WEEKS, END=END, plist=plist, detail=detail, stale_rows=stale_rows,
                assumed_received=assumed_received, later=later, trend=trend, tot_idx=tot_idx, warn=warn, payables=payables,
                recw=recw, recs=recs, novalue=novalue, ref=ref, last_week=last_week, cz_dem=cz_dem, bund_frozen=bund_frozen,
                n_ord_raw=n_ord_raw, HIST=HIST, POLICY=POLICY, CATS=CATS)


# ======================================================================================
F = 'Arial'
HF = Font(name=F, bold=True, color='FFFFFF', size=10)
HFILL = PatternFill('solid', fgColor='1F3864')
BASE = Font(name=F, size=10)
BOLD = Font(name=F, size=10, bold=True)
SMALL = Font(name=F, size=9, italic=True)
BLUE = Font(name=F, size=10, color='0000FF')
TITLE = Font(name=F, size=12, bold=True)
YEL = PatternFill('solid', fgColor='FFF2CC')
GREY = PatternFill('solid', fgColor='EDEDED')
GREEN = PatternFill('solid', fgColor='E2EFDA')
EUR = '€ #,##0'
EUR2 = '€ #,##0.00'
thin = Side(style='thin', color='BFBFBF')


def table(ws, headers, data, widths, name, fmts=None, r0=1):
    for c, h in enumerate(headers, 1):
        x = ws.cell(r0, c, h)
        x.font = HF
        x.fill = HFILL
        x.alignment = Alignment(wrap_text=True, vertical='center')
    ws.row_dimensions[r0].height = 32
    for ri, row in enumerate(data, r0 + 1):
        for c, v in enumerate(row, 1):
            x = ws.cell(ri, c, v)
            x.font = BASE
            f = (fmts or {}).get(headers[c - 1])
            if f:
                x.number_format = f
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = ws.cell(r0 + 1, 1)
    t = Table(displayName=name, ref=f'A{r0}:{get_column_letter(len(headers))}{r0 + max(len(data), 1)}')
    t.tableStyleInfo = TableStyleInfo(name='TableStyleLight1', showRowStripes=True)
    ws.add_table(t)


def write_workbook(R, prev, out_path):
    cfg, M, NW, WEEKS, detail, plist = R['cfg'], R['M'], R['NW'], R['WEEKS'], R['detail'], R['plist']
    TERMS = cfg['terms']
    run = wlabel(M)
    wb = openpyxl.Workbook()
    wsC = wb.active
    wsC.title = 'Cashflow 13 weken'

    # Betaaltermijnen
    wsT = wb.create_sheet('Betaaltermijnen')
    table(wsT, ['Termijnsleutel', 'Termijn (dagen na ontvangst)', 'Vaste betaaldatum', 'Korting op factuur', 'Btw op factuur', 'Status', 'Toelichting'],
          [[t['key'], t['days'], D.fromisoformat(t['date']) if t['date'] else None, t['discount'], t['vat'], t['status'], t['note']] for t in TERMS],
          [20, 14, 14, 11, 10, 10, 110], 'Betaaltermijnen', {'Vaste betaaldatum': 'dd-mm-yyyy', 'Korting op factuur': '0.0%', 'Btw op factuur': '0%'})
    for i in range(2, len(TERMS) + 2):
        for c in (2, 3, 4, 5):
            wsT.cell(i, c).font = BLUE
        wsT.cell(i, 6).fill = YEL if wsT.cell(i, 6).value == 'Aanname' else PatternFill()
    wsT.cell(len(TERMS) + 3, 1, 'Blauwe cellen zijn invoer voor dit bestand. Structureel wijzigen: data/inkoopprognose/config.json (dan rekent elke maandag mee).').font = SMALL
    TR = f"Betaaltermijnen!$A$2:$E${len(TERMS) + 1}"

    def lk(cell, c):
        return f'IFERROR(VLOOKUP({cell},{TR},{c},FALSE),VLOOKUP("Overig",{TR},{c},FALSE))'

    # Ontvangsten detail (prognose)
    wsD = wb.create_sheet('Ontvangsten detail')
    HD = ['Bron', 'Order referentie', 'Leverancier', 'SKU', 'Omschrijving', 'ABC-XYZ', 'Verwachte ontvangst', 'Week (ma)', 'Aantal',
          'Inkoopprijs/stuk', 'Waarde', 'Betaaldatum', 'Betaalweek (ma)', 'Toelichting', 'Termijnsleutel', 'Korting op factuur', 'Te betalen excl. btw',
          'Te betalen incl. btw']
    tkey = lambda r: 'Kamadojoe pre-order' if (r[0] == 'Pre-order' and r[2] == 'Kamadojoe') else (r[2] or 'Overig')
    rowsD = [[r[0], r[1], r[2], r[3], r[4], r[5], r[6], None, r[7], r[8], None, None, None, r[9], tkey(r), None, None, None] for r in detail]
    table(wsD, HD, rowsD, [24, 22, 14, 16, 46, 10, 12, 11, 8, 11, 12, 12, 11, 30, 18, 9, 12, 12], 'OntvangstenDetail',
          {'Verwachte ontvangst': 'dd-mm-yyyy', 'Week (ma)': 'dd-mm-yyyy', 'Inkoopprijs/stuk': EUR2, 'Waarde': EUR2,
           'Betaaldatum': 'dd-mm-yyyy', 'Betaalweek (ma)': 'dd-mm-yyyy', 'SKU': '@'})
    nD = len(rowsD)
    for i in range(2, nD + 2):
        wsD.cell(i, 8, f'=G{i}-WEEKDAY(G{i},2)+1').number_format = 'dd-mm-yyyy'
        wsD.cell(i, 11, f'=I{i}*J{i}').number_format = EUR2
        wsD.cell(i, 16, f'={lk(f"O{i}", 4)}').number_format = '0.0%'
        wsD.cell(i, 17, f'=K{i}*(1-P{i})').number_format = EUR2
        wsD.cell(i, 18, f'=Q{i}*(1+{lk(f"O{i}", 5)})').number_format = EUR2
        wsD.cell(i, 12, f'=IF({lk(f"O{i}", 3)}<>"",{lk(f"O{i}", 3)},G{i}+{lk(f"O{i}", 2)})').number_format = 'dd-mm-yyyy'
        wsD.cell(i, 13, f'=L{i}-WEEKDAY(L{i},2)+1').number_format = 'dd-mm-yyyy'
        for c in (8, 11, 12, 13, 16, 17, 18):
            wsD.cell(i, c).font = BASE
    rD = lambda col: f"'Ontvangsten detail'!${col}$2:${col}${nD + 1}"

    # Reeds ontvangen, nog te betalen
    wsP = wb.create_sheet('Ontvangen, nog te betalen')
    HP = ['Leverancier', 'Termijnsleutel', 'Referentie', 'SKU', 'Ontvangen op', 'Aantal', 'Prijs/stuk', 'Waarde', 'Korting', 'Te betalen excl. btw',
          'Vervaldatum', 'Vervalweek (ma)', 'Te betalen incl. btw']
    rowsP = [r + [None] * 6 for r in R['payables']]
    table(wsP, HP, rowsP, [16, 18, 18, 16, 12, 8, 10, 12, 8, 12, 12, 12, 12], 'OntvangenTeBetalen',
          {'Ontvangen op': 'dd-mm-yyyy', 'Prijs/stuk': EUR2, 'SKU': '@'})
    nP = max(len(rowsP), 1)
    for i in range(2, len(rowsP) + 2):
        wsP.cell(i, 8, f'=F{i}*G{i}').number_format = EUR2
        wsP.cell(i, 9, f'={lk(f"B{i}", 4)}').number_format = '0%'
        wsP.cell(i, 10, f'=H{i}*(1-I{i})').number_format = EUR2
        wsP.cell(i, 11, f'=IF({lk(f"B{i}", 3)}<>"",{lk(f"B{i}", 3)},E{i}+{lk(f"B{i}", 2)})').number_format = 'dd-mm-yyyy'
        wsP.cell(i, 12, f'=K{i}-WEEKDAY(K{i},2)+1').number_format = 'dd-mm-yyyy'
        wsP.cell(i, 13, f'=J{i}*(1+{lk(f"B{i}", 5)})').number_format = EUR2
        for c in range(8, 14):
            wsP.cell(i, c).font = BASE
    rP = lambda col: f"'Ontvangen, nog te betalen'!${col}$2:${col}${nP + 1}"

    # ---------------- Cashflow 13 weken ----------------
    prevw = {w['monday']: w for w in (prev or {}).get('weeks', [])}
    wsC.cell(1, 1, f'Inkoop- en cashflowprognose 13 weken – run {run} (maandag {M:%d-%m-%Y})').font = Font(name=F, size=14, bold=True)
    wsC.cell(2, 1, 'Bedragen in euro. Omzet = zelfde week vorig jaar × trendfactor per categorie. Ontvangsten tegen inkoopwaarde excl. btw. '
                   'Betalingen = facturen die in die week vervallen (tab Betaaltermijnen).').font = SMALL
    HC = ['Week', 'Maandag', 'Omzet producten excl. btw', 'Omzet overig excl. btw', 'Omzet totaal incl. btw',
          'Ontv. pre-orders', 'Ontv. aanvulling A/B', 'Ontv. C + bundels', 'Ontv. openstaand Monta', 'Ontvangsten totaal',
          'Betalingen op prognose-ontvangsten', 'Betalingen op reeds ontvangen goederen', 'Betalingen totaal excl. btw', 'Betalingen totaal incl. btw',
          'Vorige run: betalingen excl. btw', 'Verschil t.o.v. vorige run']
    rowsC = []
    for t, w in enumerate(WEEKS):
        rf = R['ref'][t]
        pw = prevw.get(w.isoformat())
        rowsC.append([wlabel(w), w, round(rf['prod_omzet']), round(rf['ovr_omzet']), None] + [None] * 9 +
                     [round(pw['bet_tot']) if pw else None, None])
    r0 = 4
    table(wsC, HC, rowsC, [10, 11, 13, 12, 13, 12, 12, 12, 12, 13, 14, 14, 14, 14, 13, 12], 'Cashflow13',
          {'Maandag': 'dd-mm-yyyy', 'Omzet producten excl. btw': EUR, 'Omzet overig excl. btw': EUR, 'Vorige run: betalingen excl. btw': EUR}, r0=r0)
    vat_s = cfg['vat_sales']
    for t in range(NW):
        i = r0 + 1 + t
        f = {5: f'=(C{i}+D{i})*(1+{vat_s})',
             6: f'=SUMIFS({rD("K")},{rD("H")},B{i},{rD("A")},"Pre-order")',
             7: f'=SUMIFS({rD("K")},{rD("H")},B{i},{rD("A")},"Aanvulling (prognose)")',
             8: f'=SUMIFS({rD("K")},{rD("H")},B{i},{rD("A")},"Aanvulling C (geaggregeerd)")+SUMIFS({rD("K")},{rD("H")},B{i},{rD("A")},"Aanvulling bundelcomponenten")',
             9: f'=SUMIFS({rD("K")},{rD("H")},B{i},{rD("A")},"Openstaande inkoop (Monta)")',
             10: f'=SUM(F{i}:I{i})',
             11: f'=SUMIFS({rD("Q")},{rD("M")},B{i})',
             12: f'=SUMIFS({rP("J")},{rP("L")},B{i})',
             13: f'=K{i}+L{i}',
             14: f'=SUMIFS({rD("R")},{rD("M")},B{i})+SUMIFS({rP("M")},{rP("L")},B{i})',
             16: f'=IF(O{i}="","",M{i}-O{i})'}
        for c, v in f.items():
            x = wsC.cell(i, c, v)
            x.font = BASE
            x.number_format = EUR
    tr = r0 + NW + 1
    wsC.cell(tr, 1, 'Totaal 13 weken').font = BOLD
    for c in range(3, 17):
        col = get_column_letter(c)
        x = wsC.cell(tr, c, f'=SUM({col}{r0 + 1}:{col}{tr - 1})')
        x.font = BOLD
        x.number_format = EUR
        x.fill = GREEN
    wsC.cell(tr + 1, 1, 'Na de horizon (van ontvangsten binnen de 13 weken)').font = BASE
    x = wsC.cell(tr + 1, 13, f'=SUMIFS({rD("Q")},{rD("M")},">"&B{tr - 1})+SUMIFS({rP("J")},{rP("L")},">"&B{tr - 1})')
    x.number_format = EUR
    x.font = BASE
    wsC.cell(tr + 2, 1, 'Vervallen vóór deze week (reeds ontvangen goederen: controleer of betaald)').font = BASE
    x = wsC.cell(tr + 2, 13, f'=SUMIFS({rP("J")},{rP("L")},"<"&B{r0 + 1})')
    x.number_format = EUR
    x.font = BASE
    rr = tr + 4
    notes = [
        'Lezen: kolom J = goederen die binnenkomen. Kolom M/N = facturen die in die week vervallen. Kolom C-E = verwachte verkopen (cash-in, vóór betaaltermijnen van zakelijke klanten).',
        'Betalingen op reeds ontvangen goederen = Monta-ontvangsten van de laatste 150 dagen (vanaf 17-11-2026 beschikbaar), gewaardeerd tegen kostprijs/pre-orderprijs. '
        'Indicatief: leg naast de crediteurenadministratie, anders dubbel tellen.',
        'Facturen van vóór 17-11-2026 (bijv. Kamado Joe Q4, Monolith-leveringen in okt/nov) staan hier niet in: neem die uit de crediteurenlijst.',
        'Omzet incl. btw = × 1,21 (NL en BE); 9%/6% voor food is niet uitgesplitst.',
    ]
    for txt in notes:
        wsC.cell(rr, 1, txt).font = SMALL
        rr += 1
    ch = BarChart()
    ch.type = 'col'
    ch.grouping = 'stacked'
    ch.overlap = 100
    ch.title = 'Betalingen per week (excl. btw)'
    ch.height = 9
    ch.width = 26
    ch.add_data(Reference(wsC, min_col=11, max_col=12, min_row=r0, max_row=r0 + NW), titles_from_data=True)
    ch.set_categories(Reference(wsC, min_col=1, min_row=r0 + 1, max_row=r0 + NW))
    ln = LineChart()
    ln.add_data(Reference(wsC, min_col=15, min_row=r0, max_row=r0 + NW), titles_from_data=True)
    ch += ln
    wsC.add_chart(ch, f'A{rr + 1}')

    # ---------------- Realisatie & bijsturing ----------------
    wsR = wb.create_sheet('Realisatie & bijsturing')
    wsR.cell(1, 1, f'Bijsturing op basis van de weekverkopen – run {run}').font = TITLE
    tw = cfg['trend']
    wsR.cell(2, 1, f"Trendfactor per categorie = {cfg['base_growth']:g} (basisgroei) × [1 + {tw['weight']:g} × (laatste {tw['weeks']} weken / zelfde weken vorig jaar − 1)], "
                   f"begrensd {tw['min']:g}–{tw['max']:g}. Basis: kostprijs van de verkopen.").font = SMALL
    rowsT = []
    for cat, t in sorted(R['trend'].items(), key=lambda kv: -kv[1]['ly']):
        if t['ly'] <= 0 and t['act'] <= 0 and t['lyo'] <= 0:
            continue
        rowsT.append([cat, round(t['acto']), round(t['lyo']), round(t['act']), round(t['ly']), round(t['idx'], 3), round(t['f'], 3), t['basis'],
                      'Ja' if cat in R['CATS'] else 'Nee (alleen omzet)'])
    table(wsR, ['Categorie', f"Omzet laatste {tw['weeks']} wk", 'Omzet zelfde wk vorig jaar', f"Kostprijs laatste {tw['weeks']} wk", 'Kostprijs zelfde wk vorig jaar',
                'Index', 'Toegepaste factor', 'Basis', 'In inkoopmodel'], rowsT, [26, 14, 14, 14, 14, 9, 10, 12, 16], 'Trend',
          {f"Omzet laatste {tw['weeks']} wk": EUR, 'Omzet zelfde wk vorig jaar': EUR, f"Kostprijs laatste {tw['weeks']} wk": EUR,
           'Kostprijs zelfde wk vorig jaar': EUR, 'Index': '0.00', 'Toegepaste factor': '0.00'}, r0=4)
    rr = 4 + len(rowsT) + 3
    lw = R['last_week']
    wsR.cell(rr, 1, f"Realisatie vorige week ({wlabel(lw['monday'])}) t.o.v. de prognose van de vorige run").font = BOLD
    rr += 1
    pw = prevw.get(lw['monday'].isoformat())
    act_rec = R['recw'].get(lw['monday'], 0)
    rowsV = [['Omzet producten + overig excl. btw', round(lw['omzet']), round(pw['omzet_tot']) if pw else None],
             ['Kostprijs verkopen (productcategorieën)', round(lw['kost']), round(pw['kost_prod']) if pw else None],
             ['Ontvangsten goederen (Monta, inkoopwaarde)', round(act_rec), round(pw['ontv_tot']) if pw else None]]
    for j, h in enumerate(['Meetpunt', 'Werkelijk', 'Prognose vorige run', 'Verschil', 'Verschil %']):
        x = wsR.cell(rr, 1 + j, h)
        x.font = HF
        x.fill = HFILL
    for i, row in enumerate(rowsV, rr + 1):
        for j, v in enumerate(row):
            x = wsR.cell(i, 1 + j, v)
            x.font = BASE
            if j:
                x.number_format = EUR
        wsR.cell(i, 4, f'=IF(C{i}="","",B{i}-C{i})').number_format = EUR
        wsR.cell(i, 5, f'=IF(OR(C{i}="",C{i}=0),"",B{i}/C{i}-1)').number_format = '0%'
    rr += len(rowsV) + 1
    if not pw:
        wsR.cell(rr, 1, 'Geen vorige run met deze week gevonden (eerste run of week overgeslagen).').font = SMALL
        rr += 1
    rr += 1
    wsR.cell(rr, 1, 'Verandering per week t.o.v. de vorige run').font = BOLD
    rr += 1
    hdr = ['Week', 'Ontvangsten nu', 'Ontvangsten vorige run', 'Δ ontvangsten', 'Betalingen nu (excl. btw)', 'Betalingen vorige run', 'Δ betalingen']
    for j, h in enumerate(hdr):
        x = wsR.cell(rr, 1 + j, h)
        x.font = HF
        x.fill = HFILL
    for t, w in enumerate(WEEKS):
        i = rr + 1 + t
        ci = r0 + 1 + t
        p_ = prevw.get(w.isoformat())
        wsR.cell(i, 1, wlabel(w)).font = BASE
        wsR.cell(i, 2, f"='Cashflow 13 weken'!J{ci}").number_format = EUR
        wsR.cell(i, 3, round(p_['ontv_tot']) if p_ else None).number_format = EUR
        wsR.cell(i, 4, f'=IF(C{i}="","",B{i}-C{i})').number_format = EUR
        wsR.cell(i, 5, f"='Cashflow 13 weken'!M{ci}").number_format = EUR
        wsR.cell(i, 6, round(p_['bet_tot']) if p_ else None).number_format = EUR
        wsR.cell(i, 7, f'=IF(F{i}="","",E{i}-F{i})').number_format = EUR
    for c, w_ in zip('ABCDEFG', [30, 14, 14, 14, 14, 14, 14]):
        wsR.column_dimensions[c].width = w_
    rr += NW + 3
    for txt in R['warn']:
        wsR.cell(rr, 1, '⚠ ' + txt).font = Font(name=F, size=10, bold=True, color='C00000')
        rr += 1

    # ---------------- Per leverancier ----------------
    wsL = wb.create_sheet('Per leverancier')
    sups = collections.Counter()
    for r in detail:
        sups[r[2] or '(onbekend)'] += r[7] * r[8]
    suplist = [s for s, _ in sups.most_common()]
    HL = ['Leverancier', 'Betaaltermijn'] + [wlabel(w) for w in WEEKS] + ['Ontvangsten 13 wk', 'Waarvan pre-order', 'Betaald binnen 13 wk', 'Betaling na 13 wk']
    rowsL = [[s, None] + [None] * NW + [None] * 4 for s in suplist]
    table(wsL, HL, rowsL, [18, 16] + [9] * NW + [13, 13, 13, 13], 'PerLeverancier')
    hr = len(rowsL) + 4
    wsL.cell(hr, 1, 'Maandag (hulp)').font = SMALL
    for t, w in enumerate(WEEKS):
        x = wsL.cell(hr, 3 + t, w)
        x.number_format = 'dd-mm'
        x.font = SMALL
    lastmon = f'DATE({WEEKS[-1].year},{WEEKS[-1].month},{WEEKS[-1].day})'
    for i in range(2, len(rowsL) + 2):
        wsL.cell(i, 2, f'=IFERROR(IF(VLOOKUP(A{i},{TR},3,FALSE)<>"","vóór "&TEXT(VLOOKUP(A{i},{TR},3,FALSE),"dd-mm-yyyy"),VLOOKUP(A{i},{TR},2,FALSE)&" dgn"),VLOOKUP("Overig",{TR},2,FALSE)&" dgn (std)")').font = BASE
        if wsL.cell(i, 1).value == 'Kamadojoe':
            wsL.cell(i, 2, f'="pre-order "&VLOOKUP("Kamadojoe pre-order",{TR},2,FALSE)&" dgn -"&TEXT(VLOOKUP("Kamadojoe pre-order",{TR},4,FALSE),"0%")&", los "&VLOOKUP("Kamadojoe",{TR},2,FALSE)&" dgn"').font = BASE
        for t in range(NW):
            col = get_column_letter(3 + t)
            x = wsL.cell(i, 3 + t, f'=SUMIFS({rD("K")},{rD("C")},$A{i},{rD("H")},{col}${hr})')
            x.number_format = EUR
            x.font = BASE
        c1, c2 = get_column_letter(3), get_column_letter(2 + NW)
        f = {3 + NW: f'=SUM({c1}{i}:{c2}{i})', 4 + NW: f'=SUMIFS({rD("K")},{rD("C")},$A{i},{rD("A")},"Pre-order")',
             5 + NW: f'=SUMIFS({rD("Q")},{rD("C")},$A{i},{rD("M")},"<="&{lastmon})',
             6 + NW: f'=SUMIFS({rD("Q")},{rD("C")},$A{i},{rD("M")},">"&{lastmon})'}
        for c, v in f.items():
            x = wsL.cell(i, c, v)
            x.number_format = EUR
            x.font = BASE
    tr_ = len(rowsL) + 2
    wsL.cell(tr_, 1, 'Totaal').font = BOLD
    for c in range(3, 7 + NW):
        col = get_column_letter(c)
        x = wsL.cell(tr_, c, f'=SUM({col}2:{col}{tr_ - 1})')
        x.font = BOLD
        x.number_format = EUR
    if rowsL:
        wsL.conditional_formatting.add(f'C2:{get_column_letter(2 + NW)}{tr_ - 1}',
                                       ColorScaleRule(start_type='num', start_value=0, start_color='FFFFFF', end_type='max', end_color='F4B183'))

    # ---------------- SKU-analyse ----------------
    wsS = wb.create_sheet('SKU-analyse')
    HS = ['Monta SKU', 'Omschrijving', 'Merk', 'Categorie', 'Leverancier (Monta)', 'ABC', 'XYZ', 'Klasse', 'CV (4-wk perioden)', 'Omzet 52 wk',
          'Afzet 52 wk', 'Kostprijs/stuk', 'Voorraad Monta', 'Pre-order in horizon', 'Overig openstaand', 'Vraag 13 wk',
          'Aanvulling 13 wk (stuks)', 'Aanvulling (waarde)', 'Eindvoorraad', 'Eerste tekort (week)', 'Levenscyclusfactor', 'Trendfactor',
          'Signaal: tekort pre-orderreeks (stuks)', 'Levertijd (wk)', 'MOQ (stuks)', 'Bestelstap', 'Bron MOQ', 'Aanvulling zonder MOQ (stuks)',
          'Ordergroottes Monta', 'Opmerking']
    rowsS = []
    for p in plist:
        note = p['note']
        if p['abc'] == 'C':
            note = note or ('Niet op voorraad houden: alleen op klantorder' if p['xyz'] == 'Z' else 'Geaggregeerd: vervanging van verkochte stuks')
        elif not p['looked']:
            note = note or 'Niet gevonden in Monta'
        if p['frozen'] and p['gap'] >= 1 and not note:
            note = 'Pre-orderreeks: geen extra aanvulling ingepland. Prognose verwacht tekort → bijbestellen bij leverancier overwegen'
        elif p['frozen'] and not note:
            note = 'Pre-orderreeks: pre-order dekt de prognose'
        if p['stockout_wk'] and p['stockout_wk'] < WEEKS[min(p['lead'], NW - 1)] and not note:
            note = f"Tekort vóór de eerste mogelijke nieuwe levering (levertijd {p['lead']} wk): spoed/alternatief"
        rowsS.append([p['sku'], p['naam'], p['merk'], p['cat'], p['sup'], p['abc'], p['xyz'], p['cls'], round(p['cv'], 2),
                      round(p['rev'], 2), p['q'], p['uc'], p['avail'], p['pre'] or None, p['open'] or None, round(sum(p['dem'][:NW]), 1),
                      sum(p['repl']) or None, None, None if p['end'] is None else round(p['end'], 1), p['stockout_wk'],
                      round(p['lcf'], 2), round(p['tf'], 2), round(p['gap']) or None, p['lead'] if p['abc'] in 'AB' else None,
                      p['moqi'][0] if p['moqi'][0] > 1 else None, p['moqi'][1] if p['moqi'][1] > 1 else None,
                      p['moqi'][2] if p['abc'] in 'AB' else None, p['repl_raw'] or None,
                      ', '.join(f'{x:g}' for x in R['HIST'].get(key(p['sku']), [])[:6]) or None, note])
    table(wsS, HS, rowsS, [15, 44, 16, 14, 14, 5, 5, 7, 8, 12, 9, 10, 9, 10, 10, 10, 11, 12, 11, 11, 10, 10, 12, 9, 9, 9, 30, 11, 22, 60], 'SKUAnalyse',
          {'Monta SKU': '@', 'Omzet 52 wk': EUR, 'Kostprijs/stuk': EUR2, 'Aanvulling (waarde)': EUR, 'Eerste tekort (week)': 'dd-mm-yyyy'})
    nS = len(rowsS)
    for i in range(2, nS + 2):
        x = wsS.cell(i, 18, f'=IF(Q{i}="","",Q{i}*L{i})')
        x.number_format = EUR
        x.font = BASE
    rS = lambda col: f"'SKU-analyse'!${col}$2:${col}${nS + 1}"

    # ---------------- ABC-XYZ matrix ----------------
    wsM = wb.create_sheet('ABC-XYZ matrix')
    wsM.cell(1, 1, 'ABC-XYZ matrix – omzet laatste 52 weken (ABC) en variatie in afzet per 4 weken (XYZ)').font = TITLE
    blocks = [("Aantal SKU's", lambda c: f'=COUNTIFS({rS("H")},"{c}")', '#,##0'),
              ('Omzet 52 wk', lambda c: f'=SUMIFS({rS("J")},{rS("H")},"{c}")', EUR),
              ('Aandeel omzet', None, '0.0%'),
              ('Aanvulling 13 wk (prognose)', lambda c: f'=SUMIFS({rS("R")},{rS("H")},"{c}")' if c[0] != 'C' else '=0', EUR)]
    r = 3
    anchors = {}
    for title, fn, fmt in blocks:
        wsM.cell(r, 1, title).font = BOLD
        for j, x in enumerate('XYZ'):
            c = wsM.cell(r, 2 + j, x)
            c.font = HF
            c.fill = HFILL
            c.alignment = Alignment(horizontal='center')
        c = wsM.cell(r, 5, 'Totaal')
        c.font = HF
        c.fill = HFILL
        for i, a in enumerate('ABC'):
            wsM.cell(r + 1 + i, 1, a).font = BOLD
            for j, x in enumerate('XYZ'):
                cell = wsM.cell(r + 1 + i, 2 + j)
                if fn:
                    cell.value = fn(a + x)
                else:
                    ra = anchors['Omzet 52 wk']
                    cell.value = f'={get_column_letter(2 + j)}{ra + 1 + i}/$E${ra + 4}'
                cell.number_format = fmt
                cell.font = BASE
                cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
                if a + x == 'CZ':
                    cell.fill = GREY
            x = wsM.cell(r + 1 + i, 5, f'=SUM(B{r + 1 + i}:D{r + 1 + i})')
            x.number_format = fmt
            x.font = BOLD
        wsM.cell(r + 4, 1, 'Totaal').font = BOLD
        for j in range(4):
            col = get_column_letter(2 + j)
            x = wsM.cell(r + 4, 2 + j, f'=SUM({col}{r + 1}:{col}{r + 3})')
            x.number_format = fmt
            x.font = BOLD
        anchors[title] = r
        r += 7
    ra = anchors['Aanvulling 13 wk (prognose)']
    wsM.cell(ra + 3, 2, f'=SUMIFS({rD("K")},{rD("A")},"Aanvulling C (geaggregeerd)")').number_format = EUR
    wsM.cell(ra + 3, 3, '(C-X/Y samen, in CX)').font = SMALL
    wsM.cell(r, 1, 'Beleid per klasse').font = BOLD
    for j, h in enumerate(['Klasse', 'Buffer (weken vraag)', 'Bestelcyclus (weken)', 'Bestellen?']):
        x = wsM.cell(r + 1, 1 + j, h)
        x.font = HF
        x.fill = HFILL
    for i, c in enumerate(['AX', 'AY', 'AZ', 'BX', 'BY', 'BZ', 'CX', 'CY', 'CZ']):
        for j, v in enumerate([c] + list(R['POLICY'][c])):
            wsM.cell(r + 2 + i, 1 + j, v).font = BASE
    for c, w_ in zip('ABCDE', [30, 16, 16, 16, 14]):
        wsM.column_dimensions[c].width = w_

    # ---------------- Achterstallige inbound ----------------
    wsA = wb.create_sheet('Achterstallige inbound')
    rowsA = [r[:7] + [None, r[7]] for r in sorted(R['stale_rows'], key=lambda r: -r[5] * (r[6] or 0))]
    table(wsA, ['Monta SKU', 'Omschrijving', 'Leverancier', 'Klasse', 'Verwachte datum (Monta)', 'Open stuks', 'Prijs/stuk', 'Waarde', 'Soort'],
          rowsA, [15, 44, 14, 7, 14, 10, 11, 12, 30], 'Achterstallig',
          {'Monta SKU': '@', 'Verwachte datum (Monta)': 'dd-mm-yyyy', 'Prijs/stuk': EUR2})
    for i in range(2, len(rowsA) + 2):
        x = wsA.cell(i, 8, f'=F{i}*G{i}')
        x.number_format = EUR
        x.font = BASE

    # ---------------- Ontvangsten Monta (werkelijk) ----------------
    wsO = wb.create_sheet('Ontvangsten Monta')
    wsO.cell(1, 1, 'Werkelijke ontvangsten Monta per week (inkoopwaarde = stuks × kostprijs of pre-orderprijs). Historie loopt vanaf 17-11-2026 en groeit elke week.').font = TITLE
    wks = sorted(R['recw'])
    rowsO = [[wlabel(w), w, round(R['recw'][w])] for w in wks]
    table(wsO, ['Week', 'Maandag', 'Ontvangen (inkoopwaarde)'], rowsO, [10, 11, 16], 'MontaOntv',
          {'Maandag': 'dd-mm-yyyy', 'Ontvangen (inkoopwaarde)': EUR}, r0=3)
    rr = 5 + len(rowsO)
    wsO.cell(rr, 1, 'Per leverancier, laatste 5 weken').font = BOLD
    for j, (sp, v) in enumerate(sorted(R['recs'].items(), key=lambda kv: -kv[1])[:25], rr + 1):
        wsO.cell(j, 1, sp).font = BASE
        x = wsO.cell(j, 3, round(v))
        x.number_format = EUR
        x.font = BASE

    # ---------------- Toelichting ----------------
    ws0 = wb.create_sheet('Toelichting', 1)
    pre_h = sum(r[7] * r[8] for r in detail if r[0] == 'Pre-order')
    rep_h = sum(r[7] * r[8] for r in detail if r[0] == 'Aanvulling (prognose)')
    c_h = sum(r[7] * r[8] for r in detail if r[0] == 'Aanvulling C (geaggregeerd)')
    b_h = sum(r[7] * r[8] for r in detail if r[0] == 'Aanvulling bundelcomponenten')
    op_h = sum(r[7] * r[8] for r in detail if r[0] == 'Openstaande inkoop (Monta)')
    rep_raw = sum(p['repl_raw'] * p['uc'] for p in plist)
    gaps = [p for p in plist if p['frozen'] and p['gap'] >= 1]
    stale_v = sum(r[5] * (r[6] or 0) for r in R['stale_rows'])
    T = [
        (f'Inkoop- en cashflowprognose 13 weken – run {run} ({WEEKS[0]:%d-%m-%Y} t/m {R["END"]:%d-%m-%Y})', 14, True),
        ('Wordt elke maandag automatisch opnieuw gemaakt (workflows/inkoopprognose_weekly.md). Bronnen: verkoophistorie (MARGE_all_orders_by_item_per_date), '
         'Monta (voorraad, aanmeldingen, ontvangsten), pre-orderbestanden en data/inkoopprognose/config.json.', 10, False),
        ('', 10, False),
        ('Uitkomst 13 weken (inkoopwaarde excl. btw)', 11, True),
        (f'• Pre-orders € {nl(pre_h)} · aanvulling A/B € {nl(rep_h)} (zonder MOQ € {nl(rep_raw)}) · C € {nl(c_h)} · bundelcomponenten € {nl(b_h)} · '
         f'openstaand Monta € {nl(op_h)}. Totaal € {nl(pre_h + rep_h + c_h + b_h + op_h)}.', 10, False),
        (f'• Na de horizon: pre-orders € {nl(R["later"].get("Pre-order", 0))}, overige aanmeldingen € {nl(R["later"].get("Openstaande inkoop (Monta)", 0))}.', 10, False),
        (f'• Trend totaal (laatste {cfg["trend"]["weeks"]} weken t.o.v. vorig jaar, kostprijs verkopen): index {R["tot_idx"]:.2f}. Per categorie: zie Realisatie & bijsturing.', 10, False),
        (f'• Signaal (niet in totalen): {len(gaps)} SKU\'s uit pre-orderreeksen met verwacht tekort, ~€ {nl(sum(p["gap"] * p["uc"] for p in gaps))}.', 10, False),
        (f'• Niet meegeteld: {len(R["stale_rows"])} achterstallige aanmeldingen (> {cfg["stale_days"]} dagen over datum), ~€ {nl(stale_v)}. '
         f'{len(R["assumed_received"])} pre-orderregels uit het verleden staan niet meer in Monta en zijn als ontvangen beschouwd.', 10, False),
        (f'• CZ-artikelen: vraag ~€ {nl(R["cz_dem"])} tegen kostprijs, niet ingekocht (alleen op klantorder).', 10, False),
        ('', 10, False),
        ('Methode', 11, True),
        ('1. Vraag per SKU = afzet zelfde week vorig jaar (3-weeks gemiddelde) × levenscyclusfactor × trendfactor van de categorie.', 10, False),
        ('2. Levenscyclusfactor: aandeel laatste 16 weken in de 52-weeksafzet t.o.v. de categorie (0,4–1,25; ≥ 24 stuks/jaar), per categorie genormaliseerd.', 10, False),
        ('3. Trendfactor: werkelijke verkopen laatste weken t.o.v. dezelfde weken vorig jaar, gedempt (zie config). Zo stuurt elke week de prognose bij op de echte verkopen.', 10, False),
        ('4. ABC op omzet 52 weken (A 80% / B 15% / C 5%), XYZ op variatie per 4 weken. Beleid per klasse: tab ABC-XYZ matrix. CZ wordt niet ingekocht.', 10, False),
        ('5. Per A/B-SKU een weeksimulatie: Monta-voorraad + aanmeldingen/pre-orders − vraag. Onder buffer binnen de bestelcyclus → bestellen, '
         'na levertijd (Monta LeadTime, anders 2 weken), opgehoogd tot MOQ/bestelstap. Pre-orderreeksen krijgen geen extra aanvulling (signaal).', 10, False),
        ('6. Ontvangsten: Monta-aanmeldingen per regel (datum uit Monta); regels die bij een pre-order horen worden als pre-order getoond (prijs en termijn van de pre-order).', 10, False),
        ('7. Bundels: componentvraag per merk bij de hoofdleverancier (geen stuklijst in Monta). C-X/Y: vervanging verkochte stuks.', 10, False),
        ('8. Betalingen: ontvangst + termijn per leverancier (tab Betaaltermijnen), korting en btw per termijnsleutel.', 10, False),
        ('', 10, False),
        ('Onzekerheden', 11, True),
        ('• Winkelvoorraad (3 vestigingen) telt niet mee; bundelcomponenten zonder voorraadcheck; leveranciersminimum (franco) niet meegenomen.', 10, False),
        ('• Monta-aanmeldingen zijn niet bevestigd door de leverancier ("Approved" = nee); leverdatums kunnen schuiven.', 10, False),
        ('• Crediteuren van vóór 17-11-2026 ontbreken in "reeds ontvangen goederen": vul aan vanuit de boekhouding.', 10, False),
    ] + [('⚠ ' + w, 10, True) for w in R['warn']]
    for i, (txt, sz, b) in enumerate(T, 1):
        x = ws0.cell(i, 1, txt)
        x.font = Font(name=F, size=sz, bold=b)
        x.alignment = Alignment(wrap_text=True, vertical='top')
    ws0.column_dimensions['A'].width = 160
    ws0.sheet_view.showGridLines = False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return dict(pre=pre_h, rep=rep_h, c=c_h, bund=b_h, open=op_h, rep_raw=rep_raw, gaps=len(gaps), stale=stale_v)


# ======================================================================================
def snapshot(R):
    """Waarden per week zonder Excel-formules (voor vergelijking volgende week en de samenvatting)."""
    cfg, M, NW, WEEKS = R['cfg'], R['M'], R['NW'], R['WEEKS']
    terms = {t['key']: t for t in cfg['terms']}

    def due(tk, d):
        t = terms.get(tk) or terms['Overig']
        if t['date']:
            return D.fromisoformat(t['date']), t
        return d + TD(days=t['days']), t
    ontv = [collections.Counter() for _ in range(NW)]
    bet = [0.0] * NW
    bet_incl = [0.0] * NW
    for r in R['detail']:
        i = (wk_of(r[6]) - M).days // 7
        v = r[7] * r[8]
        ontv[i][r[0]] += v
        tk = 'Kamadojoe pre-order' if (r[0] == 'Pre-order' and r[2] == 'Kamadojoe') else (r[2] or 'Overig')
        dd, t = due(tk, r[6])
        j = (wk_of(dd) - M).days // 7
        if 0 <= j < NW:
            bet[j] += v * (1 - t['discount'])
            bet_incl[j] += v * (1 - t['discount']) * (1 + t['vat'])
    bet_ontv = [0.0] * NW
    overdue = 0.0
    for sup, tk, ref, sku, d_, q, pr in R['payables']:
        dd, t = due(tk, d_)
        j = (wk_of(dd) - M).days // 7
        v = q * pr * (1 - t['discount'])
        if j < 0:
            overdue += v
        elif j < NW:
            bet_ontv[j] += v
            bet_incl[j] += v * (1 + t['vat'])
    weeks = []
    for t in range(NW):
        rf = R['ref'][t]
        weeks.append(dict(monday=WEEKS[t].isoformat(), week=wlabel(WEEKS[t]), omzet_prod=round(rf['prod_omzet']), omzet_ovr=round(rf['ovr_omzet']),
                          omzet_tot=round(rf['prod_omzet'] + rf['ovr_omzet']), kost_prod=round(rf['prod_kost']),
                          ontv={k: round(v) for k, v in ontv[t].items()}, ontv_tot=round(sum(ontv[t].values())),
                          bet_prog=round(bet[t]), bet_ontv=round(bet_ontv[t]), bet_tot=round(bet[t] + bet_ontv[t]), bet_incl=round(bet_incl[t])))
    return dict(run=wlabel(M), monday=M.isoformat(), created=datetime.datetime.now().isoformat(timespec='seconds'),
                trend={c: dict(idx=round(t['idx'], 4), f=round(t['f'], 4)) for c, t in R['trend'].items()},
                tot_idx=round(R['tot_idx'], 4), overdue_payables=round(overdue), weeks=weeks, warn=R['warn'],
                last_week=dict(monday=R['last_week']['monday'].isoformat(), omzet=round(R['last_week']['omzet']),
                               kost=round(R['last_week']['kost']), ontv_monta=round(R['recw'].get(R['last_week']['monday'], 0))))


def summary_md(R, snap, prev, totals):
    M = R['M']
    w = snap['weeks']
    L = [f"# Inkoop- en cashflowprognose – run {snap['run']} (ma {M:%d-%m-%Y})", '']
    for x in R['warn']:
        L.append(f'> ⚠ {x}')
    lw = snap['last_week']
    L += ['## Vorige week (realisatie)', f"- Omzet excl. btw: € {nl(lw['omzet'])}", f"- Ontvangsten Monta (inkoopwaarde): € {nl(lw['ontv_monta'])}"]
    if prev:
        pw = {x['monday']: x for x in prev['weeks']}.get(lw['monday'])
        if pw:
            d = lw['omzet'] - pw['omzet_tot']
            L.append(f"- Prognose vorige run: omzet € {nl(pw['omzet_tot'])} → verschil € {nl(d)} ({(lw['omzet'] / pw['omzet_tot'] - 1) * 100 if pw['omzet_tot'] else 0:+.0f}%)")
    L += ['', f"## Trend (laatste {R['cfg']['trend']['weeks']} weken t.o.v. vorig jaar): index {snap['tot_idx']:.2f}"]
    for c, t in sorted(snap['trend'].items(), key=lambda kv: kv[0]):
        if c in R['CATS']:
            L.append(f"- {c}: index {t['idx']:.2f} → factor {t['f']:.2f}")
    tb = sum(x['bet_tot'] for x in w)
    to = sum(x['ontv_tot'] for x in w)
    L += ['', '## 13 weken', f'- Ontvangsten goederen: € {nl(to)}', f'- Betalingen leveranciers excl. btw: € {nl(tb)} '
          f'(incl. btw € {nl(sum(x["bet_incl"] for x in w))})', f'- Verwachte omzet excl. btw: € {nl(sum(x["omzet_tot"] for x in w))}']
    if prev:
        pm = {x['monday']: x for x in prev['weeks']}
        ov = [x for x in w if x['monday'] in pm]
        if ov:
            dt = sum(x['bet_tot'] - pm[x['monday']]['bet_tot'] for x in ov)
            L.append(f"- Verschil betalingen t.o.v. vorige run ({prev['run']}) over de {len(ov)} overlappende weken: € {nl(dt)}")
    L += ['', '| Week | Omzet excl. btw | Ontvangsten | Betalingen excl. btw | Betalingen incl. btw |', '|---|---:|---:|---:|---:|']
    for x in w:
        L.append(f"| {x['week']} | {nl(x['omzet_tot'])} | {nl(x['ontv_tot'])} | {nl(x['bet_tot'])} | {nl(x['bet_incl'])} |")
    L += ['', f"Vervallen vóór deze week (reeds ontvangen goederen, controleer of betaald): € {nl(snap['overdue_payables'])}",
          f"Signaal pre-orderreeksen: {totals['gaps']} SKU's met verwacht tekort. Achterstallige aanmeldingen: € {nl(totals['stale'])}."]
    return '\n'.join(L) + '\n'


def build(M):
    R = compute(M)
    snapdir = DATA / 'state' / 'snapshots'
    prevs = sorted(p for p in snapdir.glob('*.json') if p.stem < wlabel(M))
    prev = jload(prevs[-1]) if prevs else None
    out = OUTD / f'Inkoopprognose_13wk_{wlabel(M)}.xlsx'
    totals = write_workbook(R, prev, out)
    snap = snapshot(R)
    snapdir.mkdir(parents=True, exist_ok=True)
    (snapdir / f'{wlabel(M)}.json').write_text(json.dumps(snap, ensure_ascii=False, indent=1))
    md = summary_md(R, snap, prev, totals)
    (OUTD / f'Samenvatting_{wlabel(M)}.md').write_text(md)
    return out, snap, md, totals
