"""Walk-forward backtest of fixtures.py's opponent adjustment.

For each round r, club ratings and each player's per-match average are
built only from rounds before r, then used to predict round r's scores.
Compared with and without the matchup delta on:
- RMSE of predicted vs actual points;
- pair accuracy: of two same-position players in the same round, how
  often the one predicted higher actually scored more. This is the
  lineup decision (start A or B), so it's the number that matters.

Run from the repo root: python3 analysis/backtest_fixture_difficulty.py
"""
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fixtures  # noqa: E402

MIN_PRIOR_GAMES = 3
FIRST_TEST_ROUND = 8  # earlier rounds have too little history for ratings


def main(db='data/biwenger_data.db', weights=(0.0, 0.25, 0.5, 0.75, 1.0)):
    conn = sqlite3.connect(db)
    scores = pd.read_sql(
        "SELECT round_id, game_id, player_id, club, position, points, played FROM round_scores "
        "ORDER BY rowid", conn)
    played = fixtures.scores_with_opponents(scores)
    rounds = sorted(played['round_id'].unique())
    # Rounds come out of the season list in calendar order only for the
    # regular ids; a far-future id (games brought forward) is skipped.
    rounds = [r for i, r in enumerate(rounds) if i == 0 or r - rounds[i - 1] <= 2]

    rows = []
    for i, r in enumerate(rounds):
        if i + 1 < FIRST_TEST_ROUND:
            continue
        past = played[played['round_id'].isin(rounds[:i])]
        cur = played[played['round_id'] == r]
        ratings = fixtures.club_ratings(past)
        avg = past.groupby('player_id')['points'].agg(['mean', 'count'])
        cur = cur.join(avg, on='player_id').dropna(subset=['mean'])
        cur = cur[cur['count'] >= MIN_PRIOR_GAMES]
        cur = cur.assign(matchup=[fixtures.matchup_score(ratings, o) for o in cur['opp']])
        rows.append(cur)
    R = pd.concat(rows)
    home = np.where(R['home'], fixtures.HOME_EDGE, -fixtures.HOME_EDGE)
    matchup = R['matchup']

    def pair_acc(pred):
        ok = tot = 0
        for _, z in R.assign(pred=pred).groupby(['round_id', 'position']):
            a, y = z['pred'].values, z['points'].values
            i, j = np.triu_indices(len(z), 1)
            m = y[i] != y[j]
            ok += ((a[i] - a[j]) * (y[i] - y[j]) > 0)[m].sum()
            tot += m.sum()
        return ok / tot

    print(f"{len(R)} player-games, rounds {FIRST_TEST_ROUND}-{len(rounds)}")
    for w in weights:
        pred = R['mean'] + w * matchup + (home if w else 0)
        rmse = np.sqrt(((R['points'] - pred) ** 2).mean())
        print(f"weight {w:4.2f}: RMSE {rmse:.3f}  pair accuracy {pair_acc(pred):.1%}")


if __name__ == '__main__':
    main(*sys.argv[1:2])
