"""Read the Airbnb listing's rating, review count and "top X%" badge, save them to
listing-stats.json, and write them into the marked spots in index.html and llms.txt.

Fail-safe: if Airbnb can't be reached, or a value can't be found on the page, the
last known value is kept, so the site never goes blank or shows a wrong number.
Always exits 0 so the rest of the scheduled job (availability) still runs.

Usage: python3 scripts/fetch_listing_stats.py [--dry-run]
"""
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.request

LISTING_ID = os.environ.get("AIRBNB_LISTING_ID", "1318201189062353342").strip()
LISTING_URL = f"https://www.airbnb.com/rooms/{LISTING_ID}"
STATS_FILE = "listing-stats.json"
DRY_RUN = "--dry-run" in sys.argv
KEYS = ("rating", "review_count", "top_percent", "all_five_star")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def load_old():
    try:
        with open(STATS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def fetch_page():
    req = urllib.request.Request(LISTING_URL, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    })
    raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    # The listing data sits in embedded JSON with %-style escapes; undo those and
    # HTML entities so one set of patterns matches both the text and the JSON.
    text = raw.replace("\\u0025", "%").replace("\\u002F", "/").replace('\\"', '"')
    return html.unescape(text)


def first(patterns, text, cast):
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            try:
                return cast(m.group(1))
            except ValueError:
                continue
    return None


def extract(page):
    rating = first([
        r'"overallRatingStats"\s*:\s*\{[^}]*"ratingAverage"\s*:\s*(\d(?:\.\d+)?)',
        r"Rated (\d(?:\.\d+)?) out of 5 (?:stars\. )?from \d+ reviews",
    ], page, float)
    reviews = first([
        r'"overallRatingStats"\s*:\s*\{[^}]*"ratingCount"\s*:\s*"?(\d+)',
        r"out of 5 (?:stars\. )?from (\d+) reviews",
        r"Show all (\d+) reviews",
    ], page, int)
    top = first([
        r"in the top (\d{1,2})% of eligible listings",
        r"Top (\d{1,2})% of homes",
    ], page, int)
    five_star_pct = first([r"5 stars?, (\d{1,3})% of reviews"], page, int)
    out = {}
    if rating is not None and 1 <= rating <= 5:
        out["rating"] = f"{rating:.1f}"
    if reviews is not None and reviews > 0:
        out["review_count"] = reviews
    if five_star_pct is not None:
        out["all_five_star"] = five_star_pct == 100
    if top is not None and 1 <= top <= 50:
        out["top_percent"] = top
    return out


def reviews_label(stats):
    n = stats["review_count"]
    if stats.get("all_five_star") and stats.get("rating") == "5.0":
        return f"{n} five-star reviews"
    return f"{n} reviews"


def apply_to_html(path, stats):
    with open(path) as f:
        src = f.read()
    values = {
        "rating": stats["rating"],
        "reviews": str(stats["review_count"]),
        "reviews-label": reviews_label(stats),
        "top": str(stats["top_percent"]),
    }
    out = re.sub(r"(<!--stat:([\w-]+)-->).*?(<!--/stat-->)",
                 lambda m: m.group(1) + values.get(m.group(2), "") + m.group(3)
                 if m.group(2) in values else m.group(0), src)
    # JSON-LD aggregateRating (comments aren't allowed inside JSON)
    out = re.sub(r'("aggregateRating"\s*:\s*\{[^}]*?"ratingValue"\s*:\s*")[^"]*(")',
                 lambda m: m.group(1) + stats["rating"] + m.group(2), out)
    out = re.sub(r'("aggregateRating"\s*:\s*\{[^}]*?"reviewCount"\s*:\s*")[^"]*(")',
                 lambda m: m.group(1) + str(stats["review_count"]) + m.group(2), out)
    return src, out


def apply_to_llms(path, stats):
    with open(path) as f:
        src = f.read()
    five = " (100% five-star)" if stats.get("all_five_star") else ""
    out = re.sub(r"\d\.\d overall from \d+ reviews on Airbnb(?: \(100% five-star\))?",
                 f"{stats['rating']} overall from {stats['review_count']} reviews on Airbnb{five}", src)
    out = re.sub(r"rated \d\.\d from \d+ reviews on Airbnb",
                 f"rated {stats['rating']} from {stats['review_count']} reviews on Airbnb", out)
    out = re.sub(r"top \d{1,2}% of eligible listings",
                 f"top {stats['top_percent']}% of eligible listings", out)
    return src, out


def main():
    old = load_old()
    stats = dict(old)
    # Airbnb serves slightly different page variants from one request to the next,
    # so try a few times and combine what each one shows.
    found = {}
    for attempt in range(3):
        try:
            found = {**extract(fetch_page()), **found}
        except Exception as e:  # network error, block page, etc.
            print(f"Could not read the Airbnb listing ({e}).")
        if all(k in found for k in KEYS):
            break
        time.sleep(5)
    print(f"Found on Airbnb: {found or 'nothing'}")
    for key in KEYS:
        if key in found:
            stats[key] = found[key]
        else:
            print(f"{key} not found on the page; keeping {old.get(key)!r}.")
    missing = [k for k in ("rating", "review_count", "top_percent") if k not in stats]
    if missing:
        print(f"No value yet for {missing}; leaving the site as it is.")
        return
    changed = any(stats.get(k) != old.get(k) for k in KEYS)
    if changed:
        stats["updated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    stats["source"] = LISTING_URL
    print(f"Using: rating {stats['rating']}, {stats['review_count']} reviews, top {stats['top_percent']}%")
    if DRY_RUN:
        print("Dry run: no files written.")
        return
    if changed:
        with open(STATS_FILE, "w") as f:
            json.dump(stats, f, indent=1)
            f.write("\n")
    for path, fn in (("index.html", apply_to_html), ("llms.txt", apply_to_llms)):
        before, after = fn(path, stats)
        if after != before:
            with open(path, "w") as f:
                f.write(after)
            print(f"Updated {path}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Listing stats step failed ({e}); site left unchanged.")
    sys.exit(0)
