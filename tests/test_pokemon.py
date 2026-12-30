"""Pokémon section: data rules, the two lists, the filter, storage, pages,
and proof that the Yu-Gi-Oh outputs are unchanged."""
import json
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

import pandas as pd

from app import create_app, pokemon_analysis as pa, pokemon_routes
from scripts import pokemon_fetch, pokemon_snapshot
from tests import ygo_fixture

LATEST = date(2026, 12, 29)
DAYS = 40
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def day(offset):
    """offset 0 = latest day, -1 = the day before, ..."""
    return (LATEST + timedelta(days=offset)).isoformat()


def rising_prices(base, final, busy=True):
    """40 daily prices: `base` through the week-ago window, then up to `final`.

    busy=True  -> the price also moves on many earlier days (passes the
                  price-changed-days rule).
    busy=False -> the price moves on exactly 2 days: enough for the six
                  Yu-Gi-Oh rules, too few for the Pokémon rule.
    """
    prices = {}
    for offset in range(-(DAYS - 1), 1):
        if offset <= -6:
            price = base
            if busy and offset < -9 and offset % 2 == 0:
                price = round(base + 0.02, 2)   # small real moves before the baseline window
        elif offset <= -4:
            price = round((base + final) / 2, 2)
        else:
            price = final
        prices[offset] = price
    return prices


class PokemonDb:
    """A throwaway Pokémon database for tests."""

    def __init__(self, test):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "pokemon.db")
        self.conn = pokemon_fetch.init_db(self.path)
        test.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO groups VALUES (1, 'Test Set')")
        for offset in range(-(DAYS - 1), 1):
            self.conn.execute("INSERT INTO days VALUES (?, 'archive', 1, '')", (day(offset),))
        self.conn.commit()

    def add(self, product_id, name, prices, printing="Holofoil", card_number="1/100"):
        self.conn.execute("INSERT INTO products VALUES (?, 1, ?, ?, 'Rare', '')",
                          (product_id, name, card_number))
        self.conn.executemany(
            "INSERT INTO prices VALUES (?, ?, ?, ?, NULL, NULL, ?, NULL)",
            [(day(offset), product_id, printing, round(price * 0.95, 2), price)
             for offset, price in prices.items()])
        self.conn.commit()

    def lists(self):
        return pa.build_pokemon_lists(self.path)


def names(result, list_name):
    return [row["card_name"] for row in result[list_name]["rows"]]


class SinglesVsSealedTests(unittest.TestCase):
    def test_product_with_card_number_is_single_without_is_sealed(self):
        single = pokemon_fetch.parse_product({
            "productId": 1, "groupId": 9, "name": "Pikachu",
            "extendedData": [{"name": "Number", "value": "35/119"}, {"name": "Rarity", "value": "Common"}]})
        sealed = pokemon_fetch.parse_product({
            "productId": 2, "groupId": 9, "name": "Booster Box",
            "extendedData": [{"name": "Description", "value": "36 packs"}]})
        self.assertTrue(pokemon_fetch.is_single(single))
        self.assertFalse(pokemon_fetch.is_single(sealed))

    def test_sealed_never_appears_and_normal_printing_is_a_real_card(self):
        db = PokemonDb(self)
        # Sealed products rising hard, in both price ranges, listed as "Normal".
        db.add(1, "Booster Box", rising_prices(100.0, 160.0), printing="Normal", card_number=None)
        db.add(2, "Booster Pack", rising_prices(2.0, 3.5), printing="Normal", card_number=None)
        # A single whose printing is "Normal" (the Yu-Gi-Oh sealed rule would hide it).
        db.add(3, "Normal Printing Single", rising_prices(10.0, 15.0), printing="Normal")
        # A priced product we have no metadata for at all: left out, to be safe.
        db.conn.executemany(
            "INSERT INTO prices VALUES (?, 4, 'Normal', ?, NULL, NULL, ?, NULL)",
            [(day(o), round(p * 0.95, 2), p) for o, p in rising_prices(50.0, 90.0).items()])
        db.conn.commit()

        result = db.lists()
        self.assertEqual(names(result, pa.TOP_GAINERS), ["Normal Printing Single"])
        self.assertEqual(names(result, pa.PENNY_GAINERS), [])


