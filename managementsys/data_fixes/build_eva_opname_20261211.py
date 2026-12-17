"""Build managementsys/data_fixes/eva_opname_20261211.json from EVA_Daftar item.xlsx.

Every non-exact decision is written here, with its reason, so the mapping can be
reviewed and corrected in one place.
"""
import json, sys, openpyxl

XL, OUT = sys.argv[1], sys.argv[2]

# action: map -> count applies to `to`; protect -> not applied, listed items keep
# their stock (not zeroed); none -> no CPMS item.  conf: H/M = applied, L = not.
O = {
 'Acetylcysteine': dict(map='acetyl', why='Sama harga (2.000) & satuan CAPS; nama CPMS "acetyl"', conf='M'),
 'ACNE CARE+': dict(map='ACNE CARE +', why='Kode sama kecuali spasi', conf='H'),
 'ATRS-5': dict(none='Tidak ada item ATRS 5 di CPMS', free=True),
 'AV F Aza Cream': dict(none='Tidak ada item AV F Aza Cream di CPMS', free=True),
 'Aza 20 Gel 30 gr': dict(protect=['Aza 20 Gel 30 gr', 'GR-Aza 20 Gel (30gr/pcs)'], why='"6 btl (5gr)": botol utuh vs gram terbuka belum pasti', free=True),
 'Azitromycin': dict(map='azit', why='Sama harga (6.000) & satuan CAPS; nama CPMS "azitro"', conf='M'),
 'Betahistin 6mg': dict(none='Tidak ada item Betahistin di CPMS'),
 'Botol Pipet Biru 10ml': dict(map='Botol Pipet 10ml', why='Nama CPMS sama persis', conf='H'),
 'BP': dict(none='Tidak ada item Benzoyl Peroxide di CPMS'),
 'Caladine Lotion': dict(protect=['GR-Caladine Lotion 95ml'], why='Item CPMS satuan ml, daftar menghitung botol', conf='L'),
 'Cangkang Kapsul No. 0': dict(protect=['Capsul No. 0'], why='Item CPMS satuan PCS, daftar menghitung BOX', conf='L'),
 'Cangkang Kapsul No. 00': dict(map='Caps00', why='Nama & satuan (Box) cocok', conf='H'),
 'Cangkang Kapsul No. 1': dict(map='Caps1', why='Nama & satuan (Box) cocok', conf='H'),
 'Cangkang Kapsul No. 2': dict(map='Caps2', why='Nama & satuan (Box) cocok', conf='H'),
 'Cangkang Kapsul No. 3': dict(protect=['Capsul No. 3'], why='Item CPMS satuan PCS, daftar menghitung BOX', conf='L'),
 'CAPS NC': dict(map='CAPS  NC', why='Kode sama kecuali spasi ganda', conf='H'),
 'Clindamycin Powder': dict(map='GR-Clindamycin', why='Satuan gram, nama sama', conf='H'),
 'Combi Serum': dict(map='GR-Combi Serum', count=30, why='"30gr" = 30 gram; item gram', conf='H', free=True),
 'CTM 4mg': dict(map='Chlorphenamine Maleate (Tab/4mg)', why='Kode "CTM 4mg" di CPMS nonaktif & satuan BTL; item aktif CTM tablet berstok tepat 141', conf='M'),
 'Cyclo Harmonis': dict(none='Tidak ada item Cyclo Harmonis di CPMS'),
 'Cymalium-5': dict(none='Tidak ada item Flunarizine 5mg di CPMS'),
 'Depo Harmonis': dict(none='Tidak ada item Depo Harmonis di CPMS'),
 'Dermades Cream 10gr': dict(map='Dermades krim 10gr', why='Nama & satuan PCS sama', conf='H'),
 'DermaXP Prology Vit C': dict(map='DXP VIT C Serum', why='Vitamin C Booster Serum, jumlah sama (5)', conf='M'),
 'Diatab': dict(protect=['Diatab'], why='Daftar menghitung STRIP, CPMS CAPS', conf='L'),
 'Dxp Acne Care Body Spray': dict(map='DXP-ABS', why='Derma XP acne body spray (satu-satunya)', conf='M'),
 'Dxp Physical Tinted UV': dict(map='DXP-PHYSICAL SUN (T)', why='DXP Tinted Physical Sunscreen', conf='M'),
 'Ectoin Powder': dict(map='GR-Ectoin', why='Ectoin Powder, satuan gram', conf='H'),
 'Eminox 5%': dict(map='Eminox', why='Eminox 30ml (5%); CPMS satuan BOX, daftar BTL', conf='M'),
 'Episan Suspensi': dict(none='Tidak ada item Sucralfate/Episan di CPMS'),
 'Equinon Forte Cream 15gr': dict(protect=['Equinon Forte Cream 15gr'], why='"78 tube, 10gr": tube terbuka termasuk 78 atau tidak belum pasti', free=True),
 'Erazol Lotion': dict(protect=['GR-Erazol'], why='"15 ml" lotion; item GR-Erazol satuan gram', free=True),
 'Esdee Gel 15 gr': dict(map='Esdee Gel 10 gr', why='Harga beli sama persis (35.193); ukuran di nama berbeda', conf='M'),
 'Flasicox Tab': dict(none='Tidak ada item Flasicox di CPMS'),
 'Flunarizine': dict(none='Tidak ada item Flunarizine di CPMS'),
 'Gel': dict(none='Tidak ada item Gel 3 Hari di CPMS'),
 'Gel Ectoin': dict(none='Tidak ada item Gel Ectoin di CPMS'),
 'Hyaluron Shot Toner': dict(protect=['HYA-TONER'], why='"4 botol (120ml)": botol terbuka belum pasti', free=True),
 'Ketomed Shampoo': dict(map='Ketomed', why='Nama CPMS "Ketomed Shampoo"', conf='H'),
 'Krasna Glamming Serum': dict(map='Krasna Gleaming Serum', why='Krasna Gleaming Serum 30ml', conf='H'),
 'Lavasha Lip Care': dict(none='Tidak ada item Lavasha di CPMS'),
 'Lenfi Cuddle Baby Telon': dict(none='Tidak ada item Lenfi Cuddle Baby Telon di CPMS'),
 'Lenfi Physical Sunscreen': dict(map='LENFI-PHY SUNSCREEN', why='Satu-satunya Lenfi Physical Sunscreen (20gr di CPMS, 30gr di daftar)', conf='M'),
 'Lenfi Sensitive Facial Wash': dict(none='Tidak ada item Lenfi Sensitive di CPMS', free=True),
 'Medicort': dict(protect=['GR-Medicort'], why='"2 tb (5gr)": tidak ada item tube Medicort, hanya gram', free=True),
 'Mediklin Gel 15gr': dict(protect=['GR-Mediklin Gel 15gr', 'GR-Mediklin Gel (15gr/tube)'], why='Daftar menghitung TUBE (70); item CPMS satuan gram', conf='L'),
 'Metronidazole': dict(protect=['GR-Metronidazole'], why='Tablet 500mg vs item gram yang dijual Rp 500; bentrok dengan Metronidazole Powder', conf='L'),
 'Metronidazole Powder': dict(protect=['GR-Metronidazole'], why='Bentrok dengan Metronidazole tablet pada item yang sama', conf='L'),
 'MINOX +': dict(map='EMINOX+', why='Eminox Plus, harga jual sama (210.000)', conf='H'),
 'NOMIKA Capsul': dict(map='Nomika 100', why='Nomika/Minocycline 100mg', conf='H'),
 'OVMENT Cream': dict(none='Tidak ada item OVMENT di CPMS'),
 'Parasol Sunscreen Gel': dict(none='Tidak ada item Parasol di CPMS'),
 'POT 15gr': dict(map='POT15gr', why='Kode CPMS tanpa spasi, nama "Pot 15gr"', conf='H'),
 'Prology B Acne Sulfur': dict(protect=['Prology Acne Sulfur', 'GR-Prology Acne Sulfur'], why='"1tb(121gr)": tube vs gram belum pasti', free=True),
 'Prology B Aqua Gel': dict(protect=['Prology Aqua G', 'GR-Prology Aqua Gel'], why='"1tb (27gr)": tube vs gram belum pasti', free=True),
 'Prology B Niacinamide Creaam': dict(protect=['Prology B Niacinamide CR', 'GR-Prology B Niacinamide Cream'], why='"10tb (80gr)": tube terbuka termasuk 10 atau tidak belum pasti', free=True),
 'Prology B Niacinamide Gel': dict(protect=['Prology B Niacinamide G', 'GR-Prology B Niacinamide Gel'], why='"3tb (98gr)": tube vs gram belum pasti', free=True),
 'Prology B Sheer Moist': dict(protect=['Prology B Sheer Moist', 'GR-Prology B Sheer Moist'], why='"1tb (60gr)": tube vs gram belum pasti', free=True),
 'Prology B Tinted UV': dict(protect=['Prology B Tinted', 'GR-Prology B Tinted'], why='"121gr": tube vs gram belum pasti', free=True),
 'Ressal': dict(protect=['Ressal', 'GR-Ressal Acne Lotion 100ml/botol'], why='"1btl (70ml)": botol vs ml belum pasti', free=True),
 'Serum C Normal': dict(map='Serum C N', why='Nama CPMS "Serum C Normal"', conf='H'),
 'Skeyndor Deep Moisturizing Aquatherm': dict(protect=['TR-SKR Deep Moist'], why='"3 (30gr)" dan item juga dipakai di gudang Treatment', free=True),
 'SPF 50N 10gr': dict(map='Spf 50N pot 10gr', why='Nama sama', conf='H'),
 'SPF 50TL 10gr': dict(map='SPF 50TL', why='Nama CPMS sama persis "SPF 50 Tinted Light 10gr"', conf='H'),
 'SPF 50TM 10gr': dict(map='Spf 50TM', why='Spf 50T Medium, harga sama', conf='H'),
 'SPF M': dict(map='SPF50 M', why='Nama sama', conf='H'),
 'Surevit Vitamin D3': dict(none='Tidak ada item Vitamin D3 di CPMS'),
 'Surevit-TAB': dict(none='Tidak ada item Vitamin D3 tablet di CPMS'),
 'Tegoder Enzym Peeling': dict(none='Tidak ada item Tegoder Enzym Peeling di CPMS'),
 'Tegoder Whitening Lux': dict(protect=['White Lux'], why='Mungkin White Lux Cream 200ml, tetapi 21 vs 6 dan harga beli berbeda (660.500 vs ±1,47 jt) — periksa', conf='L'),
 'Topcort': dict(map='GR-Topcort', why='Harga beli sama persis (26.001); satuan CPMS gram, daftar tube', conf='M'),
 'Triamcinolone Tab': dict(map='Triamcinolone 4mg', why='Nama & satuan tablet', conf='H'),
 'Vaksin Qdenga': dict(map='Qdenga', why='Vaksin Qdenga (DBD)', conf='M'),
 'Vitacid Gel': dict(protect=['Vitacid Gel', 'GR-Vitacid G'], why='"16tb (10gr)": tube terbuka termasuk 16 atau tidak belum pasti', free=True),
 'Apisate': dict(protect=['Apisate', 'GR-Apisate'], why='Daftar 600; GR-Apisate (tablet) juga tepat 600 — hitungan untuk item yang mana belum pasti', conf='L'),
 'Soothing Toner': dict(protect=['Soothing Toner'], why='Daftar menghitung BTL (12), CPMS satuan ml', conf='L'),
}

