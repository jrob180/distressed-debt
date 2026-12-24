#!/usr/bin/env python3
"""
Builds data.js for the NYC distress dashboard (index.html). Python 3 stdlib only.

    python3 build.py            # rebuild everything (takes a few minutes)

Sources (all public):
  - Condo common-charge liens (ACRIS "LOCC"), minus ones since terminated ("TOLCC")
  - NYC tax lien sale, final sale list (NYC Open Data 9rz4-mjek)
  - Hudson County sheriff foreclosure sales, Hoboken only (salesweb.civilview.com)
  - Lis pendens / pre-foreclosure lists you export yourself, dropped into imports/*.csv
Enriched with PLUTO, DOF valuation, DOF sales, ACRIS mortgages, MTA stations, NTA neighborhoods.
"""
import csv, glob, hashlib, html, json, math, os, re, statistics, sys, time
import http.cookiejar, urllib.parse, urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ROOT, ".cache")
os.makedirs(CACHE, exist_ok=True)
SOC = "https://data.cityofnewyork.us/resource/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
LIEN_SINCE = "2024-07-01"   # condo liens recorded on/after this date

# Neighborhoods to keep (2020 NTA name -> label shown in the dashboard)
TARGET = {
    "West Village": "West Village",
    "Greenwich Village": "Greenwich Village",
    "SoHo-Little Italy-Hudson Square": "SoHo / Hudson Sq",
    "Tribeca-Civic Center": "Tribeca",
    "Chelsea-Hudson Yards": "Chelsea",
    "Midtown South-Flatiron-Union Square": "Flatiron / Union Sq",
    "Gramercy": "Gramercy",
    "East Village": "East Village",
    "Financial District-Battery Park City": "FiDi / Battery Park City",
    "Upper East Side-Carnegie Hill": "UES · Carnegie Hill",
    "Upper East Side-Lenox Hill-Roosevelt Island": "UES · Lenox Hill",
    "Upper East Side-Yorkville": "UES · Yorkville",
    "Upper West Side (Central)": "Upper West Side",
    "Upper West Side-Lincoln Square": "UWS · Lincoln Sq",
    "Williamsburg": "Williamsburg",
    "Greenpoint": "Greenpoint",
    "Downtown Brooklyn-DUMBO-Boerum Hill": "DUMBO / Boerum Hill",
    "Brooklyn Heights": "Brooklyn Heights",
    "Carroll Gardens-Cobble Hill-Gowanus-Red Hook": "Carroll Gardens / Cobble Hill",
    "Park Slope": "Park Slope",
    "Fort Greene": "Fort Greene",
    "Clinton Hill": "Clinton Hill",
    "Prospect Heights": "Prospect Heights",
    "Windsor Terrace-South Slope": "Windsor Terrace / South Slope",
}
BORO = {"1": "Manhattan", "2": "Bronx", "3": "Brooklyn", "4": "Queens", "5": "Staten Island"}
# Residential classes worth looking at for a tax lien (houses, small walk-ups, mixed small, condo units)
TAX_CLASSES = re.compile(r"^(A\d|B\d|C0|C3|S\d|R[1-46-9])$")
RES_CONDO = {"R1", "R2", "R3", "R4", "R6", "R9", "RR", "RD"}
HOBOKEN_STATIONS = [  # PATH + Hudson-Bergen Light Rail
    {"name": "Hoboken Terminal", "routes": "PATH · HBLR · NJ Transit", "lat": 40.7353, "lng": -74.0290},
    {"name": "2nd St", "routes": "HBLR", "lat": 40.7417, "lng": -74.0428},
    {"name": "9th St–Congress St", "routes": "HBLR", "lat": 40.7487, "lng": -74.0383},
]