class ListSplitTests(unittest.TestCase):
    def test_four_dollar_base_is_top_and_399_is_penny(self):
        self.assertEqual(pa.classify_list(4.00, 5.00), pa.TOP_GAINERS)
        self.assertEqual(pa.classify_list(3.99, 5.00), pa.PENNY_GAINERS)

        db = PokemonDb(self)
        db.add(1, "Base 4.00", rising_prices(4.00, 6.00))
        db.add(2, "Base 3.99", rising_prices(3.99, 6.00))
        result = db.lists()
        self.assertEqual(names(result, pa.TOP_GAINERS), ["Base 4.00"])
        self.assertEqual(names(result, pa.PENNY_GAINERS), ["Base 3.99"])
        self.assertEqual(result[pa.TOP_GAINERS]["rows"][0]["baseline_value"], 4.00)
        self.assertEqual(result[pa.PENNY_GAINERS]["rows"][0]["baseline_value"], 3.99)

    def test_penny_minimums_match_yugioh(self):
        self.assertIsNone(pa.classify_list(0.24, 1.00))                      # base under $0.25
        self.assertEqual(pa.classify_list(0.25, 0.50), pa.PENNY_GAINERS)
        self.assertIsNone(pa.classify_list(0.50, 0.74))                      # gain under $0.25
        self.assertIsNone(pa.classify_list(3.00, 3.50))                      # gain under 20%
        self.assertEqual(pa.classify_list(3.00, 3.60), pa.PENNY_GAINERS)
        self.assertIsNone(pa.classify_list(5.00, 5.00))                      # no gain

    def test_ranked_by_percent_gain(self):
        db = PokemonDb(self)
        db.add(1, "Up 25%", rising_prices(8.00, 10.00))
        db.add(2, "Up 100%", rising_prices(8.00, 16.00))
        db.add(3, "Up 50%", rising_prices(8.00, 12.00))
        rows = db.lists()[pa.TOP_GAINERS]["rows"]
        self.assertEqual([r["card_name"] for r in rows], ["Up 100%", "Up 50%", "Up 25%"])
        self.assertEqual([r["rank"] for r in rows], [1, 2, 3])


