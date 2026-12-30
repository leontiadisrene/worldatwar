"""Country geometry from the repository's own world-atlas file (countries-110m.json, TopoJSON).

Gives, with the standard library only:
  * numeric ISO 3166-1 code -> country name (War WATCH's map data uses the same numeric codes),
  * an approximate centroid per country (centroid of its largest polygon),
  * which countries a lat/lon point is inside of (or within a small margin of).
Used by the one-time War WATCH import to place new conflict dots and to find candidate duplicates.
Centroids are deliberately labelled approximate wherever they are used."""
import json
import re

DEFAULT_PATH = "countries-110m.json"

# War WATCH / English long forms -> the short names the topology uses
NAME_ALIASES = {
    "russian federation": "russia",
    "turkiye": "turkey",
    "united states": "united states of america",
    "democratic republic of the congo": "dem. rep. congo",
    "democratic republic of congo": "dem. rep. congo",
    "republic of the congo": "congo",
    "central african republic": "central african rep.",
    "south sudan": "s. sudan",
    "western sahara": "w. sahara",
    "bosnia and herzegovina": "bosnia and herz.",
    "dominican republic": "dominican rep.",
    "czech republic": "czechia",
    "ivory coast": "cote d'ivoire",
    "eswatini": "eswatini",
    "north korea": "north korea",
    "south korea": "south korea",
    "dr congo": "dem. rep. congo",
    "drc": "dem. rep. congo",
    "congo kinshasa": "dem. rep. congo",
    "burma": "myanmar",
    "democratic people's republic of korea": "north korea",
    "republic of korea": "south korea",
    "state of palestine": "palestine",
    "north macedonia": "macedonia",
    "equatorial guinea": "eq. guinea",
    "great britain": "united kingdom",
    "britain": "united kingdom",
    "usa": "united states of america",
}


def norm_code(code):
    """'51', 51 and '051' are the same country (ISO 3166-1 numeric, three digits)."""
    c = str(code).strip()
    return c.zfill(3) if c.isdigit() else c


