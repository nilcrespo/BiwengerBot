"""Buy/sell recommendation logic, shared by the Flask dashboard (app.py)
and the standalone Telegram digest (notify.py) so the two never drift —
each just calls build_recommendations(conn, date) against its own DB
connection and gets back the same two ranked DataFrames.
"""
import unicodedata
import itertools
from itertools import combinations
from statistics import NormalDist

import pandas as pd

import fixtures

# ---------- Player <-> start-probability matching ----------
# Biwenger (player/club names) and futbolfantasy.com (probability source)
# don't always agree on how to write the same real person: accents differ
# ("Atlético" vs "Atletico"), and some show a full name where the other
# shows a bare surname ("Antonio Rudiger" vs "Rudiger"). Exact match after
# accent-folding handles the first; a club-scoped surname/subset fallback
# (accepted only when it resolves to exactly one candidate, never a guess
# among several) handles the second.

def _strip_accents(s):
    if not s:
        return ''
    return ''.join(c for c in unicodedata.normalize('NFKD', str(s)) if not unicodedata.combining(c))

def _normalize_name(s):
    return _strip_accents(s).lower().strip()

def _build_probability_lookup(prob_df):
    """{normalized_club: [(normalized_name, probability), ...]}"""
    lookup = {}
    for _, row in prob_df.iterrows():
        club = _normalize_name(row['team_name'])
        lookup.setdefault(club, []).append((_normalize_name(row['player_name']), row['probability']))
    return lookup

def _find_probability(name, club, lookup):
    candidates = lookup.get(_normalize_name(club))
    if not candidates:
        return None
    target = _normalize_name(name)
    target_tokens = target.split()
    if not target_tokens:
        return None

    for cand_name, prob in candidates:
        if cand_name == target:
            return prob

    # Surname match: most reliable single signal for "Rudiger" vs
    # "Antonio Rudiger" — only trust it if exactly one squad-mate shares
    # that surname.
    target_last = target_tokens[-1]
    surname_matches = [p for cn, p in candidates if cn.split() and cn.split()[-1] == target_last]
    if len(surname_matches) == 1:
        return surname_matches[0]

    # Fallback: one name's full token set contained in the other's
    # ("El Hilali" ⊂ "Omar El Hilali"). Same one-candidate-only guard.
    target_set = set(target_tokens)
    subset_matches = []
    for cand_name, prob in candidates:
        cand_set = set(cand_name.split())
        shorter, longer = (target_set, cand_set) if len(target_set) <= len(cand_set) else (cand_set, target_set)
        if shorter and shorter.issubset(longer):
            subset_matches.append(prob)
    if len(subset_matches) == 1:
        return subset_matches[0]

    return None

def attach_probabilities(df, prob_df, name_col='name', club_col='club'):
    lookup = _build_probability_lookup(prob_df)
    df = df.copy()
    df['probability'] = df.apply(
        lambda r: _find_probability(r[name_col], r[club_col], lookup) or '0%', axis=1
    )
    return df

def accent_fold_sql(col):
    """SQL equivalent of _normalize_name's accent-stripping, for joins that
    have to happen in SQL rather than pandas. Must cover the same character
    set _normalize_name (NFKD-based, strips any accent) and scraper.py's
    normalize_player_name handle, plus their uppercase forms explicitly:
    SQLite's LOWER() only folds ASCII without the ICU extension, so an
    accented capital (e.g. the Á in "Álvaro") survives a trailing LOWER()
    untouched and needs its own REPLACE.
    """
    pairs = [
        ('á', 'a'), ('Á', 'a'), ('à', 'a'), ('À', 'a'), ('ã', 'a'), ('Ã', 'a'),
        ('é', 'e'), ('É', 'e'), ('è', 'e'), ('È', 'e'),
        ('í', 'i'), ('Í', 'i'), ('ï', 'i'), ('Ï', 'i'),
        ('ó', 'o'), ('Ó', 'o'), ('ò', 'o'), ('Ò', 'o'),
        ('ú', 'u'), ('Ú', 'u'), ('ü', 'u'), ('Ü', 'u'),
        ('ñ', 'n'), ('Ñ', 'n'),
        ('ç', 'c'), ('Ç', 'c'),
    ]
    expr = col
    for accented, plain in pairs:
        expr = f"REPLACE({expr},'{accented}','{plain}')"
    return f"LOWER({expr})"

def to_records(df):
    """NaN isn't valid JSON (and prints ugly in an f-string); swap it
    (and pandas NaT) for None before to_dict."""
    return df.astype(object).where(pd.notna(df), None).to_dict('records')

def resolve_scraped_at(conn, date):
    """A calendar date can have more than one scrape behind it — a manual
    workflow_dispatch rerun, a retry after a failure, testing — and every
    one of those runs shares the same 'YYYY-MM-DD' prefix. Querying with
    `scraped_at LIKE 'date%'` (the old approach, used everywhere) silently
    unions rows from ALL of that date's runs instead of picking one,
    which is exactly what looked like "accumulating instead of
    refreshing": double-counted market listings, duplicated squad rows,
    inflated recommendation pools.

    This resolves `date` to the single latest run's exact scraped_at
    timestamp, so callers can filter with `scraped_at = ?` and always get
    one consistent snapshot. Falls back to the `date%` prefix itself if
    nothing matches, so a caller that doesn't get a real hit here still
    behaves the same (correctly empty) way it did before.
    """
    row = conn.execute(
        "SELECT MAX(scraped_at) FROM teams WHERE scraped_at LIKE ?",
        (f"{date}%",)
    ).fetchone()
    return row[0] if row and row[0] else f"{date}%"

def get_my_balance(conn, date):
    """Current live balance for the logged-in user's team — prefers the
    real scraped number (actual_balance) over the forum-post-ledger
    reconstruction (ledger_balance, a FIFO approximation that can drift
    from Biwenger's own number) when both exist. actual_balance is only
    ever populated for our own team, which is the only one this needs
    anyway.

    Shared by build_recommendations' affordability check and notify.py's
    balance-health warning — Biwenger requires a non-negative balance
    heading into each round, so a negative reading here is a real,
    near-term forced-sale risk, not just a low number.
    """
    d = resolve_scraped_at(conn, date)
    balance_row = pd.read_sql(
        "SELECT COALESCE(actual_balance, ledger_balance) AS balance "
        "FROM team_balance WHERE is_me = 1 AND scraped_at LIKE ?",
        conn, params=(d,)
    )
    return float(balance_row['balance'].iloc[0]) if len(balance_row) else 0.0


POSITION_LABELS = {'Goalkeeper': 'GK', 'Defender': 'DEF', 'Midfielder': 'MID', 'Forward': 'FWD'}

# ---------- Buy/sell recommenders ----------
# Heuristic scoring over data we actually have — starting-XI probability,
# season/recent points, and (for buy) historical bid-count patterns by
# price bracket. Not a market-value model, just a way to surface and rank
# candidates worth a closer look; every input is shown alongside the score
# so the number is checkable, not a black box.

# Mirrors money_left.py's BID_BUCKETS — duplicated rather than imported
# (importing across the scraper/app boundary isn't worth it for six
# tuples; migration.py already does its own importlib dance for the
# heavier functions in that module).
BID_BUCKETS = [
    (0, 500_000, "<500k"),
    (500_000, 1_000_000, "500k-1M"),
    (1_000_000, 3_000_000, "1M-3M"),
    (3_000_000, 5_000_000, "3M-5M"),
    (5_000_000, 10_000_000, "5M-10M"),
    (10_000_000, float("inf"), "10M+"),
]

def _bucket_label(price):
    for lo, hi, label in BID_BUCKETS:
        if lo <= price < hi:
            return label
    return BID_BUCKETS[-1][2]

# ---------- Bid competition model ----------
# Replaces the original flat "bucket markup" bid suggestion, which knew
# only one thing about a player: which price bracket he fell into. It had
# no idea WHO would compete for him, whether those managers could even
# afford him, or what real bids have historically looked like in euros
# (bid_history only ever recovers a bid *count* from the forum ledger —
# no amounts, no bidder identity).
#
# Three inputs now, in decreasing order of how much history backs them:
#   1. bid_history_buckets — the anchor. Hundreds of real signings,
#      bucketed by price, telling us how many bidders a player in this
#      bracket typically draws. Kept exactly as the prior it always was.
#   2. rival_lineups + team values — who could actually compete for THIS
#      player: can they afford him, and does their locked lineup show a
#      hole at his position or are they already stocked there. This
#      modulates the bucket prior up or down; it never replaces it.
#   3. market_bid_history — real euro amounts from the league board.
#      Calibrates how much each additional bidder is actually worth as a
#      premium over asking price. One day old at the time of writing, so
#      it's shrunk toward the old 2%/bidder assumption in proportion to
#      how many real transactions we have (see _markup_per_bidder).

# What each COMPETING bidder adds to the winning bid, as a fraction of
# asking price. This is the old _suggested_bid's own 2% assumption, moved
# from "per bidder" to "per bidder beyond the first" — a small,
# deliberate reduction, because the old reading implied a markup even on
# an uncontested signing and the captured data shows that isn't how it
# works: Biwenger's minimum bid IS the asking price, a lone bidder pays
# exactly that, and a real losing bid in the captured data landed on the
# market price to the euro.
#
# The "bidders" figure means the same thing in both data sources, which
# is worth stating because the model mixes them: the forum ledger's
# "7 licitacions" for the Miguel Sierra sale matches the board feed's
# winner + 6 losing bids exactly, and "2 licitacions" matches Bauzà's
# winner + 1. So bid_history.bids and market_bid_history.num_bidders both
# count the winner, and competing bidders is that number minus one.
FALLBACK_MARKUP_PER_BIDDER = 0.02
# Real transactions needed before the observed premium is trusted on its
# own. Below this, observed and fallback are blended proportionally
# rather than switching over at a cliff. Raised from 5 to 20 on
# 2026-09-09: with just 5, a backtest against 90 real auctions showed the
# "fully calibrated" (weight=1.0 at n=51) markup made predictions WORSE
# than the untuned fallback (MAPE 11.1% in-sample vs 7.3% out-of-sample) —
# 5 real transactions is an anecdote, not enough to earn full trust over a
# deliberately conservative default.
MIN_CALIBRATION_SAMPLES = 20
# Real auctions needed before the empirical bidder-count spread (see
# BidCompetitionModel.suggest's use of bidder_ratio_samples) replaces the
# Normal-distribution fallback below. Same reasoning as
# MIN_CALIBRATION_SAMPLES: read the real shape once there's enough of it,
# don't lean on a handful of points.
MIN_QUANTILE_SAMPLES = 20

# Win-probability bids are read straight off how far above asking price
# real winning bids went, over a recent window and within the player's
# price band. Replayed against 319 past auctions (each scored only on what
# was known the day before), the older bidder-count route said "90%" but
# won about 60% of the time, every month since September; this one said
# "90%" and won 86-95%. Bands are coarse on purpose: the 6M+ band only has
# a couple of dozen auctions all season.
WIN_RATIO_WINDOW_DAYS = 45
WIN_RATIO_BANDS = [(0, 1_000_000), (1_000_000, 3_000_000),
                   (3_000_000, 6_000_000), (6_000_000, float('inf'))]
MIN_WIN_RATIO_BAND_SAMPLES = MIN_QUANTILE_SAMPLES
# The price trend on the day matters more than the price band (Nil's
# point, 2026-11-26: a falling player rarely needs more than asking).
# Replay of 322 auctions: falling players mostly had 1 bidder and the
# "90%" bid fell from +31% over asking (band samples) to +13% (trend
# samples), while hot risers (+4%/day or more) went from a 50% bid that
# won only 12% of the time to one that won about half. Buckets use the
# day's change as a share of asking price.
WIN_TREND_HOT = 0.02
# Exception: a star whose price is sliding (injury, bad form) can still
# draw a bidding war from managers expecting him back (Adeyemi went for
# +82% with 6 bidders while falling). Above this asking price a falling
# listing keeps the price-band samples instead of the falling ones.
FALLING_STAR_PRICE = 6_000_000
# FALLBACK ONLY as of 2026-09-09 — used solely when fewer than
# MIN_QUANTILE_SAMPLES real auctions are available to read the spread off
# directly (see bidder_ratio_samples). Checked against 9 real auctions on
# 2026-08-22 and again against 90 on 2026-09-09: bidder counts are NOT
# Normally distributed around the mean — 43% of the 90 auctions (39/90)
# had exactly ONE bidder while a handful ran to 6-10, a right-skewed,
# near-bimodal shape no symmetric bell curve can represent. That mismatch
# was the direct cause of two measured symptoms: bids up to 33% short on
# real bidding wars (mean error worsens monotonically from +1.6% at 1
# actual bidder to -33.5% at 10), and a bid aimed at "90% safe" that only
# actually won 64% of the time. BIDDER_UNCERTAINTY stays only for the
# cold-start case (a fresh board feed with too few real auctions yet).
BIDDER_UNCERTAINTY = 1.5
# A falling price is evidence THIS player isn't in demand, so the
# bracket-wide competition average doesn't apply to him (unchanged
# reasoning from the original _suggested_bid — it's what keeps an
# expensive, sliding player from being handed a big markup).
FALLING_PRICE_DAMPEN = 0.25
# A rising price isn't just a forecast that it'll keep rising — in
# Biwenger it's the demand signal itself, since prices move on how much
# the player is being bought and bid on. So it belongs in the expected
# BIDDER count too, not only in the price the bid resolves at. Applied
# only on the way up: on the way down FALLING_PRICE_DAMPEN above already
# encodes the (deliberately asymmetric) view that a sliding price means
# no competition worth paying for.
MOMENTUM_FULL_RISE_PCT = 0.05   # a 5%-in-a-day rise is as loud as this signal gets
MOMENTUM_FULL_RISE_EUR = 100_000  # ...and so is a €100k one
MOMENTUM_BIDDER_BOOST = 0.5     # a maxed-out rise draws at most 50% more bidders
MAX_EXPECTED_BIDDERS = 10
# Used only when a price bracket has no historical signings at all. 2.5
# bidders at the fallback 2%/bidder reproduces the flat 5% cushion the
# original _suggested_bid fell back to in exactly this situation.
NO_BUCKET_DATA_BIDDERS = 2.5

