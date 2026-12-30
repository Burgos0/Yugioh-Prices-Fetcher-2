"""Pokémon Top Gainers and Penny Gainers, read from data/pokemon.db.

Uses the Yu-Gi-Oh confirmation filter (app.analysis.detect_spike, all six
rules, called unchanged) plus one Pokémon-only rule: the market price must
have changed on enough of the last 30 days. Nothing here writes to or reads
from the Yu-Gi-Oh database.
"""
import sqlite3
from datetime import timedelta

import pandas as pd

from app.analysis import detect_spike, _select_weekly_mover_windows

# ---- Settings ---------------------------------------------------------------
TOP_GAINERS_MIN_BASE = 4.00        # base (week-ago 3-day median) >= $4 -> Top Gainers
PENNY_MIN_BASE = 0.25              # Penny Gainers: $0.25 <= base < $4 ...
PENNY_MIN_DOLLAR_GAIN = 0.25       # ... gain at least $0.25 ...
PENNY_MIN_PERCENT_GAIN = 20.0      # ... and at least 20%

# Pokémon-only rule: the market price must have changed on at least this many
# of the last PRICE_CHANGE_WINDOW_DAYS days. One setting per list.
PRICE_CHANGE_WINDOW_DAYS = 30
# Chosen from the 12-month filter test (scripts/research/pokemon_filter_backtest.py):
# at 10 days the share of listed Top Gainers whose price then sat frozen for a
# week fell from 36% to 3% with ~29 cards a day left; for Penny Gainers 5 days
# already cut it from 14% to 5%, and 10 only made the list shorter.
TOP_GAINERS_MIN_PRICE_CHANGE_DAYS = 10
PENNY_GAINERS_MIN_PRICE_CHANGE_DAYS = 5
PRICE_CHANGE_EPSILON = 0.005       # same "did it move" threshold as detect_spike rule 4

LIST_LIMIT = 50                    # at most 50 per list; never padded
HISTORY_DAYS = 45
# The 9 daily snapshots used (3 recent + 3 from about a week ago) normally span
# 8 days. If days are missing (e.g. a half-finished backfill) the "week ago"
# window could really be weeks old, so refuse to build lists past this span.
MAX_WINDOW_SPAN_DAYS = 11

TOP_GAINERS = "top_gainers"
PENNY_GAINERS = "penny_gainers"
MIN_PRICE_CHANGE_DAYS = {
    TOP_GAINERS: TOP_GAINERS_MIN_PRICE_CHANGE_DAYS,
    PENNY_GAINERS: PENNY_GAINERS_MIN_PRICE_CHANGE_DAYS,
}


def classify_list(baseline_value, current_value):
    """Which list a rising card belongs to, or None. The $4 line is on the BASE price."""
    if current_value <= baseline_value:
        return None
    if baseline_value >= TOP_GAINERS_MIN_BASE:
        return TOP_GAINERS
    if baseline_value < PENNY_MIN_BASE:
        return None
    dollar_gain = current_value - baseline_value
    if dollar_gain < PENNY_MIN_DOLLAR_GAIN:
        return None
    if dollar_gain / baseline_value * 100 < PENNY_MIN_PERCENT_GAIN:
        return None
    return PENNY_GAINERS


def price_change_days(history, latest_date, window_days=PRICE_CHANGE_WINDOW_DAYS):
    """Number of days in the last `window_days` days (ending at latest_date) on
    which the market price differed from the previous recorded day's price.

    `history` has `date` and `market_price` columns for ONE card printing.
    """
    prices = history[history["market_price"].notna()].sort_values("date")
    changed = prices["market_price"].diff().abs() > PRICE_CHANGE_EPSILON
    in_window = prices["date"] > latest_date - timedelta(days=window_days)
    return int((changed & in_window).sum())


def _window_dates(conn, as_of=None):
    query = "SELECT date FROM days WHERE source != 'missing'"
    params = ()
    if as_of is not None:
        query += " AND date <= ?"
        params = (as_of,)
    dates = [row[0] for row in conn.execute(query + " ORDER BY date", params)]
    if not dates:
        return []
    cutoff = (pd.Timestamp(dates[-1]) - timedelta(days=HISTORY_DAYS - 1)).strftime("%Y-%m-%d")
    return [d for d in dates if d >= cutoff]


