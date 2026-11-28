#!/usr/bin/env python3
"""Crawl a Google Scholar profile and save publications + metrics as JSON.

Publications listed in the manual file (for papers Scholar has not indexed yet)
are merged in, duplicates (same normalized title) are dropped, and the result is
sorted by year, then citations.

Standard library only. Usage:
    python3 scripts/scholar_crawl.py [--user tvgoK10AAAAJ]
        [--out data/publications.json] [--manual data/manual_publications.json]
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, parse_qs, urlparse

BASE = "https://scholar.google.com"
PAGE_SIZE = 100
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class ScholarParser(HTMLParser):
    """Collects publication rows and the metrics table from a profile page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.metrics_rows = []  # list of [label, all, since]
        self.metrics_header = []
        self._row = None
        self._field = None       # which field is collecting text
        self._gray_index = 0     # 0 = authors, 1 = venue
        self._skip_depth = 0     # inside span.gs_oph (", 2023" suffix)
        self._depth = {}         # tag stack depth for current field
        self._in_metrics = False
        self._metrics_cells = None
        self._cell = None

    @staticmethod
    def _classes(attrs):
        return (dict(attrs).get("class") or "").split()

    def handle_starttag(self, tag, attrs):
        cls = self._classes(attrs)
        a = dict(attrs)

        # Metrics table
        if tag == "table" and a.get("id") == "gsc_rsb_st":
            self._in_metrics = True
        if self._in_metrics:
            if tag == "tr":
                self._metrics_cells = []
            elif tag in ("td", "th"):
                self._cell = ""

        # Publication rows
        if tag == "tr" and "gsc_a_tr" in cls:
            self._row = {"title": "", "authors": "", "venue": "", "citations": "",
                         "year": "", "url": ""}
            self._gray_index = 0
            return
        if self._row is None:
            return

        if self._field and tag == "span" and "gs_oph" in cls:
            self._skip_depth += 1
            return
        if self._skip_depth and tag == "span":
            self._skip_depth += 1
            return

        if tag == "a" and "gsc_a_at" in cls:
            self._field = "title"
            self._row["url"] = urljoin(BASE, a.get("href", ""))
        elif tag == "div" and "gs_gray" in cls:
            self._field = "authors" if self._gray_index == 0 else "venue"
            self._gray_index += 1
        elif tag == "a" and "gsc_a_ac" in cls:
            self._field = "citations"
        elif tag == "span" and "gsc_a_h" in cls:
            self._field = "year"

    def handle_endtag(self, tag):
        if self._in_metrics:
            if tag in ("td", "th") and self._cell is not None:
                self._metrics_cells.append(self._cell.strip())
                self._cell = None
            elif tag == "tr" and self._metrics_cells is not None:
                if not self.metrics_header:
                    self.metrics_header = self._metrics_cells
                else:
                    self.metrics_rows.append(self._metrics_cells)
                self._metrics_cells = None
            elif tag == "table":
                self._in_metrics = False

        if self._row is None:
            return
        if self._skip_depth and tag == "span":
            self._skip_depth -= 1
            return
        if tag == "tr":
            self.rows.append(self._row)
            self._row = None
            self._field = None
            return
        if self._field == "title" and tag == "a":
            self._field = None
        elif self._field in ("authors", "venue") and tag == "div":
            self._field = None
        elif self._field == "citations" and tag == "a":
            self._field = None
        elif self._field == "year" and tag == "span":
            self._field = None

    def handle_data(self, data):
        if self._in_metrics and self._cell is not None:
            self._cell += data
        if self._row is not None and self._field and not self._skip_depth:
            self._row[self._field] += data


