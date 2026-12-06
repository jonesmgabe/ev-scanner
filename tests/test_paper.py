"""Unit tests for the paper-trading tracker: staking, CLV, grading, dedupe, settlement, page."""
import math
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ev  # noqa: E402
from evtool import devig as dv, grading as gr, paper  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)
START = NOW + timedelta(hours=5)


def bet(**kw):
    b = {"sport": "NBA", "event": "Celtics @ Pistons", "event_id": "ev1", "commence_utc": START.isoformat(),
         "market": "Points", "market_key": "player_points", "selection": "Jalen Duren Over 12.5",
         "outcome": "Over", "point": 12.5, "player": "Jalen Duren", "book_key": "fanduel", "book": "FanDuel",
         "book_decimal": 2.0, "effective_decimal": 2.0, "book_american": "+100", "fair_prob": 0.55,
         "fair_american": "-122", "ev_pct": 10.0, "kelly_pct": 2.5, "fair_source": "blend(draftkings)",
         "is_dfs": False, "home_team": "Detroit Pistons", "away_team": "Boston Celtics"}
    b.update(kw)
    return b


class TestMath(unittest.TestCase):
    def test_stake_is_quarter_kelly_pct_of_notional_bankroll(self):
        # full Kelly at p=.55, 2.0 decimal is 10% -> quarter Kelly 2.5% -> $25 on $1,000
        kelly = dv.kelly_fraction(0.55, 2.0, 0.25) * 100
        self.assertAlmostEqual(kelly, 2.5)
        self.assertEqual(paper.stake_amount(kelly, 1000), 25.0)
        self.assertEqual(paper.stake_amount(5.0, 2000), 100.0)
        self.assertEqual(paper.stake_amount(-1, 1000), 0.0)

    def test_clv_positive_when_market_moves_toward_you(self):
        # entry +100 (2.0). Fair at entry 50% -> no edge. Close fair 55% -> beat the close by 10%.
        self.assertAlmostEqual(paper.clv_pct(2.0, 0.55), 10.0)
        self.assertAlmostEqual(paper.clv_pct(2.0, 0.50), 0.0)
        self.assertAlmostEqual(paper.clv_pct(2.0, 0.45), -10.0)
        # bet the same as the closing price: CLV equals minus the closing vig-free edge of zero
        self.assertAlmostEqual(paper.clv_pct(1 / 0.6, 0.6), 0.0, places=6)

    def test_pnl(self):
        self.assertEqual(paper.pnl_for("won", 25, 2.2), 30.0)
        self.assertEqual(paper.pnl_for("lost", 25, 2.2), -25.0)
        self.assertEqual(paper.pnl_for("push", 25, 2.2), 0.0)
        self.assertEqual(paper.pnl_for("void", 25, 2.2), 0.0)

    def test_bet_id_stable_and_book_specific(self):
        a = paper.bet_id("e", "h2h", "Celtics ML", "fanduel")
        self.assertEqual(a, paper.bet_id("e", "h2h", "Celtics ML", "fanduel"))
        self.assertNotEqual(a, paper.bet_id("e", "h2h", "Celtics ML", "draftkings"))
        self.assertNotEqual(a, paper.bet_id("e", "spreads", "Celtics ML", "fanduel"))


