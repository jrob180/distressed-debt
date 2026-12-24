#!/usr/bin/env python3
"""Miami-Dade OCS: search RPMF commercial + non-homestead, download Complaint (and Note) PDFs.

    export DADE_USER=... DADE_PASS=...
    python3 dade_ocs.py --days 14 --download

Flow (authenticated SPA APIs):
  PostSearchByFiledDate → GetMultipleCaseResult
  PostSearchByCaseID?caseID= → GetSingleCaseResult?qs=
  docket.encID → GetSDocumentByEvent?qs= → encDocInfo
  GET /ocs/api/CaseInfo/image?imagePath=encDocInfo  → PDF bytes
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

try:
    import requests
except ImportError:
    sys.exit("pip install requests")

ROOT = os.path.dirname(os.path.abspath(__file__))
BASE = "https://www2.miamidadeclerk.gov"
OCS_URL = f"{BASE}/ocs"
UMS = f"{BASE}/usermanagementservices"
DROP = os.environ.get("DADE_DROP") or os.path.join(ROOT, "imports", "miami-dade")
META = os.path.join(ROOT, "notes_dade_cases.json")

CASE_TYPES = {
    "25362": "REAL PROPERTY / MORTGAGE FORECLOSURE",
    "28286": "MORTGAGE/REAL PROPERTY FORECLOSURE (COUNTY $15,001 - $30K)",
    "28287": "MORTGAGE/REAL PROPERTY FORECLOSURE (COUNTY $30,001 - $50K)",
    "27304": "MORTGAGE/REAL PROPERTY FORECLOSURE (COUNTY $8,001- $15K)",
}

BIZ = re.compile(
    r"\b(LLC|L\.L\.C|INC|INCORPORATED|CORP|CORPORATION|LP|L\.P|LTD|LIMITED|LLP|"
    r"COMPANY|PARTNERS|PARTNERSHIP|TRUST|HOLDINGS|INVESTMENTS|PROPERTIES|ASSOC|"
    r"ASSOCIATION|BANK|N\.A\.|NATIONAL ASSOCIATION)\b",
    re.I,
)

COMPLAINT_RX = re.compile(r"\bcomplaint\b", re.I)
NOTE_RX = re.compile(r"\b(promissory\s+note|mortgage\s+note|note\s+and\s+mortgage|\bnote\b)", re.I)
SKIP_STYLE = re.compile(r"PERSONAL INJURY|PIP\b|SMALL CLAIMS|DISSOLUTION|CHILD SUPPORT|CONSUMER DEBT", re.I)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class OCS:
    def __init__(self, user: str | None = None, password: str | None = None):
        self.user = user or os.environ.get("DADE_USER") or os.environ.get("MIAMIDADE_USER")
        self.password = password or os.environ.get("DADE_PASS") or os.environ.get("MIAMIDADE_PASS")
        self.s = requests.Session()
        self.s.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
                "Origin": BASE,
                "Referer": f"{OCS_URL}/",
            }
        )

    def login(self) -> bool:
        if not self.user or not self.password:
            log("Set DADE_USER and DADE_PASS")
            return False
        self.s.get(f"{UMS}/?hs=OCSB", timeout=30)
        self.s.post(
            f"{UMS}/Home/LoginOrRegister",
            data={
                "ApplicationCallID": "OCSB",
                "userName": self.user,
                "password": self.password,
                "btnCall": "Login",
            },
            allow_redirects=True,
            timeout=30,
        )
        r = self.s.get(f"{OCS_URL}/api/settings/loggedin", timeout=20)
        ok = r.status_code == 200 and r.text.strip().lower().strip('"') == "true"
        log(f"login: {'ok' if ok else 'FAILED'}")
        return ok

    def _iso(self, d: date, end: bool = False) -> str:
        if end:
            dt = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
        else:
            dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", ".000Z")

    def search_type(self, case_type: str, start: date, end: date) -> list[dict]:
        body = {
            "filingDateFrom": self._iso(start),
            "filingDateTo": self._iso(end, end=True),
            "caseType": str(case_type),
            "section": 0,
        }
        r = self.s.post(
            f"{OCS_URL}/api/CaseInfo/PostSearchByFiledDate",
            json=body,
            headers={"Content-Type": "application/json", "Custom-Header": "Access-Control-Allow-Origin"},
            timeout=60,
        )
        j = r.json()
        if not j.get("success"):
            log(f"  type {case_type}: {j.get('message') or j}")
            return []
        rr = self.s.get(
            f"{OCS_URL}/api/CaseInfo/GetMultipleCaseResult?qs={j['qs']}",
            timeout=90,
        )
        return (rr.json() or {}).get("caseListResult") or []

    def search_rpmf(self, days: int = 14) -> list[dict]:
        end = date.today()
        start = end - timedelta(days=days)
        seen: dict[str, dict] = {}
        for ct, label in CASE_TYPES.items():
            rows = self.search_type(ct, start, end)
            log(f"  type {ct}: {len(rows)} raw")
            for row in rows:
                num = (row.get("caseNumber") or "").strip()
                if not num or num in seen:
                    continue
                style = re.sub(r"\s+", " ", (row.get("caseStyle") or "").replace("\n", " ")).strip()
                ctype = row.get("caseType") or label
                if SKIP_STYLE.search(ctype) or SKIP_STYLE.search(style):
                    continue
                bucket = classify_style(style, ctype)
                if not bucket:
                    continue
                seen[num] = {
                    "case_number": num,
                    "case_id": row.get("caseID"),
                    "filing_date": row.get("filingDate"),
                    "case_type": ctype,
                    "case_type_code": ct,
                    "style": style,
                    "rpmf_kind": bucket,
                    "pulled_at": date.today().isoformat(),
                    "is_new": True,
                }
        return sorted(seen.values(), key=lambda x: x.get("filing_date") or "", reverse=True)

    def _qs_from_case_id(self, case_id: int) -> str:
        r = self.s.post(
            f"{OCS_URL}/api/CaseInfo/PostSearchByCaseID?caseID={int(case_id)}",
            headers={"Content-Type": "application/json", "Custom-Header": "Access-Control-Allow-Origin"},
            timeout=30,
        )
        text = r.text.strip()
        try:
            j = json.loads(text)
            if isinstance(j, str):
                return j
            return j.get("qs") or text
        except Exception:
            return text.strip('"')

    def get_case(self, case_id: int) -> dict:
        qs = self._qs_from_case_id(case_id)
        r = self.s.get(
            f"{OCS_URL}/api/CaseInfo/GetSingleCaseResult?qs={qs}",
            timeout=60,
        )
        return r.json()

    def documents_for_event(self, enc_id: str) -> list[dict]:
        r = self.s.get(
            f"{OCS_URL}/api/CaseInfo/GetSDocumentByEvent?qs={enc_id}",
            timeout=45,
        )
        try:
            data = r.json()
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def download_pdf(self, enc_doc_info: str) -> bytes | None:
        r = self.s.get(
            f"{OCS_URL}/api/CaseInfo/image",
            params={"imagePath": enc_doc_info},
            timeout=120,
        )
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            return None
        return r.content

    def pull_complaint_pdfs(self, case: dict, out_dir: str) -> list[str]:
        """Download Complaint (and Note if listed) PDFs for one case. Returns paths."""
        os.makedirs(out_dir, exist_ok=True)
        case_id = case.get("case_id")
        if not case_id:
            return []
        detail = self.get_case(int(case_id))
        dockets = detail.get("dockets") or []
        targets = []
        for d in dockets:
            if not d.get("numberOfDocuments"):
                continue
            desc = d.get("docketDescrition") or d.get("docketDescription") or ""
            if COMPLAINT_RX.search(desc):
                targets.append(("complaint", d))
            elif NOTE_RX.search(desc) and not COMPLAINT_RX.search(desc):
                targets.append(("note", d))
        if not targets:
            # first filing-ish document with files
            for d in dockets:
                desc = (d.get("docketDescrition") or "").lower()
                if d.get("numberOfDocuments") and any(k in desc for k in ("complaint", "foreclos", "mortgage")):
                    targets.append(("complaint", d))
                    break

        saved = []
        safe = re.sub(r"[^A-Za-z0-9]+", "-", case["case_number"]).strip("-")
        for kind, d in targets:
            docs = self.documents_for_event(d["encID"])
            for i, doc in enumerate(docs):
                if (doc.get("documentName") or "").lower() == "redirect":
                    log("  session expired (Redirect)")
                    return saved
                info = doc.get("encDocInfo")
                if not info:
                    continue
                pdf = self.download_pdf(info)
                if not pdf:
                    continue
                name = f"{safe}-{kind}" + (f"-{i}" if i else "") + ".pdf"
                path = os.path.join(out_dir, name)
                with open(path, "wb") as f:
                    f.write(pdf)
                log(f"  saved {name} ({len(pdf)} bytes) — {doc.get('documentName')}")
                saved.append(path)
                time.sleep(0.4)
        return saved


def classify_style(style: str, case_type: str) -> str | None:
    parts = re.split(r"\s+vs?\.?\s+", style, maxsplit=1, flags=re.I)
    defendant = parts[-1] if parts else style
    if re.search(r"commercial", case_type, re.I):
        return "commercial"
    if BIZ.search(defendant) or BIZ.search(style):
        return "non_homestead"
    return None


def save_meta(rows: list[dict], path: str = META) -> dict:
    prev = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                prev = json.load(f)
        except Exception:
            prev = {}
    if not isinstance(prev, dict):
        prev = {}
    new = 0
    for r in rows:
        k = r["case_number"]
        if k not in prev:
            new += 1
            r = {**r, "is_new": True}
        else:
            r = {**prev[k], **r, "is_new": prev[k].get("is_new", True)}
        prev[k] = r
    with open(path, "w") as f:
        json.dump(prev, f, indent=2, sort_keys=True)
    log(f"meta {path}: {len(prev)} cases ({new} new)")
    return prev


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--download", action="store_true", help="Download Complaint/Note PDFs into imports/miami-dade/")
    ap.add_argument("--limit", type=int, default=0, help="Max cases to download (0=all)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    client = OCS()
    if not client.login():
        return 1
    rows = client.search_rpmf(args.days)
    log(f"kept {len(rows)} commercial/non-homestead candidates")
    save_meta(rows)

    if args.download:
        n = 0
        for case in rows:
            if args.limit and n >= args.limit:
                break
            log(f"docs {case['case_number']} ({case['rpmf_kind']})")
            try:
                paths = client.pull_complaint_pdfs(case, DROP)
                n += 1 if paths else 0
            except Exception as e:
                log(f"  error: {e}")
            time.sleep(0.6)
        log(f"downloaded docs for {n} cases → {DROP}")

    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows[:40]:
            print(f"{r.get('filing_date')}\t{r['rpmf_kind']}\t{r['case_number']}\t{r['style'][:70]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
