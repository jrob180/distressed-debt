#!/usr/bin/env python3
"""
Finds every quoted fact on the scanned page it came from, so the site can show the page with the words highlighted.
Reads pages locally with macOS text recognition; nothing is uploaded. A quote that can't be found on the page is marked unverified.
Writes notes_cites.json and cites/<document>-p<N>.jpg
"""
import json, os, re, subprocess
from concurrent.futures import ThreadPoolExecutor

import notes as N

OUT = os.path.join(N.ROOT, "cites")
PAGES = os.path.join(N.CACHE, "pages")
TOOL = os.path.join(N.ROOT, ".cache", "pages")
os.makedirs(OUT, exist_ok=True)


def tool():
    src = os.path.join(N.ROOT, "tools", "pages.swift")
    if not os.path.exists(TOOL) or os.path.getmtime(TOOL) < os.path.getmtime(src):
        subprocess.run(["swiftc", "-O", src, "-o", TOOL], check=True, capture_output=True)


def pages(pdf, wanted):
    """Text lines with positions for some pages of a PDF; kept once read."""
    d = os.path.join(PAGES, os.path.splitext(os.path.basename(pdf))[0])
    os.makedirs(d, exist_ok=True)
    need = [n for n in wanted if n > 0 and not os.path.exists(f"{d}/p{n}.json")]
    if need:
        subprocess.run([TOOL, pdf, d, ",".join(map(str, need))], capture_output=True, timeout=180)
    return {n: N.load(f"{d}/p{n}.json", []) for n in wanted if os.path.exists(f"{d}/p{n}.json")}, d


def toks(s):
    return re.findall(r"[a-z0-9]+", re.sub(r"(?<=\d)[,.](?=\d)", "", s.lower()))


def key(t):
    """Forgive the usual scanning mix-ups."""
    return t.translate(str.maketrans("oilsb", "01158"))


def find(lines, quote):
    want = [key(t) for t in toks(quote)]
    if not want or not lines:
        return 0, []
    lines = sorted(lines, key=lambda l: (round(l["y"], 2), l["x"]))
    have = [[key(t) for t in toks(l["t"])] for l in lines]
    ws, best = set(want), (0, [])
    for i in range(len(lines)):
        got, used = set(), []
        for j in range(i, min(i + 9, len(lines))):
            hit = ws & set(have[j])
            if len(hit) >= max(1, 0.3 * len(set(have[j]))) or (hit and any(len(h) > 3 for h in hit)):
                got |= hit
                used.append(j)
            s = len(got) / len(ws) - 0.012 * len(used)
            if s > best[0]:
                best = (s, list(used))
    return best[0], [lines[j] for j in best[1]]


def numbers(s):
    return {x for x in (re.sub(r"\D", "", re.sub(r"\.00\b", "", m)) for m in re.findall(r"\$?\d[\d,]*(?:\.\d+)?", s)) if len(x) >= 2}


def cite(pdf, page, quote, value=None):
    """-> {img, boxes, page, quote, ok} or None"""
    p = page if isinstance(page, int) and page > 0 else 1
    for group in ([p], [p - 1, p + 1], [n for n in range(1, 7) if abs(n - p) > 1], [n for n in range(7, 25) if abs(n - p) > 1], [n for n in range(25, 61) if abs(n - p) > 1]):
        got, d = pages(pdf, group)
        scored = [(find(ls, quote), n) for n, ls in got.items()]
        if scored:
            (s, hit), n = max(scored, key=lambda t: t[0][0])
            if s >= 0.72:
                text = " ".join(l["t"] for l in hit)
                # A figure has to be on the page too, not just the words around it.
                nums_ok = True
                if isinstance(value, (int, float)) and value >= 1000:
                    nums_ok = str(int(value)) in {re.sub(r"^0+", "", x) for x in numbers(text)} or str(int(value)) in re.sub(r"[^\d]", "", text)
                name = f"{os.path.splitext(os.path.basename(pdf))[0]}-p{n}.jpg"
                dst = os.path.join(OUT, name)
                if not os.path.exists(dst):
                    try:
                        os.link(f"{d}/p{n}.jpg", dst)
                    except FileExistsError:
                        pass
                return {"img": "cites/" + name, "page": n, "quote": quote, "ok": nums_ok, "boxes": [[round(l[k], 4) for k in "xywh"] for l in hit]}
    # Usually the clerk's UNCERTIFIED COPY stamp covers the line: show the page Claude cited, unhighlighted and marked for checking.
    got, d = pages(pdf, [p])
    if p in got and os.path.exists(f"{d}/p{p}.jpg"):
        name = f"{os.path.splitext(os.path.basename(pdf))[0]}-p{p}.jpg"
        try:
            os.link(f"{d}/p{p}.jpg", os.path.join(OUT, name))
        except FileExistsError:
            pass
        return {"img": "cites/" + name, "page": p, "quote": quote, "ok": False, "nohit": True, "boxes": []}
    return None