class FilterTests(unittest.TestCase):
    def history(self, prices):
        return pd.DataFrame({"date": pd.to_datetime([day(o) for o in prices]),
                             "market_price": list(prices.values())})

    def test_price_change_days_counts_days_the_price_moved(self):
        latest = pd.Timestamp(day(0))
        flat = {o: 5.0 for o in range(-39, 1)}
        self.assertEqual(pa.price_change_days(self.history(flat), latest), 0)

        moved = dict(flat)
        for o in (-20, -15, -10, -5, 0):
            for later in range(o, 1):
                moved[later] = round(moved[later] + 0.10, 2)
        self.assertEqual(pa.price_change_days(self.history(moved), latest), 5)

    def test_price_change_days_only_looks_at_the_last_30_days(self):
        latest = pd.Timestamp(day(0))
        prices = {o: (5.0 if o < -29 or o % 2 else 5.1) for o in range(-39, 1)}
        old_moves = {o: (5.0 if o >= -29 or o % 2 else 5.1) for o in range(-39, 1)}
        self.assertGreaterEqual(pa.price_change_days(self.history(prices), latest), 25)
        # Moves older than 30 days do not count (only the move back at the edge can).
        self.assertLessEqual(pa.price_change_days(self.history(old_moves), latest), 1)

    def test_tiny_moves_under_half_a_cent_do_not_count(self):
        latest = pd.Timestamp(day(0))
        prices = {o: 5.0 + (0.004 if o % 2 else 0) for o in range(-39, 1)}
        self.assertEqual(pa.price_change_days(self.history(prices), latest), 0)

    def test_rule_removes_card_confirmed_by_six_rules_but_rarely_changing(self):
        db = PokemonDb(self)
        db.add(1, "Busy Card", rising_prices(10.0, 15.0, busy=True))
        db.add(2, "Quiet Card", rising_prices(10.0, 15.0, busy=False))
        candidates, _ = pa.find_candidates(db.conn)
        by_id = candidates.set_index("product_id")
        # Both pass all six Yu-Gi-Oh rules...
        self.assertEqual(by_id.loc[1, "status"], "CONFIRMED")
        self.assertEqual(by_id.loc[2, "status"], "CONFIRMED")
        # ...but only one has a price that changed on 5+ of the last 30 days.
        self.assertGreaterEqual(by_id.loc[1, "price_change_days"], 5)
        self.assertEqual(by_id.loc[2, "price_change_days"], 2)

        shown, funnel = pa.select_list(candidates, pa.TOP_GAINERS, min_price_change_days=5)
        self.assertEqual(list(shown["product_id"]), [1])
        self.assertEqual(funnel["removed_by_price_change_days"], 1)
        # The setting is what decides it: at 2 days both are shown.
        shown, _ = pa.select_list(candidates, pa.TOP_GAINERS, min_price_change_days=2)
        self.assertEqual(sorted(shown["product_id"]), [1, 2])

    def test_each_list_has_its_own_named_setting(self):
        self.assertEqual(pa.MIN_PRICE_CHANGE_DAYS[pa.TOP_GAINERS], pa.TOP_GAINERS_MIN_PRICE_CHANGE_DAYS)
        self.assertEqual(pa.MIN_PRICE_CHANGE_DAYS[pa.PENNY_GAINERS], pa.PENNY_GAINERS_MIN_PRICE_CHANGE_DAYS)
        self.assertEqual(pa.PRICE_CHANGE_WINDOW_DAYS, 30)

    def test_all_six_yugioh_rules_are_applied(self):
        """detect_spike must be called with the baseline window, which is what
        switches on rules 3-6."""
        db = PokemonDb(self)
        db.add(1, "Card", rising_prices(10.0, 15.0))
        with mock.patch.object(pa, "detect_spike", return_value="CONFIRMED") as spy:
            pa.find_candidates(db.conn)
        args = spy.call_args[0]
        self.assertEqual(len(args), 8)
        self.assertEqual(len(args[7]), 3)       # baseline_dates
        self.assertEqual(args[6], "Holofoil")   # printing

    def test_unconfirmed_cards_are_never_shown_and_list_is_not_padded(self):
        db = PokemonDb(self)
        db.add(1, "Confirmed", rising_prices(10.0, 15.0))
        # Up a little, then a one-day jump on the last day: fails the six rules.
        spike = {o: 10.0 for o in range(-39, 1)}
        spike[-2], spike[-1], spike[0] = 11.0, 11.0, 30.0
        db.add(2, "One Day Spike", spike)
        result = db.lists()
        self.assertEqual(names(result, pa.TOP_GAINERS), ["Confirmed"])
        funnel = result[pa.TOP_GAINERS]["funnel"]
        self.assertEqual(funnel["rising_singles"], 2)
        self.assertEqual(funnel["removed_by_six_rules"], 1)
        self.assertEqual(funnel["shown"], 1)
        self.assertTrue(all(r["status"] == "CONFIRMED" for r in result[pa.TOP_GAINERS]["rows"]))

    def test_lists_are_not_built_when_price_history_has_a_big_gap(self):
        db = PokemonDb(self)
        db.add(1, "Card", rising_prices(10.0, 15.0))
        # Lose two weeks in the middle of the comparison windows.
        db.conn.execute("DELETE FROM days WHERE date BETWEEN ? AND ?", (day(-20), day(-4)))
        db.conn.commit()
        result = db.lists()
        self.assertIn("gaps", result["error"])
        self.assertEqual(result[pa.TOP_GAINERS]["rows"], [])
        out = os.path.join(db.dir.name, "movers.json")
        from scripts import pokemon_gainers
        self.assertEqual(pokemon_gainers.main(["--db", db.path, "--out", out]), 1)
        self.assertFalse(os.path.exists(out))      # the published file is left alone

    def test_list_is_capped_at_fifty(self):
        db = PokemonDb(self)
        for product_id in range(1, 56):
            db.add(product_id, f"Card {product_id}", rising_prices(10.0, 12.0 + product_id * 0.1))
        result = db.lists()
        self.assertEqual(len(result[pa.TOP_GAINERS]["rows"]), 50)
        self.assertEqual(result[pa.TOP_GAINERS]["funnel"]["passed_all_filters"], 55)


