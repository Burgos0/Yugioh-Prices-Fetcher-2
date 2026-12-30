"""Pokémon pages. Everything is read from data/pokemon_movers.json (written by
scripts.pokemon_gainers), so these pages never need a database and a missing
or broken file simply shows an empty list."""
import json
import os
from datetime import datetime

from flask import Blueprint, abort, render_template

from app import printing_slug
from app.pokemon_analysis import PENNY_GAINERS, TOP_GAINERS, history_key

pokemon_bp = Blueprint('pokemon', __name__, url_prefix='/pokemon')

MOVERS_JSON_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'pokemon_movers.json')

LISTS = {
    TOP_GAINERS: {
        'title': 'Top Gainers',
        'blurb': 'Pokémon singles that were $4 or more a week ago, ranked by percent gain.',
        'empty': 'No confirmed Pokémon gainers today.',
    },
    PENNY_GAINERS: {
        'title': 'Penny Gainers',
        'blurb': 'Pokémon singles that were under $4 a week ago, ranked by percent gain.',
        'empty': 'No confirmed Pokémon penny gainers today.',
    },
}


def load_movers(path=None):
    """The published lists, or an empty structure if the file is missing/unreadable."""
    try:
        with open(path or MOVERS_JSON_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError('unexpected format')
    except (OSError, ValueError):
        data = {}
    data.setdefault('price_date', None)
    data.setdefault('histories', {})
    for name in LISTS:
        block = data.get(name)
        if not isinstance(block, dict) or not isinstance(block.get('rows'), list):
            data[name] = {'rows': [], 'funnel': {}}
    return data


def pretty_date(date_str):
    try:
        return datetime.strptime(date_str, '%Y-%m-%d').strftime('%b %-d, %Y')
    except (TypeError, ValueError):
        return None


def _render_list(list_name):
    data = load_movers()
    # Confirmed cards only, always: never show an unconfirmed row even if one
    # were present in the file.
    rows = [row for row in data[list_name]['rows'] if row.get('status') == 'CONFIRMED']
    return render_template(
        'pokemon/gainers.html',
        rows=rows,
        list_name=list_name,
        page=LISTS[list_name],
        pokemon_last_updated=pretty_date(data['price_date']),
    )


@pokemon_bp.route('/')
def top_gainers():
    return _render_list(TOP_GAINERS)


@pokemon_bp.route('/penny/')
def penny_gainers():
    return _render_list(PENNY_GAINERS)


@pokemon_bp.route('/card/<int:product_id>/<printing_slug_value>/')
def card_page(product_id, printing_slug_value):
    data = load_movers()
    for list_name in LISTS:
        for row in data[list_name]['rows']:
            if row.get('product_id') == product_id and printing_slug(row.get('printing')) == printing_slug_value:
                history = data['histories'].get(history_key(product_id, row['printing']), [])
                return render_template(
                    'pokemon/card_detail.html',
                    card=row,
                    dates=[point[0] for point in history],
                    prices=[point[1] for point in history],
                    list_name=list_name,
                    pokemon_last_updated=pretty_date(data['price_date']),
                )
    abort(404)
