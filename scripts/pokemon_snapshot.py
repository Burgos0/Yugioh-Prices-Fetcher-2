"""Keep data/pokemon.db between daily runs as a GitHub Release asset.

Completely separate from the Yu-Gi-Oh snapshots (scripts/snapshot_storage.py):
  - Pokémon releases are tagged  pokemon-data-YYYYMMDDTHHMMSSZ
  - Yu-Gi-Oh releases are tagged data-... and data-pointer-...
This script only ever lists, downloads, creates or deletes tags that match
the full Pokémon pattern below, so it cannot touch a Yu-Gi-Oh release.

Only the KEEP_SNAPSHOTS most recent Pokémon copies are kept; older ones are
deleted after each successful publish.

Usage:
    python -m scripts.pokemon_snapshot restore   # newest good copy -> data/pokemon.db
    python -m scripts.pokemon_snapshot publish   # upload, verify, prune old copies
"""
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

DB_PATH = "data/pokemon.db"
ASSET_NAME = "pokemon.db.gz"
TAG_PREFIX = "pokemon-data-"
TAG_PATTERN = re.compile(r"^pokemon-data-\d{8}T\d{6}Z$")
KEEP_SNAPSHOTS = 3


def is_pokemon_tag(tag):
    return bool(TAG_PATTERN.match(tag or ""))


def pokemon_tags(all_tags):
    """Pokémon snapshot tags only, newest first."""
    return sorted((t for t in all_tags if is_pokemon_tag(t)), reverse=True)


def tags_to_delete(all_tags, keep=KEEP_SNAPSHOTS):
    """Pokémon tags beyond the newest `keep`. Never returns a non-Pokémon tag."""
    return pokemon_tags(all_tags)[keep:]


def make_tag(now=None):
    return TAG_PREFIX + (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def database_ok(path):
    """A usable Pokémon database: passes integrity_check and has price rows."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False
            return conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] > 0
        finally:
            conn.close()
    except sqlite3.Error:
        return False


class GhReleases:
    """Thin wrapper over the `gh` CLI."""

    def run(self, args):
        return subprocess.run(["gh"] + args, capture_output=True, text=True)

    def list_tags(self):
        result = self.run(["release", "list", "--json", "tagName", "-L", "1000"])
        if result.returncode != 0:
            raise RuntimeError(f"gh release list failed: {result.stderr.strip()}")
        return [entry["tagName"] for entry in json.loads(result.stdout)]

    def download(self, tag, dest_dir):
        result = self.run(["release", "download", tag, "--pattern", ASSET_NAME,
                           "--dir", dest_dir, "--clobber"])
        if result.returncode != 0:
            raise RuntimeError(f"download of {tag} failed: {result.stderr.strip()}")
        return os.path.join(dest_dir, ASSET_NAME)

    def create(self, tag, asset_path, notes):
        # --latest=false: the repo's "Latest" release badge stays with Yu-Gi-Oh.
        result = self.run(["release", "create", tag, asset_path, "--title", tag,
                           "--notes", notes, "--latest=false"])
        if result.returncode != 0:
            raise RuntimeError(f"gh release create {tag} failed: {result.stderr.strip()}")

    def delete(self, tag):
        if not is_pokemon_tag(tag):   # second lock on the same door
            raise RuntimeError(f"Refusing to delete non-Pokémon release {tag!r}")
        result = self.run(["release", "delete", tag, "--cleanup-tag", "--yes"])
        if result.returncode != 0:
            raise RuntimeError(f"gh release delete {tag} failed: {result.stderr.strip()}")


def restore(releases, db_path=DB_PATH):
    """Install the newest Pokémon copy that downloads and validates. Returns its
    tag, or None when there is no usable copy (the fetcher then rebuilds the
    45 days from TCGCSV's archives)."""
    for tag in pokemon_tags(releases.list_tags()):
        tmp = tempfile.mkdtemp(prefix="pokemon_restore_")
        try:
            packed = releases.download(tag, tmp)
            unpacked = os.path.join(tmp, "pokemon.db")
            with gzip.open(packed, "rb") as src, open(unpacked, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if not database_ok(unpacked):
                raise RuntimeError("database failed validation")
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            os.replace(unpacked, db_path)
            return tag
        except Exception as error:
            print(f"Warning: Pokémon snapshot {tag} unusable ({error}); trying an older one.")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return None


def publish(releases, db_path=DB_PATH, keep=KEEP_SNAPSHOTS, tag=None):
    """Upload a new copy, download it back to verify, then delete old copies."""
    if not database_ok(db_path):
        raise RuntimeError(f"{db_path} failed validation; not publishing")
    tag = tag or make_tag()
    tmp = tempfile.mkdtemp(prefix="pokemon_publish_")
    try:
        # Consistent copy via SQLite's backup API, then gzip.
        staged = os.path.join(tmp, "pokemon.db")
        src, dst = sqlite3.connect(db_path), sqlite3.connect(staged)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        packed = os.path.join(tmp, ASSET_NAME)
        with open(staged, "rb") as f_in, gzip.open(packed, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        releases.create(tag, packed, "Rolling 45-day Pokémon price database for tcgtrending. "
                                     "Only the 3 most recent copies are kept.")

        verify_dir = os.path.join(tmp, "verify")
        os.makedirs(verify_dir)
        if sha256(releases.download(tag, verify_dir)) != sha256(packed):
            raise RuntimeError(f"{tag} did not download back intact; old copies were kept")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # Only now, with the new copy verified, remove the oldest ones.
    deleted = []
    for old_tag in tags_to_delete(releases.list_tags(), keep):
        try:
            releases.delete(old_tag)
            deleted.append(old_tag)
        except Exception as error:
            print(f"Warning: could not delete old Pokémon snapshot {old_tag}: {error}")
    return tag, deleted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["restore", "publish"])
    parser.add_argument("--db", default=DB_PATH)
    args = parser.parse_args(argv)
    releases = GhReleases()
    try:
        if args.action == "restore":
            tag = restore(releases, args.db)
            print(f"Restored Pokémon database from {tag}." if tag else
                  "No Pokémon snapshot found; the fetcher will backfill from archives.")
        else:
            tag, deleted = publish(releases, args.db)
            print(f"Published {tag}; deleted {len(deleted)} old Pokémon snapshot(s): {deleted}")
        return 0
    except Exception as error:
        print(f"ERROR: Pokémon snapshot {args.action} failed: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