class TestGradingMath(unittest.TestCase):
    def test_over_under(self):
        self.assertEqual(gr.grade_over_under("Over", 12.5, 13), "won")
        self.assertEqual(gr.grade_over_under("Over", 12.5, 12), "lost")
        self.assertEqual(gr.grade_over_under("Under", 12.5, 12), "won")
        self.assertEqual(gr.grade_over_under("Under", 12.0, 12), "push")
        self.assertEqual(gr.grade_over_under("Over", 12.0, 12), "push")

    def test_moneyline_spread_total(self):
        H, A = "Detroit Pistons", "Boston Celtics"
        self.assertEqual(gr.grade_main("h2h", A, None, H, A, 103, 117), "won")
        self.assertEqual(gr.grade_main("h2h", H, None, H, A, 103, 117), "lost")
        self.assertEqual(gr.grade_main("h2h", H, None, H, A, 100, 100), "push")
        # Celtics -13.5: win by 14 covers, win by 13 does not, by 14 with -14 pushes
        self.assertEqual(gr.grade_main("spreads", A, -13.5, H, A, 103, 117), "won")
        self.assertEqual(gr.grade_main("spreads", A, -14.5, H, A, 103, 117), "lost")
        self.assertEqual(gr.grade_main("spreads", A, -14, H, A, 103, 117), "push")
        self.assertEqual(gr.grade_main("spreads", H, 14.5, H, A, 103, 117), "won")
        self.assertEqual(gr.grade_main("totals", "Over", 219.5, H, A, 103, 117), "won")      # 220 total
        self.assertEqual(gr.grade_main("totals", "Under", 219.5, H, A, 103, 117), "lost")
        self.assertEqual(gr.grade_main("totals", "Over", 220, H, A, 103, 117), "push")
        self.assertIsNone(gr.grade_main("h2h", "Someone Else", None, H, A, 1, 2))
        self.assertIsNone(gr.grade_main("player_points", "Over", 3, H, A, 1, 2))


def box(rows, group_name=None, keys=None):
    return {"boxscore": {"players": [{"statistics": [
        {"name": group_name, "keys": keys, "athletes": [
            {"athlete": {"displayName": n}, "stats": s, **({"didNotPlay": True} if dnp else {})}
            for n, s, dnp in rows]}]}]}}


NBA_KEYS = ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted",
            "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "rebounds", "assists"]


class TestBoxScoreGrading(unittest.TestCase):
    def players(self):
        s = box([("Jalen Duren", ["30", "14", "6-9", "0-0", "11", "2"], False),
                 ("Bench Guy", [], True),
                 ("Cade Cunningham", ["35", "25", "9-20", "3-8", "5", "9"], False)], None, NBA_KEYS)
        return gr.box_players(s)

    def test_nba_prop_grades(self):
        p = self.players()
        self.assertEqual(gr.grade_prop("NBA", "player_points", "Over", 12.5, "Jalen Duren", p)[0], "won")
        self.assertEqual(gr.grade_prop("NBA", "player_rebounds", "Under", 11, "Jalen Duren", p)[0], "push")
        self.assertEqual(gr.grade_prop("NBA", "player_threes", "Over", 2.5, "Cade Cunningham", p)[0], "won")
        self.assertEqual(gr.grade_prop("NBA", "player_points_rebounds_assists", "Over", 38.5, "Cade Cunningham", p)[0], "won")

    def test_dnp_is_void_but_unknown_name_is_not_guessed(self):
        p = self.players()
        self.assertEqual(gr.grade_prop("NBA", "player_points", "Over", 3.5, "Bench Guy", p)[0], "void")
        res, note = gr.grade_prop("NBA", "player_points", "Over", 3.5, "Nobody Here", p)
        self.assertIsNone(res)
        self.assertIn("not found", note)

    def test_unsupported_market_is_ungradeable(self):
        p = self.players()
        res, note = gr.grade_prop("MLB", "batter_total_bases", "Over", 1.5, "Jalen Duren", p)
        self.assertIsNone(res)
        self.assertIn("can't be graded", note)

    def test_negative_yards_and_group_filter(self):
        keys = ["rushingAttempts", "rushingYards"]
        p = gr.box_players(box([("Run Back", ["3", "-2"], False)], "rushing", keys))
        self.assertEqual(gr.grade_prop("NFL", "player_rush_yds", "Under", 0.5, "Run Back", p)[0], "won")
        # he's in the rushing group only: a receiving prop is "missing", never guessed as 0
        self.assertIsNone(gr.grade_prop("NFL", "player_reception_yds", "Over", 0.5, "Run Back", p)[0])

    def test_nhl_points_is_goals_plus_assists(self):
        keys = ["goals", "assists", "shotsTotal"]
        p = gr.box_players(box([("Sniper", ["1", "1", "4"], False)], "forwards", keys))
        self.assertEqual(gr.grade_prop("NHL", "player_points", "Over", 1.5, "Sniper", p)[0], "won")
        self.assertEqual(gr.grade_prop("NHL", "player_shots_on_goal", "Over", 4.5, "Sniper", p)[0], "lost")

    def test_mlb_pitcher_ks_uses_pitching_group_not_batting(self):
        pitch = box([("Ace", ["6.0", "4", "2", "2", "1", "8"], False)], None,
                    ["fullInnings.partInnings", "hits", "runs", "earnedRuns", "walks", "strikeouts"])
        p = gr.box_players(pitch)
        self.assertEqual(gr.grade_prop("MLB", "pitcher_strikeouts", "Over", 7.5, "Ace", p)[0], "won")
        self.assertIsNone(gr.grade_prop("MLB", "batter_hits", "Over", 0.5, "Ace", p)[0])


