"""Rebuild src/deals/airport_info.json from OurAirports' CSVs.

    curl -O https://davidmegginson.github.io/ourairports-data/airports.csv
    curl -O https://davidmegginson.github.io/ourairports-data/countries.csv
    curl -O https://raw.githubusercontent.com/jpatokal/openflights/master/data/routes.dat
    python -I scripts/airport_info.py airports.csv countries.csv routes.dat src/deals/airport_info.json

airportsdata (what the airports table is seeded from) has neither country
names nor any sense of size. This adds both: country names, so typing
"curacao" finds CUR, and per airport with airline service, how many airports
it has flights to (OpenFlights' routes; old, but which airport is a place's
big one rarely changes), so the picker can point at the one to fly into.
Airports OurAirports says have airline service but OpenFlights has no
routes for (newer ones, like Tulum's) get -1: served, size unknown.
"""

import csv
import json
import sys

airports_csv, countries_csv, routes_dat, out = sys.argv[1:5]
with open(countries_csv, newline="", encoding="utf-8") as f:
    countries = {r["code"]: r["name"] for r in csv.DictReader(f)}
links: dict[str, set[str]] = {}
with open(routes_dat, newline="", encoding="utf-8") as f:
    for r in csv.reader(f):
        a, b = r[2].upper(), r[4].upper()
        links.setdefault(a, set()).add(b)
        links.setdefault(b, set()).add(a)
served: dict[str, int] = {}
aka: dict[str, str] = {}  # other names people search by: "Oahu", "NYC", "Guanacaste"
with open(airports_csv, newline="", encoding="utf-8") as f:
    for r in csv.DictReader(f):
        code = r["iata_code"].strip().upper()
        if len(code) == 3 and r["scheduled_service"] == "yes":
            served[code] = len(links.get(code, ())) or -1
            words = ", ".join(w for w in (r["municipality"], r["keywords"]) if w.strip())
            if words:
                aka[code] = words
with open(out, "w", encoding="utf-8") as f:
    json.dump({"countries": countries, "served": dict(sorted(served.items())), "aka": dict(sorted(aka.items()))}, f, ensure_ascii=False, separators=(",", ":"))
print(f"{len(countries)} countries, {len(served)} airports with airline service")
