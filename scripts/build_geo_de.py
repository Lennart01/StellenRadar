"""Build src/stellenradar/defaults/geo_de.tsv.gz from the GeoNames DE postal-code dump.

Usage: uv run python scripts/build_geo_de.py

Data: GeoNames (https://www.geonames.org/), licensed CC BY 4.0.
Output rows: key \t lat \t lon. Keys are norm_city(place name) and every 5-digit PLZ.
The PLZ rows of one place name collapse to their centroid; places of the same name more
than CLUSTER_KM apart stay separate rows (Neustadt, Frankfurt (Oder) vs. Frankfurt).
"""

from __future__ import annotations

import gzip
import io
import re
import urllib.request
import zipfile
from pathlib import Path

from stellenradar.geo import haversine_km
from stellenradar.normalize import norm_city

URL = "https://download.geonames.org/export/zip/DE.zip"
OUT = Path(__file__).resolve().parent.parent / "src" / "stellenradar" / "defaults" / "geo_de.tsv.gz"
CLUSTER_KM = 25.0
# PLZ rows of large receivers (companies, banks, insurers) carry the receiver's name,
# not a place: keep their PLZ, skip the name.
_RECEIVER = re.compile(
    r"(?i)\b(gmbh|ag|kg|se|e\.\s?v\.?|mbh|bank|volksbank|sparkasse|versicherung\w*|krankenkasse|"
    r"krankenversicherung|verlag|postfach|zeitung|ug)\b"
)


_QUALIFIER = re.compile(r"\s+(?:im|in|am|an der|an|ob der|bei)\s+|\s*\(")


def _add(clusters: list[list[float]], lat: float, lon: float) -> None:
    """Add a point to the nearest cluster within CLUSTER_KM, else start a new cluster."""
    for c in clusters:
        if haversine_km((c[0] / c[2], c[1] / c[2]), (lat, lon)) <= CLUSTER_KM:
            c[0] += lat
            c[1] += lon
            c[2] += 1
            return
    clusters.append([lat, lon, 1])


def main() -> None:
    with urllib.request.urlopen(URL, timeout=60) as resp:
        payload = resp.read()
    text = zipfile.ZipFile(io.BytesIO(payload)).read("DE.txt").decode("utf-8")

    places: dict[str, list[list[float]]] = {}  # key -> clusters of [lat_sum, lon_sum, n]
    short: dict[str, list[list[float]]] = {}  # "freiburg" for "Freiburg im Breisgau"
    plz: dict[str, list[float]] = {}
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 11 or not cols[9] or not cols[10]:
            continue
        code, name, lat, lon = cols[1], cols[2], float(cols[9]), float(cols[10])
        acc = plz.setdefault(code, [0.0, 0.0, 0])
        acc[0] += lat
        acc[1] += lon
        acc[2] += 1
        key = norm_city(name)
        if not key or _RECEIVER.search(name):
            continue
        _add(places.setdefault(key, []), lat, lon)
        # common short form of a qualified name: "Freiburg im Breisgau", "Freiburg (Elbe)"
        short_name = _QUALIFIER.split(name)[0].strip()
        short_key = norm_city(short_name) if short_name != name else ""
        if short_key and short_key != key:
            _add(short.setdefault(short_key, []), lat, lon)

    for key, clusters in short.items():
        if key not in places:  # an exact place name always wins over a short form
            places[key] = clusters

    rows: list[str] = []
    for key in sorted(places):
        for c in places[key]:
            rows.append(f"{key}\t{c[0] / c[2]:.4f}\t{c[1] / c[2]:.4f}")
    for code in sorted(plz):
        a = plz[code]
        rows.append(f"{code}\t{a[0] / a[2]:.4f}\t{a[1] / a[2]:.4f}")
    OUT.write_bytes(gzip.compress(("\n".join(rows) + "\n").encode("utf-8"), compresslevel=9, mtime=0))
    print(f"wrote {OUT} ({len(rows)} rows)")


if __name__ == "__main__":
    main()
