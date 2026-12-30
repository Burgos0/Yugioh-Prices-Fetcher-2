"""Build the Pokémon Top Gainers and Penny Gainers lists into data/pokemon_movers.json.

Usage:  python -m scripts.pokemon_gainers [--db data/pokemon.db] [--out data/pokemon_movers.json]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

from app.pokemon_analysis import PENNY_GAINERS, TOP_GAINERS, build_pokemon_lists

DB_PATH = "data/pokemon.db"
JSON_PATH = "data/pokemon_movers.json"
TITLES = {TOP_GAINERS: "POKÉMON TOP GAINERS (base $4+)", PENNY_GAINERS: "POKÉMON PENNY GAINERS (base under $4)"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--out", default=JSON_PATH)
    args = parser.parse_args(argv)

    if not os.path.exists(args.db):
        print(f"ERROR: {args.db} does not exist; run scripts.pokemon_fetch first.")
        return 1
    result = build_pokemon_lists(args.db)
    # Not enough (or gappy) history: keep whatever lists are already published.
    error = result.pop("error", None)
    if error or result["recent_dates"] is None:
        reason = error or f"only {result['days_available']} days of Pokémon prices; need at least 9"
        print(f"ERROR: Pokémon lists not rebuilt: {reason}.")
        return 1
    result["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tmp_path = args.out + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(result, f, indent=1)
    os.replace(tmp_path, args.out)

    print(f"Price date: {result['price_date']}  ({result['days_available']} days of history)")
    for list_name in (TOP_GAINERS, PENNY_GAINERS):
        block = result[list_name]
        funnel = block["funnel"]
        print("\n" + "=" * 118)
        print(TITLES[list_name])
        print("=" * 118)
        print(f"{'#':<4}{'Card':<44}{'Set':<34}{'Printing':<18}{'Base':>8}{'Now':>9}{'Gain %':>9}")
        for row in block["rows"]:
            print(f"{row['rank']:<4}{(row['card_name'] or '')[:42]:<44}{(row['set_name'] or '')[:32]:<34}"
                  f"{row['printing'][:16]:<18}{row['baseline_value']:>8.2f}{row['current_value']:>9.2f}"
                  f"{row['percent_gain']:>8.1f}%")
        print(f"Rising singles: {funnel['rising_singles']:,} | removed by the six rules: "
              f"{funnel['removed_by_six_rules']:,} | removed by price-changed-days "
              f"(min {funnel['min_price_change_days']} of 30): {funnel['removed_by_price_change_days']:,} "
              f"| passed: {funnel['passed_all_filters']:,} | shown: {funnel['shown']}")
    print(f"\nSaved to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