FORMATION_POSITION_ORDER = ('DEF', 'MID', 'FWD')


def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _formation_requirements(formation):
    """'4-4-2' -> {'GK': 1, 'DEF': 4, 'MID': 4, 'FWD': 2}.

    Biwenger formations are always outfield-only and always in
    defender-midfielder-forward order (the goalkeeper is implicit), which
    matches how it orders `lineup.players` — verified live against every
    team in the league.
    """
    parts = [p for p in str(formation or '').split('-') if p.strip().isdigit()]
    if len(parts) != len(FORMATION_POSITION_ORDER):
        return None
    reqs = {'GK': 1}
    reqs.update({label: int(n) for label, n in zip(FORMATION_POSITION_ORDER, parts)})
    return reqs


SHORT_POSITIONS = frozenset(POSITION_LABELS.values())


def _player_position_labels(position_str):
    """Position tokens as GK/DEF/MID/FWD, accepting either the market
    table's long form ("Forward/Midfielder") or the short form Biwenger's
    own APIs use (rival_lineups, market_bid_history). Unknown tokens —
    notably "Coach", which the market really does list — drop out, and
    the caller treats an empty result as "no positional read on this
    one" rather than as "nobody needs him".
    """
    labels = []
    for token in str(position_str).split('/'):
        token = token.strip()
        label = POSITION_LABELS.get(token) or (token if token in SHORT_POSITIONS else None)
        if label:
            labels.append(label)
    return labels


class BidCompetitionModel:
    """Predicts a winning-bid RANGE for a market listing, given who in
    this specific league is actually in a position to compete for him.

    Built once per build_recommendations() call (it does a handful of
    queries), then asked for a suggestion per player. Also used directly
    by analysis/backtest_bid_model.py, which is why it's a module-level
    class rather than a closure inside build_recommendations.
    """

    def __init__(self, rivals, bucket_avg_bids, markup_per_bidder, calibration_samples,
                 bidder_ratio_samples=None, win_ratio_samples=None):
        # rivals: [{'team_id', 'team_name', 'capacity', 'depth': {POS: float}}]
        self.rivals = rivals
        self.bucket_avg_bids = bucket_avg_bids
        self.markup_per_bidder = markup_per_bidder
        self.calibration_samples = calibration_samples
        # Sorted list of real_bidders / bucket_avg_bidders ratios from
        # completed auctions — the empirical spread that replaces
        # BIDDER_UNCERTAINTY's Normal assumption once there's enough of it.
        self.bidder_ratio_samples = bidder_ratio_samples or []
        # {band index | 'all': sorted winning/asking ratios} from recent
        # auctions — see _winning_ratio_samples and WIN_RATIO_WINDOW_DAYS.
        self.win_ratio_samples = win_ratio_samples or {}

    # --- competitor weighting -------------------------------------------------
    @staticmethod
    def _afford_weight(capacity, price):
        """How freely a manager could bid on a player at this price.

        capacity is Biwenger's own max-bid limit — a credit line, not
        cash — so "can afford" isn't binary: a bid that would eat a
        manager's entire limit is one they're far less likely to actually
        make than one that costs them a fraction of it.
        """
        if not price or not capacity or capacity < price:
            return 0.0
        return 1.0 if capacity >= 2 * price else 0.5

    @staticmethod
    def _need_weight(depth):
        """How badly a manager needs another player at this position,
        from squad depth relative to what his own locked formation
        actually fields there (1.0 = exactly enough bodies to field it,
        2.0 = two full sets).

        A team already carrying two deep at a position is a much weaker
        bidder for a third than one running with no cover at all — but
        not a zero: managers do buy upgrades, and they buy to flip.
        """
        if depth is None:
            return 0.6  # lineup unknown for this team — stay neutral
        if depth < 1.35:
            return 1.0
        if depth < 2.0:
            return 0.6
        return 0.25

    def competitors(self, price, position_str):
        """Per-rival competition weight for this specific player, biggest
        threat first. A dual-position player is judged on whichever of
        his positions a given rival most needs."""
        labels = _player_position_labels(position_str)
        out = []
        for r in self.rivals:
            afford = self._afford_weight(r['capacity'], price)
            if not afford:
                continue
            needs = [self._need_weight(r['depth'].get(l)) for l in labels] or [0.6]
            weight = afford * max(needs)
            if weight > 0:
                out.append({'team_id': r['team_id'], 'team_name': r['team_name'], 'weight': weight})
        return sorted(out, key=lambda c: c['weight'], reverse=True)

    def expected_bidders(self, price, position_str, change=0.0):
        """How many managers are likely to bid (winner included), as the
        bracket's own historical average scaled by how contested THIS
        player looks and by how hard his price is currently rising.

        The bucket average stays the anchor deliberately: it's backed by
        hundreds of real signings, where the competitor model is backed
        by one round of lineups. Pressure of 0.5 — half the league
        plausibly interested, i.e. an unremarkable player — reproduces
        the bucket average exactly; a player every rival needs and can
        afford gets 1.5x it, one nobody can touch gets 0.5x.

        That 0.5x floor is deliberate rather than zero: rival capacity is
        a known LOWER bound (see build_bid_competition_model on why their
        balances can't be trusted), so "nobody can afford him" really
        means "nobody can afford him out of the credit line we can see",
        and the bracket's own history still says players at this price do
        get bid on.
        """
        bucket_avg = self.bucket_avg_bids.get(_bucket_label(price))
        base = bucket_avg if bucket_avg else NO_BUCKET_DATA_BIDDERS
        comps = self.competitors(price, position_str)
        if not self.rivals:
            pressure = 0.5  # no lineup data — fall back to the bucket average as-is
        else:
            pressure = sum(c['weight'] for c in comps) / len(self.rivals)
        # The rise has to be meaningful in BOTH relative and absolute
        # terms — hence the smaller of the two readings. Biwenger moves
        # prices in coarse steps, so on a cheap listing a single step is
        # already several percent: Bauzà's €30,000 move was +13% in a day
        # and drew all of two bidders, where the same percentage on a
        # mid-price player is a genuine stampede. Percentage alone
        # mistakes quantization for demand at the bottom of the market.
        momentum = 0.0
        if price and change > 0:
            momentum = min(change / price / MOMENTUM_FULL_RISE_PCT,
                           change / MOMENTUM_FULL_RISE_EUR, 1.0)
        bidders = base * (0.5 + pressure) * (1 + MOMENTUM_BIDDER_BOOST * momentum)
        return min(bidders, MAX_EXPECTED_BIDDERS), comps, pressure

    # --- bid range ------------------------------------------------------------
    def suggest(self, price, change, position_str):
        """Predicted winning-bid range for one listing, PLUS the bid
        actually worth acting on: the minimum euro amount needed to clear
        a chosen win probability.

        Why the range alone isn't the answer: checked against 9 real
        auctions (analysis/backtest_bid_model.py), every real listing here
        turned out to be a first-price sealed-bid auction — the winner
        pays exactly what they bid, never the runner-up's amount plus an
        increment (confirmed on all 9: winning_amount == the winner's own
        bid_amount, to the euro, every time). In a first-price auction,
        matching the historical AVERAGE clearing price is the wrong
        target — every euro bid above the true minimum needed to clear
        the field is pure waste, not a safety margin. A user who bid
        below both this model's and the old model's suggestion on 2 of 3
        real auctions still won both, €50,000-€80,000 cheaper than either
        model would have told them to pay. The range fields below are
        kept for backward compatibility (shortfall affordability checks
        key off suggested_bid_high); win_bid_50/75/90 are what should
        actually inform a bid decision.
        """
        price = float(price or 0)
        change = float(change) if pd.notna(change) else 0.0
        bidders, comps, pressure = self.expected_bidders(price, position_str, change)

        dampen = 1.0 if change > 0 else FALLING_PRICE_DAMPEN
        # A fast riser is likely still rising by the time a bid resolves,
        # so today's own growth is added on top of asking price rather
        # than being folded into a percentage of it.
        base = price + max(change, 0.0)

        def _at(n_bidders):
            # Bidders beyond the first: an uncontested signing goes for
            # the asking price, not the asking price plus a cushion.
            markup = max(n_bidders - 1, 0.0) * self.markup_per_bidder * dampen
            return base * (1 + markup)

        # Win-probability bids: "how many bidders actually show up" is NOT
        # well modeled as Normal(mean=bidders, sd=BIDDER_UNCERTAINTY) — a
        # backtest against 90 real auctions (2026-09-09) found bidder
        # counts right-skewed/near-bimodal (43% had exactly 1, a handful
        # ran 6-10), which a symmetric bell curve can't represent. Instead,
        # read the spread directly off real auctions: bidder_ratio_samples
        # holds real_bidders / bucket_avg_bidders from completed auctions,
        # sorted, so its p-th percentile IS the empirical answer to "how
        # much more (or less) contested than the bucket average does the
        # top p% of real auctions get" — applied multiplicatively to this
        # player's own pressure-adjusted `bidders` estimate rather than
        # the bucket average alone, since pressure already knows more
        # about THIS listing than the bucket does. Falls back to the old
        # Normal approximation only when too few real auctions exist yet
        # to trust an empirical quantile (see MIN_QUANTILE_SAMPLES).
        use_empirical = len(self.bidder_ratio_samples) >= MIN_QUANTILE_SAMPLES

        def _n_at_quantile(p):
            if use_empirical:
                ratio = _empirical_quantile(self.bidder_ratio_samples, p)
                return max(bidders * ratio, 1.0)
            bidder_dist = NormalDist(bidders, max(BIDDER_UNCERTAINTY, 1e-6))
            return max(bidder_dist.inv_cdf(min(max(p, 0.001), 0.999)), 1.0)

        # Since _at() is monotonic in n_bidders, "the bid that clears win
        # probability p" is just _at() evaluated at the bidder count whose
        # quantile is p. A bid can never need fewer than 1 bidder's worth
        # (nobody signs for under asking), so n is floored at 1 regardless
        # of how low p is — enforced inside _n_at_quantile.
        low = max(_at(_n_at_quantile(0.25)), price)
        high = _at(_n_at_quantile(0.75))
        mid = _at(bidders)

        win_50 = _at(_n_at_quantile(0.50))
        win_75 = _at(_n_at_quantile(0.75))
        win_90 = _at(_n_at_quantile(0.90))

        # Preferred route for the win-probability bids: the empirical
        # winning-ratio quantiles (see WIN_RATIO_WINDOW_DAYS for why).
        # The bidder-count route above stays as the fallback for a
        # thin window, and still drives the range fields.
        trend = _win_trend(price, change)
        falling_star = trend == 'fall' and price - change >= FALLING_STAR_PRICE
        ratios = [] if falling_star else (
            self.win_ratio_samples.get(('trend', trend)) or [])
        sample_label = f'{trend} price'
        if len(ratios) < MIN_WIN_RATIO_BAND_SAMPLES:
            # Banded by asking price, the same way the samples are.
            ratios = self.win_ratio_samples.get(_win_band(price - change)) or []
            sample_label = 'falling star, price band' if falling_star else 'price band'
        if len(ratios) < MIN_WIN_RATIO_BAND_SAMPLES:
            ratios = self.win_ratio_samples.get('all') or []
            sample_label = 'all'
        win_bid_source = 'bidder model'
        if len(ratios) >= MIN_QUANTILE_SAMPLES and price > 0:
            # Applied to today's asking price, the same reference the
            # samples are measured against (winning bid / asking price on
            # the auction day). That is what the 319-auction replay
            # validated; adding today's rise on top would count it twice.
            win_50 = price * _empirical_quantile(ratios, 0.50)
            win_75 = price * _empirical_quantile(ratios, 0.75)
            win_90 = price * _empirical_quantile(ratios, 0.90)
            win_bid_source = (f'last {WIN_RATIO_WINDOW_DAYS} days, '
                              f'{len(ratios)} auctions, {sample_label}')

        # The original flat €10,000 rounding collapses the whole range to
        # a single number on cheap players — a €210k listing's realistic
        # spread is a few thousand euros, which rounds away entirely and
        # renders as "€210,000 – €210,000". Bids are per-euro anyway, so
        # the rounding is only ever about not implying false precision.
        unit = 10_000 if price >= 1_000_000 else 1_000

        def _round(v):
            return round(v / unit) * unit

        return {
            'suggested_bid': _round(mid),
            'suggested_bid_low': _round(low),
            'suggested_bid_high': _round(high),
            'win_bid_50': _round(win_50),
            'win_bid_75': _round(win_75),
            'win_bid_90': _round(win_90),
            'win_bid_source': win_bid_source,
            'expected_bidders': round(bidders, 1),
            'competitor_pressure': round(pressure, 2),
            'markup_per_bidder': round(self.markup_per_bidder, 4),
            'bid_calibration_samples': self.calibration_samples,
            'top_competitors': ', '.join(c['team_name'] for c in comps[:3]) or None,
            'competitor_count': len(comps),
        }


def _empirical_quantile(sorted_values, p):
    """Nearest-rank percentile from a pre-sorted sample — reads off what
    real observations actually did at/below this percentile, with no
    assumption about the shape of the distribution they came from."""
    if not sorted_values:
        return None
    idx = min(int(p * len(sorted_values)), len(sorted_values) - 1)
    return sorted_values[idx]