class FetchStorageTests(unittest.TestCase):
    def test_every_price_row_is_kept_with_no_price_floor(self):
        rows = pokemon_fetch.price_rows([
            {"productId": 1, "subTypeName": "Normal", "marketPrice": 0.01, "lowPrice": 0.01},
            {"productId": 1, "subTypeName": "Reverse Holofoil", "marketPrice": 0.05},
            {"productId": 2, "subTypeName": "Holofoil", "marketPrice": 900.0},
            {"productId": 3, "subTypeName": "Normal"},                 # no price at all
        ], "2026-12-29")
        self.assertEqual(len(rows), 3)
        self.assertEqual(sorted(r[1:3] for r in rows),
                         [(1, "Normal"), (1, "Reverse Holofoil"), (2, "Holofoil")])

    def test_only_a_rolling_45_days_is_kept(self):
        db = PokemonDb(self)
        for offset in range(-59, 1):
            db.conn.execute("INSERT OR REPLACE INTO prices VALUES (?, 1, 'Normal', 1, 1, 1, 1, 1)",
                            (day(offset),))
            db.conn.execute("INSERT OR REPLACE INTO days VALUES (?, 'archive', 1, '')", (day(offset),))
        db.conn.commit()
        pokemon_fetch.prune(db.conn, day(0))
        kept = [r[0] for r in db.conn.execute("SELECT DISTINCT date FROM prices ORDER BY date")]
        self.assertEqual(len(kept), 45)
        self.assertEqual((kept[0], kept[-1]), (day(-44), day(0)))
        self.assertEqual(db.conn.execute("SELECT MIN(date) FROM days").fetchone()[0], day(-44))

    def test_backfill_downloads_each_archive_only_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = pokemon_fetch.init_db(os.path.join(tmp.name, "pokemon.db"))
        self.addCleanup(conn.close)
        cache = os.path.join(tmp.name, "cache")
        readonly = os.path.join(tmp.name, "readonly")
        os.makedirs(readonly)
        # One archive is already in a read-only cache; one date has no archive.
        open(os.path.join(readonly, pokemon_fetch.archive_file_name(day(-10))), "w").close()
        downloads = []

        def fake_download(date_str, cache_dir):
            downloads.append(date_str)
            if date_str == day(-20):
                raise pokemon_fetch.ArchiveNotFound("no archive")
            os.makedirs(cache_dir, exist_ok=True)
            path = os.path.join(cache_dir, pokemon_fetch.archive_file_name(date_str))
            open(path, "w").close()
            return path

        def fake_read(path, date_str):
            return [(date_str, 1, "Normal", 1.0, None, None, 1.0, None)], {}

        with mock.patch.object(pokemon_fetch, "read_archive", fake_read), \
                mock.patch.object(pokemon_fetch, "MIN_EXPECTED_DAILY_ROWS", 1):
            with conn:
                conn.execute("INSERT INTO days VALUES (?, 'live', 1, '')", (day(0),))
            first = pokemon_fetch.backfill(conn, day(0), cache, [readonly],
                                           download=fake_download, sleep=lambda s: None)
            second = pokemon_fetch.backfill(conn, day(0), cache, [readonly],
                                            download=fake_download, sleep=lambda s: None)

        self.assertEqual(len(first["loaded"]), 43)          # 45 days - live day - missing day
        self.assertEqual(len(downloads), 43)                # 42 real + the one 404
        self.assertNotIn(day(-10), downloads)               # came from the read-only cache
        self.assertNotIn(day(0), downloads)                 # already loaded live
        self.assertEqual(len(set(downloads)), len(downloads))
        self.assertEqual(second, {"loaded": [], "downloaded": [], "missing": [], "failed": []})
        self.assertEqual(os.listdir(readonly), [pokemon_fetch.archive_file_name(day(-10))])


