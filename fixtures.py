"""Fixture difficulty: how much a player's opponent should move his
expected points for a round.

Built from the league's own round_scores (every player's fantasy score in
every finished fixture), not from real-world goals, because fantasy
points are what we are trying to predict. For each club two numbers:

- conceded: how far above their positional average opposing players
  score against this club (a leaky defence is positive);
- strength: how far above their positional average this club's own
  players score (a strong side is positive; a strong side keeps the ball
  and limits the other team's chances, so it hurts its opponents too).

A player facing club X gets ``MATCHUP_WEIGHT * (conceded[X] -
strength[X])`` points added to his per-match rate, plus a small home/away
edge. Both club numbers are shrunk toward 0 by SHRINK_GAMES phantom
average games, so a club with a handful of fixtures can't swing a pick
on noise.

Backtested walk-forward over rounds 8-16 of 2026-27 in
analysis/backtest_fixture_difficulty.py: ordering same-position players
within a round improved from 60.8% to 62.8% of pairs, and RMSE from 3.41
to 3.38. A position-specific version (defenders vs strong attacks, etc.)
was no better, so the team-level one is used.
"""
import json
import os
import unicodedata

import pandas as pd

MATCHUP_WEIGHT = 0.5      # points per point of matchup score (backtest optimum 0.5-0.75)
HOME_EDGE = 0.08          # +/- points for playing at home/away (backtest: ~0.16 home vs away)
SHRINK_GAMES = 3          # phantom average games in each club's numbers
BUY_HORIZON_ROUNDS = 3    # buy advice looks at the next 3 rounds, lineups at the next one
NEXT_ROUND_PATH = 'csvs/others/next_round.json'


def club_key(name):
    """'Atlético' (round API) and 'Atletico' (squad scrape) are the same club."""
    s = unicodedata.normalize('NFKD', str(name or ''))
    return ''.join(c for c in s if not unicodedata.combining(c)).strip().lower()


def scores_with_opponents(scores):
    """round_scores rows of players who played, with `opp` (opposing
    club) and `home` columns added. Coaches are dropped.

    The round API lists the home side first and the scraper writes each
    fixture's rows home then away, so the first club seen per game_id is
    the home side (checked against the API for round 16).
    """
    df = scores.reset_index(drop=True).copy()
    df = df.drop_duplicates(['round_id', 'game_id', 'player_id'], keep='last')
    first = df.groupby('game_id')['club'].first()
    clubs = df.groupby('game_id')['club'].unique()
    df = df[df['game_id'].map(clubs.apply(len)) == 2]
    df['home'] = df['club'] == df['game_id'].map(first)
    df['opp'] = [next(c for c in clubs[g] if c != cl) for g, cl in zip(df['game_id'], df['club'])]
    df = df[(df['played'] == 1) & df['points'].notna() & df['position'].between(1, 4)]
    return df


def club_ratings(played):
    """club_key -> {'conceded', 'strength'} from scores_with_opponents rows,
    plus the home edge actually seen in the data."""
    if not len(played):
        return {}
    pos_mean = played.groupby('position')['points'].mean()
    rel = played['points'] - played['position'].map(pos_mean)
    played = played.assign(rel=rel)
    per_game = played.groupby(['game_id', 'club', 'opp'])['rel'].mean().reset_index()
    conceded = per_game.groupby('opp')['rel'].agg(['sum', 'count'])
    strength = per_game.groupby('club')['rel'].agg(['sum', 'count'])
    conceded = conceded['sum'] / (conceded['count'] + SHRINK_GAMES)
    strength = strength['sum'] / (strength['count'] + SHRINK_GAMES)
    return {
        club_key(c): {'conceded': float(conceded.get(c, 0.0)), 'strength': float(strength.get(c, 0.0))}
        for c in set(conceded.index) | set(strength.index)
    }


def matchup_score(ratings, opponent):
    """How kind `opponent` is to the players facing it, in points above
    average before weighting (positive = easy fixture)."""
    r = ratings.get(club_key(opponent))
    return 0.0 if r is None else r['conceded'] - r['strength']


def matchup_delta(ratings, opponent, home):
    """Expected-points adjustment for one player facing `opponent`."""
    if club_key(opponent) not in ratings:
        return 0.0
    return MATCHUP_WEIGHT * matchup_score(ratings, opponent) + (HOME_EDGE if home else -HOME_EDGE)


def load_upcoming_fixtures(path=NEXT_ROUND_PATH):
    """The fixtures scraper.get_next_round saved: a list of
    {round_id, round_name, home, away, date}, next round first. Empty
    when the file predates fixture scraping."""
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            return json.load(f).get('fixtures') or []
    except Exception:
        return []


def load_ratings(conn):
    scores = pd.read_sql(
        "SELECT round_id, game_id, player_id, club, position, points, played FROM round_scores "
        "ORDER BY rowid", conn)
    return club_ratings(scores_with_opponents(scores))


def fixture_deltas(conn, rounds=1, fixtures=None):
    """club_key -> average matchup delta over the next `rounds` rounds,
    plus a per-club description of the next fixture for display.

    Returns (deltas, next_opponent). A club with no fixture in a round
    (postponed game) simply averages over the rounds it does play.
    """
    fixtures = load_upcoming_fixtures() if fixtures is None else fixtures
    if not fixtures:
        return {}, {}
    ratings = load_ratings(conn)
    round_order = list(dict.fromkeys(f['round_id'] for f in fixtures))[:rounds]
    per_club, next_opp = {}, {}
    for f in fixtures:
        if f['round_id'] not in round_order:
            continue
        for club, opp, home in ((f['home'], f['away'], True), (f['away'], f['home'], False)):
            per_club.setdefault(club_key(club), []).append(matchup_delta(ratings, opp, home))
            if f['round_id'] == round_order[0]:
                next_opp[club_key(club)] = f"{'vs' if home else '@'} {opp}"
    deltas = {c: sum(v) / len(v) for c, v in per_club.items()}
    return deltas, next_opp
