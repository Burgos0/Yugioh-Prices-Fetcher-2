"""Step 7: test the Pokémon filters on a year of history before choosing them.

Reads the raw daily archives already cached by the pokemon-sniper repo
(read-only: nothing is downloaded and that folder is never written to),
loads the Pokémon rows into a scratch database, then once a week builds the
lists exactly as the live site does (app.pokemon_analysis.find_candidates)
and checks what happened to the listed cards over the following 7 days.

Groups:   base under $4 (Penny Gainers) | base $4 to $5 | base $5 and up
Filters:  six Yu-Gi-Oh rules | + price changed on 5 of last 30 days | + 10 of 30

Usage:
    python -m scripts.research.pokemon_filter_backtest \
        --archives "~/Desktop/Project SNIPER/pokemon-sniper/data/archive_cache"
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import date, timedelta
from multiprocessing import Pool

import pandas as pd

from app import pokemon_analysis as pa
from scripts import pokemon_fetch

RESEARCH_DB = "data/research/pokemon_backtest.db"
RESULTS_JSON = "data/research/pokemon_filter_backtest.json"
LAST_ARCHIVE = "2026-11-20"
WEEKS = 52
FOLLOW_DAYS = 7
GROUPS = ("base under $4", "base $4 to $5", "base $5 and up")
# The two lists as the site shows them (Top Gainers = the $4-5 and $5+ groups together).
LIST_GROUPS = ("Penny Gainers list (base under $4)", "Top Gainers list (base $4 and up)")
ALL_GROUPS = GROUPS + LIST_GROUPS[1:]
FILTERS = (("six rules only", 0), ("+ changed 5 of 30 days", 5), ("+ changed 10 of 30 days", 10))


def as_of_dates(last_archive=LAST_ARCHIVE, weeks=WEEKS):
    last = date.fromisoformat(last_archive) - timedelta(days=FOLLOW_DAYS)
    return [(last - timedelta(days=7 * k)).isoformat() for k in range(weeks - 1, -1, -1)]


def _load_one(args):
    archive_dir, date_str = args
    path = os.path.join(archive_dir, pokemon_fetch.archive_file_name(date_str))
    if not os.path.isfile(path):
        return date_str, None
    rows, _ = pokemon_fetch.read_archive(path, date_str)
    return date_str, rows


def build_research_db(archive_dir, metadata_db, db_path=RESEARCH_DB, workers=6):
    """Load every needed day from the archive cache (skipping days already loaded)."""
    dates = as_of_dates()
    first = date.fromisoformat(dates[0]) - timedelta(days=pa.HISTORY_DAYS - 1)
    last = date.fromisoformat(LAST_ARCHIVE)
    wanted = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    conn = pokemon_fetch.init_db(db_path)
    done = {row[0] for row in conn.execute("SELECT date FROM days")}
    todo = [d for d in wanted if d not in done]
    print(f"Research DB: {len(wanted)} days needed ({wanted[0]} to {wanted[-1]}), {len(todo)} to load")
    with Pool(workers) as pool:
        for n, (date_str, rows) in enumerate(pool.imap_unordered(
                _load_one, [(archive_dir, d) for d in todo]), 1):
            if rows is None:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO days VALUES (?, 'missing', 0, '')", (date_str,))
            else:
                pokemon_fetch.write_day(conn, date_str, rows, "archive", min_rows=1)
            if n % 50 == 0:
                print(f"  loaded {n}/{len(todo)}")
    # Product metadata (card Number = single) comes from the live Pokémon database.
    conn.execute("ATTACH DATABASE ? AS live", (metadata_db,))
    with conn:
        conn.execute("INSERT OR REPLACE INTO products SELECT * FROM live.products")
        conn.execute("INSERT OR REPLACE INTO groups SELECT * FROM live.groups")
    conn.execute("DETACH DATABASE live")
    conn.close()


def group_of(baseline_value):
    if baseline_value < pa.TOP_GAINERS_MIN_BASE:
        return GROUPS[0]
    return GROUPS[1] if baseline_value < 5.0 else GROUPS[2]


def evaluate_week(args):
    db_path, as_of = args
    conn = sqlite3.connect(db_path)
    try:
        candidates, info = pa.find_candidates(conn, as_of)
        if info["price_date"] != as_of or candidates.empty:
            return as_of, None
        candidates["group"] = candidates["baseline_value"].map(group_of)
        end = (date.fromisoformat(as_of) + timedelta(days=FOLLOW_DAYS)).isoformat()
        out = {}
        for group in ALL_GROUPS:
            in_group = (candidates[candidates["baseline_value"] >= pa.TOP_GAINERS_MIN_BASE]
                        if group == LIST_GROUPS[1] else candidates[candidates["group"] == group])
            confirmed = in_group[in_group["status"] == "CONFIRMED"]
            out[group] = {"rising": int(len(in_group))}
            for label, min_days in FILTERS:
                passed = confirmed[confirmed["price_change_days"] >= min_days]
                listed = passed.sort_values("percent_gain", ascending=False).head(pa.LIST_LIMIT)
                no_change = held = held_and_changed = 0
                for row in listed.itertuples():
                    prices = [p for (p,) in conn.execute(
                        """SELECT market_price FROM prices WHERE product_id = ? AND printing = ?
                           AND date >= ? AND date <= ? AND market_price IS NOT NULL ORDER BY date""",
                        (int(row.product_id), row.printing, as_of, end))]
                    start_price, later = prices[0], prices[1:]
                    unchanged = all(abs(p - start_price) <= pa.PRICE_CHANGE_EPSILON for p in later)
                    no_change += unchanged
                    final_price = later[-1] if later else start_price
                    if final_price >= row.baseline_value + 0.5 * (row.current_value - row.baseline_value):
                        held += 1
                        held_and_changed += not unchanged
                out[group][label] = {"passed": int(len(passed)), "listed": int(len(listed)),
                                     "no_change_7d": int(no_change), "held_half_7d": held,
                                     "held_half_7d_of_changed": int(held_and_changed)}
        return as_of, out
    finally:
        conn.close()


def summarize(weekly):
    weeks = [w for w in weekly.values() if w is not None]
    summary = {}
    for group in ALL_GROUPS:
        summary[group] = {"avg_rising_per_day": sum(w[group]["rising"] for w in weeks) / len(weeks)}
        for label, _ in FILTERS:
            cells = [w[group][label] for w in weeks]
            listed = sum(c["listed"] for c in cells)
            summary[group][label] = {
                "avg_passed_per_day": sum(c["passed"] for c in cells) / len(weeks),
                "avg_listed_per_day": listed / len(weeks),
                "days_with_empty_list": sum(1 for c in cells if c["listed"] == 0),
                "listed_total": listed,
                "no_change_7d": sum(c["no_change_7d"] for c in cells),
                "held_half_7d": sum(c["held_half_7d"] for c in cells),
                "held_half_7d_of_changed": sum(c["held_half_7d_of_changed"] for c in cells),
            }
    return {"weeks": len(weeks), "groups": summary}


def print_summary(summary):
    print(f"\n{summary['weeks']} weekly list dates; listed = top {pa.LIST_LIMIT} by percent gain\n")
    for group in ALL_GROUPS:
        block = summary["groups"][group]
        print(f"{group}  (rising singles per day: {block['avg_rising_per_day']:.0f})")
        print(f"  {'filter':<26}{'pass/day':>9}{'listed/day':>11}{'listed':>8}"
              f"{'no change 7d':>15}{'held half 7d':>15}{'held, of those that moved':>27}")
        for label, _ in FILTERS:
            c = block[label]
            n = max(c["listed_total"], 1)
            moved = max(c["listed_total"] - c["no_change_7d"], 1)
            print(f"  {label:<26}{c['avg_passed_per_day']:>9.1f}{c['avg_listed_per_day']:>11.1f}"
                  f"{c['listed_total']:>8}"
                  f"{c['no_change_7d']:>8} ({c['no_change_7d'] / n:>4.0%})"
                  f"{c['held_half_7d']:>8} ({c['held_half_7d'] / n:>4.0%})"
                  f"{c['held_half_7d_of_changed']:>14} of {moved:<5}({c['held_half_7d_of_changed'] / moved:>4.0%})")
        print()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--archives", required=True, help="Folder of cached prices-YYYY-MM-DD.ppmd.7z (read only)")
    parser.add_argument("--metadata-db", default=pokemon_fetch.DB_PATH)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(argv)
    os.makedirs(os.path.dirname(RESEARCH_DB), exist_ok=True)
    build_research_db(os.path.expanduser(args.archives), args.metadata_db, workers=args.workers)

    weekly = {}
    with Pool(args.workers) as pool:
        for as_of, result in pool.imap_unordered(evaluate_week, [(RESEARCH_DB, d) for d in as_of_dates()]):
            weekly[as_of] = result
            print(f"  evaluated {as_of}" + ("" if result else "  (no data for that day; skipped)"), flush=True)
    summary = summarize(weekly)
    with open(RESULTS_JSON, "w") as f:
        json.dump({"summary": summary, "weekly": dict(sorted(weekly.items()))}, f, indent=1)
    print_summary(summary)
    print(f"Saved to {RESULTS_JSON}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