def _fold(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower().strip()


def _unwrap(ring):
    """Make longitudes continuous across the antimeridian (Russia, Fiji): a jump of more than 180 degrees
    between neighbouring points is a wrap, not a real edge."""
    out, off, prev = [], 0.0, None
    for x, y in ring:
        if prev is not None:
            if x - prev > 180:
                off -= 360
            elif prev - x > 180:
                off += 360
        out.append((x + off, y))
        prev = x
    return out


def _area_centroid(ring):
    a = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        cr = x0 * y1 - x1 * y0
        a += cr
        cx += (x0 + x1) * cr
        cy += (y0 + y1) * cr
    a *= 0.5
    if abs(a) < 1e-9:
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        return 0.0, ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    return abs(a), (cx / (6 * a), cy / (6 * a))


def _inside(lon, lat, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


class Geo:
    def __init__(self, topo):
        tr = topo.get("transform") or {"scale": [1, 1], "translate": [0, 0]}
        (sx, sy), (tx, ty) = tr["scale"], tr["translate"]
        self._arcs = []
        for arc in topo["arcs"]:
            x = y = 0
            pts = []
            for dx, dy in arc:
                x += dx
                y += dy
                pts.append((x * sx + tx, y * sy + ty))
            self._arcs.append(pts)
        self.countries = {}
        for g in topo["objects"]["countries"]["geometries"]:
            cid = g.get("id")
            if cid is None:
                continue
            polys = g["arcs"] if g["type"] == "MultiPolygon" else [g["arcs"]]
            rings = [_unwrap(self._ring(p[0])) for p in polys if p]
            best = max(((_area_centroid(r)[0], r) for r in rings), default=(0, None), key=lambda t: t[0])
            cen = _area_centroid(best[1])[1] if best[1] else None
            if cen:
                cen = (((cen[0] + 180) % 360) - 180, cen[1])          # back into -180..180
            self.countries[norm_code(cid)] = {"name": (g.get("properties") or {}).get("name", ""), "rings": rings,
                                        "area": round(best[0], 2),
                                        "centroid": (round(cen[1], 3), round(cen[0], 3)) if cen else None}  # (lat, lon)

    def _ring(self, arc_ids):
        pts = []
        for i in arc_ids:
            seg = self._arcs[i] if i >= 0 else self._arcs[~i][::-1]
            pts.extend(seg if not pts else seg[1:])
        return pts

    def name(self, code):
        return (self.countries.get(norm_code(code)) or {}).get("name", "")

    def centroid(self, code):
        return (self.countries.get(norm_code(code)) or {}).get("centroid")

    def countries_at(self, lat, lon, margin=0.0):
        """Codes of the countries containing the point, plus (if margin > 0) those with a border vertex within
        `margin` degrees. 110m polygons are coarse; small places (Gaza, Lebanon) need the margin."""
        lat, lon = float(lat), float(lon)      # a dot may have been saved with its coordinates as text
        out = []
        for code, c in self.countries.items():
            hit = any(_inside(lon + k, lat, r) for r in c["rings"] for k in (0, 360, -360))
            if not hit and margin:
                hit = any((x - lon - k) ** 2 + (y - lat) ** 2 <= margin ** 2
                          for r in c["rings"] for x, y in r for k in (0, 360, -360))
            if hit:
                out.append(code)
        return out

    def variants(self, code):
        """Every spelling of one country as a token string (' ' separated lowercase words)."""
        nm = _fold(self.name(code))
        names = {nm} | {k for k, v in NAME_ALIASES.items() if _fold(v) == nm}
        return {" ".join(re.findall(r"[a-z0-9]+", n)) for n in names if n}

    def codes_in_text(self, text):
        """Countries named in a text, in order of appearance. Longest name first and non-overlapping, so
        'Democratic Republic of the Congo' is not also 'Congo', and 'South Sudan' is not also 'Sudan'."""
        toks = re.findall(r"[a-z0-9]+", _fold(text))
        hits = []
        for code in self.countries:
            for v in self.variants(code):
                vt = v.split()
                n = len(vt)
                for i in range(len(toks) - n + 1):
                    if toks[i:i + n] == vt:
                        hits.append((i, i + n, code))
        hits.sort(key=lambda h: (-(h[1] - h[0]), h[0]))
        taken, out = [], []
        for a, b, code in hits:
            if any(a < y and x < b for x, y in taken):
                continue
            taken.append((a, b))
            out.append((a, code))
        out.sort()
        seen, codes = set(), []
        for _, code in out:
            if code not in seen:
                seen.add(code)
                codes.append(code)
        return codes

    def area(self, code):
        """Rough size (square degrees of the largest polygon); only used to compare countries with each other."""
        return (self.countries.get(norm_code(code)) or {}).get("area", 0.0)

    def location_code(self, title, codes):
        """Where to put ONE dot for a situation that involves several countries. The countries named in the title
        (else all of `codes`) are candidates and the SMALLEST wins: a dot for 'Russia and Ukraine' belongs on
        Ukraine, not on the middle of Siberia (the centroid of Russia), and the same holds for Moldova, Venezuela, Israel."""
        wanted = {norm_code(x) for x in codes}
        named = [c for c in self.codes_in_text(title) if c in wanted] or [norm_code(c) for c in codes]
        named = [c for c in named if self.centroid(c)]
        if not named:
            return None
        return min(named, key=lambda c: (self.area(c), c))

    def primary_code(self, title, codes):
        """Which of `codes` is the 'location' country of a situation titled e.g. 'International armed conflict
        between Moldova and Russian Federation': the one named first in the title; else the first code."""
        t = " " + " ".join(re.findall(r"[a-z0-9']+", _fold(title))) + " "
        best = None
        for code in codes:
            nm = _fold(self.name(code))
            variants = {nm} | {k for k, v in NAME_ALIASES.items() if _fold(v) == nm}
            for v in variants:
                pos = t.find(" " + " ".join(re.findall(r"[a-z0-9']+", v)) + " ")
                if pos >= 0 and (best is None or pos < best[0]):
                    best = (pos, code)
        if best:
            return best[1]
        return codes[0] if codes else None


def load(path=DEFAULT_PATH):
    with open(path, encoding="utf-8") as f:
        return Geo(json.load(f))
