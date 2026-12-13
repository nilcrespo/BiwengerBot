"""Sends a daily Telegram digest: buy/sell recommendations (via
recommenders.py, the same logic the dashboard uses) plus the outcome of
scraper.py's auto-renewal step, if it ran. Run after migration.py in the
daily GitHub Action, once the DB reflects today's scrape.

Requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID as env vars — see
README/setup notes for how to obtain them. Missing/unset is treated as
"not configured yet", not an error: this prints a warning and exits
cleanly rather than failing the workflow.
"""
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request

import pandas as pd

import recommenders
import review

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
RENEWAL_RESULTS_PATH = "csvs/others/renewal_results.json"
MADRID_TZ = "Europe/Madrid"
FLIPS_SHOWN = 5


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — skipping notification")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = resp.status == 200
        print("✅ Telegram message sent" if ok else f"⚠️ Telegram send returned HTTP {resp.status}")
        return ok
    except Exception as e:
        print(f"⚠️ Telegram send failed: {e}")
        return False


def _money(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    sign = "-" if n < 0 else ""
    return f"{sign}€{abs(n):,.0f}"


def _load_next_round(now=None):
    return recommenders.load_next_round(now)


def _when(info) -> str:
    kickoff = pd.Timestamp(info["start"], unit="s", tz=MADRID_TZ)
    days = info["days_left"]
    if days * 24 < 1:
        left = f"in {max(days * 1440, 1):.0f} min"
    elif days < 1:
        left = f"in {days * 24:.0f} h"
    else:
        left = f"in {days:.1f} days"
    name = info.get("round_name") or "Next round"
    return f"{name} locks {kickoff:%a %d %b, %H:%M} ({left})"


def _funding_sells(sell_df, shortfall, flips_df=None):
    """Players to sell to cover a shortfall: owned flips first, then the
    sell recommender's own picks in its ranking order, until their value
    covers it. Value is the computer's instant offer when there is one,
    market value otherwise.

    Returns (picks, certain, total): certain counts only instant offers,
    the money sure to land before the lock; total counts every pick at
    its value. The caller words the advice from both."""
    picks, certain, total = [], 0.0, 0.0
    candidates = []
    # Flip players go first, always: they were bought to be sold, so
    # covering a shortfall should never cost a starter while one is held.
    for _, r in (flips_df if flips_df is not None else pd.DataFrame()).iterrows():
        candidates.append((f"{r['name']} [flip]", r.get("sale_value"), pd.notna(r.get("offer_price"))))
    flip_names = {c[0].replace(" [flip]", "") for c in candidates}
    for _, r in (sell_df if sell_df is not None else pd.DataFrame()).iterrows():
        if r["player"] not in flip_names:
            candidates.append((r["player"], r.get("effective_price"), bool(r.get("has_offer"))))
    for name, value, has_offer in candidates:
        if total >= shortfall:
            break
        if value is None or pd.isna(value) or value <= 0:
            continue
        picks.append((name, float(value), has_offer))
        total += float(value)
        if has_offer:
            certain += float(value)
    return picks, certain, total


def _balance_section(conn, date, sell_df=None, now=None, flips_df=None) -> str:
    """Countdown to the next matchweek lock, plus a loud warning when the
    live balance is negative.

    Biwenger needs a non-negative balance when a round starts, or the
    whole round scores zero (see recommenders.get_my_balance). That cost
    us round 10, so a negative balance always comes with the deadline and
    a concrete list of sells that would cover it. A healthy balance still
    gets the one-line countdown, so the deadline is never a surprise."""
    balance = recommenders.get_my_balance(conn, date)
    info = _load_next_round(now)
    when = _when(info) if info else None

    if balance >= 0:
        if not when:
            return ""
        return f"📅 {when}\n  Balance {_money(balance)} ✅"

    shortfall = -balance
    lines = [f"🚨 <b>Balance is negative: {_money(balance)}</b>"]
    if when:
        lines.append(f"  {when}. If it's still negative then, the whole round scores 0.")
    else:
        lines.append("  Biwenger needs a non-negative balance before the next round, "
                     "or the round scores 0.")
    picks, certain, total = _funding_sells(sell_df, shortfall, flips_df)
    parts = [f"{name} ({_money(value)}{', instant offer' if offer else ', no offer yet'})"
             for name, value, offer in picks]
    if picks and total >= shortfall:
        lines.append(f"  To cover {_money(shortfall)}, sell: " + ", ".join(parts))
        if certain < shortfall:
            lines.append("  Not all of these have an instant offer yet. List them now so the money "
                         "arrives before the lock.")
    elif picks:
        lines.append(f"  The sell list only covers {_money(total)} of the {_money(shortfall)} needed: "
                     + ", ".join(parts) + ". You'll need to sell someone outside it too.")
    else:
        lines.append(f"  Sell someone to cover {_money(shortfall)} before then.")
    return "\n".join(lines)


def _renewal_section() -> str:
    """One line confirming the auto-renew step ran and succeeded — cheap
    peace of mind that listings aren't quietly lapsing, distinct from the
    buy/sell sections below which only appear when there's something
    worth acting on."""
    if not os.path.exists(RENEWAL_RESULTS_PATH):
        return ""
    try:
        with open(RENEWAL_RESULTS_PATH) as f:
            results = json.load(f)
    except Exception:
        return ""
    if not results:
        return ""

    ok = [r for r in results if r.get("ok")]
    failed = [r for r in results if not r.get("ok")]
    line = f"🔄 <b>Renewed {len(ok)}/{len(results)} listings</b>"
    if failed:
        names = ", ".join(r.get("player_name") or str(r.get("player_id")) for r in failed[:5])
        line += f"\n  ⚠️ Failed: {names}"
    return line


def _log_flip_plan(plan, date):
    """Add today's flip suggestions to the flip log, so a player bought
    off this list is later recognized as a flip (sold first, tracked
    separately). Rows are only ever added: a rerun later the same day can
    refresh a player's row but never erases a plan that was already sent,
    since someone may have bid on it."""
    path = recommenders.FLIP_LOG_PATH
    cols = ["date", "name", "club", "price", "bid", "expected_profit", "round_name"]
    if not len(plan):
        return
    try:
        log = pd.read_csv(path)
    except Exception:
        log = pd.DataFrame(columns=cols)
    # Only the rows the digest actually shows (_flip_section's head(5)):
    # a player the user never saw as a flip must never be tagged as one.
    today = plan.head(FLIPS_SHOWN).assign(date=date)[cols]
    log = pd.concat([log, today], ignore_index=True).drop_duplicates(["date", "name"], keep="last")
    log[cols].to_csv(path, index=False)


def _flip_section(conn, date, plan, note, owned, now=None) -> str:
    # note (why there's no plan) is only printed to the run log, so a
    # quiet day doesn't become a Telegram message on its own.
    if note and not len(plan):
        print(f"No flips today: {note}")
    lines = []
    if len(owned):
        info = recommenders.load_next_round(now)
        by = f" before {_when(info)}" if info else ""
        lines.append(f"🔁 <b>Your flip players</b> (sell these first{by})")
        for _, r in owned.iterrows():
            src = "computer offer" if pd.notna(r.get("offer_price")) else "market value"
            profit = f", profit {_money(r['profit'])}" if pd.notna(r.get("profit")) else ""
            lines.append(f"  • {r['name']} — {src} {_money(r['sale_value'])}{profit}")
    if len(plan):
        lines.append(f"💰 <b>Buy for value</b> (flip for profit only, spare money only, "
                     + (f"{plan['horizon_days'].iloc[0]} days to {plan['round_name'].iloc[0] or 'the matchweek'})"
                        if pd.notna(plan['sell_by'].iloc[0]) else
                        f"bids settle after tonight's lock, sell within {plan['horizon_days'].iloc[0]} days)"))
        for _, r in plan.head(FLIPS_SHOWN).iterrows():
            lines.append(
                f"  • {r['name']} ({r['club']}) — {_money(r['price'])}, up {r['rise_today_pct']:.1f}% today → "
                f"bid {_money(r['bid'])}, expect about +{_money(r['expected_profit'])} "
                f"({r['expected_profit_pct']:.0f}%) if sold "
                + ("before the lock" if pd.notna(r.get('sell_by')) else f"within {r['horizon_days']} days")
            )
    return "\n".join(lines)


ROUND_LOCKS_PATH = "csvs/others/round_locks.csv"
DAILY_START_PCT_WARN = 60


def _log_round_lock():
    """Keep a history of each round's lock time (from next_round.json), so
    the after-round review can check the balance at the real deadline."""
    info = recommenders.load_next_round()
    if not info or info.get("round_id") is None:
        return
    if os.path.exists(ROUND_LOCKS_PATH) and os.path.getsize(ROUND_LOCKS_PATH) > 0:
        # A parse error raises (and the caller skips this run) rather than
        # overwriting the lock history with a single row.
        locks = pd.read_csv(ROUND_LOCKS_PATH)
    else:
        locks = pd.DataFrame(columns=["round_id", "round_name", "start"])
    row = pd.DataFrame([{"round_id": info["round_id"], "round_name": info.get("round_name"),
                         "start": int(info["start"])}])
    locks = pd.concat([locks, row], ignore_index=True).drop_duplicates("round_id", keep="last")
    locks.to_csv(ROUND_LOCKS_PATH, index=False)


def _my_lineup_risks(conn, date, threshold, suggested_xi) -> list:
    """Starters in the lineup Nil actually saved who might not play.

    The check above only looks at the suggested XI, so a player it had
    already benched never got a warning, even while he stayed in Nil's
    real lineup: Pedri (injured, 0% to start from 8 Dec) started in
    Round 16 and nothing told Nil to take him out. Biwenger carries a
    lineup over from round to round, so the latest one scraped for my
    team is what will play unless it is changed. Players no longer in
    the squad are skipped (a stale lineup).
    """
    try:
        d = recommenders.resolve_scraped_at(conn, date)
        lineup = pd.read_sql(
            "SELECT rl.player_name FROM rival_lineups rl "
            "JOIN team_balance tb ON tb.team_id = rl.team_id AND tb.is_me = 1 AND tb.scraped_at = ? "
            "WHERE rl.slot = 'starter' AND rl.scraped_at = ("
            "  SELECT MAX(scraped_at) FROM rival_lineups WHERE team_id = rl.team_id AND scraped_at <= ?)",
            conn, params=(d, d))
        squad = pd.read_sql(
            "SELECT tp.name, tp.club, tp.status FROM team_players tp "
            "JOIN team_balance tb ON tb.team_id = tp.team_id AND tb.is_me = 1 AND tb.scraped_at = tp.scraped_at "
            "WHERE tp.scraped_at = ?", conn, params=(d,))
    except Exception as e:
        print(f"⚠️ Lineup check failed: {e}")
        return []
    if not len(lineup) or not len(squad):
        return []
    squad = recommenders.attach_probabilities(squad, recommenders.load_probabilities(conn, d))
    starters = {recommenders._normalize_name(n) for n in lineup["player_name"].dropna()}
    risks = []
    for _, p in squad.iterrows():
        if recommenders._normalize_name(p["name"]) not in starters or p["name"] in suggested_xi:
            continue
        status = str(p["status"] or "")
        bad_status = any(w in status.lower() for w in ("injur", "suspend", "doubt", "lesion", "sancion"))
        pct = recommenders._parse_pct(p["probability"])
        if pct < threshold or bad_status:
            risks.append(f"{p['name']} ({pct:.0f}% start" + (f", {status}" if bad_status else "") + ")")
    return risks


def _daily_check_section(conn, date) -> str:
    """Daily check, from the lessons so far: starters in the best XI who
    might not play (low start %, injured or suspended). A starter who
    doesn't play scores 0, which has happened in 6 of the first 13 rounds."""
    try:
        xi = recommenders.build_best_eleven(conn, date)
    except Exception as e:
        print(f"⚠️ Best XI failed: {e}")
        return ""
    # Feedback from the reviews: when starters not playing keeps coming
    # back as a lesson, warn earlier (at a higher start %).
    threshold = DAILY_START_PCT_WARN
    try:
        if "dnp" in review.recurring_lessons():
            threshold = 75
    except Exception:
        pass
    risky = []
    for p in xi.get("starters", []):
        status = str(p.get("status") or "")
        bad_status = any(w in status.lower() for w in ("injur", "suspend", "doubt", "lesion", "sancion"))
        if (p.get("start_pct") or 0) < threshold or bad_status:
            risky.append(f"{p['player']} ({p.get('start_pct', 0):.0f}% start"
                         + (f", {status}" if bad_status else "") + ")")
    lines = []
    if risky:
        lines.append("⚠️ <b>Check before the lock</b>: " + ", ".join(risky)
                     + ". Have a bench player ready or swap him out.")
    in_lineup = _my_lineup_risks(conn, date, threshold,
                                 {p["player"] for p in xi.get("starters", [])})
    if in_lineup:
        lines.append("🚑 <b>Take out of your lineup</b> (starting in the lineup you saved, "
                     "but not in the suggested XI): " + ", ".join(in_lineup))
    captain = next((p["player"] for p in xi.get("starters", []) if p.get("is_captain")), None)
    if captain:
        lines.append(f"🧢 Suggested captain: {captain}")
    return "\n".join(lines)


def _review_section(conn) -> str:
    """The review of any round that finished since the last run, plus the
    lessons that keep coming back over recent rounds."""
    try:
        new = review.review_new_rounds(conn)
        recurring = review.recurring_lessons()
    except Exception as e:
        print(f"⚠️ Round review failed: {e}")
        return f"⚠️ Matchweek review failed ({e}). Check csvs/others/round_reviews.csv."
    parts = [review.format_review(r) for r in new]
    if new and recurring:
        parts.append("🔁 <b>Keeps happening</b>\n" + "\n".join(
            f"  • {review.RECURRING_ADVICE.get(k, k)}" for k in recurring))
    return "\n\n".join(parts)


def build_digest(conn, date) -> str:
    buy_df, sell_df = recommenders.build_recommendations(conn, date)

    sections = []

    try:
        _log_round_lock()
    except Exception as e:
        print(f"⚠️ Could not log the round lock: {e}")
    # The flip code must never cost us the balance warning below, which
    # is the line that matters most, so any failure in it is contained.
    try:
        flip_plan, flip_note = recommenders.build_flip_plan(conn, date, buy_df=buy_df)
        plan_ok = True
    except Exception as e:
        print(f"⚠️ Flip plan failed: {e}")
        flip_plan, flip_note, plan_ok = pd.DataFrame(), f"couldn't compute ({e})", False
    # Only a plan that was really computed may replace today's log rows:
    # a failed rerun must not erase the plan that was already sent.
    if plan_ok:
        try:
            _log_flip_plan(flip_plan, date)
        except Exception as e:
            print(f"⚠️ Could not write the flip log: {e}")
    try:
        owned = recommenders.owned_flips(conn, date)
    except Exception as e:
        print(f"⚠️ Owned-flip lookup failed: {e}")
        owned = pd.DataFrame()
    balance_warning = _balance_section(conn, date, sell_df, flips_df=owned)
    if balance_warning:
        sections.append(balance_warning)

    review_text = _review_section(conn)
    if review_text:
        sections.append(review_text)

    try:
        daily = _daily_check_section(conn, date)
    except Exception as e:
        print(f"⚠️ Daily check failed: {e}")
        daily = ""
    if daily:
        sections.append(daily)

    renewal = _renewal_section()
    if renewal:
        sections.append(renewal)

    kind = buy_df['buy_kind'] if 'buy_kind' in buy_df else pd.Series('points', index=buy_df.index)
    # "None today" lines only fill out a digest that has something else in
    # it: a quiet day must not become a Telegram message on its own.
    empty_notes = []
    points_df = buy_df[kind == 'points']
    if len(points_df):
        sections.append(_buy_section(points_df, "🎯 <b>Buy for points</b> (would make your XI)"))
    else:
        empty_notes.append("🎯 <b>Buy for points</b>: nobody on the market would make your XI today")
    bench_df = buy_df[kind == 'bench']
    if len(bench_df):
        sections.append(_buy_section(bench_df, "🪑 <b>Buy for bench depth</b> (starts for his club, "
                                     "not your XI; fits the money left after the points buy)"))

    if len(sell_df):
        lines = [f"📤 <b>Sell: {len(sell_df)} candidate(s)</b>"]
        for _, r in sell_df.head(5).iterrows():
            tag = ""
            if r.get('offer_is_generous'):
                tag = f" 🔥 offer beats market by {r['offer_premium_pct']:.1f}% — worth grabbing"
            elif r.get('offer_is_lowball'):
                tag = f" ⏳ offer is {abs(r['offer_premium_pct']):.1f}% under market — consider waiting"
            if r.get('momentum_reversal'):
                tag += f" 📉 was +{r['trend_pct_window']:.1f}% but turned down today — lock it in"
            profit = _money(r['profit']) if pd.notna(r['profit']) else "—"
            lines.append(f"  • {r['player']} ({r['club']}) — profit {profit}, score {r['score']}{tag}")
        sections.append("\n".join(lines))
    held = sell_df.attrs.get('held_for_lock') or []
    if held:
        sections.append("🔒 <b>Not selling today</b> (in tonight's XI, sell after the round if still worth it): "
                        + ", ".join(held))

    # Value buys: profit-only flips, kept apart from the two lists above.
    # They're judged on resale before the matchweek, never on points (see
    # the flip rules in recommenders.py).
    flips = _flip_section(conn, date, flip_plan, flip_note, owned)
    if flips:
        sections.append(flips)
    else:
        empty_notes.append(f"💰 <b>Buy for value</b>: none today ({flip_note or 'no rise beats the overpay'})")

    sections = [s for s in sections if s]
    if sections:
        sections += empty_notes
    return "\n\n".join(sections)


def _buy_section(buy_df, title, empty_text=None) -> str:
    if not len(buy_df):
        return empty_text or ""
    lines = [title]
    for _, r in buy_df.head(5).iterrows():
        need = f" [{r['squad_need']}]" if r.get('squad_need') else ""
        afford = ""
        if r.get('shortfall', 0) > 0:
            if r.get('funding_plan'):
                afford = f"\n    ⚠️ short {_money(r['shortfall'])} — would need to sell: {r['funding_plan']}"
            else:
                afford = f"\n    ⚠️ short {_money(r['shortfall'])}, no sells available to cover it"
        # Biwenger's market is a first-price sealed-bid auction — the
        # winner pays exactly what they bid, never the runner-up's
        # amount plus an increment (confirmed on 9/9 real transactions
        # captured so far). That makes "bid the predicted average
        # price" the wrong advice: every euro above the true minimum
        # needed to clear the field is pure waste. win_bid_50/90 are
        # framed as what they actually are — the minimum bid for a
        # roughly-coin-flip vs. a pretty-safe chance of winning — not
        # a range around an expected price.
        rivals = f", vs {r['top_competitors']}" if r.get('top_competitors') else ""
        # A high buy score only ever judges the incoming player alone.
        # potential_points_gain re-runs Best XI with him swapped in
        # and the funded sells swapped out — a good player on paper
        # can still be a net-zero (or worse) squad upgrade once that
        # actually plays out, and this is the only place that shows.
        gain = r.get('potential_points_gain')
        xi_note = f"\n    📈 Best XI: +{gain:.1f} pts/round net of the sells above" if gain and gain > 0 else ""
        # Rising value doesn't make him a better buy for points, it only
        # means waiting will cost more.
        if (r.get('momentum_pct') or 0) > 0:
            xi_note += "\n    ⏫ price rising: bid today rather than wait"
        lines.append(
            f"  • {r['name']} ({r['club']}, {r['position']}) — {_money(r['price'])}, "
            f"{r['probability']} start, score {r['score']}{need} → "
            f"bid {_money(r['win_bid_50'])} for even odds, {_money(r['win_bid_90'])} to be safe "
            f"(~{r['expected_bidders']:g} bidders expected{rivals}){afford}{xi_note}"
        )
    return "\n".join(lines)


def main():
    date = sys.argv[1] if len(sys.argv) > 1 else None
    conn = sqlite3.connect('data/biwenger_data.db')
    if not date:
        row = conn.execute("SELECT MAX(scraped_at) FROM market").fetchone()
        date = (row[0] or "")[:10]
    if not date:
        print("No scraped data yet — nothing to notify about")
        conn.close()
        return

    digest = build_digest(conn, date)
    conn.close()

    if not digest:
        print("Nothing noteworthy today — skipping Telegram message")
        return

    send_telegram_message(f"⚽ <b>Biwenger digest — {date}</b>\n\n{digest}")


if __name__ == "__main__":
    main()
