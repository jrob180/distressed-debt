#!/usr/bin/env python3
"""
Serves the dashboard at http://127.0.0.1:8791 and lets the page add lis pendens.

    python3 serve.py

POST /api/import  {"csv": "<file text>", "name": "file.csv"}   saves imports/<name>
                  {"entry": {address, borough, unit, filed, plaintiff, defendant, index}}  appends imports/manual.csv
Then runs `build.py --imports-only` (seconds) and the page reloads.
Only listens on this computer (127.0.0.1).
"""
import base64, csv, html, io, json, os, re, subprocess, sys, zipfile
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
IMPORTS = os.path.join(ROOT, "imports")
PORT = int(os.environ.get("PORT", "8791"))
FIELDS = ["address", "borough", "unit", "filed", "plaintiff", "defendant", "index"]


def file_text(name, raw):
    """Text of an exported file: CSV, web page, Excel or PDF."""
    if raw[:2] == b"PK":      # .xlsx
        z = zipfile.ZipFile(io.BytesIO(raw))
        strip = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x))
        shared = [strip(x) for x in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "replace"), re.S)] if "xl/sharedStrings.xml" in z.namelist() else []
        out = []
        for n in sorted(x for x in z.namelist() if x.startswith("xl/worksheets/sheet")):
            for row in re.findall(r"<row.*?</row>", z.read(n).decode("utf-8", "replace"), re.S):
                cells = []
                for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    cells.append(shared[int(v[1])] if v and 't="s"' in attrs else html.unescape(v[1]) if v else strip(inner))
                out.append(" | ".join(cells))
        return "\n".join(out)
    if raw[:4] == b"%PDF":
        import tempfile, cites
        cites.tool()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "in.pdf")
            open(p, "wb").write(raw)
            subprocess.run([cites.TOOL, p, d, ",".join(map(str, range(1, 41)))], capture_output=True, timeout=300)
            files = sorted((f for f in os.listdir(d) if f.endswith(".json")), key=lambda f: int(re.sub(r"\D", "", f)))
            return "\n".join(l["t"] for f in files for l in sorted(json.load(open(os.path.join(d, f))), key=lambda l: (round(l["y"], 2), l["x"])))
    t = raw.decode("utf-8-sig", "replace")
    if re.search(r"<(html|table|body)", t, re.I):
        t = html.unescape(re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"</t[dh]>", " | ", re.sub(r"<(script|style).*?</\1>", "", t, flags=re.S | re.I), flags=re.I))))
    return t


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def notes_post(self):
        """Note deals: add cases (/api/notes/import) or read a complaint PDF with Claude (/api/notes/filing)."""
        import notes
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 60_000_000:
                return self.reply(413, {"error": "That file is over 40 MB."})
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/notes/filing":
                cid = re.sub(r"[^A-Za-z0-9_-]+", "-", str(body.get("id") or ""))
                pdf = base64.b64decode(body.get("pdf") or "")
                if not cid or not pdf.startswith(b"%PDF"):
                    return self.reply(400, {"error": "That isn't a PDF."})
                folder = os.path.join(notes.FILINGS, cid)
                os.makedirs(folder, exist_ok=True)
                name = datetime.now().strftime("%Y%m%d-%H%M%S.pdf")
                with open(os.path.join(folder, name), "wb") as f:
                    f.write(pdf)
                found = notes.read_filing(str(body["id"]), folder, name)
                import cites
                cites.main()
                args = ["--rescore", "--no-ai"]
            elif self.path == "/api/notes/import":
                found = None
                if body.get("text") or body.get("file"):
                    text = body.get("text") or file_text(body.get("name") or "", base64.b64decode(body["file"]))
                    if len(text.strip()) < 20:
                        return self.reply(400, {"error": "Couldn't find any text in that."})
                    rows, skipped = notes.parse_pasted(text, body.get("county") or "")
                    found = {"added": len(rows), "skipped": skipped}
                    if not rows:
                        return self.reply(400, {"error": "No commercial foreclosures found in that. Homeowner, eviction and closed cases are skipped."})
                    with open(os.path.join(notes.IMPORTS, datetime.now().strftime("%Y%m%d-%H%M%S-court.csv")), "w", newline="", encoding="utf-8") as f:
                        w = csv.DictWriter(f, fieldnames=list(rows[0]))
                        w.writeheader()
                        w.writerows(rows)
                elif body.get("csv"):
                    name = re.sub(r"[^A-Za-z0-9-]+", "-", os.path.splitext(body.get("name") or "import")[0]).strip("-") or "import"
                    with open(os.path.join(notes.IMPORTS, datetime.now().strftime("%Y%m%d-%H%M%S-") + name + ".csv"), "w", encoding="utf-8") as f:
                        f.write(body["csv"])
                else:
                    keys = ["county", "case", "plaintiff", "defendant", "address", "filed", "amount"]
                    e = {k: str((body.get("entry") or {}).get(k, "")).strip() for k in keys}
                    if not (e["defendant"] or e["address"]):
                        return self.reply(400, {"error": "Enter a borrower or an address."})
                    path = os.path.join(notes.IMPORTS, "manual.csv")
                    new = not os.path.exists(path)
                    with open(path, "a", newline="", encoding="utf-8") as f:
                        w = csv.DictWriter(f, fieldnames=keys)
                        if new:
                            w.writeheader()
                        w.writerow(e)
                args = ["--rescore"]
            else:
                return self.reply(404, {"error": "not found"})
            r = subprocess.run([sys.executable, os.path.join(ROOT, "notes.py")] + args, cwd=ROOT, capture_output=True, text=True, timeout=900)
            if r.returncode != 0:
                return self.reply(500, {"error": "Rebuild failed: " + r.stderr[-400:]})
            return self.reply(200, {"ok": True, "found": found})
        except Exception as ex:  # noqa: BLE001
            return self.reply(500, {"error": str(ex)[:400]})

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.reply(403, {"error": "Only this dashboard can do that."})
        if self.path.startswith("/api/notes/"):
            return self.notes_post()
        if self.path != "/api/import":
            return self.reply(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 20_000_000:
                return self.reply(413, {"error": "That file is over 20 MB."})
            body = json.loads(self.rfile.read(n) or b"{}")
            os.makedirs(IMPORTS, exist_ok=True)
            if body.get("csv"):
                name = re.sub(r"[^A-Za-z0-9._-]+", "-", body.get("name") or "import.csv").strip("-") or "import.csv"
                if not name.lower().endswith(".csv"):
                    name += ".csv"
                path = os.path.join(IMPORTS, datetime.now().strftime("%Y%m%d-%H%M%S-") + name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(body["csv"])
            elif body.get("entry"):
                e = {k: str(body["entry"].get(k, "")).strip() for k in FIELDS}
                if not e["address"]:
                    return self.reply(400, {"error": "Address is required."})
                path = os.path.join(IMPORTS, "manual.csv")
                new = not os.path.exists(path)
                with open(path, "a", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=FIELDS)
                    if new:
                        w.writeheader()
                    w.writerow(e)
            else:
                return self.reply(400, {"error": "Nothing to import."})
            r = subprocess.run([sys.executable, os.path.join(ROOT, "build.py"), "--imports-only"],
                               cwd=ROOT, capture_output=True, text=True, timeout=900)
            if r.returncode != 0:
                return self.reply(500, {"error": "Rebuild failed", "log": r.stderr[-3000:]})
            summary = [l for l in r.stderr.splitlines() if l.startswith("lis pendens:")]
            return self.reply(200, {"ok": True, "summary": summary[-1] if summary else "", "log": r.stderr[-1500:]})
        except Exception as ex:  # noqa: BLE001
            return self.reply(500, {"error": str(ex)})


if __name__ == "__main__":
    print(f"Distress map: http://127.0.0.1:{PORT}/", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