def amount_cite(pdf, amount):
    """The recorder's index gives an amount: find it written in the mortgage itself."""
    want = str(int(amount))
    got, d = pages(pdf, [1, 2, 3, 4])
    for n in sorted(got):
        for l in got[n]:
            if want in {re.sub(r"\D", "", re.sub(r"\.\d\d$", "", m.rstrip("."))) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", l["t"])}:
                name = f"{os.path.splitext(os.path.basename(pdf))[0]}-p{n}.jpg"
                if not os.path.exists(os.path.join(OUT, name)):
                    try:
                        os.link(f"{d}/p{n}.jpg", os.path.join(OUT, name))
                    except FileExistsError:
                        pass
                return {"img": "cites/" + name, "page": n, "quote": l["t"], "ok": True, "boxes": [[round(l[k], 4) for k in "xywh"]]}
    return None


def value(rd, f):
    m = re.match(r"loan(\d+)_(\w+)$", f)
    if not m:
        return rd.get(f)
    ls = rd.get("loans") or []
    return ls[int(m[1]) - 1].get(m[2]) if int(m[1]) <= len(ls) else None


def main():
    tool()
    loans, filings, old, out = N.all_loans(), N.all_filings(), N.load(os.path.join(N.ROOT, "notes_cites.json"), {}), {}
    rec = os.path.join(N.CACHE, "recorded")
    jobs = []
    for cid, L in loans.items():
        p, rd = L.get("pick"), N.reading(L)
        for f, c in (rd.get("cites") or {}).items():
            pdf = L.get("pdf") or os.path.join(rec, re.sub(r"\D", "", str((c or {}).get("doc") or "")) + ".pdf")
            if L.get("pdf"):
                if c and c.get("quote") and os.path.exists(pdf):
                    jobs.append((cid, f, pdf, c.get("page"), c["quote"], value(rd, f), {"source": L["source"], "url": L["url"]}))
                continue
            if c and c.get("quote") and os.path.exists(pdf):
                jobs.append((cid, f, pdf, c.get("page"), c["quote"], value(rd, f), {"source": "Recorded document " + os.path.basename(pdf)[:-4], "instrument": os.path.basename(pdf)[:-4]}))
        if p and p["amount"] >= 50000 and "loan1_original" not in (rd.get("cites") or {}) and len(rd.get("loans") or [1]) == 1:
            pdf = os.path.join(rec, p["inst"] + ".pdf")
            if os.path.exists(pdf):
                jobs.append((cid, "loan1_original", pdf, None, None, p["amount"], {"source": "Recorded mortgage " + p["inst"], "instrument": p["inst"]}))
    for cid, f in filings.items():
        pdf = os.path.join(N.FILINGS, re.sub(r"[^A-Za-z0-9_-]+", "-", cid), f.get("file") or "")
        for k, c in (f.get("cites") or {}).items():
            if c and c.get("quote") and os.path.isfile(pdf):
                jobs.append((cid, "filing_" + k, pdf, c.get("page"), c["quote"], f.get(k), {"source": "Uploaded court filing"}))

    def do(j):
        cid, f, pdf, page, quote, val, extra = j
        sig = [os.path.basename(pdf), page, quote, val]
        prev = old.get(cid, {}).get(f)
        if prev and prev.get("sig") == sig and os.path.exists(os.path.join(N.ROOT, prev["img"])):
            return cid, f, prev
        try:
            r = cite(pdf, page, quote, val) if quote else amount_cite(pdf, val)
        except Exception as e:  # noqa: BLE001
            N.log("  cite failed:", cid, f, str(e)[:120])
            r = None
        return cid, f, {**r, **extra, "sig": sig} if r else None
    miss = []
    with ThreadPoolExecutor(4) as ex:
        for cid, f, r in ex.map(do, jobs):
            if r:
                out.setdefault(cid, {})[f] = r
            else:
                miss.append((cid, f))
    N.save(os.path.join(N.ROOT, "notes_cites.json"), out)
    N.log(f"citations: {len(jobs)} quotes, {sum(c['ok'] for v in out.values() for c in v.values())} found and highlighted, {sum(not c['ok'] for v in out.values() for c in v.values())} to check by eye, {len(miss)} with no page")
    return miss


if __name__ == "__main__":
    for m in main()[:15]:
        N.log("  not found:", *m)