class SnapshotTests(unittest.TestCase):
    YGO_TAGS = ["data-20261229T141758Z-d47d11caffee", "data-pointer-20261229T142005662613Z",
                "data-20261228T141758Z-aaaaaaaaaaaa", "data-pointer-20261228T143201105314Z", "v1.0"]

    def test_only_old_pokemon_copies_are_ever_selected_for_deletion(self):
        pokemon = [f"pokemon-data-202612{d:02d}T143000Z" for d in range(20, 30)]
        doomed = pokemon_snapshot.tags_to_delete(self.YGO_TAGS + pokemon)
        self.assertEqual(sorted(doomed), pokemon[:7])       # the 3 newest are kept
        self.assertTrue(all(pokemon_snapshot.is_pokemon_tag(t) for t in doomed))
        self.assertEqual(pokemon_snapshot.tags_to_delete(self.YGO_TAGS), [])
        for tag in self.YGO_TAGS + ["pokemon-data-", "xpokemon-data-20261229T143000Z",
                                    "pokemon-data-20261229T143000Z-extra"]:
            self.assertFalse(pokemon_snapshot.is_pokemon_tag(tag), tag)

    def test_delete_refuses_a_yugioh_tag(self):
        releases = pokemon_snapshot.GhReleases()
        with mock.patch.object(releases, "run") as run:
            for tag in self.YGO_TAGS:
                with self.assertRaises(RuntimeError):
                    releases.delete(tag)
            run.assert_not_called()

    def test_publish_keeps_three_and_restore_round_trips(self):
        class FakeReleases:
            def __init__(self, tags):
                self.assets = {tag: None for tag in tags}
                self.deleted = []

            def list_tags(self):
                return list(self.assets)

            def create(self, tag, asset_path, notes):
                with open(asset_path, "rb") as f:
                    self.assets[tag] = f.read()

            def download(self, tag, dest_dir):
                path = os.path.join(dest_dir, pokemon_snapshot.ASSET_NAME)
                with open(path, "wb") as f:
                    f.write(self.assets[tag] or b"corrupt")
                return path

            def delete(self, tag):
                self.deleted.append(tag)
                del self.assets[tag]

        db = PokemonDb(self)
        db.add(1, "Card", rising_prices(10.0, 15.0))
        old = [f"pokemon-data-2026122{d}T143000Z" for d in range(5, 9)]
        releases = FakeReleases(self.YGO_TAGS + old)

        tag, deleted = pokemon_snapshot.publish(releases, db.path, tag="pokemon-data-20261229T143000Z")
        self.assertEqual(sorted(deleted), old[:2])
        self.assertEqual(pokemon_snapshot.pokemon_tags(releases.list_tags()),
                         [tag, old[3], old[2]])
        for ygo_tag in self.YGO_TAGS:
            self.assertIn(ygo_tag, releases.assets)

        restored = os.path.join(db.dir.name, "restored.db")
        self.assertEqual(pokemon_snapshot.restore(releases, restored), tag)
        conn = sqlite3.connect(restored)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0], DAYS)

        # A broken newest copy falls back to the next one; none usable -> None.
        releases.assets["pokemon-data-20261230T143000Z"] = b"not a gzip file"
        self.assertEqual(pokemon_snapshot.restore(releases, restored), tag)
        self.assertIsNone(pokemon_snapshot.restore(FakeReleases(self.YGO_TAGS), restored))


class PageTests(unittest.TestCase):
    def movers_file(self, data):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(os.unlink, tmp.name)
        json.dump(data, tmp)
        tmp.close()
        patcher = mock.patch.object(pokemon_routes, "MOVERS_JSON_PATH", tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, **overrides):
        row = {"rank": 1, "product_id": 123, "printing": "Reverse Holofoil", "card_name": "Test Mon",
               "set_name": "Test Set", "card_number": "1/100", "rarity": "Rare", "baseline_value": 4.0,
               "current_value": 6.0, "dollar_gain": 2.0, "percent_gain": 50.0, "price_change_days": 9,
               "status": "CONFIRMED"}
        row.update(overrides)
        return row

    def test_pages_links_and_last_updated(self):
        self.movers_file({
            "price_date": "2026-12-29",
            "top_gainers": {"rows": [self.row(), self.row(product_id=124, card_name="Hidden Mon",
                                                          status="UNCONFIRMED")], "funnel": {}},
            "penny_gainers": {"rows": [self.row(product_id=456, card_name="Penny Mon")], "funnel": {}},
            "histories": {"123|Reverse Holofoil": [["2026-12-28", 5.0], ["2026-12-29", 6.0]]},
        })
        client = create_app().test_client()
        top = client.get("/pokemon/").data.decode()
        self.assertIn("Pokémon Top Gainers", top)
        self.assertIn("Last updated: <strong>Dec 29, 2026</strong>", top)
        self.assertIn('href="/pokemon/card/123/reverse-holofoil/"', top)
        self.assertIn("https://www.tcgplayer.com/product/123", top)
        self.assertIn("Test Mon", top)
        self.assertNotIn("Hidden Mon", top)                 # unconfirmed rows are never shown
        self.assertNotIn("Penny Mon", top)
        self.assertNotIn("Konami", top)

        penny = client.get("/pokemon/penny/").data.decode()
        self.assertIn("Pokémon Penny Gainers", penny)
        self.assertIn("Penny Mon", penny)

        card = client.get("/pokemon/card/123/reverse-holofoil/")
        self.assertEqual(card.status_code, 200)
        self.assertIn("2026-12-28", card.data.decode())
        self.assertEqual(client.get("/pokemon/card/999/normal/").status_code, 404)

    def test_missing_or_broken_file_shows_an_empty_page_not_an_error(self):
        with mock.patch.object(pokemon_routes, "MOVERS_JSON_PATH", "/nonexistent/pokemon.json"):
            client = create_app().test_client()
            for url in ("/pokemon/", "/pokemon/penny/"):
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertIn("No confirmed Pokémon", response.data.decode())
        self.movers_file(["not", "the", "right", "shape"])
        self.assertEqual(create_app().test_client().get("/pokemon/").status_code, 200)

    def test_both_games_link_to_each_other(self):
        self.movers_file({})
        client = create_app().test_client()
        for url in ("/", "/losers", "/pokemon/", "/pokemon/penny/"):
            html = client.get(url).data.decode()
            self.assertIn('class="game-switch"', html, url)
            self.assertRegex(html, r'<a href="/" class="game-btn[^"]*">Yu-Gi-Oh!</a>')
            self.assertRegex(html, r'<a href="/pokemon/" class="game-btn[^"]*">Pokémon</a>')