def _bidder_ratio_samples(conn, date, bucket_avg_bids):
    """Sorted real_bidders / bucket_avg_bidders ratios from completed
    auctions — the empirical spread BidCompetitionModel.suggest reads
    quantiles off, in place of assuming bidder counts are Normally
    distributed (see BIDDER_UNCERTAINTY's docstring for why that
    assumption was rejected).

    Only transactions first captured on or before `date`, same
    look-ahead discipline as _markup_per_bidder — a backtest should see
    only what would genuinely have been known at the time.

    Approximation worth knowing about: bucket_avg_bids is the CURRENT
    run's bucket table, not a reconstruction of what the bucket average
    was on each historical transaction's own day (bid_history_buckets
    isn't indexed for that lookup cheaply). Bucket averages move slowly
    round to round, so this is a minor approximation — the same kind
    this module already accepts elsewhere (e.g. _markup_per_bidder's
    price-reconstruction note) — not a structural one.
    """
    if not _table_exists(conn, 'market_bid_history'):
        return []

    txns = pd.read_sql(
        """
        SELECT DISTINCT txn_key, player_price, price_change, num_bidders
        FROM market_bid_history
        WHERE is_winner = 1 AND DATE(scraped_at) <= ?
        """,
        conn, params=(date,)
    )
    if not len(txns):
        return []

    asking = txns['player_price'] - txns['price_change'].fillna(0)
    usable = txns[(asking > 0) & txns['num_bidders'].notna()].copy()
    if not len(usable):
        return []
    usable.loc[:, 'asking'] = asking[usable.index]
    usable.loc[:, 'bucket_avg'] = usable['asking'].apply(
        lambda p: bucket_avg_bids.get(_bucket_label(p)) or NO_BUCKET_DATA_BIDDERS
    )
    ratios = (usable['num_bidders'] / usable['bucket_avg']).tolist()
    return sorted(ratios)


def _win_band(price):
    for i, (lo, hi) in enumerate(WIN_RATIO_BANDS):
        if lo <= price < hi:
            return i
    return len(WIN_RATIO_BANDS) - 1


def _win_trend(price, change):
    """'fall' / 'flat' / 'up' / 'hot' from the day's change relative to
    the asking price (price before today's change)."""
    change = float(change) if pd.notna(change) else 0.0
    asking = float(price or 0) - change
    if change < 0:
        return 'fall'
    if change == 0 or asking <= 0:
        return 'flat'
    return 'hot' if change / asking >= WIN_TREND_HOT else 'up'


def _winning_ratio_samples(conn, date, window_days=WIN_RATIO_WINDOW_DAYS):
    """Sorted winning_amount / asking_price ratios from auctions completed
    in the `window_days` before `date`, per price band plus 'all'.

    Same look-ahead discipline as _markup_per_bidder (only rows captured
    on or before `date`), and the same asking-price reconstruction
    (captured price minus that day's own increment). The window keeps the
    numbers tracking how the league bids now rather than in August.
    """
    if not _table_exists(conn, 'market_bid_history'):
        return {}
    txns = pd.read_sql(
        """
        SELECT DISTINCT txn_key, txn_date, player_price, price_change, winning_amount
        FROM market_bid_history
        WHERE is_winner = 1 AND DATE(scraped_at) <= ?
        """,
        conn, params=(date,)
    )
    if not len(txns):
        return {}
    cutoff = (pd.Timestamp(date) - pd.Timedelta(days=window_days)).timestamp()
    end = (pd.Timestamp(date) + pd.Timedelta(days=1)).timestamp()
    txns = txns[(txns['txn_date'] >= cutoff) & (txns['txn_date'] < end)]
    asking = txns['player_price'] - txns['price_change'].fillna(0)
    ok = (asking > 0) & txns['winning_amount'].notna()
    ratios = (txns.loc[ok, 'winning_amount'] / asking[ok]).clip(lower=1.0)
    bands = asking[ok].apply(_win_band)
    out = {'all': sorted(ratios.tolist())}
    for b in range(len(WIN_RATIO_BANDS)):
        out[b] = sorted(ratios[bands == b].tolist())
    trends = txns.loc[ok].apply(
        lambda r: _win_trend(r['player_price'], r['price_change']), axis=1)
    for t in ('fall', 'flat', 'up', 'hot'):
        out[('trend', t)] = sorted(ratios[trends == t].tolist()) if len(trends) else []
    return out


def _markup_per_bidder(conn, date):
    """How much each additional bidder actually adds to the winning bid,
    as a fraction of asking price, learned from real completed auctions.

    Only transactions first captured on or before `date` are used, so a
    backtest can ask what the model would have said at the time instead
    of quietly reading the answer off future data.

    Two approximations worth knowing about:
    - Asking price is reconstructed as (price at capture − that day's own
      price increment), since Biwenger bumps a player's price the day he
      sells. Checked against the real prior-day market listings for the
      transactions captured so far and it reproduced them to the euro
      (€1,440,000 and €230,000), so this is a sound reconstruction — but
      only of the price. The increment ITSELF is rewritten on the sale
      and can't be trusted as that day's momentum, which is why nothing
      here reads a price change off these rows.
    - The result is shrunk toward FALLBACK_MARKUP_PER_BIDDER in
      proportion to how few transactions back it. At the time of writing
      that's 2 auctions, which is not a sample — it's an anecdote, and it
      should not be allowed to overrule a bucket table built from
      hundreds of signings. As the board feed accumulates day by day, the
      observed number takes over on its own.
    """
    if not _table_exists(conn, 'market_bid_history'):
        return FALLBACK_MARKUP_PER_BIDDER, 0

    txns = pd.read_sql(
        """
        SELECT DISTINCT txn_key, player_price, price_change, winning_amount, num_bidders
        FROM market_bid_history
        WHERE is_winner = 1 AND DATE(scraped_at) <= ?
        """,
        conn, params=(date,)
    )
    if not len(txns):
        return FALLBACK_MARKUP_PER_BIDDER, 0

    asking = txns['player_price'] - txns['price_change'].fillna(0)
    # An uncontested signing (num_bidders == 1) carries no information
    # about what competition costs, and would divide by zero besides.
    usable = txns[(asking > 0) & (txns['num_bidders'] > 1) & txns['winning_amount'].notna()].copy()
    usable.loc[:, 'asking'] = asking[usable.index]
    if not len(usable):
        return FALLBACK_MARKUP_PER_BIDDER, 0

    competitors = usable['num_bidders'] - 1
    per_bidder = ((usable['winning_amount'] / usable['asking'] - 1) / competitors).clip(lower=0)
    # Median, not mean: one runaway auction shouldn't reset the league's
    # whole price level, and with a sample this small the mean is exactly
    # what one such auction would do.
    observed = float(per_bidder.median())
    n = len(usable)
    weight = min(n / MIN_CALIBRATION_SAMPLES, 1.0)
    return weight * observed + (1 - weight) * FALLBACK_MARKUP_PER_BIDDER, n


def build_bid_competition_model(conn, date, my_team_id=None):
    """Assemble the per-league inputs the bid model needs: every rival's
    spending capacity and positional depth, the historical bid-count
    buckets, and the euro calibration from real auctions.

    Degrades cleanly: with no rival_lineups rows (an older DB, or a date
    scraped before that capture existed) the competitor model contributes
    nothing and the bucket prior is used exactly as it was before.
    """
    d = resolve_scraped_at(conn, date)
    bid_buckets = pd.read_sql(
        "SELECT bucket, avg_bids, count FROM bid_history_buckets WHERE scraped_at LIKE ?",
        conn, params=(d,)
    )
    bucket_avg_bids = dict(zip(bid_buckets['bucket'], bid_buckets['avg_bids']))
    bucket_sample_size = dict(zip(bid_buckets['bucket'], bid_buckets['count']))

    markup, samples = _markup_per_bidder(conn, date)
    bidder_ratio_samples = _bidder_ratio_samples(conn, date, bucket_avg_bids)
    win_ratio_samples = _winning_ratio_samples(conn, date)

    rivals = []
    if _table_exists(conn, 'rival_lineups'):
        lineups = pd.read_sql(
            """
            SELECT team_id, team_name, team_value, formation, slot, position
            FROM rival_lineups
            WHERE scraped_at = (SELECT MAX(scraped_at) FROM rival_lineups WHERE DATE(scraped_at) <= ?)
            """,
            conn, params=(date,)
        )
        for team_id, group in lineups.groupby('team_id'):
            if my_team_id is not None and team_id == my_team_id:
                continue
            reqs = _formation_requirements(group['formation'].iloc[0])
            squad = group['position'].value_counts().to_dict()
            depth = {}
            for label in ('GK', 'DEF', 'MID', 'FWD'):
                need = (reqs or {}).get(label)
                if need:
                    depth[label] = squad.get(label, 0) / need
            # Spending capacity. Deliberately NOT balance + 25% of squad
            # value, the formula dashboard_data.py uses for our own team:
            # the only balance available for a rival is the forum-ledger
            # reconstruction, and that is measurably wrong — migration.py's
            # own validation prints a €37M mismatch against the one team
            # whose real balance we can see. Feeding it in here would put
            # every rival tens of millions in the red and silently declare
            # that nobody in the league can afford anyone.
            #
            # 25% of squad value alone is instead a true LOWER bound on a
            # rival's max bid: Biwenger requires a non-negative balance
            # heading into each round, so their real limit is this plus
            # some cash we can't see. Under-crediting rivals is the safe
            # direction — it can only ever make the model predict less
            # competition than there really is, never invent competition
            # out of a broken number.
            capacity = 0.25 * float(group['team_value'].iloc[0] or 0)
            rivals.append({
                'team_id': team_id,
                'team_name': group['team_name'].iloc[0],
                'capacity': capacity,
                'depth': depth,
            })

    model = BidCompetitionModel(rivals, bucket_avg_bids, markup, samples, bidder_ratio_samples,
                                win_ratio_samples)
    return model, bucket_avg_bids, bucket_sample_size


def _parse_pct(s):
    try:
        return float(str(s).rstrip('%'))
    except (ValueError, TypeError):
        return 0.0

def _normalize(series):
    """Min-max scale to 0-100. A constant or empty series has no signal to
    rank on, so it's given a neutral 50 rather than collapsing to 0 (which
    would look like the worst possible score, not "no data")."""
    s = series.astype(float)
    lo, hi = s.min(), s.max()
    if pd.isna(lo) or pd.isna(hi) or hi == lo:
        return pd.Series([50.0] * len(s), index=s.index)
    return (s - lo) / (hi - lo) * 100

# Rounds into the season at which this_season_pts is trusted as the
# whole picture and last_season_pts stops counting at all. La Liga runs
# 38 rounds; ~10 (roughly a quarter of the season) is the rough point
# real analytics starts treating current-season sample size as reliable
# on its own. Adjustable without touching the interpolation logic below.
BLEND_TRANSITION_ROUNDS = 10
# How much weight this season's points carry at round 0, before it's had
# any chance to accumulate a real sample (see _blended_pts's docstring
# for why this used to be 0.5 and why that was too high this early on).
THIS_WEIGHT_FLOOR = 0.15

def _blended_pts(df, rounds_played):
    """A talent/output estimate blending both seasons, with the mix
    sliding from "mostly last season" to "only this season" as the
    season itself progresses — not a fixed split. At round 0,
    last_season_pts carries full weight and this_season_pts a small
    floor (THIS_WEIGHT_FLOOR — one or two matches is genuinely too
    noisy to lean on much yet, even though a hot start is real signal
    worth SOME weight). By BLEND_TRANSITION_ROUNDS, last_season_pts has
    decayed to zero weight and this_season_pts carries full weight —
    enough matches have been played that current form should stand on
    its own, and a club promoted since last season (last_season_pts=0,
    not necessarily a worse player) stops being penalized for something
    that was never a real signal about them in the first place.

    THIS_WEIGHT_FLOOR was 0.5 (this season already got HALF weight on
    day one of the season) until it was pointed out live, early in a new
    season, that this let one or two rounds of noise compete on close to
    even footing with a full prior season's real sample — exactly
    backwards this early on. Doesn't rescue a player with truly zero
    recorded output in BOTH fields (a genuine outside-league transfer
    with no history this source tracks) — 0 times any weight is still 0,
    so a real "insufficient data" flag for that case is a separate,
    unbuilt piece of work, not something this weighting alone can fix.

    THIS_WEIGHT_FLOOR only applies when there's an actual last-season
    number to shrink toward — applying it unconditionally suppressed
    this season's real points to ~32% of themselves for anyone with NO
    last-season record at all, floor or not: caught live, Aubameyang (23
    points in 2 games, 0 last season — a newly-promoted-club signing
    with no prior here) blended down to 7.4, well below market players
    with a weaker real record but an old last-season number to lean on.
    There's nothing to distrust the current-season number IN FAVOR OF
    when no prior exists, so it gets full weight instead.
    """
    progress = min(max(rounds_played, 0) / BLEND_TRANSITION_ROUNDS, 1.0)
    last_weight = 1.0 - progress
    has_last_season = df['last_season_pts'].fillna(0) > 0
    this_weight = pd.Series(1.0, index=df.index)
    this_weight[has_last_season] = THIS_WEIGHT_FLOOR + (1.0 - THIS_WEIGHT_FLOOR) * progress
    return df['last_season_pts'].fillna(0) * last_weight + df['this_season_pts'].fillna(0) * this_weight