def find_candidates(conn, as_of=None):
    """Every single (product + printing) whose price rose into one of the two
    lists, with its six-rule status and price-change-day count.

    Returns (candidates_df, info). Works on the 45 days ending at `as_of`
    (default: the latest day in the database), so the same code serves the
    daily lists and the historical filter test.
    """
    dates = _window_dates(conn, as_of)
    info = {"price_date": dates[-1] if dates else None, "days_available": len(dates)}
    windows = _select_weekly_mover_windows(pd.DataFrame({"date": pd.to_datetime(dates)}))
    if windows is None:
        return pd.DataFrame(), info
    recent_dates, baseline_dates = windows
    latest_date = pd.Timestamp(dates[-1])
    as_text = lambda stamps: [pd.Timestamp(s).strftime("%Y-%m-%d") for s in stamps]
    info["window_span_days"] = int((latest_date - pd.Timestamp(min(baseline_dates))).days)
    if info["window_span_days"] > MAX_WINDOW_SPAN_DAYS:
        info["error"] = (f"price history has gaps: the comparison windows span "
                         f"{info['window_span_days']} days (max {MAX_WINDOW_SPAN_DAYS})")
        return pd.DataFrame(), info
    info["recent_dates"], info["baseline_dates"] = as_text(recent_dates), as_text(baseline_dates)

    # Singles only: the product must have a card Number. Unknown products are left out.
    window_days = info["recent_dates"] + info["baseline_dates"]
    df = pd.read_sql(
        f"""SELECT p.date, p.product_id, p.printing, p.market_price
            FROM prices p JOIN products m ON m.product_id = p.product_id
            WHERE m.card_number IS NOT NULL AND p.market_price IS NOT NULL
              AND p.date IN ({','.join('?' * len(window_days))})""",
        conn, params=window_days)
    if df.empty:
        return pd.DataFrame(), info
    df["date"] = pd.to_datetime(df["date"])
    identity = ["product_id", "printing"]

    def window_median(window):
        rows = df[df["date"].isin(window)].groupby(identity)["market_price"]
        medians = rows.median()
        return medians[rows.count() == len(window)]   # a price on all 3 days, like Yu-Gi-Oh

    table = pd.concat([window_median(baseline_dates).rename("baseline_value"),
                       window_median(recent_dates).rename("current_value")],
                      axis=1, join="inner").reset_index()
    table["list"] = [classify_list(b, c)
                     for b, c in zip(table["baseline_value"], table["current_value"])]
    table = table[table["list"].notna()].reset_index(drop=True)
    if table.empty:
        return table, info
    table["dollar_gain"] = table["current_value"] - table["baseline_value"]
    table["percent_gain"] = table["dollar_gain"] / table["baseline_value"] * 100

    # Full window history, only for the candidates.
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _candidates (product_id INTEGER, printing TEXT, "
                 "PRIMARY KEY (product_id, printing))")
    conn.execute("DELETE FROM _candidates")
    conn.executemany("INSERT INTO _candidates VALUES (?, ?)",
                     [(int(pid), printing) for pid, printing in zip(table["product_id"], table["printing"])])
    history = pd.read_sql(
        """SELECT p.date, p.product_id, p.printing, p.market_price, p.low_price
           FROM prices p JOIN _candidates c
             ON c.product_id = p.product_id AND c.printing = p.printing
           WHERE p.date >= ? AND p.date <= ?""",
        conn, params=(dates[0], dates[-1]))
    history["date"] = pd.to_datetime(history["date"])
    grouped = history.groupby(identity, sort=False)

    statuses, change_days = [], []
    for product_id, printing, baseline_value, current_value in zip(
            table["product_id"], table["printing"], table["baseline_value"], table["current_value"]):
        rows = grouped.get_group((product_id, printing))
        statuses.append(detect_spike(product_id, baseline_value, current_value, rows,
                                     latest_date, recent_dates, printing, baseline_dates))
        change_days.append(price_change_days(rows, latest_date))
    table["status"] = statuses
    table["price_change_days"] = change_days
    return table, info


