"""A small, fully deterministic Yu-Gi-Oh price database used to prove that the
Yu-Gi-Oh outputs did not change when the Pokémon section was added.

tests/fixtures/ygo_golden_outputs.json was generated from this fixture with
the Yu-Gi-Oh code as it was on main BEFORE the Pokémon change
(python -m tests.ygo_fixture <out.json>, run against that checkout).
"""
import json
import random
import sys
from datetime import date, timedelta

SETS = ["Alpha Legends", "Beta Storm", "Gamma Vault", "Tournament Pack 1", "Cheap Commons"]
PRINTINGS = ["1st Edition", "Unlimited", "Limited", "Normal"]
DAYS = 14


def build_fixture_db(db_path):
    from scripts.fetch_prices import init_db
    rng = random.Random(20261230)
    start = date(2026, 6, 1)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(DAYS)]
    conn = init_db(db_path)
    prices, printing_prices = [], []
    for product_id in range(1000, 1140):
        set_name = SETS[product_id % len(SETS)]
        if set_name == "Cheap Commons":
            base = rng.choice([0.3, 0.6, 1.1, 1.8])
        else:
            base = rng.choice([0.5, 1.5, 2.5, 3.2, 6.0, 12.0, 30.0, 80.0])
        pattern = rng.choice(["flat", "ramp_up", "ramp_down", "spike", "step_up", "noisy_up", "revert"])
        card_name = f"Fixture Card {product_id}"
        for printing in rng.sample(PRINTINGS, rng.choice([1, 2, 2, 3])):
            scale = 1.0 + 0.15 * PRINTINGS.index(printing)
            for day, day_str in enumerate(dates):
                market = _price(base * scale, pattern, day, rng)
                low = round(market * rng.choice([0.7, 0.9, 0.95, 1.0, 2.4]), 2)
                if rng.random() < 0.03:
                    continue  # a missing day now and then
                row = (low, round(market * 1.1, 2), round(market * 3, 2), market, None, day_str)
                printing_prices.append((product_id, printing, card_name, set_name, *row))
                if printing == PRINTINGS[product_id % 2]:
                    prices.append((product_id, card_name, set_name, *row))
    conn.executemany("INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", prices)
    conn.executemany("INSERT OR REPLACE INTO printing_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     printing_prices)
    conn.commit()
    conn.close()


def _price(base, pattern, day, rng):
    late = max(0, day - (DAYS - 7))
    if pattern == "ramp_up":
        value = base * (1 + 0.09 * late)
    elif pattern == "ramp_down":
        value = base * (1 - 0.07 * late)
    elif pattern == "spike":
        value = base * (2.2 if day == DAYS - 1 else 1.0)
    elif pattern == "step_up":
        value = base * (1.4 if day >= DAYS - 4 else 1.0)
    elif pattern == "noisy_up":
        value = base * (1 + 0.08 * late) * rng.choice([0.97, 1.0, 1.03])
    elif pattern == "revert":
        value = base * (1.5 if DAYS - 4 <= day < DAYS - 1 else 1.0)
    else:
        value = base
    return round(value, 2)


def compute_outputs(db_path):
    """Every public Yu-Gi-Oh list, serialised exactly as the daily scripts do."""
    from app.analysis import (calculate_penny_movers, calculate_sealed_gainers,
                              calculate_top_gainers, calculate_top_losers)
    outputs = {
        "top_gainers.json": calculate_top_gainers(db_path, limit=50),
        "sealed_gainers.json": calculate_sealed_gainers(db_path),
        "top_losers.json": calculate_top_losers(db_path, limit=50),
        "penny_movers": calculate_penny_movers(db_path, limit=50),
    }
    return {name: json.dumps([] if frame.empty else frame.to_dict("records"), indent=2)
            for name, frame in outputs.items()}


if __name__ == "__main__":
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "prices.db")
        build_fixture_db(path)
        with open(sys.argv[1], "w") as f:
            json.dump(compute_outputs(path), f, indent=1)
