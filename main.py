import argparse
import json
import os
import sys
import time
import csv
from typing import List, Dict

import pandas as pd

from maps_scraper import MapsScraper
from enrich import enrich_website, normalize_domain
from fallback_osm import search_osm_by_keywords

LOCATION = "De Pijp, Amsterdam, Noord-Holland, Netherlands"
COLUMNS = ["name", "website", "linkedin_url", "team_size"]

def normalize_name(name: str) -> str:
    return "".join(ch.lower() for ch in name if ch.isalnum()).strip()

def dedupe(records: List[Dict]) -> List[Dict]:
    seen = set()
    out = []
    for r in records:
        name_key = normalize_name(r.get("name", ""))
        domain_key = normalize_domain(r.get("website")) or ""
        key = (name_key, domain_key)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out

def read_keywords(path: str = "keywords.json") -> List[str]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("keywords.json must contain a JSON list of strings")
        return [str(x).strip() for x in data if str(x).strip()]

def write_batch(rows: List[Dict], batch_index: int, output_dir: str):
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, f"leads_batch_{batch_index:04d}.csv")
    df = pd.DataFrame(rows, columns=COLUMNS)
    df.to_csv(path, index=False)
    print(f"[Batch] Wrote {len(rows)} rows → {path}")

def parse_args():
    p = argparse.ArgumentParser(description="Google Maps lead scraper")
    p.add_argument("--batch-size", type=int, default=50, help="Rows per batch file")
    p.add_argument("--output-dir", type=str, default="output", help="Directory for batch CSVs")
    p.add_argument("--final-csv", type=str, default="leads.csv", help="Final consolidated CSV path")
    p.add_argument("--headless", action="store_true", help="Run browser headless (default)")
    p.add_argument("--no-headless", dest="headless", action="store_false", help="Run browser visible")
    p.add_argument(
        "--limit",
        type=int,
        default=3,
        help="Maximum number of leads to scrape/enrich (0 = unlimited)",
    )
    p.set_defaults(headless=True)
    return p.parse_args()

def main():
    args = parse_args()
    try:
        keywords = read_keywords()
    except Exception as e:
        print(f"Failed to read keywords.json: {e}")
        sys.exit(1)

    scraper = MapsScraper(headless=args.headless, base_delay_s=10.0)
    try:
        scraper.start()
    except RuntimeError as e:
        print(str(e))
        print("Hint: pip install -r requirements.txt && playwright install chromium")
        sys.exit(2)

    all_records: List[Dict] = []
    max_rows = args.limit if args.limit and args.limit > 0 else None
    try:
        for idx, kw in enumerate(keywords):
            print(f"[Keyword {idx+1}/{len(keywords)}] Searching: {kw} in {LOCATION}")
            try:
                results = scraper.search(kw, LOCATION)
            except Exception as e:
                print(f"Search failed for '{kw}': {e}")
                results = []
            # normalize fields
            for r in results:
                all_records.append({
                    "name": r.get("name") or "",
                    "website": r.get("website") or "",
                    "linkedin_url": "",
                    "team_size": "",
                })
                if max_rows and len(all_records) >= max_rows:
                    break
            if max_rows and len(all_records) >= max_rows:
                break
            time.sleep(10)  # polite delay between keywords
    finally:
        scraper.stop()

    deduped = dedupe(all_records)
    if max_rows is not None:
        deduped = deduped[:max_rows]
    print(f"Collected {len(all_records)} records; {len(deduped)} after dedupe.")

    # ---------- SAVE RAW BEFORE ENRICHMENT ----------
    raw_path = "leads_raw.csv"
    with open(raw_path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in deduped:
            w.writerow({
                "name": r.get("name",""),
                "website": r.get("website",""),
                "linkedin_url": "",
                "team_size": "",
            })
    print(f"[Raw] Wrote {len(deduped)} rows → {raw_path}")
    # ------------------------------------------------

    # Fallback to OSM only if truly nothing from Maps
    if len(deduped) == 0:
        print("Maps returned 0 records; falling back to OpenStreetMap (Overpass).")
        try:
            osm_rows = search_osm_by_keywords(keywords)
        except Exception as e:
            print(f"OSM fallback failed: {e}")
            osm_rows = []
        for r in osm_rows:
            deduped.append({
                "name": r.get("name", ""),
                "website": r.get("website", ""),
                "linkedin_url": "",
                "team_size": "",
            })
        deduped = dedupe(deduped)
        print(f"After OSM fallback: {len(deduped)} candidates.")

    batch_rows: List[Dict] = []
    batch_index = 1
    consolidated: List[Dict] = []

    for i, r in enumerate(deduped):
        name = r.get("name", "").strip()
        website = (r.get("website") or "").strip()
        linkedin = ""
        team_bucket = ""

        if website:
            try:
                e = enrich_website(website)
                linkedin = e.linkedin_url or ""
                team_bucket = e.team_size_bucket or ""
            except Exception as ex:
                # don't fail enrichment per-row
                print(f"[Enrich] {name} error: {ex}")

        row = {
            "name": name,
            "website": website,
            "linkedin_url": linkedin,
            "team_size": team_bucket,
        }
        batch_rows.append(row)
        consolidated.append(row)

        if len(batch_rows) >= args.batch_size:
            write_batch(batch_rows, batch_index, args.output_dir)
            batch_rows = []
            batch_index += 1

        if (i + 1) % 5 == 0:
            print(f"Enriched {i+1}/{len(deduped)}...")

    if batch_rows:
        write_batch(batch_rows, batch_index, args.output_dir)

    if consolidated:
        df = pd.DataFrame(consolidated, columns=COLUMNS)
        df.to_csv(args.final_csv, index=False)
        print(f"[Final] Wrote {len(consolidated)} rows → {args.final_csv}")
    else:
        print("[Final] 0 rows after enrichment; keeping existing files.")

if __name__ == "__main__":
    main()