def fake_fetch(final=True, home_score="103", away_score="117", dnp=False):
    sb = {"events": [{"id": "401", "date": START.strftime("%Y-%m-%dT%H:%MZ"),
                      "status": {"type": {"name": "STATUS_FINAL" if final else "STATUS_IN_PROGRESS",
                                          "state": "post" if final else "in", "completed": final}},
                      "competitions": [{"competitors": [
                          {"homeAway": "home", "score": home_score, "team": {"displayName": "Detroit Pistons", "name": "Pistons"}},
                          {"homeAway": "away", "score": away_score, "team": {"displayName": "Boston Celtics", "name": "Celtics"}}]}]}]}
    summ = box([("Jalen Duren", [] if dnp else ["30", "14", "6-9", "0-0", "11", "2"], dnp)], None, NBA_KEYS)

    def f(url):
        return sb if "scoreboard" in url else summ
    return f


class TestTrackerFlow(unittest.TestCase):
    def test_dedupe_keeps_first_entry_and_best_price(self):
        rows = []
        s1 = paper.update_from_scan(rows, [bet()], [], NOW)
        self.assertEqual((s1["new"], len(rows)), (1, 1))
        self.assertEqual(rows[0]["stake"], 25.0)
        later = bet(effective_decimal=2.1, ev_pct=15.0)
        s2 = paper.update_from_scan(rows, [later], [], NOW + timedelta(hours=2))
        self.assertEqual((s2["new"], s2["seen_again"], len(rows)), (0, 1, 1))
        self.assertEqual(rows[0]["entry_decimal"], 2.0)       # first entry kept
        self.assertEqual(rows[0]["best_decimal"], 2.1)        # best price remembered
        self.assertEqual(rows[0]["edge_pct"], 10.0)

    def test_dfs_started_and_negative_bets_are_not_logged(self):
        rows = []
        paper.update_from_scan(rows, [bet(is_dfs=True, kelly_pct=None), bet(commence_utc=(NOW - timedelta(hours=1)).isoformat()),
                                      bet(selection="x", ev_pct=-1.0)], [], NOW)
        self.assertEqual(rows, [])

    def test_clv_updates_only_on_later_scans_before_the_start(self):
        rows = []
        snap = {"event_id": "ev1", "market_key": "player_points", "selection": "Jalen Duren Over 12.5",
                "book_key": "fanduel", "fair_prob": 0.56, "eff_decimal": 1.95}
        paper.update_from_scan(rows, [bet()], [snap], NOW)
        self.assertIsNone(rows[0]["clv_pct"])                 # same scan as the entry: no CLV yet
        s = paper.update_from_scan(rows, [], [snap], NOW + timedelta(hours=3))
        self.assertEqual(s["clv_updates"], 1)
        self.assertAlmostEqual(rows[0]["clv_pct"], 12.0)      # 2.0 * .56 - 1
        snap2 = dict(snap, fair_prob=0.52)
        paper.update_from_scan(rows, [], [snap2], START + timedelta(minutes=1))   # after the start: ignored
        self.assertAlmostEqual(rows[0]["clv_pct"], 12.0)

    def test_settle_grades_prop_and_pnl(self):
        rows = []
        paper.update_from_scan(rows, [bet()], [], NOW)
        espn = gr.ESPN(fake_fetch())
        self.assertEqual(paper.settle(rows, NOW + timedelta(hours=1), espn)["graded"], 0)   # too early
        out = paper.settle(rows, START + timedelta(hours=4), espn)
        self.assertEqual(out["graded"], 1)
        self.assertEqual(rows[0]["status"], "won")            # Duren 14 > 12.5
        self.assertEqual(rows[0]["pnl"], 25.0)                # $25 at 2.0

    def test_settle_main_market_and_void_and_waiting(self):
        rows = []
        paper.update_from_scan(rows, [bet(market_key="h2h", market="Moneyline", selection="Boston Celtics ML",
                                          outcome="Boston Celtics", point=None, player="")], [], NOW)
        paper.settle(rows, START + timedelta(hours=4), gr.ESPN(fake_fetch()))
        self.assertEqual(rows[0]["status"], "won")
        rows2 = []
        paper.update_from_scan(rows2, [bet()], [], NOW)
        paper.settle(rows2, START + timedelta(hours=4), gr.ESPN(fake_fetch(dnp=True)))
        self.assertEqual((rows2[0]["status"], rows2[0]["pnl"]), ("void", 0.0))
        rows3 = []
        paper.update_from_scan(rows3, [bet()], [], NOW)
        out = paper.settle(rows3, START + timedelta(hours=3), gr.ESPN(fake_fetch(final=False)))
        self.assertEqual((out["waiting"], rows3[0]["status"]), (1, "open"))

    def test_ungradeable_is_retried_then_marked_ungraded_never_guessed(self):
        rows = []
        paper.update_from_scan(rows, [bet(player="Not In Box")], [], NOW)
        paper.settle(rows, START + timedelta(days=1), gr.ESPN(fake_fetch()))
        self.assertEqual((rows[0]["status"], rows[0]["pnl"]), ("open", None))
        paper.settle(rows, START + timedelta(days=8), gr.ESPN(fake_fetch()))
        self.assertEqual((rows[0]["status"], rows[0]["pnl"]), ("ungraded", None))
        rows2 = []
        paper.update_from_scan(rows2, [bet(sport="MLB", market_key="batter_total_bases", market="Total Bases")], [], NOW)
        paper.settle(rows2, START + timedelta(hours=4), gr.ESPN(fake_fetch()))
        self.assertEqual(rows2[0]["status"], "ungraded")

    def test_network_error_does_not_crash_or_grade(self):
        def boom(url):
            raise OSError("down")
        rows = []
        paper.update_from_scan(rows, [bet()], [], NOW)
        out = paper.settle(rows, START + timedelta(hours=4), gr.ESPN(boom))
        self.assertEqual((out["errors"], rows[0]["status"]), (1, "open"))

    def test_odds_api_scores_fallback_for_main_markets_only(self):
        rows = []
        paper.update_from_scan(rows, [bet(market_key="totals", market="Total", selection="Over 219.5", outcome="Over",
                                          point=219.5, player="")], [], NOW)
        calls = []
        fb = lambda sport: calls.append(sport) or {"ev1": {"completed": True, "home_score": 103, "away_score": 117}}  # noqa: E731
        paper.settle(rows, START + timedelta(days=2), gr.ESPN(lambda u: {"events": []}), scores_fallback=fb)
        self.assertEqual((rows[0]["status"], calls), ("won", ["NBA"]))   # 103+117=220 > 219.5