# ---------------------------------------------------------------- http helpers
CV = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def fetch_cv(url):
    """civilview.com needs the session cookie from the search page for detail pages."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with CV.open(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def fetch(url, data=None, headers=None, tries=5, cache=False, timeout=90):
    key = os.path.join(CACHE, hashlib.sha1((url + str(data)).encode()).hexdigest())
    if cache and os.path.exists(key):
        return open(key, "rb").read()
    h = {"User-Agent": UA, "Accept": "application/json, text/html"}
    h.update(headers or {})
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
            if cache:
                open(key, "wb").write(body)
            return body
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def soql(dataset, cache=False, **params):
    """Page through a Socrata query; params are SoQL without the $."""
    out, offset, limit = [], 0, 50000
    while True:
        q = {"$" + k: v for k, v in params.items()}
        q.update({"$limit": limit, "$offset": offset})
        rows = json.loads(fetch(SOC + dataset + ".json?" + urllib.parse.urlencode(q), cache=cache))
        out += rows
        if len(rows) < limit:
            return out
        offset += limit


def mail_line(p):
    parts = [p.get("address_1"), p.get("address_2")]
    city = ", ".join(x for x in [p.get("city"), " ".join(x for x in [p.get("state"), (p.get("zip") or "")[:5]] if x)] if x)
    line = ", ".join(x.strip() for x in parts + [city] if x and x.strip())
    return line.title().replace(" Ny ", " NY ") if line else None


def chunks(xs, n):
    xs = list(xs)
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def qlist(xs):
    return ",".join("'" + str(x).replace("'", "''") + "'" for x in xs)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- geography
def load_ntas():
    gj = json.loads(fetch(SOC + "9nt8-h7nd.geojson?$limit=400", cache=True))
    polys = []
    for f in gj["features"]:
        p = f["properties"]
        g = f["geometry"]
        rings = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for poly in rings:
            outer = poly[0]
            xs = [c[0] for c in outer]; ys = [c[1] for c in outer]
            polys.append((p["ntaname"], p["boroname"], (min(xs), min(ys), max(xs), max(ys)), poly))
    return polys


def in_ring(x, y, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-15) + xi:
            inside = not inside
        j = i
    return inside


def nta_of(lng, lat, polys):
    for name, boro, (x0, y0, x1, y1), poly in polys:
        if x0 <= lng <= x1 and y0 <= lat <= y1 and in_ring(lng, lat, poly[0]) \
                and not any(in_ring(lng, lat, h) for h in poly[1:]):
            return name
    return None


def meters(a_lat, a_lng, b_lat, b_lng):
    r = 6371000
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def load_stations():
    rows = json.loads(fetch("https://data.ny.gov/resource/39hk-dx4f.json?$limit=1000", cache=True))
    by_complex = {}
    for r in rows:
        c = r.get("complex_id") or r["station_id"]
        s = by_complex.setdefault(c, {"name": r["stop_name"], "routes": set(), "lat": float(r["gtfs_latitude"]),
                                      "lng": float(r["gtfs_longitude"])})
        s["routes"].update((r.get("daytime_routes") or "").split())
    return [{**s, "routes": " ".join(sorted(s["routes"], key=lambda x: (len(x), x)))} for s in by_complex.values()]


def nearby(lat, lng, stations, n=3):
    ds = sorted(((meters(lat, lng, s["lat"], s["lng"]), s) for s in stations), key=lambda t: t[0])[:n]
    # walking ≈ straight line × 1.3 at 80 m/min
    return [{"name": s["name"], "routes": s["routes"], "walk_min": max(1, round(d * 1.3 / 80))} for d, s in ds]


# ---------------------------------------------------------------- PLUTO (locate + building facts)
PLUTO_FIELDS = "bbl,borough,block,lot,address,zipcode,latitude,longitude,bldgclass,yearbuilt,numfloors,unitsres,landuse"


def pluto_blocks(pairs):
    """pairs: {(boro_code, block)} -> {(boro, block): [rows]}"""
    out = defaultdict(list)
    boro_code = {"1": "MN", "3": "BK"}
    by_boro = defaultdict(set)
    for b, blk in pairs:
        by_boro[b].add(str(int(blk)))
    for b, blocks in by_boro.items():
        for ch in chunks(sorted(blocks), 150):
            rows = soql("64uk-42ks", select=PLUTO_FIELDS,
                        where=f"borough='{boro_code[b]}' and block in({','.join(ch)})")
            for r in rows:
                out[(b, str(int(float(r["block"]))))].append(r)
    return out


def locate(boro, block, lot, street, pluto):
    """Best PLUTO row for a lot. Condo unit lots (1001-6999) are not in PLUTO: use the building's billing lot."""
    rows = pluto.get((boro, str(int(block))), [])
    if not rows:
        return None
    lot = int(lot)
    exact = [r for r in rows if int(float(r["lot"])) == lot]
    if exact and exact[0].get("latitude"):
        return exact[0]
    st = (street or "").upper().split()
    def score(r):
        addr = (r.get("address") or "").upper()
        s = 0
        if int(float(r["lot"])) >= 7501: s += 2          # condo billing lot
        if st and all(w in addr for w in st[-2:]): s += 3
        return s
    cands = sorted((r for r in rows if r.get("latitude")), key=score, reverse=True)
    return cands[0] if cands else None