def build_recommendations(conn, date):
    """Returns (buy_recommendations, sell_recommendations) — both filtered
    to candidates that actually clear a real quality bar, not just "top N
    of whatever's available today" (see the buy/sell filtering comments
    below for what "clears the bar" means for each)."""
    # Exact match on one resolved run, not a `date%` prefix that could
    # span more than one run from the same calendar day — see
    # resolve_scraped_at's docstring.
    d = resolve_scraped_at(conn, date)

    # How far into the season are we? team_players.played (matches
    # actually appeared in) isn't itself a round counter, but the
    # highest value across the whole scraped roster set is a reliable
    # proxy for it — anyone who's played every match so far has played
    # == rounds elapsed. Feeds _blended_pts' last-season/this-season mix.
    rounds_row = pd.read_sql(
        "SELECT MAX(played) AS rounds FROM team_players WHERE scraped_at LIKE ?",
        conn, params=(d,)
    )
    rounds_played = int(rounds_row['rounds'].iloc[0]) if len(rounds_row) and pd.notna(rounds_row['rounds'].iloc[0]) else 0

    market = pd.read_sql(
        """
        SELECT position, club, name, price, change, status, recent_pts,
               this_season_pts, last_season_pts
        FROM market
        WHERE scraped_at LIKE ?
        ORDER BY price DESC
        LIMIT 50
        """,
        conn, params=(d,)
    )

    teams_summary = pd.read_sql(
        """
        SELECT tp.team_id, MAX(tb.is_me) AS is_me
        FROM team_players tp
        LEFT JOIN team_balance tb ON tb.team_id = tp.team_id AND tb.scraped_at LIKE ?
        WHERE tp.scraped_at LIKE ?
        GROUP BY tp.team_id
        """,
        conn, params=(d, d)
    )

    # Position breakdown per team (GK/DEF/MID/FWD counts) — dual-position
    # players ("Defender/Midfielder") count toward each position they cover.
    positions_df = pd.read_sql(
        "SELECT team_id, position FROM team_players WHERE scraped_at LIKE ?",
        conn, params=(d,)
    )
    pos_counts = {}
    for _, row in positions_df.iterrows():
        counts = pos_counts.setdefault(row['team_id'], {'GK': 0, 'DEF': 0, 'MID': 0, 'FWD': 0})
        for token in str(row['position']).split('/'):
            label = POSITION_LABELS.get(token.strip())
            if label:
                counts[label] += 1

    prob_df = pd.read_sql(
        "SELECT player_name, team_name, probability FROM player_probabilities "
        "WHERE scraped_at LIKE ? AND probability != '0%'",
        conn, params=(d,)
    )
    market = attach_probabilities(market, prob_df)

    # --- Buy recommender: rank market listings by starting-XI probability,
    # a points-per-euro value score, and recent form, with a squad-need
    # flag (position counts below the league median for my team) and a
    # predicted winning-bid range from BidCompetitionModel — historical
    # bid counts for the price bracket, scaled by which rivals could
    # actually afford and need this specific player, priced in euros
    # against real observed auction premiums. ---
    my_team_row = teams_summary[teams_summary['is_me'] == 1]
    my_team_id = my_team_row['team_id'].iloc[0] if len(my_team_row) else None
    my_counts = pos_counts.get(my_team_id, {'GK': 0, 'DEF': 0, 'MID': 0, 'FWD': 0})
    position_medians = {}
    if pos_counts:
        for label in ('GK', 'DEF', 'MID', 'FWD'):
            vals = sorted(c[label] for c in pos_counts.values())
            n = len(vals)
            position_medians[label] = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    def _needed_positions(position_str):
        needed = [
            POSITION_LABELS[token.strip()]
            for token in str(position_str).split('/')
            if POSITION_LABELS.get(token.strip())
            and my_counts.get(POSITION_LABELS[token.strip()], 0) < position_medians.get(POSITION_LABELS[token.strip()], 0)
        ]
        return ', '.join(needed) or None

    # Who in this league would actually compete for a given player, and
    # what does a competing bidder really cost in euros — see
    # BidCompetitionModel. My own team is excluded from the rival set
    # (bidding against yourself isn't a thing).
    bid_model, bucket_avg_bids, bucket_sample_size = build_bid_competition_model(
        conn, date, my_team_id=my_team_id
    )

    buy = market.copy()
    buy.loc[:, 'start_pct'] = buy['probability'].apply(_parse_pct)
    buy.loc[:, 'blended_pts'] = _blended_pts(buy, rounds_played)
    # Two different lenses on blended_pts: talent_score is "how good is
    # this player, full stop" (rewards proven output regardless of
    # price); value_score is "how good per euro" (rewards bargains).
    # Scoring on value_score alone systematically buried expensive,
    # clearly-good players — a €9M player with a strong points history
    # scores terribly on points-per-euro next to a €200k bench option,
    # even though "clearly a good player" is exactly the kind of signal
    # a buy recommender should surface.
    buy.loc[:, 'talent_score'] = buy['blended_pts']
    buy.loc[:, 'value_score'] = buy.apply(
        lambda r: (r['blended_pts'] / (r['price'] / 1_000_000)) if r['price'] else 0, axis=1
    )
    buy.loc[:, 'recent_score'] = buy['recent_pts'].fillna(0)
    # Percentage move, not raw euros — a €90 drop matters differently on
    # a €150k player than an €12M one. Rewards a price the market is
    # actively bidding up (real demand) and penalizes one sliding down
    # (a real risk signal — declining form, a doubt, reduced role — not
    # just noise to ignore, even though it's only one day's reading).
    buy.loc[:, 'momentum_pct'] = buy.apply(
        lambda r: (r['change'] / r['price'] * 100) if r['price'] else 0, axis=1
    )
    buy.loc[:, 'score'] = (
        0.30 * _normalize(buy['start_pct']) +
        0.25 * _normalize(buy['talent_score']) +
        0.20 * _normalize(buy['value_score']) +
        0.10 * _normalize(buy['recent_score']) +
        0.15 * _normalize(buy['momentum_pct'])
    ).round(1)
    buy.loc[:, 'squad_need'] = buy['position'].apply(_needed_positions)
    buy.loc[:, 'bid_bucket'] = buy['price'].apply(_bucket_label)
    buy.loc[:, 'bucket_avg_bids'] = buy['bid_bucket'].map(bucket_avg_bids)
    buy.loc[:, 'bucket_sample'] = buy['bid_bucket'].map(bucket_sample_size)
    # Predicted winning-bid range, one dict per listing, unpacked into
    # columns. Written this way (rather than one apply per field) so the
    # model is only asked once per player.
    bid_fields = ('suggested_bid', 'suggested_bid_low', 'suggested_bid_high',
                  'win_bid_50', 'win_bid_75', 'win_bid_90',
                  'expected_bidders', 'competitor_pressure', 'markup_per_bidder',
                  'bid_calibration_samples', 'top_competitors', 'competitor_count',
                  'win_bid_source')
    bids = [bid_model.suggest(r['price'], r['change'], r['position']) for _, r in buy.iterrows()]
    for field in bid_fields:
        buy.loc[:, field] = [b[field] for b in bids]
    # A relative 0-100 score only ever measures "best of today's market" —
    # even a mediocre snapshot has a top scorer. That's fine for ranking,
    # but not for deciding whether a suggested bid should exist at all:
    # a real chance of actually starting (>=40%) is a hard requirement,
    # and the score itself must clear a real quality bar, not just be the
    # least-bad option on a thin day.
    buy_candidates = buy[buy['start_pct'] >= 40]
    buy_recommendations = buy_candidates[buy_candidates['score'] >= 40].sort_values('score', ascending=False).head(12)

    # --- Sell recommender: my full roster, ranked by a mix of bench risk
    # (low starting-XI probability) and profit already banked (where a
    # purchase price is known — original-squad players have none, so they
    # rank purely on bench risk instead of being excluded). A live
    # purchase offer from another manager (see scraper.get_my_offers) is
    # the single strongest signal available — someone is offering real
    # money right now — so it overrides the heuristic score outright. ---
    sell_pool = pd.read_sql(
        f"""
        SELECT tp.name AS player, tp.club, tp.position, tp.price AS current_price,
               tp.change AS price_change_today, tp.this_season_pts, tp.last_season_pts,
               tp.status, tp.played, op.buy_price, po.price AS offer_price
        FROM team_players tp
        JOIN team_balance tb ON tb.team_id = tp.team_id AND tb.is_me = 1 AND tb.scraped_at LIKE ?
        LEFT JOIN open_positions op ON op.team_id = tp.team_id AND op.scraped_at LIKE ?
          AND {accent_fold_sql('op.player')} = {accent_fold_sql('tp.name')}
        LEFT JOIN player_offers po ON po.scraped_at LIKE ?
          AND {accent_fold_sql('po.player_name')} = {accent_fold_sql('tp.name')}
        WHERE tp.scraped_at LIKE ?
        """,
        conn, params=(d, d, d, d)
    )
    sell_pool = attach_probabilities(sell_pool, prob_df, name_col='player', club_col='club')
    sell_pool.loc[:, 'start_pct'] = sell_pool['probability'].apply(_parse_pct)
    sell_pool.loc[:, 'bench_score'] = 100 - sell_pool['start_pct']
    sell_pool.loc[:, 'has_offer'] = sell_pool['offer_price'].notna()
    # Forward-looking take-profit signal: was this player's price on a
    # real multi-day run (see _price_history_lookup), and has today's own
    # reading just turned negative — i.e. the run stalling right now,
    # not a fixed profit_pct threshold already crossed after the fact.
    # >3% over the window is the same "meaningful, not noise" bar
    # momentum_pct-style signals use elsewhere in this module.
    price_trends = _price_history_lookup(conn, date)
    sell_pool.loc[:, 'trend_key'] = list(zip(
        sell_pool['player'].map(_normalize_name), sell_pool['club'].map(_normalize_name)
    ))
    sell_pool.loc[:, 'trend_pct_window'] = sell_pool['trend_key'].apply(
        lambda k: price_trends.get(k, {}).get('pct_change', 0.0)
    )
    sell_pool.loc[:, 'momentum_reversal'] = (
        (sell_pool['trend_pct_window'] > 3)
        & (sell_pool['price_change_today'].fillna(0) < 0)
    )
    sell_pool = sell_pool.drop(columns=['trend_key'])
    # Profit should reflect what you'd actually be paid, not an abstract
    # valuation — when there's a live offer, that's the real number
    # (offer_price is a guaranteed instant sale, current_price is just
    # today's listed value, never actually paid to you as-is).
    sell_pool.loc[:, 'effective_price'] = sell_pool['offer_price'].where(sell_pool['has_offer'], sell_pool['current_price'])
    sell_pool.loc[:, 'profit'] = sell_pool['effective_price'] - sell_pool['buy_price']
    sell_pool.loc[:, 'profit_pct'] = (sell_pool['profit'] / sell_pool['buy_price']).where(sell_pool['buy_price'] > 0)
    sell_pool.loc[:, 'injured'] = sell_pool['status'].fillna('').str.startswith(('Injured', 'Doubtful'))
    # An offer existing isn't itself the signal — biwenger.as.com/market/
    # offers shows one of these for basically every squad player (its own
    # algorithmic "instant sale" price), and it's routinely BELOW the
    # listed price, not just above. What matters is whether it's actually
    # a good deal: offer_premium_pct compares it to today's market price
    # (positive = the guaranteed offer beats what he's listed for;
    # meaningfully negative = a discount not worth taking, i.e. "wait for
    # a better one" rather than an automatic reason to sell).
    sell_pool.loc[:, 'offer_premium_pct'] = (
        (sell_pool['offer_price'] - sell_pool['current_price']) / sell_pool['current_price'] * 100
    ).where(sell_pool['has_offer'] & (sell_pool['current_price'] > 0))
    sell_pool.loc[:, 'offer_is_generous'] = sell_pool['has_offer'] & (sell_pool['offer_premium_pct'] >= 3)
    sell_pool.loc[:, 'offer_is_lowball'] = sell_pool['has_offer'] & (sell_pool['offer_premium_pct'] < -3)

    # A good offer alone doesn't mean sell — a productive starter is
    # still worth keeping for the points, not just the cash (the goal is
    # points AND money). talent_keep is how much output he'd be taking
    # with him, expressed the same "more = more sellable" direction as
    # every other component (100 - normalize(talent)) so a proven
    # performer pulls the score DOWN regardless of how good the offer
    # looks, instead of a good offer unconditionally maxing the score.
    sell_pool.loc[:, 'blended_pts'] = _blended_pts(sell_pool, rounds_played)
    sell_pool.loc[:, 'talent_keep'] = 100 - _normalize(sell_pool['blended_pts'])
    # injured was 0.10 — barely more than a rounding nudge next to bench
    # risk and talent. An injury/doubt is a concrete, near-term reason to
    # sell (he can't score points he doesn't play, on top of whatever his
    # start_pct already implies), not a marginal tiebreaker, so it's
    # doubled to 0.20, taken from profit_pct and talent_keep equally —
    # bench risk and offer quality are left untouched since neither one
    # is a proxy for this.
    #
    # momentum_reversal (0.15, new) is funded by trimming 0.05 each off
    # bench_score/profit_pct/talent_keep: a real multi-day run stalling
    # TODAY is worth acting on before the banked gain erodes, not just a
    # tiebreaker among players who already clear the profit_pct bar.
    sell_pool.loc[:, 'score'] = (
        0.20 * _normalize(sell_pool['bench_score']) +
        0.10 * _normalize(sell_pool['profit_pct'].fillna(0).clip(lower=0)) +
        0.20 * sell_pool['injured'].map({True: 100.0, False: 0.0}) +
        0.20 * _normalize(sell_pool['offer_premium_pct'].fillna(0)) +
        0.15 * sell_pool['talent_keep'] +
        0.15 * sell_pool['momentum_reversal'].map({True: 100.0, False: 0.0})
    ).round(1)

    # Positional depth veto: don't recommend selling a player if he's
    # currently the ONLY viable (start_pct >= 40) cover at a position he
    # plays — no offer or profit is worth leaving a lineup hole. Counts
    # are taken before any hypothetical sale, per position, across the
    # whole squad.
    viable_by_position = {'GK': 0, 'DEF': 0, 'MID': 0, 'FWD': 0}
    for _, row in sell_pool[sell_pool['start_pct'] >= 40].iterrows():
        for token in str(row['position']).split('/'):
            label = POSITION_LABELS.get(token.strip())
            if label:
                viable_by_position[label] += 1

    def _leaves_thin(position_str, start_pct):
        if start_pct < 40:
            return False  # wasn't part of the viable count to begin with
        tokens = [POSITION_LABELS.get(t.strip()) for t in str(position_str).split('/')]
        return any(viable_by_position.get(t, 0) <= 1 for t in tokens if t)

    sell_pool.loc[:, 'leaves_thin'] = sell_pool.apply(
        lambda r: _leaves_thin(r['position'], r['start_pct']), axis=1
    )

    # Only surface sells that actually make sense: an offer that beats
    # market value (worth grabbing even for a player you weren't
    # otherwise planning to move), meaningful banked profit on a player
    # who isn't nailed to the starting XI, a clear loss worth cutting
    # before it drops further, bench fodder with no games and no cost
    # basis to protect, or a real price run that just stalled today with
    # real profit already banked (take the win before it erodes, rather
    # than waiting for profit_pct to cross a fixed threshold after the
    # run has already reversed). A nailed-on starter (>=70% start odds)
    # only qualifies if the payday is large enough to outweigh the points
    # they'd score, or the going-rate offer itself is what's compelling —
    # and never if it would leave a position with no viable cover at all.
    profit_pct = sell_pool['profit_pct']
    is_starter = sell_pool['start_pct'] >= 70
    worth_selling = (
        sell_pool['offer_is_generous']
        | (profit_pct.notna() & (profit_pct >= 0.15) & ~is_starter)
        | (profit_pct.notna() & (profit_pct <= -0.15))
        | (sell_pool['momentum_reversal'] & profit_pct.notna() & (profit_pct >= 0.05) & ~is_starter)
        | (sell_pool['buy_price'].isna() & (sell_pool['start_pct'] <= 20))
        | (profit_pct.notna() & (profit_pct >= 0.5))
    ) & ~sell_pool['leaves_thin']
    sell_recommendations = sell_pool[worth_selling].sort_values('score', ascending=False)

    # Lock-day guard: a sale goes through at once, but tonight's lineup
    # is locked with whoever is still in the squad. So when the matchweek
    # locks within LOCK_DAY_HOURS of this scrape, never suggest selling a
    # player in today's Best XI: his replacement would be a weaker bench
    # player, and the sale can just as well wait until the round is over.
    # Not when the balance is negative: then a sale is what saves the
    # round from scoring 0, so every candidate must stay available.
    # held_for_lock rides on the frame's attrs (so every caller keeps the
    # same two return values) and is set before any early return below.
    held_for_lock = []
    if len(sell_recommendations) and _locks_soon(d) and get_my_balance(conn, date) >= 0:
        try:
            xi = {_normalize_name(p['player']) for p in build_best_eleven(conn, date).get('starters', [])}
        except Exception as e:
            print(f"⚠️ Lock-day sell guard skipped, Best XI failed: {e}")
            xi = set()
        in_xi = sell_recommendations['player'].map(_normalize_name).isin(xi)
        held_for_lock = sell_recommendations.loc[in_xi, 'player'].tolist()
        sell_recommendations = sell_recommendations[~in_xi]
    sell_recommendations.attrs['held_for_lock'] = held_for_lock

    # --- Affordability: Biwenger requires a non-negative balance heading
    # into each round, so "can I bid this" isn't just "is it under my
    # max-bid limit" (balance + 25% of squad value — a credit line, not
    # cash on hand). A bid can be within that limit and still force
    # panic-selling before the next round if it's not actually covered
    # by cash plus players that were worth selling anyway. shortfall is
    # what's left to cover after today's balance; raisable_from_sells is
    # what today's own sell recommendations would free up if all sold —
    # if that doesn't cover the shortfall, funding this buy would mean
    # selling players that don't otherwise make sense to let go of. ---
    my_balance = get_my_balance(conn, date)

    # Funding candidates draw from the WHOLE roster, not just today's sell
    # recommendations — restricting to that short list meant a modest
    # shortfall with no small "worth selling anyway" candidates available
    # had nowhere to go but a star player (e.g. suggesting Pedri to cover
    # a 1.3M gap, wildly disproportionate — "overkill", per the user).
    # Price ascending is the PRIMARY sort — cheapest, least-disruptive
    # sells get used first, which is what actually avoids overkill.
    # is_star is a hard-ish gate ahead of that (protect proven players
    # even if one happens to be cheap-ish relative to a big shortfall);
    # "already recommended for other reasons" is deliberately only a
    # tiebreaker, not a priority driver — a player being a good sell for
    # unrelated reasons (e.g. a generous offer) doesn't make him the
    # right size for THIS shortfall if he costs 10M and the gap is 1.4M.
    funding_pool = sell_pool.copy()
    funding_pool.loc[:, 'blended_pts'] = _blended_pts(funding_pool, rounds_played)
    funding_pool.loc[:, 'keep_value'] = funding_pool['blended_pts'] + funding_pool['start_pct'] * 0.5
    funding_pool.loc[:, 'already_recommended'] = funding_pool.index.isin(sell_recommendations.index)
    # Top quartile of keep_value on the squad = a "star" — someone worth
    # actively protecting, only tapped if nothing smaller covers the gap.
    star_cutoff = funding_pool['keep_value'].quantile(0.75) if len(funding_pool) else 0
    # keep_value counts today's start odds, so an injured star (Pedri,
    # 10% start in Dec 2026) dropped below the cutoff and was offered as
    # a funding sale. Nil: a star out for a while is still a star. So a
    # player is also a star when his output alone is top quartile.
    talent_cutoff = funding_pool['blended_pts'].quantile(0.75) if len(funding_pool) else 0
    funding_pool.loc[:, 'is_star'] = (
        (funding_pool['keep_value'] >= star_cutoff) | (funding_pool['blended_pts'] >= talent_cutoff)
    )
    funding_pool = funding_pool.sort_values(
        by=['is_star', 'current_price', 'already_recommended'],
        ascending=[True, True, False]
    )
    funding_candidates = funding_pool[['player', 'current_price', 'keep_value', 'is_star']].to_dict('records')
    non_star_candidates = [c for c in funding_candidates if not c['is_star']]
    raisable_from_sells = float(funding_pool['current_price'].sum())

    def _funding_plan(shortfall, exclude=()):
        """Fewest players first, and — among combinations of that size
        that clear the shortfall — the one giving up the LEAST keep_value
        (talent + how nailed-on to start), not the one costing the
        fewest euros. Cheapest-first was the earlier version of this and
        it picked purely by price: e.g. it once chose a 92-last-season-
        point squad player over several near-zero-output ones just
        because he happened to be the cheapest single option, which
        undersells exactly what "worth keeping" means. Stars (top
        quartile of squad keep_value) are excluded from this search
        entirely — never offered as an option — up to 3 players; only
        the last-resort fallback below will ever reach for one, and only
        if nothing smaller-scale works at all."""
        if shortfall <= 0:
            return {'names': '', 'details': [], 'requires_star': False}
        pool = [c for c in non_star_candidates if c['player'] not in exclude]

        for group_size in (1, 2, 3):
            best_combo, best_keep = None, None
            for combo in combinations(pool, group_size):
                total_price = sum(c['current_price'] for c in combo)
                if total_price < shortfall:
                    continue
                total_keep = sum(c['keep_value'] for c in combo)
                if best_keep is None or total_keep < best_keep:
                    best_combo, best_keep = combo, total_keep
            if best_combo is not None:
                details = [{'player': c['player'], 'price': c['current_price'], 'is_star': bool(c['is_star'])} for c in best_combo]
                return {
                    'names': ', '.join(d['player'] for d in details),
                    'details': details,
                    'requires_star': any(d['is_star'] for d in details),
                }

        # Nothing up to 3 players covers it — fall back to the ordered
        # walk (cheapest/most-expendable first) regardless of how many
        # that takes.
        total, details = 0.0, []
        for c in funding_candidates:
            if c['player'] in exclude:
                continue
            if total >= shortfall:
                break
            details.append({'player': c['player'], 'price': c['current_price'], 'is_star': bool(c['is_star'])})
            total += c['current_price']
        return {
            'names': ', '.join(d['player'] for d in details),
            'details': details,
            'requires_star': any(d['is_star'] for d in details),
        }

    buy_recommendations = buy_recommendations.copy()
    # A thin day — nothing cleared the score/start_pct bar above — leaves
    # buy_recommendations with 0 rows, which crashes several of the
    # scalar column assignments below: `df.loc[:, col] = scalar` raises
    # ValueError: cannot set a frame with no defined index and a scalar
    # on an empty-index frame (confirmed live, 2026-09-04 — a real "no
    # buy candidates today" market state, not a code path anyone had hit
    # before). sell_recommendations is already fully computed above, so
    # it's safe to return here with nothing further to add.
    if not len(buy_recommendations):
        return buy_recommendations, sell_recommendations
    # Affordability is checked against the TOP of the predicted range,
    # not its midpoint: the point of a range is that the high end is what
    # it takes to win a contested auction, and "✅ in balance" followed by
    # not actually being able to fund the bid you needed to place is the
    # exact failure this is meant to catch.
    # The digest calls win_bid_90 the bid "to be safe", and since it now
    # comes from a separate (empirical) route it can sit above the range's
    # top, so affordability uses whichever is higher.
    top_bid = buy_recommendations[['suggested_bid_high', 'win_bid_90']].max(axis=1)
    buy_recommendations.loc[:, 'shortfall'] = (top_bid - my_balance).clip(lower=0)
    buy_recommendations.loc[:, 'raisable_from_sells'] = raisable_from_sells
    buy_recommendations.loc[:, 'funded_without_hard_choices'] = buy_recommendations['shortfall'] <= raisable_from_sells
    plans = buy_recommendations['shortfall'].apply(_funding_plan)
    buy_recommendations.loc[:, 'funding_plan'] = plans.apply(lambda p: p['names'])
    buy_recommendations.loc[:, 'funding_details'] = plans.apply(lambda p: p['details'])
    buy_recommendations.loc[:, 'funding_requires_star'] = plans.apply(lambda p: p['requires_star'])

    # The score so far only judges the player himself — it's blind to
    # what funding the bid actually costs. Selling a pile of players (or
    # ones with real point potential) to afford a bid is a worse deal
    # than the same bid funded from cash on hand, and could leave the
    # rest of the squad unable to field a full, credible XI — that has
    # to feed back into the score, not just sit in a side panel. Broken
    # into visible parts ("desgranable") rather than one opaque number:
    # how many players, how many points those players would have scored,
    # and whether the remaining squad can still field a real lineup.
    def _funding_impact(details):
        if not details:
            return {'players_sold': 0, 'points_given_up': 0.0, 'leaves_squad_thin': False}
        names = {d['player'] for d in details}
        sold = funding_pool[funding_pool['player'].isin(names)]
        remaining = funding_pool[~funding_pool['player'].isin(names)]
        points_given_up = float(sold['blended_pts'].sum())
        # Rough "can still field 11" proxy: at least one viable GK, and
        # at least 10 more viable (start_pct >= 40) outfield players
        # left across the rest of the squad. An approximation, not an
        # exact lineup-legality check (formations vary) — but a squad
        # that fails this is clearly in trouble.
        viable_after = {'GK': 0, 'DEF': 0, 'MID': 0, 'FWD': 0}
        for _, row in remaining[remaining['start_pct'] >= 40].iterrows():
            for token in str(row['position']).split('/'):
                label = POSITION_LABELS.get(token.strip())
                if label:
                    viable_after[label] += 1
        leaves_squad_thin = viable_after['GK'] == 0 or sum(viable_after.values()) < 11
        return {
            'players_sold': len(names),
            'points_given_up': points_given_up,
            'leaves_squad_thin': leaves_squad_thin,
        }

    impact = buy_recommendations['funding_details'].apply(_funding_impact)
    buy_recommendations.loc[:, 'funding_players_sold'] = impact.apply(lambda i: i['players_sold'])
    buy_recommendations.loc[:, 'funding_points_given_up'] = impact.apply(lambda i: i['points_given_up'])
    buy_recommendations.loc[:, 'funding_leaves_squad_thin'] = impact.apply(lambda i: i['leaves_squad_thin'])
    buy_recommendations.loc[:, 'funding_penalty'] = (
        0.6 * _normalize(buy_recommendations['funding_points_given_up']) +
        0.4 * _normalize(buy_recommendations['funding_players_sold'])
    ) * 0.3  # secondary adjustment, not the dominant factor in the score

    # A candidate whose own price is climbing fast has real upside that
    # offsets some of what funding him costs — today's rise is money on
    # the table for as long as it holds. Discount the penalty for that,
    # but only partially (capped at 40%) and visibly (momentum_discount_pct
    # is its own field, not folded away): one day's price movement is a
    # real signal, not a forecast, and shouldn't erase a genuine funding
    # cost just because a player looks hot today.
    buy_recommendations.loc[:, 'momentum_discount_pct'] = (
        (_normalize(buy_recommendations['momentum_pct']) / 100).clip(lower=0, upper=1) * 40
    ).round(1)
    buy_recommendations.loc[:, 'funding_penalty'] = (
        buy_recommendations['funding_penalty'] * (1 - buy_recommendations['momentum_discount_pct'] / 100)
    )
    # Leaving the squad unable to field 11 isn't a matter of degree — no
    # amount of momentum makes that an acceptable trade.
    buy_recommendations.loc[buy_recommendations['funding_leaves_squad_thin'], 'funding_penalty'] = 100.0
    buy_recommendations.loc[:, 'score'] = (
        buy_recommendations['score'] - buy_recommendations['funding_penalty']
    ).clip(lower=0).round(1)
    # Re-apply the same quality bar now that funding cost is factored in
    # — a bid that only cleared 40 before accounting for what it costs to
    # fund isn't actually a real deal once that's priced in.
    buy_recommendations = buy_recommendations[buy_recommendations['score'] >= 40].sort_values('score', ascending=False)

    # Does this signing actually make the SQUAD better, net of whoever it
    # costs to fund? A high buy score only ever judged the incoming
    # player in isolation — funding_penalty already dings the score for
    # sells that cost real points, but never asked the more direct
    # question: swap him in, the funded sells out, and re-run Best XI —
    # does the squad's own best lineup score more or less? Only computed
    # for the handful of candidates that already cleared the bar above,
    # not the whole market — this is a real (if approximate) simulation
    # per candidate, not a cheap heuristic.
    base_roster = funding_pool.rename(columns={'current_price': 'price'})[
        ['player', 'position', 'club', 'price', 'status', 'start_pct', 'last_season_pts', 'played', 'this_season_pts']
    ].copy()
    base_roster.loc[:, 'this_ppm'] = (base_roster['this_season_pts'] / base_roster['played'].replace(0, pd.NA)).fillna(0)
    base_roster.loc[:, 'has_this_signal'] = base_roster['played'] > 0
    # Upcoming fixtures over the next few rounds, so a signing facing
    # Barcelona and Real Madrid next isn't valued like one facing the
    # bottom of the table (fixtures.py).
    buy_deltas, _ = fixtures.fixture_deltas(conn, rounds=fixtures.BUY_HORIZON_ROUNDS)
    base_roster.loc[:, 'fixture_delta'] = base_roster['club'].map(fixtures.club_key).map(buy_deltas).fillna(0)
    baseline_xi = _solve_best_eleven(base_roster, rounds_played)
    baseline_total = baseline_xi['total_projected_points']
    baseline_has_xi = bool(baseline_xi.get('formation'))

    def _simulate(row, names, boost=0.0):
        """Best XI with this candidate in and the named players sold.
        boost adds projected points to the candidate only (near-miss
        check). None when the sells leave no valid XI."""
        remaining = base_roster[~base_roster['player'].isin(names)]
        # No exact games-played count exists for a market listing (unlike
        # the owned roster, where team_players tracks it exactly) — a
        # player showing real season points is assumed to have played
        # every round so far, which is the same "has he actually been
        # getting picked" question start_pct itself answers for whether
        # he plays GOING forward.
        candidate_ppm = row['this_season_pts'] / rounds_played if rounds_played > 0 else 0.0
        candidate = pd.DataFrame([{
            'player': row['name'], 'position': row['position'], 'club': row['club'],
            'price': row['price'], 'status': row['status'], 'start_pct': row['start_pct'],
            'last_season_pts': row['last_season_pts'], 'this_ppm': candidate_ppm,
            'has_this_signal': row['this_season_pts'] > 0,
            'fixture_delta': buy_deltas.get(fixtures.club_key(row['club']), 0.0) + boost,
        }])
        simulated = pd.concat([remaining, candidate], ignore_index=True)
        simulated_xi = _solve_best_eleven(simulated, rounds_played)
        if baseline_has_xi and not simulated_xi.get('formation'):
            return None
        return simulated_xi

    def _potential_points_gain(row, names=None):
        if names is None:
            names = {d['player'] for d in row['funding_details']}
        simulated_xi = _simulate(row, names)
        if simulated_xi is None:
            # The funding sells leave too few players to field any valid
            # XI. The solver reports that as 0 points, which used to show
            # up as a huge negative "gain" (Radu funded by Amatucci showed
            # -65.4, i.e. the whole lineup) while still being recommended.
            return None
        return round(simulated_xi['total_projected_points'] - baseline_total, 1)

    if len(buy_recommendations):
        buy_recommendations.loc[:, 'potential_points_gain'] = buy_recommendations.apply(_potential_points_gain, axis=1)
        # The league is won on points: a signing whose funding leaves the
        # best XI weaker, or unable to field a full XI at all, is a loss
        # however good the player looks alone. Gain of exactly 0 stays in
        # (bench depth that doesn't break into the XI is still worth it).
        gain = buy_recommendations['potential_points_gain']
        # None only happens when funding breaks an XI that existed. A
        # squad that can't field an XI today compares against 0, so a
        # signing that doesn't fix it scores 0 and stays listed.
        buy_recommendations = buy_recommendations[gain.notna() & (gain >= 0)]
    else:
        buy_recommendations.loc[:, 'potential_points_gain'] = pd.Series(dtype=float)

    # Three kinds of squad buy, shown as separate lists:
    #  - 'points': he'd walk into my Best XI (gain > 0). Ranked by how many
    #    projected points he adds, since the league is won on points.
    #  - 'near': he just misses my XI (within NEAR_MISS_PTS projected
    #    points of taking a starter's place). Eric García lost the 4th DEF
    #    slot to Pathé Ciss by ~0.1 on 2026-12-20 and Nil never heard of
    #    him; a near miss is a call Nil should make himself.
    #  - 'bench': he wouldn't make my XI but is likely to start for his
    #    own club, so he's real cover when a starter is out. Paid from the
    #    cash left after the top points buy, or, when that runs out, by
    #    selling players who don't make the XI and aren't stars (the
    #    funding sells are part of the XI check above, so they never cost
    #    points). Only as many as that covers at the "to be safe" bid.
    # Anyone else (no XI gain, unlikely to start) isn't a buy at all.
    # Profit-only buys are a fourth list, build_flip_plan, kept apart.
    gain = buy_recommendations['potential_points_gain']
    points = buy_recommendations[gain > 0].sort_values(
        ['potential_points_gain', 'score'], ascending=False)
    points = points.assign(buy_kind='points')

    def _near_miss(row):
        names = {d['player'] for d in row['funding_details']}
        boosted = _simulate(row, names, boost=NEAR_MISS_PTS)
        if not boosted:
            return None
        in_xi = {p['player'] for p in boosted['starters']}
        if row['name'] not in in_xi:
            return None
        before = {p['player'] for p in baseline_xi['starters']}
        out = sorted(before - in_xi - names)
        return ', '.join(out) or None

    zero = buy_recommendations[gain == 0]
    near_of = zero.apply(_near_miss, axis=1) if len(zero) else pd.Series(dtype=object)
    near_idx = near_of[near_of.notna()].index
    near = buy_recommendations.loc[near_idx].assign(
        buy_kind='near', near_miss_replaces=near_of[near_idx]).sort_values('score', ascending=False)

    cash = my_balance
    used_sells = set()
    if len(points):
        if pd.notna(points['win_bid_90'].iloc[0]):
            cash -= float(points['win_bid_90'].iloc[0])
        used_sells |= {d['player'] for d in points['funding_details'].iloc[0]}
    bench_pool = buy_recommendations[(gain == 0) & (buy_recommendations['start_pct'] >= BENCH_MIN_START_PCT)
                                     & ~buy_recommendations.index.isin(near_idx)]
    keep, bench_cash, bench_plan, bench_details = [], [], [], []
    for i, r in bench_pool.sort_values('score', ascending=False).iterrows():
        bid = float(r['win_bid_90']) if pd.notna(r['win_bid_90']) else float(r['price'])
        if bid <= cash:
            keep.append(i); bench_cash.append(bid); bench_plan.append(''); bench_details.append([])
            cash -= bid
            continue
        plan = _funding_plan(bid - max(cash, 0.0), exclude=used_sells)
        names = {d['player'] for d in plan['details']}
        if not names or plan['requires_star'] or sum(d['price'] for d in plan['details']) < bid - max(cash, 0.0):
            continue
        # The sells must not cost XI points (or the XI itself).
        if _potential_points_gain(r, names) != 0:
            continue
        keep.append(i); bench_cash.append(max(cash, 0.0))
        bench_plan.append(plan['names']); bench_details.append(plan['details'])
        used_sells |= names
        cash = min(cash, 0.0)
    bench = bench_pool.loc[keep].assign(buy_kind='bench', bench_cash=bench_cash)
    if keep:
        # Bench buys show the sells that fund them, not the plan worked
        # out for the whole balance earlier.
        bench['funding_plan'] = bench_plan
        bench['funding_details'] = bench_details
        bench['shortfall'] = [float(r['win_bid_90'] if pd.notna(r['win_bid_90']) else r['price']) - c
                              for (_, r), c in zip(bench.iterrows(), bench_cash)]

    buy_recommendations = pd.concat([points, near, bench])

    return buy_recommendations, sell_recommendations