class TestStatsAndPage(unittest.TestCase):
    def rows(self):
        base = dict(first_seen_utc=NOW.isoformat(), commence_utc=START.isoformat(), clv_pct=None)
        def r(i, status, pnl, edge=5.0, clv=None, book="fanduel"):
            return dict(base, id=f"id{i}", status=status, pnl=pnl, stake=25.0, edge_pct=edge, clv_pct=clv,
                        book_key=book, book="FanDuel", sport="NBA", market="Points", market_key="player_points",
                        event="A @ B", event_id=f"e{i}", selection=f"S{i}", entry_american="+100",
                        fair_american="-110", result_note="", last_seen_utc="", home_team="", away_team="",
                        outcome="", point=None, player="", entry_decimal=2.0, best_decimal=2.0, fair_prob=.5,
                        kelly_pct=2.5, fair_source="x", close_fair_prob=None, close_decimal=None, close_at_utc="",
                        graded_at_utc="")
        return [r(1, "won", 25.0, clv=4.0), r(2, "lost", -25.0, clv=-2.0), r(3, "push", 0.0), r(4, "void", 0.0),
                r(5, "open", None), r(6, "ungraded", None, book="draftkings")]

    def test_record_roi_and_exclusions(self):
        s = paper.roi_stats(self.rows())
        self.assertEqual((s["w"], s["l"], s["p"], s["n"]), (1, 1, 1, 3))   # void/open/ungraded excluded
        self.assertEqual(s["staked"], 75.0)
        self.assertAlmostEqual(s["roi"], 0.0)
        self.assertAlmostEqual(s["exp_roi"], 5.0)
        self.assertTrue(s["ci"] > 0)
        self.assertEqual(paper.avg_clv(self.rows()), (1.0, 2))

    def test_roi_nonzero(self):
        rows = [r for r in self.rows() if r["status"] == "won"]
        self.assertAlmostEqual(paper.roi_stats(rows)["roi"], 100.0)

    def test_bankroll_curve(self):
        rows = self.rows()
        self.assertEqual([p[1] for p in paper.bankroll_curve(rows, 1000)], [1025.0, 1000.0, 1000.0])

    def test_ledger_roundtrip_and_page(self):
        rows = self.rows()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "led.csv"
            paper.save_ledger(p, rows)
            back = paper.load_ledger(p)
            self.assertEqual(len(back), len(rows))
            self.assertEqual({r["id"]: r["pnl"] for r in back}, {r["id"]: r["pnl"] for r in rows})
            paper.write_site(back, Path(d) / "paper", NOW)
            page = (Path(d) / "paper" / "index.html").read_text()
            self.assertIn("Paper-trading results", page)
            self.assertIn("<svg", page)
            self.assertTrue((Path(d) / "paper" / "ledger.csv").exists())
            # an empty ledger must still render a page (no 404 on day one)
            paper.write_site([], Path(d) / "empty", NOW)
            self.assertIn("No settled bets yet", (Path(d) / "empty" / "index.html").read_text())

    def test_views_best_price_one_per_proposition(self):
        a, b = self.rows()[0], dict(self.rows()[0], id="x", book_key="draftkings", entry_decimal=2.1)
        v = paper.views([a, b], ["fanduel"])
        self.assertEqual(len(v["All flagged bets"]), 2)
        self.assertEqual(len(v["My books (DK / FD / Caesars / ESPN BET)"]), 1)
        self.assertEqual([r["id"] for r in v["One bet per game/market (best price)"]], ["x"])


class TestWorkflowWiring(unittest.TestCase):
    def test_workflow_commits_ledger_and_publishes_page(self):
        wf = (ROOT / ".github/workflows/scan.yml").read_text()
        self.assertIn("--paper-ledger data/paper_ledger.csv", wf)
        self.assertIn("evtool.paper settle", wf)
        self.assertIn("contents: write", wf)
        self.assertNotIn("novig", (ROOT / "evtool" / "paper.py").read_text().lower())


if __name__ == "__main__":
    unittest.main()