# ---------------------------------------------------------------- sources
def condo_liens():
    log("condo liens: ACRIS LOCC since", LIEN_SINCE)
    master = soql("bnx9-e6tj", select="document_id,doc_type,recorded_datetime,document_date,document_amt,recorded_borough",
                  where=f"doc_type in('LOCC','TOLCC') and recorded_borough in('1','3') and recorded_datetime>='{LIEN_SINCE}'")
    ids = [m["document_id"] for m in master]
    log("  docs:", len(ids))
    legals = []
    with ThreadPoolExecutor(6) as ex:
        for rows in ex.map(lambda ch: soql("8h5j-fqxa", select="document_id,borough,block,lot,street_number,street_name,unit",
                                          where=f"document_id in({qlist(ch)})"), chunks(ids, 150)):
            legals += rows
    parties = []
    lien_ids = [m["document_id"] for m in master if m["doc_type"] == "LOCC"]
    with ThreadPoolExecutor(6) as ex:
        for rows in ex.map(lambda ch: soql("636b-3b5g", select="document_id,party_type,name,address_1,address_2,city,state,zip",
                                          where=f"document_id in({qlist(ch)})"), chunks(lien_ids, 150)):
            parties += rows
    meta = {m["document_id"]: m for m in master}
    names = defaultdict(lambda: {"1": [], "2": []})
    debtor_mail = defaultdict(list)
    for p in parties:
        names[p["document_id"]].setdefault(p["party_type"], []).append(p["name"])
        if p["party_type"] == "1" and mail_line(p):
            debtor_mail[p["document_id"]].append({"name": p["name"], "address": mail_line(p)})

    latest_lien, latest_term = {}, {}
    for l in legals:
        m = meta.get(l["document_id"])
        if not m:
            continue
        bbl = (l["borough"], str(int(l["block"])), str(int(l["lot"])))
        rec = m["recorded_datetime"][:10]
        if m["doc_type"] == "TOLCC":
            latest_term[bbl] = max(latest_term.get(bbl, ""), rec)
        elif rec > latest_lien.get(bbl, ({},))[0].get("recorded", "") if bbl in latest_lien else True:
            latest_lien[bbl] = ({"recorded": rec, "doc": l["document_id"], "amount": num(m.get("document_amt")),
                                 "street": f'{l.get("street_number","")} {l.get("street_name","")}'.strip(),
                                 "unit": l.get("unit") or ""}, None)
    out = []
    for bbl, (lien, _) in latest_lien.items():
        if latest_term.get(bbl, "") >= lien["recorded"]:
            continue  # paid off / terminated since
        n = names[lien["doc"]]
        out.append({"boro": bbl[0], "block": bbl[1], "lot": bbl[2], "street": lien["street"], "unit": lien["unit"],
                    "signal": "condo_lien", "date": lien["recorded"],
                    "detail": {"Recorded": lien["recorded"],
                               "Lien amount": lien["amount"] if lien["amount"] else None,
                               "Unit owner (debtor)": "; ".join(dict.fromkeys(n.get("1", []))) or None,
                               "Filed by": "; ".join(dict.fromkeys(n.get("2", []))) or None},
                    "doc_id": lien["doc"],
                    "mail": [dict(m, source=f"Condo lien, {lien['recorded'][:4]}") for m in debtor_mail[lien["doc"]]]})
    log("  open liens (not terminated):", len(out))
    return out


def tax_liens():
    log("tax lien sale: final sale list")
    rows = soql("9rz4-mjek", where="cycle='Final Sale' and borough in('1','3')", order="month DESC")
    seen, out = set(), []
    for r in rows:
        cls = r.get("building_class", "")
        if not TAX_CLASSES.match(cls):
            continue
        key = (r["borough"], str(int(r["block"])), str(int(r["lot"])))
        if key in seen:
            continue
        seen.add(key)
        out.append({"boro": key[0], "block": key[1], "lot": key[2],
                    "street": f'{r.get("house_number","")} {r.get("street_name","")}'.strip(), "unit": "",
                    "signal": "tax_lien", "date": r["month"][:10],
                    "detail": {"Lien sale": "Final sale " + r["month"][:7],
                               "Water/sewer debt only": "Yes" if r.get("water_debt_only") == "Y" else "No",
                               "Building class": cls}})
    log("  residential lots:", len(out))
    return out


def civilview_text(s):
    s = re.sub(r"<script.*?</script>", "", s, flags=re.S)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", s)))


