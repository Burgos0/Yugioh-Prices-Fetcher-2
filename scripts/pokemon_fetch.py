"""Pokémon daily price fetcher (TCGCSV category 3), kept apart from Yu-Gi-Oh.

Everything Pokémon lives in its own database, data/pokemon.db, so nothing
here can touch data/prices.db.

What one run does:
  1. Fetch today's price rows for EVERY Pokémon product (no price floor).
  2. Refresh product metadata for sets that contain products we have not
     seen. A product with a card Number is a single; one without is sealed.
  3. Backfill any date missing from the rolling window out of TCGCSV's
     daily archives. Each archive is downloaded at most once: loaded dates
     are recorded in the `days` table and the raw files stay in the cache.
  4. Delete everything older than RETENTION_DAYS.

Dates: a row is dated by the TCGCSV refresh it came from (last-updated.txt),
which is also the date in the archive file name, so live days and backfilled
days line up.

Usage:
    python -m scripts.pokemon_fetch                 # daily run
    python -m scripts.pokemon_fetch --backfill-only # only fill missing days
    python -m scripts.pokemon_fetch --readonly-cache DIR   # extra archive
        folder that is read but never written (already-downloaded archives)
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Reused as-is (read-only imports): the paced/retrying JSON client and the
# 7z helpers. Nothing in the Yu-Gi-Oh fetcher is modified.
from scripts.fetch_prices import TCGCSVClient, extract_archive, find_category_dir

CATEGORY_ID = 3  # Pokémon on TCGplayer/TCGCSV
BASE_API = "https://tcgcsv.com/tcgplayer"
LAST_UPDATED_URL = "https://tcgcsv.com/last-updated.txt"
ARCHIVE_URL_TEMPLATE = "https://tcgcsv.com/archive/tcgplayer/prices-{date}.ppmd.7z"
USER_AGENT = "TCGTrending/1.0 (tcgtrending.com)"

DB_PATH = "data/pokemon.db"
ARCHIVE_CACHE_DIR = "data/pokemon_archive_cache"

RETENTION_DAYS = 45              # rolling window of Pokémon prices kept in the DB
MIN_EXPECTED_DAILY_ROWS = 30000  # a normal day is ~45,000 rows
MAX_FAILED_GROUP_SHARE = 0.02    # refuse a live day with more than 2% of sets missing
ARCHIVE_DOWNLOAD_INTERVAL = 10.0   # seconds between archive downloads (be polite)
ARCHIVE_MISSING_GRACE_DAYS = 3     # a 404 this recent may just not be published yet
ARCHIVE_RATE_LIMIT_BACKOFF = 120.0   # first pause after a 429; doubles each time in a row
ARCHIVE_MAX_RATE_LIMIT_HITS = 3      # give up for this run after this many 429s in a row
BACKFILL_TIME_BUDGET_SECONDS = 20 * 60   # stop cleanly (and save progress) after this long
REQUEST_TIMEOUT = 60

PRICE_FIELDS = ("lowPrice", "midPrice", "highPrice", "marketPrice", "directLowPrice")


class ArchiveNotFound(RuntimeError):
    pass


class ArchiveRateLimited(RuntimeError):
    pass


# --------------------------------------------------------------------- database

def init_db(db_path=DB_PATH):
    directory = os.path.dirname(db_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS prices (
        date TEXT NOT NULL,
        product_id INTEGER NOT NULL,
        printing TEXT NOT NULL,
        low_price REAL,
        mid_price REAL,
        high_price REAL,
        market_price REAL,
        direct_low_price REAL,
        PRIMARY KEY (date, product_id, printing)
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS products (
        product_id INTEGER PRIMARY KEY,
        group_id INTEGER,
        name TEXT,
        card_number TEXT,          -- NULL = no card Number = sealed product
        rarity TEXT,
        fetched_at TEXT
    );
    CREATE TABLE IF NOT EXISTS groups (
        group_id INTEGER PRIMARY KEY,
        name TEXT
    );
    -- One row per date we have dealt with, so no archive is fetched twice.
    -- source: 'live', 'archive', or 'missing' (TCGCSV has no archive for it).
    CREATE TABLE IF NOT EXISTS days (
        date TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        loaded_at TEXT NOT NULL
    );
    """)
    conn.commit()
    return conn


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def price_rows(items, date_str):
    """Turn raw TCGCSV price items into DB rows. Keeps every row that has any price."""
    rows = {}
    for item in items:
        product_id = item.get("productId")
        if product_id is None:
            continue
        values = tuple(item.get(field) for field in PRICE_FIELDS)
        if all(value is None for value in values):
            continue
        printing = item.get("subTypeName") or "Unspecified"
        rows[(product_id, printing)] = (date_str, product_id, printing, *values)
    return list(rows.values())