# ---------- Speculative ("flip") recommender ----------
# build_recommendations' buy list answers "is this player good for my
# starting XI" — start_pct >= 40 is a hard requirement there, and the
# score itself is 85% about talent/starting odds/recent form. That's
# exactly wrong for the OTHER reason to buy a player in Biwenger: his
# price is climbing and reselling him later is the point, whether or not
# he ever starts for you. A bench/rotation player riding a breakout cameo
# or transfer hype is a legitimate flip target at 10% start odds — the
# squad-fit filters above would never let him through.
#
# The signal used here is also different in kind, not just threshold: the
# buy score's only price-direction input is momentum_pct, today's single
# day of `change` — which can't tell a real multi-day run from one day's
# noise (a listing can read +0% today after three days of real gains, or
# -2% today in the middle of an overall uptrend). _price_history_lookup
# reconstructs an actual multi-day trend per player instead.

def _price_history_lookup(conn, date, lookback_days=14):
    """Per-player daily price series over the trailing `lookback_days`,
    keyed by (normalized name, normalized club).

    Biwenger doesn't expose a price-history endpoint this scraper reads,
    but the daily snapshots already taken for other reasons add up to
    one: team_players.price on any day the player was owned by someone
    (his tracked card value), falling back to market.price on a day he
    was free-agent-listed instead. team_players is preferred when both
    exist for the same day — confirmed live that a free-agent listing's
    asking price can be manually set away from true card value (Koke
    listed at €3,140,000 the same day his card value, read off a squad
    that later owned him, was €2,870,000) — team_players is Biwenger's
    own tracked number, not a price a manager chose when listing him.

    Returns {} entries only for players with >=2 days of observations —
    a single snapshot has no delta to compute a trend from.
    """
    d = resolve_scraped_at(conn, date)
    since = (pd.Timestamp(d[:10]) - pd.Timedelta(days=lookback_days)).strftime('%Y-%m-%d')

    tp = pd.read_sql(
        "SELECT name, club, DATE(scraped_at) AS day, price FROM team_players "
        "WHERE DATE(scraped_at) >= ? AND DATE(scraped_at) <= ?",
        conn, params=(since, d[:10])
    )
    mkt = pd.read_sql(
        "SELECT name, club, DATE(scraped_at) AS day, price FROM market "
        "WHERE DATE(scraped_at) >= ? AND DATE(scraped_at) <= ?",
        conn, params=(since, d[:10])
    )
    if not len(tp) and not len(mkt):
        return {}

    tp = tp.assign(key=list(zip(tp['name'].map(_normalize_name), tp['club'].map(_normalize_name))))
    mkt = mkt.assign(key=list(zip(mkt['name'].map(_normalize_name), mkt['club'].map(_normalize_name))))
    tp = tp[['key', 'day', 'price']].drop_duplicates(['key', 'day'])
    mkt = mkt[['key', 'day', 'price']].drop_duplicates(['key', 'day'])
    # team_players (src=0) wins a same-day tie over market (src=1).
    combined = pd.concat([tp.assign(src=0), mkt.assign(src=1)])
    combined = combined.sort_values('src').drop_duplicates(['key', 'day'], keep='first')

    trends = {}
    for key, g in combined.groupby('key'):
        g = g.sort_values('day')
        if len(g) < 2:
            continue
        first_price, last_price = float(g['price'].iloc[0]), float(g['price'].iloc[-1])
        if first_price <= 0:
            continue
        days_span = max((pd.Timestamp(g['day'].iloc[-1]) - pd.Timestamp(g['day'].iloc[0])).days, 1)
        trends[key] = {
            'days_observed': len(g),
            'first_price': first_price,
            'last_price': last_price,
            'pct_change': (last_price - first_price) / first_price * 100,
            'pct_change_per_day': (last_price - first_price) / first_price * 100 / days_span,
        }
    return trends


