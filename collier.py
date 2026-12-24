#!/usr/bin/env python3
"""Reads the "Foreclosure Sales By Year (Detail)" report the Collier Clerk publishes for the public, for this month and the next three.
   The report has case numbers and auction dates but no names. Uses Google Chrome through Playwright because the report viewer needs a browser.

    python3 collier.py
"""
import os, re, sys
from datetime import date
import notes as N

URL = "https://cms.collierclerk.com/reportportal/Reports.aspx?type=public&name=Foreclosure%20Sales%20By%20Year"
V = "#ReportViewer1_ctl08_"


def main():
    from playwright.sync_api import sync_playwright
    rows, seen = [], set()
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome")
        pg = b.new_page()
        for i in range(4):
            y, m = date.today().year + (date.today().month - 1 + i) // 12, (date.today().month - 1 + i) % 12 + 1
            pg.goto(URL)
            pg.wait_for_timeout(2500)
            if "captcha" in pg.content().lower():
                sys.exit("Collier now asks for a captcha: open the report in your browser and use + Add cases instead.")
            pg.select_option(V + "ctl05_ddValue", label=str(y))
            pg.wait_for_timeout(1500)
            pg.select_option(V + "ctl07_ddValue", label=date(y, m, 1).strftime("%B"))
            pg.wait_for_timeout(1500)
            pg.click(V + "ctl00")
            pg.wait_for_timeout(7000)
            day = None
            while True:
                for line in pg.inner_text("#ReportViewer1_ctl13").splitlines():
                    line = line.strip()
                    if re.fullmatch(r"\d\d/\d\d/\d{4}", line):
                        day = N.iso(line)
                    elif re.fullmatch(r"11-\d{4}-C[AC]-[\w-]+", line):
                        rows.append({"case": re.sub(r"-0001-\w\w$", "", line), "date": day, "status": "", "report": f"Foreclosure Sales By Year (Detail), {date(y, m, 1):%B %Y}"})
                    elif line == "Cancelled" and rows:
                        rows[-1]["status"] = "Cancelled"
                nxt = pg.locator("[title='Next Page']:not([disabled])")
                more = re.search(r"Page:\s*(\d+) of (\d+)", pg.inner_text("#ReportViewer1_ctl13"))
                if not more or more[1] == more[2] or not nxt.count():
                    break
                nxt.first.click()
                pg.wait_for_timeout(4000)
        b.close()
    out = []
    for r in rows:   # circuit cases only (CA): county-court ones (CC) are small HOA claims
        if r["status"] != "Cancelled" and "-CA-" in r["case"] and r["date"] and r["date"] >= date.today().isoformat() and r["case"] not in seen:
            seen.add(r["case"])
            out.append(r)
    os.makedirs(os.path.join(N.CACHE, "collier"), exist_ok=True)
    N.save(os.path.join(N.CACHE, "collier", "sales.json"), out)
    N.log(f"Collier: {len(rows)} sales listed, {len(out)} upcoming circuit-court auctions kept")


if __name__ == "__main__":
    main()