def write_day(conn, date_str, rows, source, min_rows=None):
    """Replace one date's rows in a single transaction; refuse a short day."""
    if min_rows is None:
        min_rows = MIN_EXPECTED_DAILY_ROWS
    if len(rows) < min_rows:
        raise RuntimeError(
            f"Only {len(rows):,} Pokémon rows for {date_str}; expected at least {min_rows:,}")
    with conn:
        conn.execute("DELETE FROM prices WHERE date = ?", (date_str,))
        conn.executemany("INSERT OR REPLACE INTO prices VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.execute("INSERT OR REPLACE INTO days VALUES (?, ?, ?, ?)",
                     (date_str, source, len(rows), _now_iso()))


def window_dates(latest_date_str, retention_days=RETENTION_DAYS):
    """The dates the rolling window holds, oldest first, ending at latest_date_str."""
    latest = date.fromisoformat(latest_date_str)
    return [(latest - timedelta(days=offset)).isoformat()
            for offset in range(retention_days - 1, -1, -1)]


def prune(conn, latest_date_str, retention_days=RETENTION_DAYS):
    """Drop everything older than the rolling window. Returns rows deleted."""
    cutoff = window_dates(latest_date_str, retention_days)[0]
    with conn:
        deleted = conn.execute("DELETE FROM prices WHERE date < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM days WHERE date < ?", (cutoff,))
    return deleted


# --------------------------------------------------------------------- metadata

def parse_product(product, fetched_at=None):
    """Singles carry an extendedData entry named "Number" (e.g. "35/119");
    booster boxes, packs, ETBs, tins and code cards do not. Same rule as the
    pokemon-sniper repo."""
    fields = {entry.get("name"): entry.get("value")
              for entry in (product.get("extendedData") or []) if entry.get("name")}

    def clean(value):
        value = None if value is None else str(value).strip()
        return value or None

    return (product["productId"], product.get("groupId"), product.get("name"),
            clean(fields.get("Number")), clean(fields.get("Rarity")),
            fetched_at or _now_iso())


def is_single(parsed_product):
    return parsed_product[3] is not None


def save_groups(conn, groups):
    with conn:
        conn.executemany("INSERT OR REPLACE INTO groups VALUES (?, ?)",
                         [(g["groupId"], g.get("name")) for g in groups if "groupId" in g])


def refresh_products(conn, client, group_ids):
    """Fetch product metadata for the given sets. Best effort per set."""
    saved = 0
    for group_id in sorted(group_ids):
        try:
            products = client.fetch_json(f"{BASE_API}/{CATEGORY_ID}/{group_id}/products")
            rows = [parse_product(p) for p in products if p.get("productId") is not None]
            with conn:
                conn.executemany("INSERT OR REPLACE INTO products VALUES (?, ?, ?, ?, ?, ?)", rows)
            saved += len(rows)
        except Exception as error:  # metadata is retried on the next run
            print(f"Warning: could not fetch products for set {group_id}: {error}")
    return saved


def groups_with_unknown_products(conn, date_str, group_of_product):
    """Sets holding a priced product we have no metadata for yet."""
    known = {row[0] for row in conn.execute("SELECT product_id FROM products")}
    return {group_of_product[pid]
            for (pid,) in conn.execute(
                "SELECT DISTINCT product_id FROM prices WHERE date = ?", (date_str,))
            if pid not in known and pid in group_of_product}


# --------------------------------------------------------------------- live day