def build_speculative_recommendations(conn, date, lookback_days=14):
    """No longer used by the digest (build_flip_plan replaced its section);
    kept for the dashboard work and ad-hoc analysis.

    Today's market listings ranked purely on likely PROFIT — a real,
    sustained multi-day price rise, weighted toward cheap listings (the
    same euro move is a bigger % gain, and costs less capital/roster risk,
    lower down the price ladder) — with no requirement that the player
    would ever start for you. This is the deliberate complement to
    build_recommendations' buy list, not a replacement for it: this
    league is won on points, not team value, so money only matters as
    fuel for a better XI later — this list is meant to run ALONGSIDE the
    squad-fit buy list, never instead of it.

    Requires >=2 days of observed price history (an actual trend, not
    one day's reading), a genuinely rising trend (both the whole-window
    and per-day change must be positive — this is "ride a real run", not
    "bet on a reversal"), and at least some real season output as a
    plausibility floor against pure noise. Returns an empty frame on a
    day with no real candidate, same as the buy/sell recommenders above —
    manufacturing a "top pick" out of a flat market would be worse than
    saying there isn't one.
    """
    d = resolve_scraped_at(conn, date)
    market = pd.read_sql(
        """
        SELECT position, club, name, price, change, status, recent_pts,
               this_season_pts, last_season_pts
        FROM market WHERE scraped_at = ?
        """,
        conn, params=(d,)
    )
    if not len(market):
        return market.assign(flip_score=pd.Series(dtype=float))

    trends = _price_history_lookup(conn, date, lookback_days=lookback_days)
    market = market.assign(
        key=list(zip(market['name'].map(_normalize_name), market['club'].map(_normalize_name)))
    )
    market.loc[:, 'days_observed'] = market['key'].apply(lambda k: trends.get(k, {}).get('days_observed', 1))
    market.loc[:, 'pct_change_window'] = market['key'].apply(lambda k: trends.get(k, {}).get('pct_change', 0.0))
    market.loc[:, 'pct_change_per_day'] = market['key'].apply(lambda k: trends.get(k, {}).get('pct_change_per_day', 0.0))

    candidates = market[
        (market['days_observed'] >= 2)
        & (market['pct_change_window'] > 0)
        & (market['pct_change_per_day'] > 0)
        & (market['this_season_pts'].fillna(0) > 0)
    ].copy()
    if not len(candidates):
        return candidates.assign(flip_score=pd.Series(dtype=float))

    # Cheaper listings score higher on price alone — the opposite bias
    # from the buy score's value_score, which favors established, pricier
    # talent. A sustained trend (more days observed) is weighted ahead of
    # a raw per-day rate so a steady 5-day climb beats a 2-day blip at a
    # similar daily pace.
    candidates.loc[:, 'cheap_score'] = 100 - _normalize(candidates['price'])
    candidates.loc[:, 'flip_score'] = (
        0.40 * _normalize(candidates['pct_change_per_day']) +
        0.25 * _normalize(candidates['days_observed']) +
        0.15 * _normalize(candidates['pct_change_window']) +
        0.20 * candidates['cheap_score']
    ).round(1)

    return candidates.drop(columns=['key']).sort_values('flip_score', ascending=False).head(8)


