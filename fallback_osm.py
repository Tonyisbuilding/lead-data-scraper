import re
import time
from typing import List, Dict, Optional

import httpx


# Rough bounding box for De Pijp, Amsterdam
# south,west,north,east
# Broadened Amsterdam inner area bbox to ensure results
DE_PIJP_BBOX = (52.3300, 4.8500, 52.3700, 4.9500)


def build_query(keyword: str, bbox=DE_PIJP_BBOX) -> str:
    s, w, n, e = bbox
    kw = keyword.strip()
    # Overpass regex filter for names with keyword (case-insensitive)
    name_filter = f'~"{re.escape(kw)}"i'
    # Broaden to offices and banks in the bbox
    # Also capture generic companies and banks in the bbox
    return f"""
    [out:json][timeout:30];
    (
      node["name"{name_filter}]({s},{w},{n},{e});
      way["name"{name_filter}]({s},{w},{n},{e});
      relation["name"{name_filter}]({s},{w},{n},{e});
      node["office"~"financial|invest|asset|wealth|fund",i]({s},{w},{n},{e});
      way["office"~"financial|invest|asset|wealth|fund",i]({s},{w},{n},{e});
      relation["office"~"financial|invest|asset|wealth|fund",i]({s},{w},{n},{e});
      node["office"="company"]({s},{w},{n},{e});
      way["office"="company"]({s},{w},{n},{e});
      relation["office"="company"]({s},{w},{n},{e});
      node["amenity"="bank"]({s},{w},{n},{e});
      way["amenity"="bank"]({s},{w},{n},{e});
      relation["amenity"="bank"]({s},{w},{n},{e});
    );
    out body;
    >;
    out skel qt;
    """.strip()


def call_overpass(query: str) -> Optional[Dict]:
    url = "https://overpass-api.de/api/interpreter"
    try:
        with httpx.Client(timeout=httpx.Timeout(20.0)) as client:
            r = client.post(url, data={"data": query}, headers={"User-Agent": "LeadBot/1.0"})
            if r.status_code != 200:
                return None
            return r.json()
    except Exception:
        return None


def parse_elements(data: Dict) -> List[Dict]:
    out: List[Dict] = []
    if not data or "elements" not in data:
        return out
    for el in data["elements"]:
        tags = el.get("tags", {})
        name = tags.get("name")
        if not name:
            continue
        website = tags.get("website") or tags.get("contact:website") or ""
        out.append({
            "name": name,
            "website": website,
            "source": "osm",
        })
    return out


def search_osm_by_keywords(keywords: List[str]) -> List[Dict]:
    results: List[Dict] = []
    for kw in keywords:
        q = build_query(kw)
        data = call_overpass(q)
        rows = parse_elements(data)
        results.extend(rows)
        time.sleep(2)
    return results


__all__ = ["search_osm_by_keywords"]