def fetch(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def to_int(text):
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


def clean_publication(raw, user):
    authors = [a.strip() for a in raw["authors"].split(",") if a.strip()]
    if authors and authors[-1].endswith("..."):
        last = authors[-1][:-3].strip()
        authors = authors[:-1] + ([last] if last else []) + ["..."]
    venue = re.sub(r"\s+", " ", raw["venue"]).strip().rstrip(",").strip()
    qs = parse_qs(urlparse(raw["url"]).query)
    pub_id = (qs.get("citation_for_view") or [""])[0]
    # Clean, stable link to the publication page (no paging params).
    url = (f"{BASE}/citations?view_op=view_citation&hl=en&user={user}"
           f"&citation_for_view={pub_id}") if pub_id else ""
    return {
        "id": pub_id,
        "title": re.sub(r"\s+", " ", raw["title"]).strip(),
        "authors": authors,
        "venue": venue,
        "year": to_int(raw["year"]),
        "citations": to_int(raw["citations"]) or 0,
        "url": url,
        "source": "scholar",
    }


def parse_metrics(header, rows):
    since_year = None
    for h in header:
        m = re.search(r"(\d{4})", h)
        if m:
            since_year = int(m.group(1))
    keys = {"citations": "citations", "h-index": "h_index", "i10-index": "i10_index"}
    metrics = {}
    for row in rows:
        if len(row) < 3:
            continue
        key = keys.get(row[0].strip().lower())
        if key:
            metrics[key] = {"all": to_int(row[1]), "since": to_int(row[2])}
    metrics["since_year"] = since_year
    return metrics


def crawl(user):
    publications, metrics = [], None
    cstart = 0
    while True:
        url = (f"{BASE}/citations?user={user}&hl=en"
               f"&cstart={cstart}&pagesize={PAGE_SIZE}")
        print(f"Fetching {url}", file=sys.stderr)
        parser = ScholarParser()
        parser.feed(fetch(url))
        if metrics is None:
            metrics = parse_metrics(parser.metrics_header, parser.metrics_rows)
        rows = [r for r in parser.rows if r["title"].strip()]
        publications.extend(clean_publication(raw, user) for raw in rows)
        if len(rows) < PAGE_SIZE:
            break
        cstart += PAGE_SIZE
        time.sleep(1)
    return metrics, publications


def load_manual(path):
    """Read hand-added publications. A missing file means none."""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    except json.JSONDecodeError as exc:
        sys.exit(f"Invalid JSON in {path}: {exc}")
    if not isinstance(entries, list):
        sys.exit(f"{path} must contain a JSON list of publications.")
    manual = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not entry.get("title"):
            sys.exit(f"{path}: entry #{i + 1} needs at least a \"title\".")
        manual.append({
            "id": entry.get("id", ""),
            "title": entry["title"].strip(),
            "authors": entry.get("authors", []),
            "venue": entry.get("venue", ""),
            "year": entry.get("year"),
            "citations": entry.get("citations", 0) or 0,
            "url": entry.get("url", ""),
            "source": "manual",
        })
    return manual


def title_key(title):
    text = unicodedata.normalize("NFD", title)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def dedupe(publications):
    """Keep one entry per normalized title.

    Winner: most citations; then most recent year; then a Scholar entry over a
    manual one; then whichever came first (Scholar's own order).
    """
    groups = {}
    for index, pub in enumerate(publications):
        groups.setdefault(title_key(pub["title"]), []).append((index, pub))

    kept = []
    for entries in groups.values():
        entries.sort(key=lambda item: (
            -item[1]["citations"],
            -(item[1]["year"] or 0),
            item[1]["source"] != "scholar",
            item[0],
        ))
        winner = entries[0][1]
        kept.append(winner)
        for _, loser in entries[1:]:
            print(f'Dropped duplicate: "{loser["title"]}" '
                  f'({loser["year"]}, {loser["citations"]} citations, {loser["source"]})',
                  file=sys.stderr)
            if loser["source"] == "manual" and winner["source"] == "scholar":
                print(f'  -> "{winner["title"]}" is now on Scholar; you can remove it '
                      f"from the manual publications file.", file=sys.stderr)
    return kept


def total_citations(metrics):
    return ((metrics or {}).get("citations") or {}).get("all")


def has_changed(path, metrics, publications):
    """True if total citations or the number of publications differ from `path`."""
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, json.JSONDecodeError):
        print(f"No readable {path} yet; writing it.", file=sys.stderr)
        return True
    old_cites = total_citations(old.get("metrics"))
    new_cites = total_citations(metrics)
    old_count = len(old.get("publications") or [])
    new_count = len(publications)
    changes = []
    if old_cites != new_cites:
        changes.append(f"citations {old_cites} -> {new_cites}")
    if old_count != new_count:
        changes.append(f"publications {old_count} -> {new_count}")
    if changes:
        print("Changed: " + ", ".join(changes), file=sys.stderr)
    return bool(changes)


def set_github_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--user", default="tvgoK10AAAAJ")
    ap.add_argument("--out", default="data/publications.json")
    ap.add_argument("--manual", default="data/manual_publications.json")
    ap.add_argument("--only-if-changed", action="store_true",
                    help="write only if total citations or publication count changed")
    ap.add_argument("--force", action="store_true",
                    help="always write (overrides --only-if-changed)")
    args = ap.parse_args()

    try:
        metrics, publications = crawl(args.user)
    except Exception as exc:  # network error, HTTP 429, etc.
        sys.exit(f"Error fetching Scholar profile: {exc}")

    if not publications:
        sys.exit("No publications parsed (CAPTCHA or layout change?). "
                 "Existing JSON left untouched.")

    manual = load_manual(args.manual)
    publications = dedupe(publications + manual)
    publications.sort(key=lambda p: (-(p["year"] or 0), -p["citations"]))

    changed = True
    if args.only_if_changed and not args.force:
        changed = has_changed(args.out, metrics, publications)
    set_github_output("changed", "true" if changed else "false")
    if not changed:
        print(f"No change (citations={total_citations(metrics)}, "
              f"publications={len(publications)}); not writing.", file=sys.stderr)
        return

    data = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metrics": metrics,
        "publications": publications,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Saved {len(publications)} publications to {args.out}; metrics: {metrics}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
