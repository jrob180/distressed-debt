Easiest: click "+ Add lis pendens" on the dashboard (needs: python3 serve.py). Or drop .csv files here and run:  python3 build.py --imports-only

Any CSV works as long as it has an address column. Column names are matched loosely:
  address / property / street      (required)
  borough / city / county          (helps geocoding, e.g. "Brooklyn")
  unit / apt
  filed / date / recorded          (filing date)
  plaintiff / lender
  defendant / owner
  index / case                     (index number)
  amount / mortgage / debt

PropertyShark: Foreclosures > Pre-foreclosures, filter to Manhattan + Brooklyn, export CSV.