def hoboken_sales(stations):
    log("hudson sheriff sales (Hoboken)")
    page = fetch_cv("https://salesweb.civilview.com/Sales/SalesSearch?countyId=10")
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        if not re.search(r"HOBOKEN", row, re.I):
            continue
        pid = re.search(r"PropertyId=(\d+)", row)
        cells = [html.unescape(re.sub(r"<[^>]+>", " ", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        cells = [re.sub(r"\s+", " ", c) for c in cells]
        if not pid or len(cells) < 6:
            continue
        sheriff, sale_date, address, plaintiff, defendant = cells[1:6]
        det = civilview_text(fetch_cv(f"https://salesweb.civilview.com/Sales/SaleDetails?PropertyId={pid.group(1)}"))
        def field(label):
            m = re.search(re.escape(label) + r"\s*\|[\s|]*([^|]+)", det)
            return m.group(1).strip() if m else None
        desc = field("Description:") or ""
        upset = re.search(r"UPSET BID AMOUNT:\s*\$([\d,\.]+)", desc)
        occ = re.search(r"OCCUPANCY STATUS:\s*([A-Z ]+?)(?:\s\d|\s[A-Z]+:|$)", desc)
        hist = re.findall(r"\|\s*([A-Za-z][A-Za-z \-:]+?)\s*\|[\s|]*(\d{1,2}/\d{1,2}/\d{4})", det.split("Status History")[-1])
        m = re.match(r"(.*?)\s+HOBOKEN", address, re.I)
        street = m.group(1) if m else address
        geo = census_geocode(street + ", Hoboken, NJ 07030")
        rec = {"boro": "NJ", "street": street, "unit": "", "signal": "sheriff_sale",
               "date": datetime.strptime(sale_date, "%m/%d/%Y").date().isoformat(),
               "address": street.title() + ", Hoboken", "neighborhood": "Hoboken", "borough": "Hoboken",
               "lat": geo[0] if geo else None, "lng": geo[1] if geo else None,
               "detail": {"Sheriff sale date": sale_date, "Sheriff #": sheriff, "Court case": field("Court Case #:"),
                          "Plaintiff (lender)": plaintiff, "Defendant (owner)": defendant,
                          "Judgment": field("Judgment:"), "Upset bid": ("$" + upset.group(1)) if upset else field("Good Faith Upset*:"),
                          "Occupancy": occ.group(1).title() if occ else None,
                          "Plaintiff's attorney": field("Attorney:"), "Attorney phone": field("Attorney Phone:"),
                          "Times adjourned": sum(1 for s, _ in hist if "Adjourn" in s) or None,
                          "Sale details": f"https://salesweb.civilview.com/Sales/SaleDetails?PropertyId={pid.group(1)}"}}
        if geo:
            rec["transit"] = nearby(geo[0], geo[1], HOBOKEN_STATIONS)
        out.append(rec)
    log("  Hoboken sales:", len(out))
    return out


def census_geocode(addr):
    url = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?" + urllib.parse.urlencode(
        {"address": addr, "benchmark": "Public_AR_Current", "format": "json"})
    try:
        m = json.loads(fetch(url, cache=True))["result"]["addressMatches"]
        if m:
            return m[0]["coordinates"]["y"], m[0]["coordinates"]["x"]
    except Exception:  # noqa: BLE001
        pass
    return None


def nyc_geocode(addr):
    url = "https://geosearch.planninglabs.nyc/v2/search?" + urllib.parse.urlencode({"text": addr, "size": 1})
    try:
        f = json.loads(fetch(url, cache=True))["features"]
        if f:
            p = f[0]["properties"]
            bbl = (((p.get("addendum") or {}).get("pad") or {}).get("bbl")) or ""
            lng, lat = f[0]["geometry"]["coordinates"]
            return {"lat": lat, "lng": lng, "bbl": bbl, "label": p.get("label")}
    except Exception:  # noqa: BLE001
        pass
    return None


def imported():
    """imports/*.csv from PropertyShark, PropStream, NYSCEF notes... any CSV with an address column."""
    files = sorted(glob.glob(os.path.join(ROOT, "imports", "*.csv")))
    out = []
    def pick(row, *names):
        for k, v in row.items():
            if k and any(n in k.lower() for n in names) and (v or "").strip():
                return v.strip()
        return None
    for path in files:
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                addr = pick(row, "address", "property", "street")
                if not addr:
                    continue
                city = pick(row, "borough", "city", "county") or ""
                unit = pick(row, "unit", "apt") or ""
                full = addr if re.search(r"brooklyn|new york|manhattan|hoboken", addr, re.I) else f"{addr}, {city}"
                if re.search(r"hoboken", full, re.I):
                    geo = census_geocode(full)
                    g = {"lat": geo[0], "lng": geo[1], "bbl": ""} if geo else None
                else:
                    g = nyc_geocode(full)
                rec = {"signal": "lis_pendens", "street": addr, "keep_address": True, "unit": unit, "source_file": os.path.basename(path),
                       "date": normalize_date(pick(row, "filed", "date", "recorded")),
                       "detail": {"Filed": pick(row, "filed", "date", "recorded"),
                                  "Plaintiff (lender)": pick(row, "plaintiff", "lender"),
                                  "Defendant (owner)": pick(row, "defendant", "owner"),
                                  "Index #": pick(row, "index", "case"),
                                  "Amount": pick(row, "amount", "mortgage", "debt"),
                                  "Imported from": os.path.basename(path)}}
                if g:
                    rec.update({"lat": g["lat"], "lng": g["lng"]})
                    if len(g["bbl"]) == 10:
                        rec.update({"boro": g["bbl"][0], "block": str(int(g["bbl"][1:6])), "lot": str(int(g["bbl"][6:]))})
                    elif re.search(r"hoboken", full, re.I):
                        rec.update({"boro": "NJ", "neighborhood": "Hoboken", "borough": "Hoboken",
                                    "address": addr.title() + ", Hoboken"})
                out.append(rec)
    log("imported lis pendens rows:", len(out), "from", len(files), "file(s)")
    return out


def normalize_date(s):
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s.strip()[:19], fmt).date().isoformat()
        except ValueError:
            pass
    return None


# ---------------------------------------------------------------- enrichment
def enrich_nyc(recs, polys, stations):
    blocks = {(r["boro"], r["block"]) for r in recs if r.get("boro") in ("1", "3")}
    log("PLUTO for", len(blocks), "blocks")
    pluto = pluto_blocks(blocks)
    kept = []
    for r in recs:
        if r.get("boro") not in ("1", "3"):
            continue
        p = locate(r["boro"], r["block"], r["lot"], r.get("street"), pluto)
        lat = r.get("lat") or (float(p["latitude"]) if p and p.get("latitude") else None)
        lng = r.get("lng") or (float(p["longitude"]) if p and p.get("longitude") else None)
        if lat is None:
            continue
        nta = nta_of(lng, lat, polys)
        if nta not in TARGET:
            continue
        r.update({"lat": lat, "lng": lng, "nta": nta, "neighborhood": TARGET[nta], "borough": BORO[r["boro"]],
                  "building": {"Address": p.get("address") if p else None, "Zip": p.get("zipcode") if p else None,
                               "Year built": int(float(p["yearbuilt"])) if p and num(p.get("yearbuilt")) else None,
                               "Floors": int(float(p["numfloors"])) if p and num(p.get("numfloors")) else None,
                               "Homes in building": int(float(p["unitsres"])) if p and num(p.get("unitsres")) else None,
                               "Building class": p.get("bldgclass") if p else None},
                  "billing_bbl": (p["bbl"].split(".")[0] if p else None)})
        kept.append(r)
    log("in target neighborhoods:", len(kept))

    # DOF valuation (unit-level, includes apt #, sqft, owner)
    keyset = defaultdict(set)
    for r in kept:
        keyset[(r["boro"], r["block"])].add(r["lot"])
    val = {}
    def val_q(item):
        (b, blk), lots = item
        return soql("8y4t-faws", select="boro,block,lot,curmkttot,bldg_class,owner,gross_sqft,aptno,units,yrbuilt,housenum_lo,street_name,zip_code",
                    where=f"year='2027' and boro='{b}' and block='{blk}' and lot in({qlist(lots)})")
    with ThreadPoolExecutor(6) as ex:
        for rows in ex.map(val_q, keyset.items()):
            for v in rows:
                val[(v["boro"], str(int(v["block"])), str(int(v["lot"])))] = v
    log("DOF valuation rows:", len(val))

    # Sales: unit's own past sales + building/block comps (2023 → now)
    sales = defaultdict(list)
    def sales_q(item):
        (b, blk), _ = item
        a = soql("w2pb-icbu", select="block,lot,bbl,address,apartment_number,sale_price,sale_date,gross_square_feet,building_class_at_time_of",
                 where=f"borough='{b}' and block='{blk}' and sale_date>='2023-01-01' and sale_price>'100000'")
        c = soql("usep-8jbt", select="block,lot,address,sale_price,sale_date,building_class_at_time_of",
                 where=f"borough='{b}' and block='{blk}' and sale_price>'100000'")
        return b, blk, a + c
    with ThreadPoolExecutor(6) as ex:
        for b, blk, rows in ex.map(sales_q, keyset.items()):
            seen = set()
            for s in rows:
                k = (s.get("lot"), s.get("sale_date"), s.get("sale_price"))
                if k in seen:
                    continue
                seen.add(k)
                sales[(b, blk)].append(s)

    # size + apartment number for every lot that sold on these blocks (for $/sq ft and same-layout units)
    sold_lots = defaultdict(set)
    for (b, blk), rows in sales.items():
        for x in rows:
            if num(x.get("lot")):
                sold_lots[(b, blk)].add(str(int(float(x["lot"]))))
    def sold_q(item):
        (b, blk), lots = item
        out = []
        for ch in chunks(sorted(lots), 200):
            out += soql("8y4t-faws", select="boro,block,lot,gross_sqft,aptno", where=f"year='2027' and boro='{b}' and block='{blk}' and lot in({qlist(ch)})")
        return out
    with ThreadPoolExecutor(6) as ex:
        for rows in ex.map(sold_q, sold_lots.items()):
            for v in rows:
                val.setdefault((v["boro"], str(int(v["block"])), str(int(v["lot"]))), v)

    # ACRIS: mortgages + last deed on the exact lot
    acris = defaultdict(list)
    def acris_q(item):
        (b, blk), lots = item
        legs = soql("8h5j-fqxa", select="document_id,lot", where=f"borough='{b}' and block='{blk}' and lot in({','.join(lots)})")
        ids = {l["document_id"]: str(int(l["lot"])) for l in legs}
        docs = []
        for ch in chunks(ids, 150):
            docs += soql("bnx9-e6tj", select="document_id,doc_type,document_amt,recorded_datetime",
                         where=f"document_id in({qlist(ch)}) and doc_type in('DEED','MTGE','M&CON','AGMT','SAT','DEEDO')")
        return b, blk, [(ids[d["document_id"]], d) for d in docs]
    with ThreadPoolExecutor(6) as ex:
        for b, blk, rows in ex.map(acris_q, keyset.items()):
            for lot, d in rows:
                acris[(b, blk, lot)].append(d)

    homes = []
    for r in kept:
        k = (r["boro"], r["block"], r["lot"])
        v = val.get(k, {})
        ucls = v.get("bldg_class") or ""
        if ucls.startswith("R") and ucls not in RES_CONDO:
            continue  # retail / parking / storage / office condo units
        homes.append(r)
        unit = r.get("unit") or v.get("aptno") or ""
        r["unit"] = unit
        unit_street = f'{v.get("housenum_lo") or ""} {v.get("street_name") or ""}'.strip() if v.get("street_name") else ""
        street = (r.get("street") if r.pop("keep_address", False) else None) or unit_street or r["building"]["Address"] or r.get("street") or ""
        r["address"] = (street.title() + (f", #{unit}" if unit else "")).strip(", ")
        r["owner"] = v.get("owner") or r["detail"].get("Unit owner (debtor)")
        r["home"] = {"Type": kind(v.get("bldg_class") or r["building"]["Building class"]),
                     "Size (sq ft)": int(num(v.get("gross_sqft"))) if num(v.get("gross_sqft")) else None,
                     "City market value": int(num(v.get("curmkttot"))) if num(v.get("curmkttot")) else None,
                     "Unit": unit or None}
        # sales
        blk_sales = sales.get((r["boro"], r["block"]), [])
        own = sorted((s for s in blk_sales if str(int(float(s["lot"]))) == r["lot"]), key=lambda s: s["sale_date"], reverse=True)
        same_bldg = [s for s in blk_sales if r.get("billing_bbl") and s.get("bbl", "").split(".")[0] == r["billing_bbl"]] \
            or [s for s in blk_sales if street and street.upper().split(",")[0] in (s.get("address") or "").upper()]
        comps = sorted(same_bldg or blk_sales, key=lambda s: s["sale_date"], reverse=True)
        prices = [num(s["sale_price"]) for s in comps if num(s["sale_price"])]
        r["sales"] = {"last_sale": {"price": num(own[0]["sale_price"]), "date": own[0]["sale_date"][:10]} if own else None,
                      "comps_scope": "this building" if same_bldg else "this block",
                      "comps_count": len(prices), "comps_median": statistics.median(prices) if prices else None,
                      "comps": [{"address": (s.get("address") or "").title(), "price": num(s["sale_price"]),
                                 "date": s["sale_date"][:10], "sqft": num(s.get("gross_square_feet"))} for s in comps[:6]]}
        # mortgages since the last deed
        docs = sorted(acris.get(k, []), key=lambda d: d["recorded_datetime"])
        deeds = [d for d in docs if d["doc_type"] in ("DEED", "DEEDO") and num(d.get("document_amt"))]
        last_deed = deeds[-1] if deeds else None
        since = last_deed["recorded_datetime"] if last_deed else ""
        mtg = [d for d in docs if d["doc_type"] in ("MTGE", "M&CON", "AGMT") and d["recorded_datetime"] >= since and num(d.get("document_amt"))]
        r["debt"] = {"last_deed": {"price": num(last_deed["document_amt"]), "date": last_deed["recorded_datetime"][:10]} if last_deed else None,
                     "latest_mortgage": {"amount": num(mtg[-1]["document_amt"]), "date": mtg[-1]["recorded_datetime"][:10]} if mtg else None,
                     "mortgages_since_purchase": len(mtg)}
        r["_deed_doc"] = last_deed["document_id"] if last_deed else None
        r["sales"]["own"] = [{"price": num(s["sale_price"]), "date": s["sale_date"][:10]} for s in own[:6]]
        r["transit"] = nearby(r["lat"], r["lng"], stations)
        r["links"] = links(r)
        r["unit_links"] = unit_links(r, street)
        r["unit_info"] = unit_info(r, sorted(same_bldg, key=lambda x: x["sale_date"], reverse=True), val, street)
        owner = (r["owner"] or "").upper()
        r["owner_kind"] = "Company" if re.search(r"\b(LLC|L\.L\.C|INC|CORP|LP|TRUST|ASSOC|HOLDINGS|REALTY|PROPERT|MANAGEMENT|BANK|CONDOMINIUM|SPONSOR)\b", owner) else ("Person" if owner else None)
    # mailing address on the most recent deed (the buyer's address when they bought)
    deed_ids = [r["_deed_doc"] for r in homes if r.get("_deed_doc")]
    grantee = defaultdict(list)
    with ThreadPoolExecutor(6) as ex:
        for rows in ex.map(lambda ch: soql("636b-3b5g", select="document_id,party_type,name,address_1,address_2,city,state,zip",
                                          where=f"party_type='2' and document_id in({qlist(ch)})"), chunks(deed_ids, 150)):
            for p in rows:
                if mail_line(p):
                    grantee[p["document_id"]].append({"name": p["name"], "address": mail_line(p)})
    for r in homes:
        deed = r.pop("_deed_doc", None)
        year = (r["debt"]["last_deed"] or {}).get("date", "")[:4]
        mails = [dict(m, source=f"Deed, {year}") for m in grantee.get(deed, [])] + r.get("mail", [])
        seen, r["mail"] = set(), []
        for m in mails:
            k = re.sub(r"\W", "", m["address"].lower())
            if k not in seen:
                seen.add(k); r["mail"].append(m)
    return homes


def unit_parts(unit):
    """'22G' -> (22, 'G'); '403' -> (4, '03'); 'PH2' -> (None, None)."""
    u = (unit or "").upper().replace(" ", "").lstrip("#")
    m = re.match(r"^(\d{1,2})([A-Z]{1,2})$", u)
    if m:
        return int(m.group(1)), m.group(2)
    m = re.match(r"^(\d{1,2})(\d{2})$", u)
    if m:
        return int(m.group(1)), m.group(2)
    return None, None


def beds_guess(sqft):
    if not sqft: return None
    for cap, label in ((550, "studio"), (850, "1 bedroom"), (1250, "2 bedrooms"), (1800, "3 bedrooms")):
        if sqft < cap: return label
    return "4+ bedrooms"


def unit_info(r, comps, val, street):
    """Facts about this exact home, whether or not it has ever been listed."""
    sqft = r["home"].get("Size (sq ft)")
    condo = r["home"].get("Type") == "Condo unit"
    floor, line = unit_parts(r.get("unit"))
    sold = []
    for c in comps:
        lot = str(int(float(c["lot"]))) if num(c.get("lot")) is not None else None
        v = val.get((r["boro"], r["block"], lot), {}) if lot else {}
        apt = (v.get("aptno") or c.get("apartment_number") or "").strip()
        if not apt and "," in (c.get("address") or ""):
            apt = c["address"].rsplit(",", 1)[1].strip()
        sold.append({"unit": apt, "price": num(c["sale_price"]), "date": c["sale_date"][:10], "sqft": num(v.get("gross_sqft")) or None})
    ppsf = [x["price"] / x["sqft"] for x in sold if x["price"] and x["sqft"] and x["sqft"] > 250]
    med = statistics.median(ppsf) if len(ppsf) >= 2 else None
    me = (r.get("unit") or "").upper()
    link = lambda x: "https://www.google.com/search?q=" + urllib.parse.quote_plus(
        f"{street.title()} #{x['unit']} {r.get('borough', '')} site:streeteasy.com")
    same, seen = [], set()
    if line:
        for x in sold:
            f2, l2 = unit_parts(x["unit"])
            if l2 == line and x["unit"].upper() != me and x["unit"].upper() not in seen:
                seen.add(x["unit"].upper())
                same.append(dict(x, floor=f2, link=link(x)))
    # equivalent units: any line, within 12% of this home's size
    similar = []
    if condo and sqft:
        near = sorted((x for x in sold if x["unit"] and x["sqft"] and abs(x["sqft"] - sqft) / sqft <= 0.12
                       and x["unit"].upper() != me), key=lambda x: abs(x["sqft"] - sqft))
        for x in near:
            if x["unit"].upper() in seen:
                continue
            seen.add(x["unit"].upper())
            similar.append(dict(x, floor=unit_parts(x["unit"])[0], link=link(x)))
    return {"floor": floor if condo else None, "line": line if condo else None,
            "floors": r["building"].get("Floors"), "beds_guess": beds_guess(sqft) if condo else None,
            "ppsf": round(med) if med else None, "est_value": round(sqft * med, -3) if (med and sqft and condo) else None,
            "same_line": same[:4], "similar": similar[:4]}


def unit_links(r, street):
    """Past listings (with photos) for this exact unit: opened by you in your browser."""
    unit = r.get("unit") or ""
    addr = f"{street.title()} {('#' + unit) if unit else ''}".strip()
    q = lambda s: urllib.parse.quote_plus(s)
    where = f"{addr} {r.get('borough', '')}"
    return {"StreetEasy listing history": "https://www.google.com/search?q=" + q(where + " site:streeteasy.com"),
            "Zillow": "https://www.zillow.com/homes/" + q(where + ", NY") + "_rb/",
            "Google Images": "https://www.google.com/search?tbm=isch&q=" + q(where)}


def kind(cls):
    cls = cls or ""
    if cls.startswith("R"): return "Condo unit"
    if cls.startswith("A"): return "1-family house"
    if cls.startswith("B"): return "2-family house"
    if cls in ("C0",): return "3-family house"
    if cls.startswith("C"): return "Small walk-up"
    if cls.startswith("S"): return "Mixed-use house"
    if cls in ("D4", "C6", "C8", "D0"): return "Co-op building"
    if cls.startswith("D"): return "Elevator building"
    return cls or None


def links(r):
    bbl = f'{r["boro"]}{int(r["block"]):05d}{int(r["lot"]):04d}'
    q = urllib.parse.quote(f'{r.get("building", {}).get("Address") or r.get("street")}, {r["borough"]}, NY')
    out = {"ACRIS records": f"https://a836-acris.nyc.gov/bblsearch/bblsearch.asp?borough={r['boro']}&block={r['block']}&lot={r['lot']}",
           "ZoLa (zoning & lot)": f"https://zola.planning.nyc.gov/l/lot/{r['boro']}/{r['block']}/{r['lot']}",
           "PropertyShark": f"https://www.propertyshark.com/mason/Property-Search/?searchtext={q}",
           "StreetEasy": f"https://streeteasy.com/search?search={q}",
           "Google Maps": f"https://www.google.com/maps/search/?api=1&query={r['lat']},{r['lng']}",
           "DOF property tax bills": f"https://a836-pts-access.nyc.gov/care/search/commonsearch.aspx?mode=persprop&bbl={bbl}"}
    if r.get("doc_id"):
        out["Lien document (ACRIS)"] = f"https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id={r['doc_id']}"
    return out


# ---------------------------------------------------------------- main
def finish_nj(r):
    r.setdefault("transit", nearby(r["lat"], r["lng"], HOBOKEN_STATIONS) if r.get("lat") else [])
    r.setdefault("links", {"Google Maps": f"https://www.google.com/maps/search/?api=1&query={r['lat']},{r['lng']}" if r.get("lat") else
                           "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(r["address"])})
    street = re.sub(r",\s*Hoboken$", "", r["address"])
    r.setdefault("unit_links", unit_links({"borough": "Hoboken NJ"}, street))
    return r


def merge(recs):
    """One record per lot; several signals on the same lot stack up."""
    merged = {}
    for r in recs:
        sigs = r.pop("signals", None) or [{"type": r.pop("signal"), "date": r.get("date"), "detail": r.pop("detail")}]
        key = (r.get("boro"), str(r.get("block")), str(r.get("lot"))) if r.get("block") else ("addr", r["address"].lower())
        if key in merged:
            merged[key]["signals"] += sigs
        else:
            r["signals"] = sigs
            merged[key] = r
    out = list(merged.values())
    for i, r in enumerate(out):
        r["id"] = i
        r["signals"].sort(key=lambda s: s.get("date") or "", reverse=True)
        r["date"] = r["signals"][0].get("date")
        for k in ("doc_id", "street", "billing_bbl", "nta"):
            r.pop(k, None)
    return out


def write(out):
    data = {"built": datetime.now().isoformat(timespec="minutes"), "lien_since": LIEN_SINCE,
            "neighborhoods": sorted(set(TARGET.values())) + ["Hoboken"], "records": out}
    with open(os.path.join(ROOT, "data.js"), "w") as f:
        f.write("window.DEALS = " + json.dumps(data, separators=(",", ":"), default=str) + ";\n")
    log(f"wrote data.js: {len(out)} properties")


def add_imports(polys, stations):
    imp = imported()
    recs = enrich_nyc([r for r in imp if r.get("boro") in ("1", "3")], polys, stations)
    recs += [finish_nj(r) for r in imp if r.get("boro") == "NJ" and r.get("lat")]
    return recs, len(imp)


def imports_only():
    """Fast path: keep everything already built, redo only imports/*.csv."""
    text = open(os.path.join(ROOT, "data.js")).read()
    old = json.loads(text[text.index("=") + 1:].strip().rstrip(";"))["records"]
    keep = []
    for r in old:
        r["signals"] = [s for s in r["signals"] if s["type"] != "lis_pendens"]
        if r["signals"]:
            keep.append(r)
    new, n = add_imports(load_ntas(), load_stations())
    write(merge(keep + new))
    log(f"lis pendens: {n} row(s) imported, {len(new)} in your neighborhoods")


def main():
    if "--imports-only" in sys.argv:
        return imports_only()
    polys = load_ntas()
    stations = load_stations()
    recs = enrich_nyc(condo_liens() + tax_liens(), polys, stations)
    recs += [finish_nj(r) for r in hoboken_sales(stations) if r.get("lat")]
    new, _ = add_imports(polys, stations)
    write(merge(recs + new))


if __name__ == "__main__":
    main()