def select_list(candidates, list_name, min_price_change_days=None, limit=LIST_LIMIT):
    """Apply the filters to one list. Returns (rows_df, funnel).

    Only CONFIRMED cards that also pass the price-change-days rule are shown,
    ranked by percent gain. If fewer than `limit` pass, fewer are shown.
    """
    if min_price_change_days is None:
        min_price_change_days = MIN_PRICE_CHANGE_DAYS[list_name]
    if candidates.empty:
        candidates = pd.DataFrame(columns=["list", "status", "price_change_days", "percent_gain"])
    rows = candidates[candidates["list"] == list_name]
    confirmed = rows[rows["status"] == "CONFIRMED"]
    passed = confirmed[confirmed["price_change_days"] >= min_price_change_days]
    shown = passed.sort_values("percent_gain", ascending=False).head(limit).copy()
    shown.insert(0, "rank", range(1, len(shown) + 1))
    funnel = {
        "rising_singles": int(len(rows)),
        "removed_by_six_rules": int(len(rows) - len(confirmed)),
        "removed_by_price_change_days": int(len(confirmed) - len(passed)),
        "passed_all_filters": int(len(passed)),
        "shown": int(len(shown)),
        "min_price_change_days": int(min_price_change_days),
    }
    return shown, funnel


def build_pokemon_lists(db_path, as_of=None):
    """Both lists plus everything the site needs, as one JSON-ready dict."""
    conn = sqlite3.connect(db_path)
    try:
        candidates, info = find_candidates(conn, as_of)
        result = {
            "error": info.get("error"),
            "price_date": info["price_date"],
            "days_available": info["days_available"],
            "recent_dates": info.get("recent_dates"),
            "baseline_dates": info.get("baseline_dates"),
            "settings": {
                "top_gainers_min_base": TOP_GAINERS_MIN_BASE,
                "penny_min_base": PENNY_MIN_BASE,
                "penny_min_dollar_gain": PENNY_MIN_DOLLAR_GAIN,
                "penny_min_percent_gain": PENNY_MIN_PERCENT_GAIN,
                "price_change_window_days": PRICE_CHANGE_WINDOW_DAYS,
            },
            "histories": {},
        }
        shown_keys = []
        for list_name in (TOP_GAINERS, PENNY_GAINERS):
            shown, funnel = select_list(candidates, list_name)
            records = []
            for row in shown.to_dict("records"):
                meta = conn.execute(
                    """SELECT m.name, g.name, m.card_number, m.rarity
                       FROM products m LEFT JOIN groups g ON g.group_id = m.group_id
                       WHERE m.product_id = ?""", (int(row["product_id"]),)).fetchone()
                records.append({
                    "rank": int(row["rank"]),
                    "product_id": int(row["product_id"]),
                    "printing": row["printing"],
                    "card_name": meta[0],
                    "set_name": meta[1],
                    "card_number": meta[2],
                    "rarity": meta[3],
                    "baseline_value": round(float(row["baseline_value"]), 2),
                    "current_value": round(float(row["current_value"]), 2),
                    "dollar_gain": round(float(row["dollar_gain"]), 2),
                    "percent_gain": round(float(row["percent_gain"]), 2),
                    "price_change_days": int(row["price_change_days"]),
                    "status": row["status"],
                })
                shown_keys.append((int(row["product_id"]), row["printing"]))
            result[list_name] = {"rows": records, "funnel": funnel}

        # Price history of every listed card, so card pages need no database.
        for product_id, printing in shown_keys:
            points = conn.execute(
                """SELECT date, market_price FROM prices
                   WHERE product_id = ? AND printing = ? AND market_price IS NOT NULL
                     AND date <= ? ORDER BY date""",
                (product_id, printing, info["price_date"])).fetchall()
            result["histories"][history_key(product_id, printing)] = [list(p) for p in points]
        return result
    finally:
        conn.close()


def history_key(product_id, printing):
    return f"{int(product_id)}|{printing}"