def fetch_last_updated(client):
    client._pace()
    response = client.session.get(LAST_UPDATED_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return datetime.fromisoformat(response.text.strip().replace("+0000", "+00:00"))


def data_date(last_updated):
    return last_updated.astimezone(timezone.utc).strftime("%Y-%m-%d")


def fetch_live_day(conn, client):
    """Fetch every Pokémon set's prices and store them under TCGCSV's refresh date."""
    last_updated = fetch_last_updated(client)
    date_str = data_date(last_updated)
    print(f"TCGCSV last updated {last_updated.isoformat()} -> price date {date_str}")

    groups = client.fetch_json(f"{BASE_API}/{CATEGORY_ID}/groups")
    save_groups(conn, groups)
    group_ids = [g["groupId"] for g in groups if "groupId" in g]

    rows, failed, group_of_product = [], [], {}
    for group_id in group_ids:
        try:
            items = client.fetch_json(f"{BASE_API}/{CATEGORY_ID}/{group_id}/prices")
        except Exception as error:
            failed.append(group_id)
            print(f"Warning: prices failed for set {group_id}: {error}")
            continue
        for item in items:
            if item.get("productId") is not None:
                group_of_product[item["productId"]] = group_id
        rows.extend(price_rows(items, date_str))

    if len(failed) > len(group_ids) * MAX_FAILED_GROUP_SHARE:
        raise RuntimeError(f"{len(failed)} of {len(group_ids)} Pokémon sets failed; not saving")
    if fetch_last_updated(client) != last_updated:
        raise RuntimeError("TCGCSV refreshed during the fetch; not saving a mixed day")

    write_day(conn, date_str, rows, "live")
    print(f"Saved {len(rows):,} Pokémon price rows for {date_str} "
          f"({len(group_ids) - len(failed)} sets, {len(failed)} failed)")

    unknown = groups_with_unknown_products(conn, date_str, group_of_product)
    if unknown:
        saved = refresh_products(conn, client, unknown)
        print(f"Refreshed metadata for {len(unknown)} sets ({saved:,} products)")
    return date_str


# --------------------------------------------------------------------- archives

def archive_file_name(date_str):
    return f"prices-{date_str}.ppmd.7z"


def find_cached_archive(date_str, cache_dirs):
    for cache_dir in cache_dirs:
        path = os.path.join(cache_dir, archive_file_name(date_str))
        if cache_dir and os.path.isfile(path):
            return path
    return None


def download_archive(date_str, cache_dir, session=None):
    """Download one archive into cache_dir (via a .part file). Never retries a
    404 or 429 here; the caller decides."""
    os.makedirs(cache_dir, exist_ok=True)
    dest = os.path.join(cache_dir, archive_file_name(date_str))
    response = (session or requests).get(
        ARCHIVE_URL_TEMPLATE.format(date=date_str), headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT, stream=True)
    if response.status_code in (403, 404):
        raise ArchiveNotFound(f"No archive for {date_str} (HTTP {response.status_code})")
    if response.status_code == 429:
        raise ArchiveRateLimited(f"Rate limited on {date_str}")
    response.raise_for_status()
    with open(dest + ".part", "wb") as f:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            f.write(chunk)
    os.replace(dest + ".part", dest)
    return dest


def read_archive(archive_path, date_str):
    """Extract only the Pokémon folder of one archive and return its price rows
    plus {product_id: group_id}."""
    tmp = tempfile.mkdtemp(prefix="pokemon_archive_")
    try:
        try:
            # Fast path: unpack only <date>/3/, the Pokémon folder.
            result = subprocess.run(
                ["7z", "x", archive_path, f"-o{tmp}", "-y", f"{date_str}/{CATEGORY_ID}/*"],
                capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(result.stderr or result.stdout)
            category_dir = find_category_dir(tmp, CATEGORY_ID)
        except RuntimeError:
            extract_archive(archive_path, tmp)   # unexpected layout: unpack everything
            category_dir = find_category_dir(tmp, CATEGORY_ID)
        rows, group_of_product = [], {}
        for group_id in os.listdir(category_dir):
            price_file = os.path.join(category_dir, group_id, "prices")
            if not os.path.isfile(price_file):
                continue
            with open(price_file) as f:
                data = json.load(f)
            items = data.get("results", data) if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for item in items:
                if item.get("productId") is not None:
                    group_of_product[item["productId"]] = int(group_id)
            rows.extend(price_rows(items, date_str))
        return rows, group_of_product
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def backfill(conn, latest_date_str, cache_dir=ARCHIVE_CACHE_DIR, readonly_cache_dirs=(),
             download=download_archive, sleep=time.sleep, client=None,
             time_budget=BACKFILL_TIME_BUDGET_SECONDS):
    """Fill every date of the rolling window that the `days` table does not have.

    Returns {"loaded": [...], "downloaded": [...], "missing": [...], "failed": [...]}.
    A failure on one date never aborts the others. When TCGCSV rate-limits us
    the same date is retried after a growing pause; repeated rate limits or
    the time budget end the backfill for this run, and the next run picks up
    exactly where this one stopped (finished dates are never fetched again).
    """
    done = {row[0] for row in conn.execute("SELECT date FROM days")}
    todo = [d for d in window_dates(latest_date_str) if d not in done]
    report = {"loaded": [], "downloaded": [], "missing": [], "failed": []}
    deadline = time.monotonic() + time_budget
    rate_limit_hits = 0
    group_of_product = {}
    last_download_at = None

    for index, date_str in enumerate(todo):
        stop = False
        while True:
            if time.monotonic() > deadline:
                print("Backfill time budget used up; it resumes on the next run.")
                stop = True
                break
            try:
                path = find_cached_archive(date_str, [cache_dir, *readonly_cache_dirs])
                if path is None:
                    if last_download_at is not None:
                        wait = ARCHIVE_DOWNLOAD_INTERVAL - (time.monotonic() - last_download_at)
                        if wait > 0:
                            sleep(wait)
                    last_download_at = time.monotonic()
                    path = download(date_str, cache_dir)
                    report["downloaded"].append(date_str)
                rows, groups_seen = read_archive(path, date_str)
                write_day(conn, date_str, rows, "archive")
                group_of_product.update(groups_seen)
                report["loaded"].append(date_str)
                rate_limit_hits = 0
                print(f"Backfilled {date_str}: {len(rows):,} rows", flush=True)
            except ArchiveNotFound as error:
                age = (date.fromisoformat(latest_date_str) - date.fromisoformat(date_str)).days
                if age >= ARCHIVE_MISSING_GRACE_DAYS:
                    with conn:  # remembered, so it is never requested again
                        conn.execute("INSERT OR REPLACE INTO days VALUES (?, 'missing', 0, ?)",
                                     (date_str, _now_iso()))
                report["missing"].append(date_str)
                print(f"Warning: {error}")
            except ArchiveRateLimited as error:
                rate_limit_hits += 1
                if rate_limit_hits > ARCHIVE_MAX_RATE_LIMIT_HITS:
                    print(f"Warning: {error}. Stopping backfill; it resumes on the next run.")
                    stop = True
                    break
                pause = ARCHIVE_RATE_LIMIT_BACKOFF * 2 ** (rate_limit_hits - 1)
                print(f"Rate limited on {date_str}; pausing {pause:.0f}s, then retrying it.", flush=True)
                sleep(pause)
                continue
            except Exception as error:
                report["failed"].append(date_str)
                print(f"Warning: backfill of {date_str} failed: {error}")
            break
        if stop:
            report["failed"].extend(todo[index:])
            break

    # Archives hold prices only; make sure every backfilled product has metadata.
    if group_of_product and client is not None:
        known = {row[0] for row in conn.execute("SELECT product_id FROM products")}
        unknown_groups = {gid for pid, gid in group_of_product.items() if pid not in known}
        if unknown_groups:
            if not conn.execute("SELECT 1 FROM groups LIMIT 1").fetchone():
                save_groups(conn, client.fetch_json(f"{BASE_API}/{CATEGORY_ID}/groups"))
            saved = refresh_products(conn, client, unknown_groups)
            print(f"Refreshed metadata for {len(unknown_groups)} sets ({saved:,} products)")
    return report


# --------------------------------------------------------------------- entry point

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--cache-dir", default=ARCHIVE_CACHE_DIR)
    parser.add_argument("--readonly-cache", action="append", default=[],
                        help="Folder of already-downloaded archives; read, never written.")
    parser.add_argument("--backfill-only", action="store_true",
                        help="Skip the live fetch; only fill missing days up to --latest.")
    parser.add_argument("--latest", default=None,
                        help="Latest date for --backfill-only (default: TCGCSV's refresh date).")
    parser.add_argument("--backfill-minutes", type=float, default=BACKFILL_TIME_BUDGET_SECONDS / 60,
                        help="Stop backfilling after this many minutes; the next run resumes.")
    args = parser.parse_args(argv)

    conn = init_db(args.db)
    client = TCGCSVClient()
    client.session.headers.update({"User-Agent": USER_AGENT})
    try:
        if args.backfill_only:
            latest = args.latest or data_date(fetch_last_updated(client))
        else:
            latest = fetch_live_day(conn, client)

        # The live day is safely stored; a backfill problem is only a warning.
        try:
            report = backfill(conn, latest, args.cache_dir, args.readonly_cache, client=client,
                              time_budget=args.backfill_minutes * 60)
            print(f"Backfill: {len(report['loaded'])} loaded "
                  f"({len(report['downloaded'])} downloaded), "
                  f"{len(report['missing'])} missing, {len(report['failed'])} still to do")
        except Exception as error:
            print(f"Warning: backfill stopped: {error}")

        deleted = prune(conn, latest)
        days = conn.execute(
            "SELECT COUNT(*), MIN(date), MAX(date) FROM days WHERE source != 'missing'").fetchone()
        total = conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
        print(f"Pruned {deleted:,} rows older than {RETENTION_DAYS} days. "
              f"Database now holds {days[0]} days ({days[1]} to {days[2]}), {total:,} rows.")
        return 0
    except Exception as error:
        print(f"ERROR: Pokémon fetch failed: {error}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