class YugiohUnchangedTests(unittest.TestCase):
    def test_yugioh_outputs_identical_to_before_the_pokemon_change(self):
        """Same database in, byte-identical Yu-Gi-Oh list files out. The golden
        file was produced by main's code before this change (see tests/ygo_fixture.py)."""
        with open(os.path.join(REPO_ROOT, "tests", "fixtures", "ygo_golden_outputs.json")) as f:
            golden = json.load(f)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "prices.db")
            ygo_fixture.build_fixture_db(db_path)
            outputs = ygo_fixture.compute_outputs(db_path)
        self.assertEqual(sorted(outputs), sorted(golden))
        for name in golden:
            self.assertGreater(len(json.loads(golden[name])), 5, name)   # the fixture is not trivial
            self.assertEqual(outputs[name], golden[name], f"{name} changed")

    def test_pokemon_code_never_opens_the_yugioh_database(self):
        for path in ("app/pokemon_analysis.py", "app/pokemon_routes.py", "scripts/pokemon_fetch.py",
                     "scripts/pokemon_gainers.py", "scripts/pokemon_snapshot.py"):
            with open(os.path.join(REPO_ROOT, path)) as f:
                source = f.read()
            code = "\n".join(line.split("#")[0] for line in source.split('"""')[2::2] or [source])
            self.assertNotIn("prices.db", code, path)
            self.assertNotIn("signals.db", code, path)


class DailyWorkflowTests(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(REPO_ROOT, ".github", "workflows", "daily.yml")) as f:
            text = f.read()
        self.steps = re.split(r"\n      - (?=name:|uses:)", text.split("    steps:", 1)[1])
        self.names = [re.match(r'name: "?([^"\n]+)"?', s).group(1) if s.startswith("name:") else s.split("\n")[0]
                      for s in self.steps]

    def test_every_pokemon_step_is_non_blocking_and_time_limited(self):
        pokemon = [s for s, n in zip(self.steps, self.names)
                   if n.startswith("Pokemon:") and "report a failed step" not in n]
        self.assertEqual(len(pokemon), 5)
        for step in pokemon:
            self.assertIn("continue-on-error: true", step)
            self.assertIn("timeout-minutes:", step)

    def test_pokemon_runs_after_yugioh_data_steps_and_reports_last(self):
        first_pokemon = next(i for i, n in enumerate(self.names) if n.startswith("Pokemon:"))
        for ygo_step in ("run yugioh fetcher", "Calculate top gainers", "Calculate early movers",
                         "publish database snapshot", "Commit results to repo"):
            self.assertLess(self.names.index(ygo_step), first_pokemon, ygo_step)
        self.assertEqual(self.names[-1], "Pokemon: report a failed step")
        self.assertLess(self.names.index("Deploy to GitHub Pages"), len(self.names) - 1)
        self.assertIn("if: always()", self.steps[-1])


if __name__ == "__main__":
    unittest.main()