# ---------- Profit-only flips ----------
# Rules agreed with the user for players bought only to resell:
#  1. A flip only ever uses spare money: the bid has to fit inside what the
#     balance would still have left at the next matchweek lock, after a
#     buffer, so covering a flip never means selling a starter.
#  2. The expected price rise has to beat the overpay plus a margin.
#  3. The rise only counts for the days left before the lock, so the
#     closer the matchweek, the harder a flip is to justify.
#  4. Owned flips are the first thing sold when money is tight
#     (see notify._funding_sells).
# The limits are plain constants so they're easy to change.
FLIP_MAX_SPEND = 2_000_000       # most a single flip bid may be
FLIP_BALANCE_BUFFER = 500_000    # always keep this much at the lock
FLIP_MIN_MARGIN = 0.02           # expected profit must beat the bid by 2%
FLIP_MIN_DAYS = 2                # bid resolves next day, sale a day later
FLIP_MAX_HORIZON = 5             # history only supports ~5-day forecasts
FLIP_LOCK_DAY_HORIZON = 3        # lock-day flips: days to sell before the next round
FLIP_HISTORY_DAYS = 60
FLIP_RISE_BUCKETS = [0.01, 0.02, 0.04, float('inf')]  # today's rise bands
FLIP_LOG_PATH = 'csvs/others/flip_log.csv'
FLIP_OWNED_DAYS = 14             # a logged flip bought within this many days
FLIP_BUY_WINDOW_DAYS = 3         # flip bought this soon after the plan listed him
FLIP_BID_TOLERANCE = 0.05        # ...for at most the flip bid + 5%
NEXT_ROUND_PATH = 'csvs/others/next_round.json'
LOCK_DAY_HOURS = 24              # "lock day": the matchweek locks this soon after the scrape
BENCH_MIN_START_PCT = 60         # bench-depth buys must be this likely to start for their club
NEAR_MISS_PTS = 0.5              # flag buys this many projected points short of the XI


def _locks_soon(scraped_at, hours=LOCK_DAY_HOURS):
    """True when the next matchweek locks within `hours` after this
    scrape. Judged against the scrape time, not the clock, so an old date
    never counts as lock day. scraped_at is the runner's local time,
    which is UTC on the GitHub Action that produces the real data; a
    local run in Madrid shifts the window by an hour or two, which the
    24h margin absorbs."""
    info = load_next_round(now=0)
    if not info:
        return False
    try:
        ts = pd.Timestamp(str(scraped_at)[:19], tz='UTC').timestamp()
    except Exception:
        return False
    return 0 < info['start'] - ts <= hours * 3600


def load_next_round(now=None):
    """The next matchweek lock written by scraper.get_next_round, or None
    when it's missing, unreadable or already in the past (a stale file
    must never produce a countdown to a round that has started)."""
    import json
    import os
    import time
    if not os.path.exists(NEXT_ROUND_PATH):
        return None
    try:
        with open(NEXT_ROUND_PATH) as f:
            info = json.load(f)
        start = float(info.get('start'))
    except Exception:
        return None
    now = time.time() if now is None else now
    if start <= now:
        return None
    return {**info, 'start': start, 'days_left': (start - now) / 86400}


def _daily_price_matrix(conn, date, days):
    """Day x player price matrix keyed by (normalized name, club), so two
    players sharing a name never merge into one series, from owned-player
    card values and market listings, team_players winning a same-day tie
    for the reason _price_history_lookup gives."""
    d = resolve_scraped_at(conn, date)[:10]
    since = (pd.Timestamp(d) - pd.Timedelta(days=days)).strftime('%Y-%m-%d')
    frames = []
    for src, table in enumerate(('team_players', 'market')):
        df = pd.read_sql(
            f"SELECT name, club, DATE(scraped_at) AS day, price FROM {table} "
            "WHERE DATE(scraped_at) >= ? AND DATE(scraped_at) <= ?",
            conn, params=(since, d))
        frames.append(df.assign(src=src))
    a = pd.concat(frames)
    if not len(a):
        return pd.DataFrame()
    a.loc[:, 'key'] = a['name'].map(_normalize_name) + '|' + a['club'].map(_normalize_name)
    a = a.sort_values('src', kind='stable').drop_duplicates(['key', 'day'])
    m = a.pivot_table(index='day', columns='key', values='price', aggfunc='first')
    m.index = pd.to_datetime(m.index)
    return m.asfreq('D')


def _rise_bucket(rise):
    for i, hi in enumerate(FLIP_RISE_BUCKETS):
        if rise <= hi:
            return i
    return len(FLIP_RISE_BUCKETS) - 1


def _momentum_forward_table(prices):
    """{(rise bucket, days ahead): median future % change} learned from
    the price history itself: after a player's price rose X% in a day,
    how much did it typically rise over the next h days. On the season so
    far, a 4%+ daily riser was up a median 16% three days later and 23%
    five days later, while a 1-2% riser was up only 3.5% and 6%."""
    import numpy as np
    if prices.empty:
        return {}
    P = prices.values
    past = prices.pct_change(1, fill_method=None).values
    table = {}
    for h in range(1, FLIP_MAX_HORIZON + 1):
        fut = (prices.shift(-h) / prices - 1).values
        lo = 0.0
        for b, hi in enumerate(FLIP_RISE_BUCKETS):
            mask = (past > lo) & (past <= hi) & ~np.isnan(fut) & (P > 0)
            if mask.sum() >= 30:
                table[(b, h)] = float(np.median(fut[mask]))
            lo = hi
    return table


def build_flip_plan(conn, date, model=None, now=None, buy_df=None):
    """Today's profit-only buys that pass the four flip rules above, each
    with the bid to place, the expected profit and the sell-by deadline.

    Bids are the 50% win-probability bid on purpose: losing a flip
    auction costs nothing, while every euro of overpay comes straight out
    of the profit, so there's no reason to bid to be safe.

    Returns (plan_df, note). note explains an empty plan when the reason
    isn't simply "nothing passes" (no matchweek date, no spare money).
    """
    info = load_next_round(now)
    if not info:
        return pd.DataFrame(), "no matchweek date yet"
    horizon = min(int(info['days_left']), FLIP_MAX_HORIZON)
    round_name, sell_by = info.get('round_name'), info['start']
    # Lock day: bids placed now settle after tonight's lock, so tonight's
    # balance check never sees them and the flip has until the NEXT
    # matchweek to be sold. That date isn't known yet, so use a short
    # horizon a midweek round always leaves room for.
    # The same goes for 1-2 days out: too little time to sell before the
    # lock, so the flip is held through it and sold afterwards. That's
    # safe because the bid must still fit in spare money (rule 1). Before
    # 2026-12-03 this window returned no flips at all.
    if info['days_left'] < FLIP_MIN_DAYS:
        horizon = FLIP_LOCK_DAY_HORIZON
        round_name, sell_by = 'the next matchweek', None
    if horizon < FLIP_MIN_DAYS:
        return pd.DataFrame(), f"only {info['days_left']:.1f} days until the matchweek"

    spare = get_my_balance(conn, date) - FLIP_BALANCE_BUFFER
    # Money for the top squad buy suggested today comes first, affordable
    # or not: flips only get what would still be left if that bid ("to be
    # safe" level) won. Bench-depth buys are already sized to fit what's
    # left after that, so their safe bids come off the flip money too.
    # Players already on the buy list aren't flips.
    squad_targets = set()
    if buy_df is not None and len(buy_df):
        kind = buy_df['buy_kind'] if 'buy_kind' in buy_df else pd.Series('points', index=buy_df.index)
        points, bench = buy_df[kind == 'points'], buy_df[kind == 'bench']
        if len(points) and pd.notna(points['win_bid_90'].iloc[0]):
            spare -= float(points['win_bid_90'].iloc[0])
        if len(bench):
            # Sell-funded bench buys only use the cash part.
            cash_part = bench['bench_cash'] if 'bench_cash' in bench else bench['win_bid_90'].fillna(bench['price'])
            spare -= float(cash_part.sum())
        squad_targets = set(buy_df['name'].map(_normalize_name))
    if spare <= 0:
        return pd.DataFrame(), "no spare money"

    d = resolve_scraped_at(conn, date)
    market = pd.read_sql(
        "SELECT name, club, position, price, change, this_season_pts FROM market WHERE scraped_at LIKE ?",
        conn, params=(d,))
    # Today's own price move is the signal: it's on every listing, even a
    # player listed for the first time with no history in the DB yet.
    # Some real season output is required as a floor against noise.
    market = market[(market['change'] > 0) & (market['this_season_pts'].fillna(0) > 0)]
    if not len(market):
        return pd.DataFrame(), None

    prices = _daily_price_matrix(conn, date, FLIP_HISTORY_DAYS)
    forward = _momentum_forward_table(prices)
    if model is None:
        me = pd.read_sql("SELECT team_id FROM team_balance WHERE is_me = 1 AND scraped_at LIKE ? LIMIT 1",
                         conn, params=(resolve_scraped_at(conn, date),))
        my_team_id = me['team_id'].iloc[0] if len(me) else None
        model = build_bid_competition_model(conn, date, my_team_id=my_team_id)[0]

    rows = []
    for _, r in market.iterrows():
        if _normalize_name(r['name']) in squad_targets:
            continue
        before = float(r['price']) - float(r['change'])
        if before <= 0:
            continue
        rise1 = float(r['change']) / before
        if rise1 <= FLIP_RISE_BUCKETS[0]:
            continue
        exp_rise = forward.get((_rise_bucket(rise1), horizon))
        if exp_rise is None:
            continue
        price = float(r['price'])
        bid = float(model.suggest(price, r.get('change'), r['position'])['win_bid_50'])
        exp_value = price * (1 + exp_rise)
        profit = exp_value - bid
        if bid <= 0 or profit / bid < FLIP_MIN_MARGIN or bid > FLIP_MAX_SPEND:
            continue
        rows.append({'name': r['name'], 'club': r['club'], 'position': r['position'],
                     'price': price, 'rise_today_pct': round(rise1 * 100, 1),
                     'bid': bid, 'expected_value': round(exp_value, -3),
                     'expected_profit': round(profit, -3),
                     'expected_profit_pct': round(profit / bid * 100, 1),
                     'horizon_days': horizon, 'sell_by': sell_by,
                     'round_name': round_name})
    if not rows:
        return pd.DataFrame(), None

    plan = pd.DataFrame(rows).sort_values('expected_profit_pct', ascending=False)
    # Flip bids from an earlier run today may already be placed and not
    # resolved yet, so they use up spare money too (players that are still
    # in today's plan are counted once, below).
    import os
    if os.path.exists(FLIP_LOG_PATH):
        try:
            log = pd.read_csv(FLIP_LOG_PATH)
            today = log[(log['date'] == str(date)[:10]) & ~log['name'].isin(plan['name'])]
            spare -= float(today['bid'].fillna(0).sum())
        except Exception:
            pass
    # Rule 1: all of today's flip bids together must fit in spare money,
    # since any of them could be won.
    keep, used = [], 0.0
    for i, r in plan.iterrows():
        if used + r['bid'] <= spare:
            keep.append(i)
            used += r['bid']
    note = None if keep else "spare money doesn't cover any flip bid"
    return plan.loc[keep], note


def owned_flips(conn, date, days=FLIP_OWNED_DAYS):
    """Players in my squad that I actually bought as flips in the last
    `days` days: the ones to sell first.

    Being on the flip plan isn't enough, since a player can show up there
    and then be signed later for points. A flip is an auction I won within
    FLIP_BUY_WINDOW_DAYS after the plan listed him, for no more than the
    flip bid (plus a small tolerance), i.e. the bid the plan told me to
    place. Bought price comes from that auction; an instant computer
    offer, when there is one, from player_offers."""
    import os
    if not os.path.exists(FLIP_LOG_PATH):
        return pd.DataFrame()
    log = pd.read_csv(FLIP_LOG_PATH)
    if not len(log):
        return pd.DataFrame()
    since = (pd.Timestamp(date) - pd.Timedelta(days=days)).strftime('%Y-%m-%d')
    log = log[log['date'] >= since].copy()
    if not len(log):
        return pd.DataFrame()
    log.loc[:, 'key'] = log['name'].map(_normalize_name)

    d = resolve_scraped_at(conn, date)
    me = pd.read_sql("SELECT team_id, team_name FROM team_balance WHERE is_me = 1 AND scraped_at LIKE ? LIMIT 1",
                     conn, params=(d,))
    if not len(me) or not _table_exists(conn, 'market_bid_history'):
        return pd.DataFrame()
    team_id, team_name = me['team_id'].iloc[0], me['team_name'].iloc[0]

    wins = pd.read_sql(
        "SELECT DISTINCT txn_key, txn_date, player_name, winning_amount FROM market_bid_history "
        "WHERE is_winner = 1 AND winner_name = ?", conn, params=(team_name,))
    if not len(wins):
        return pd.DataFrame()
    wins.loc[:, 'key'] = wins['player_name'].map(_normalize_name)
    # Madrid calendar days, matching the run dates the flip log uses.
    wins.loc[:, 'won_day'] = (pd.to_datetime(wins['txn_date'], unit='s', utc=True)
                              .dt.tz_convert('Europe/Madrid').dt.tz_localize(None).dt.normalize())
    m = wins.merge(log[['key', 'date', 'bid']], on='key')
    m.loc[:, 'gap'] = (m['won_day'] - pd.to_datetime(m['date'])).dt.days
    m = m[(m['gap'] >= 0) & (m['gap'] <= FLIP_BUY_WINDOW_DAYS)
          & (m['winning_amount'] <= m['bid'] * (1 + FLIP_BID_TOLERANCE))]
    if not len(m):
        return pd.DataFrame()
    bought = m.sort_values('won_day').groupby('key').agg(buy_price=('winning_amount', 'last'))

    mine = pd.read_sql("SELECT name, club, price AS current_price FROM team_players "
                       "WHERE scraped_at LIKE ? AND team_id = ?", conn, params=(d, team_id))
    mine.loc[:, 'key'] = mine['name'].map(_normalize_name)
    mine = mine.drop_duplicates('key').merge(bought, left_on='key', right_index=True)
    if not len(mine):
        return mine
    # Whatever the auction history says, a player who is now in my best XI
    # is not treated as a flip: selling him first would cost a starter,
    # which is the one thing the flip rules must never do.
    try:
        starters = {_normalize_name(p['player']) for p in build_best_eleven(conn, date).get('starters', [])}
    except Exception:
        starters = set()
    mine = mine[~mine['key'].isin(starters)]
    if not len(mine):
        return mine
    offers = pd.read_sql("SELECT player_name, price AS offer_price FROM player_offers WHERE scraped_at LIKE ?",
                         conn, params=(d[:10] + '%',))
    offers.loc[:, 'key'] = offers['player_name'].map(_normalize_name)
    mine = mine.merge(offers.groupby('key', as_index=False)['offer_price'].max(), on='key', how='left')
    mine.loc[:, 'sale_value'] = mine['offer_price'].fillna(mine['current_price'])
    mine.loc[:, 'profit'] = mine['sale_value'] - mine['buy_price']
    return mine.drop(columns=['key'])