ws = openpyxl.load_workbook(XL, data_only=True).active
rows, seen = [], set()
for n, r in enumerate(ws.iter_rows(min_row=11, values_only=True), start=11):
    if not r[0]:
        continue
    code = str(r[0])
    raw = r[4]
    numeric = isinstance(raw, (int, float))
    o = O.get(code, {})
    if code.startswith('Elabor') and 'Eucalyptus Shampoo 400ml' in code:
        o = dict(map='ELABORE Eucalyptus Shampo 450ml', why='Satu-satunya Elabore Eucalyptus Shampoo ukuran kecil; harga jual sama (220.000)', conf='M')
    seen.add(code)
    row = {'row': n, 'code': code, 'name': r[1], 'jenis': r[2], 'unit': r[5],
           'raw_count': raw if not numeric else None,
           'count': o.get('count', int(raw) if numeric else None),
           'harga_beli': r[6], 'kelompok': r[8], 'catatan': r[9]}
    if 'none' in o:
        row.update(action='none', why=o['none'])
    elif 'protect' in o:
        row.update(action='protect', protect=o['protect'], why=o['why'], conf=o.get('conf', 'L'))
    elif 'map' in o:
        row.update(action='map', to=o['map'], why=o['why'], conf=o['conf'])
    else:
        if not numeric:
            raise SystemExit(f'free-text count without a decision: {code} {raw!r}')
        row.update(action='map', to=code, why='Kode sama', conf='H')
    if row['action'] == 'map' and row['count'] is None:
        raise SystemExit(f'no count: {code}')
    rows.append(row)
missing = set(O) - seen
assert not missing, missing
json.dump({'source': 'EVA_Daftar item.xlsx', 'counted_at': '2026-12-11T10:30:00+07:00',
           'warehouse_code': 'MEDYA', 'rows': rows}, open(OUT, 'w', encoding='utf-8'),
          ensure_ascii=False, indent=1)
from collections import Counter
print(len(rows), Counter(r['action'] for r in rows), Counter(r.get('conf') for r in rows if r['action']=='map'))
