#!/usr/bin/env python3
"""Fetch publications + metrics for an ORCID iD from OpenAlex and save as JSON.

Publications listed in the manual file (for papers OpenAlex has not indexed yet)
are merged in. A manual entry with "hidden": true marks the publication with the
same title as hidden instead (it stays in the JSON; the page skips it). Duplicates (same normalized title) are dropped, and the result is
sorted by year, then citations.

Standard library only. Usage:
    python3 scripts/fetch_publications.py [--orcid 0000-0002-8987-2299]
        [--out data/publications.json] [--manual data/manual_publications.json]
        [--only-if-changed] [--force]

Set OPENALEX_API_KEY in the environment to send an OpenAlex API key (optional).
"""
import argparse
import json
import os
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlencode

API = "https://api.openalex.org"
HEADERS = {"User-Agent": "franciellyr.github.io publications script"}


def get_json(path, params=None):
    params = dict(params or {})
    api_key = os.environ.get("OPENALEX_API_KEY")
    if api_key:
        params["api_key"] = api_key
    url = f"{API}{path}" + (f"?{urlencode(params)}" if params else "")
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch_works(orcid):
    """All works for the ORCID iD, following OpenAlex cursor paging."""
    works, cursor = [], "*"
    while cursor:
        page = get_json("/works", {
            "filter": f"author.orcid:{orcid}",
            "per-page": 200,
            "cursor": cursor,
        })
        works.extend(page.get("results") or [])
        cursor = (page.get("meta") or {}).get("next_cursor")
        if not page.get("results"):
            break
    return works


def to_publication(work):
    source = ((work.get("primary_location") or {}).get("source") or {})
    return {
        "id": work.get("id", ""),
        "title": re.sub(r"\s+", " ", work.get("title") or "").strip(),
        "authors": [
            a["author"]["display_name"]
            for a in work.get("authorships") or []
            if (a.get("author") or {}).get("display_name")
        ],
        "venue": source.get("display_name") or "",
        "year": work.get("publication_year"),
        "citations": work.get("cited_by_count") or 0,
        "url": work.get("doi") or work.get("id", ""),
        "source": "openalex",
    }


def fetch_metrics(orcid):
    author = get_json(f"/authors/orcid:{orcid}")
    stats = author.get("summary_stats") or {}
    return {
        "citations": {"all": author.get("cited_by_count")},
        "h_index": {"all": stats.get("h_index")},
        "i10_index": {"all": stats.get("i10_index")},
    }


def load_manual(path):
    """Read hand-added publications and titles to hide. A missing file means none."""
    if not os.path.exists(path):
        return [], set()
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    except json.JSONDecodeError as exc:
        sys.exit(f"Invalid JSON in {path}: {exc}")
    if not isinstance(entries, list):
        sys.exit(f"{path} must contain a JSON list of publications.")
    manual, hidden = [], set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not entry.get("title"):
            sys.exit(f"{path}: entry #{i + 1} needs at least a \"title\".")
        if entry.get("hidden"):
            hidden.add(title_key(entry["title"]))
            continue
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
    return manual, hidden


def apply_hidden(publications, hidden):
    """Flag publications whose title matches a hidden manual entry."""
    matched = set()
    for pub in publications:
        key = title_key(pub["title"])
        if key in hidden:
            pub["hidden"] = True
            matched.add(key)
            print(f'Hidden: "{pub["title"]}"', file=sys.stderr)
    for key in hidden - matched:
        print(f"Warning: a hidden entry in the manual file matched no publication ({key[:40]}...)",
              file=sys.stderr)


def title_key(title):
    text = unicodedata.normalize("NFD", title)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def dedupe(publications):
    """Keep one entry per normalized title.

    Winner: most citations; then most recent year; then a fetched (OpenAlex)
    entry over a manual one; then whichever came first.
    """
    groups = {}
    for index, pub in enumerate(publications):
        groups.setdefault(title_key(pub["title"]), []).append((index, pub))

    kept = []
    for entries in groups.values():
        entries.sort(key=lambda item: (
            -item[1]["citations"],
            -(item[1]["year"] or 0),
            item[1]["source"] == "manual",
            item[0],
        ))
        winner = entries[0][1]
        kept.append(winner)
        for _, loser in entries[1:]:
            print(f'Dropped duplicate: "{loser["title"]}" '
                  f'({loser["year"]}, {loser["citations"]} citations, {loser["source"]})',
                  file=sys.stderr)
            if loser["source"] == "manual" and winner["source"] != "manual":
                print(f'  -> "{winner["title"]}" is now on OpenAlex; you can remove it '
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
    ap.add_argument("--orcid", default="0000-0002-8987-2299")
    ap.add_argument("--out", default="data/publications.json")
    ap.add_argument("--manual", default="data/manual_publications.json")
    ap.add_argument("--only-if-changed", action="store_true",
                    help="write only if total citations or publication count changed")
    ap.add_argument("--force", action="store_true",
                    help="always write (overrides --only-if-changed)")
    args = ap.parse_args()

    try:
        publications = [to_publication(w) for w in fetch_works(args.orcid)]
        publications = [p for p in publications if p["title"]]
        metrics = fetch_metrics(args.orcid)
    except Exception as exc:  # network error, HTTP 429, etc.
        sys.exit(f"Error fetching from OpenAlex: {exc}")

    if not publications:
        sys.exit("No publications returned by OpenAlex. Existing JSON left untouched.")
    print(f"Fetched {len(publications)} works from OpenAlex.", file=sys.stderr)

    manual, hidden = load_manual(args.manual)
    publications = dedupe(publications + manual)
    apply_hidden(publications, hidden)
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