# ---------- Best XI recommender ----------
# The formations Biwenger allows, as (DEF, MID, FWD) outfield counts
# alongside the fixed 1 GK. The first five were the only ones seen in
# early rival_lineups data; 5-3-2 and 5-4-1 were added on 2026-11-26
# after 5-3-2 turned up in rivals' lineups too.
# 3-6-1 added 2026-12-03: Nil and rivals have lined up in it.
BEST_XI_FORMATIONS = [(4, 4, 2), (4, 3, 3), (3, 5, 2), (3, 4, 3), (4, 5, 1), (5, 3, 2), (5, 4, 1), (3, 6, 1)]
# Hard price ceiling on the captain and the starting forward (the
# "ariete") — a standing user requirement independent of who'd otherwise
# score highest (see feedback_starting_xi_constraints in project memory).
# Deliberately NOT applied to the other 9 slots: money is instrumental
# here, not a scoring target in its own right (project_league_scoring_rules
# — the league ranks by points), so the rest of the XI stays a pure
# best-points pick. Reused as-is for both the captain and the ariete since
# the user gave the same €5M figure for both.
STARTING_XI_PRICE_CAP = 5_000_000
# Bonus on a dual player's value when he lines up in his deeper role
# (a MID goal is worth 4 vs 3 as a FWD; DEF/MID works the same way).
DEEPER_SLOT_BONUS = 0.10
SLOT_DEPTH = {'GK': 0, 'DEF': 1, 'MID': 2, 'FWD': 3}


def _position_labels(position_str):
    return [
        POSITION_LABELS[t.strip()] for t in str(position_str).split('/')
        if POSITION_LABELS.get(t.strip())
    ]


def build_best_eleven(conn, date):
    """The best valid starting XI from the user's own squad: for each of
    Biwenger's 5 legal formations, fill GK/DEF/MID/FWD slots by expected
    value (blended talent x start probability — a great player who won't
    play contributes nothing), then keep whichever complete formation
    scores highest. The captain is whoever scores highest among the 11
    UNDER STARTING_XI_PRICE_CAP (Biwenger doubles the captain's points,
    so that's always the same player who'd be picked regardless of
    formation) — a standing user requirement, not something Biwenger
    itself enforces. One starting forward under that same cap (the
    "ariete") is reserved the same way, so a cheap, scoring-capable
    striker is always part of the XI rather than being outcompeted by
    the squad's expensive attacking talent.

    Dual-position players (e.g. "Defender/Midfielder") are solved
    exactly: every combination of roles for them is tried (see
    _solve_best_eleven). An earlier greedy primary-first fill could miss
    the only valid formation on a thin squad and return no XI at all.
    """
    d = resolve_scraped_at(conn, date)

    rounds_row = pd.read_sql(
        "SELECT MAX(played) AS rounds FROM team_players WHERE scraped_at LIKE ?",
        conn, params=(d,)
    )
    rounds_played = int(rounds_row['rounds'].iloc[0]) if len(rounds_row) and pd.notna(rounds_row['rounds'].iloc[0]) else 0

    roster = pd.read_sql(
        """
        SELECT tp.name AS player, tp.position, tp.club, tp.price, tp.status,
               tp.this_season_pts, tp.last_season_pts, tp.played
        FROM team_players tp
        JOIN team_balance tb ON tb.team_id = tp.team_id AND tb.is_me = 1 AND tb.scraped_at LIKE ?
        WHERE tp.scraped_at LIKE ?
        """,
        conn, params=(d, d)
    )
    if not len(roster):
        return {'formation': None, 'starters': [], 'bench': [], 'total_projected_points': 0}

    prob_df = pd.read_sql(
        "SELECT player_name, team_name, probability FROM player_probabilities "
        "WHERE scraped_at LIKE ? AND probability != '0%'",
        conn, params=(d,)
    )
    roster = attach_probabilities(roster, prob_df, name_col='player', club_col='club')
    roster.loc[:, 'start_pct'] = roster['probability'].apply(_parse_pct)
    # this_ppm undefined (not just small) with zero games played, not
    # zero — team_players tracks exact `played`; a market candidate
    # (see build_recommendations' potential_points_gain) has no such
    # count, so its caller approximates this differently.
    roster.loc[:, 'this_ppm'] = (roster['this_season_pts'] / roster['played'].replace(0, pd.NA)).fillna(0)
    roster.loc[:, 'has_this_signal'] = roster['played'] > 0
    deltas, next_opp = fixtures.fixture_deltas(conn, rounds=1)
    if deltas:
        keys = roster['club'].map(fixtures.club_key)
        roster.loc[:, 'fixture_delta'] = keys.map(deltas).fillna(0).round(2)
        roster.loc[:, 'opponent'] = keys.map(next_opp)
    return _solve_best_eleven(roster, rounds_played)


def _solve_best_eleven(roster, rounds_played):
    """Shared core behind build_best_eleven and build_recommendations'
    potential_points_gain: given a roster (needs player/position/club/
    price/status/start_pct/last_season_pts/this_ppm/has_this_signal —
    NOT this_season_pts/played directly, so a hypothetical roster with a
    market candidate swapped in can supply an approximated this_ppm
    without needing his exact games-played count too), pick the best
    valid formation.
    """
    roster = roster.reset_index(drop=True)
    # _blended_pts (used everywhere else) blends season TOTALS, which is
    # right for a buy/sell "how good is this player overall" score but
    # wrong here: a player with a full last season on record (30+ games)
    # would always dwarf one judged only on this season's 2 games so far,
    # regardless of actual per-match quality — caught live, a player with
    # 92 last-season points and zero appearances yet this year scored 15x
    # every other candidate's expected value on the same 0-100ish scale.
    # Blending PER-MATCH rates instead keeps every player on the same
    # scale. Last season's games-played isn't tracked (only this
    # season's `played` is), so a fixed 38-game season is the
    # approximation.
    LAST_SEASON_GAMES = 38
    this_ppm = roster['this_ppm']
    last_ppm = roster['last_season_pts'].fillna(0) / LAST_SEASON_GAMES
    progress = min(max(rounds_played, 0) / BLEND_TRANSITION_ROUNDS, 1.0)
    # THIS_WEIGHT_FLOOR exists to distrust a hot streak against a real,
    # longer track record (the buy recommender's job: rank overall
    # talent). Predicting THIS round's score is a different job — with
    # no real last season to shrink toward, there's nothing better to
    # fall back on, so suppressing this season's rate anyway just throws
    # away the only signal there is. Caught live: applying the floor
    # unconditionally (as if every player had a prior worth shrinking
    # toward) cut a full starting XI's total expected points roughly in
    # half versus using the real observed rate wherever no prior exists.
    has_last_season = roster['last_season_pts'] > 0
    this_weight = pd.Series(1.0, index=roster.index)
    this_weight[has_last_season] = THIS_WEIGHT_FLOOR + (1.0 - THIS_WEIGHT_FLOOR) * progress
    blended_ppm = last_ppm * (1.0 - progress) + this_ppm * this_weight
    # A player with literally zero recorded output in both fields hasn't
    # been observed to be bad — he just hasn't been observed. Leaving him
    # at exactly 0 makes "no data" beat a real, if poor, track record: a
    # trusted 90%-start regular coming off one rough match (a real
    # negative rate) lost his own starting slot to a 20%-start benchwarmer
    # with zero appearances ever, purely because 0 > negative. Imputing
    # the roster's own median rate (among players who DO have a real
    # rate) for the truly-unobserved ones keeps that comparison honest —
    # start_pct is still what mostly decides it, this just stops a
    # results-based over-punish from outweighing a much stronger,
    # directly-observed start-probability signal.
    has_signal = roster['has_this_signal'] | (roster['last_season_pts'] > 0)
    if has_signal.any():
        blended_ppm = blended_ppm.where(has_signal, blended_ppm[has_signal].median())
    # Opponent strength (fixtures.py): a tough fixture lowers this
    # round's expected points, an easy one raises them. Callers that
    # know the fixtures set `fixture_delta`; without it nothing changes.
    if 'fixture_delta' in roster:
        blended_ppm = blended_ppm + roster['fixture_delta'].fillna(0)
    # Two different numbers, deliberately kept apart. selection_value
    # prices in whether a player actually plays at all — a doubtful bench
    # risk shouldn't outrank a nailed-on starter just because he's more
    # talented when he does play — and drives which 11 get picked below.
    # projected_points is what's actually shown per player: his own
    # per-match rate, NOT discounted by start_pct again. A player already
    # selected into the XI has had his start risk priced in once, at
    # selection; showing his points discounted a second time understates
    # him for no reason — caught live: Eric García, one game played for 8
    # points (his real per-match rate), was shown scoring "4" once he'd
    # already been picked to start, because his 50% start_pct was applied
    # on top of a selection decision that had already accounted for it.
    roster.loc[:, 'projected_points'] = blended_ppm.round(2)
    roster.loc[:, 'selection_value'] = (blended_ppm * roster['start_pct'] / 100).round(2)
    roster.loc[:, 'labels'] = roster['position'].apply(_position_labels)
    roster.loc[:, 'primary'] = roster['labels'].apply(lambda ls: ls[0] if ls else None)

    # Dual-position players get every role combination tried, rather
    # than a greedy primary-first fill (greedy once left a thin squad
    # with no valid XI at all). Once every player has one role, taking
    # the top-n per row is optimal, so this is exact; 2^k combos for a
    # handful of dual players is cheap.
    #
    # A dual player scores more in his deeper role (Nil, 2026-12-02: a
    # goal is worth 4 as a MID but 3 as a FWD), so lining him up deeper
    # than his most attacking label earns DEEPER_SLOT_BONUS on top.
    values = roster['selection_value'].fillna(0).to_dict()
    label_options = {i: ls for i, ls in roster['labels'].items() if ls}

    def _slot_value(i, label):
        v = values[i]
        ls = label_options[i]
        if len(ls) > 1 and SLOT_DEPTH[label] < max(SLOT_DEPTH[l] for l in ls):
            v *= 1 + DEEPER_SLOT_BONUS
        return v

    player_ids = list(label_options)
    combos = list(itertools.product(*(label_options[i] for i in player_ids)))

    best = None
    for def_n, mid_n, fwd_n in BEST_XI_FORMATIONS:
        needed = {'GK': 1, 'DEF': def_n, 'MID': mid_n, 'FWD': fwd_n}
        for combo in combos:
            pools = {label: [] for label in needed}
            for i, label in zip(player_ids, combo):
                pools[label].append(i)
            assigned, slot_of, total, ok = [], {}, 0.0, True
            for label, count in needed.items():
                picked = sorted(pools[label], key=lambda i: _slot_value(i, label), reverse=True)[:count]
                if len(picked) < count:
                    ok = False
                    break
                assigned.extend(picked)
                slot_of.update({i: label for i in picked})
                total += sum(_slot_value(i, label) for i in picked)
            if not ok:
                continue
            # Formations are compared on selection_value (start risk
            # matters), even though projected_points is what's shown.
            if best is None or total > best['total'] + 1e-9:
                best = {'formation': f"{def_n}-{mid_n}-{fwd_n}", 'assigned': assigned, 'slot_of': slot_of, 'total': total}

    if best is None:
        return {'formation': None, 'starters': [], 'bench': [], 'total_projected_points': 0}

    # Captain (double points) and ariete (+3 if he scores) are both picked
    # from the chosen XI, both under STARTING_XI_PRICE_CAP, and must be
    # different players. Biwenger's ariete is not a position: any starter
    # can be it, so it no longer reserves a forward slot (that forced a
    # dual FWD/MID into the attack and gave 4-4-2 over 4-5-1). The captain
    # is the cheap starter projected highest; the ariete is the cheap
    # attacker (FWD, then MID) most likely to score, using projected
    # points as the proxy since goals aren't tracked.
    starters = roster.loc[best['assigned']].sort_values('projected_points', ascending=False)
    cheap = starters[starters['price'] < STARTING_XI_PRICE_CAP]
    captain_idx = cheap.index[0] if len(cheap) else starters.index[0]
    ariete_pool = cheap.drop(index=captain_idx, errors='ignore')
    attack_rank = {'FWD': 0, 'MID': 1, 'DEF': 2, 'GK': 3}
    ariete_idx = None
    if len(ariete_pool):
        ariete_idx = min(
            ariete_pool.index,
            key=lambda i: (min(attack_rank[l] for l in label_options[i]), -ariete_pool.at[i, 'projected_points']),
        )
    starters = starters.assign(
        is_captain=starters.index == captain_idx,
        is_ariete=starters.index == ariete_idx,
        slot=[best['slot_of'][i] for i in starters.index],
    )
    bench = roster[~roster.index.isin(best['assigned'])].sort_values('projected_points', ascending=False)

    keep_cols = ['player', 'position', 'club', 'price', 'status', 'start_pct',
                 'projected_points', 'is_captain', 'is_ariete', 'slot']
    keep_cols += [c for c in ('opponent', 'fixture_delta') if c in roster]
    return {
        'formation': best['formation'],
        'starters': to_records(starters[keep_cols]),
        'bench': to_records(bench[[c for c in keep_cols if c not in ('is_captain', 'is_ariete', 'slot')]]),
        'total_projected_points': round(float(starters['projected_points'].sum()), 1),
    }
