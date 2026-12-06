"""Free bet grading for the paper-trading ledger.

Primary source: ESPN's public JSON (scoreboard + game summary/box score). It costs
ZERO Odds API credits and has player box scores, so props can be graded too.
Optional fallback for main markets only: The Odds API /scores endpoint
(2 credits per sport call with daysFrom; off by default, see config [paper]).

Rule: if a bet cannot be graded with confidence it is NOT guessed. grade_* returns
None ("ungradeable"), the caller keeps retrying for a few days and then marks the
bet `ungraded`, which is excluded from record, ROI and the bankroll curve.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .names import normalize_player

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_LEAGUE = {          # scanner sport label -> (ESPN sport, ESPN league)
    "NFL": ("football", "nfl"), "NCAAF": ("football", "college-football"),
    "NBA": ("basketball", "nba"), "NHL": ("hockey", "nhl"),
    "MLB": ("baseball", "mlb"), "WNBA": ("basketball", "wnba"),
}


# --------------------------------------------------------------------------- pure grading math
def grade_over_under(side: str, line: float, value: float) -> str:
    """'won' | 'lost' | 'push' for an Over/Under bet against the final value."""
    side = side.strip().lower()
    if side not in ("over", "under"):
        raise ValueError(f"not an over/under side: {side!r}")
    if value == line:
        return "push"
    return "won" if (value > line) == (side == "over") else "lost"


def grade_main(market_key: str, outcome: str, point, home: str, away: str,
               home_score: float, away_score: float) -> str | None:
    """Grade a moneyline / spread / total from the final score. None if it can't be done."""
    if market_key == "h2h":
        if outcome not in (home, away):
            return None
        if home_score == away_score:
            return "push"                    # tie: moneyline is a refund (a draw leg is never scanned)
        winner = home if home_score > away_score else away
        return "won" if outcome == winner else "lost"
    if market_key == "spreads":
        if point is None or outcome not in (home, away):
            return None
        mine, theirs = (home_score, away_score) if outcome == home else (away_score, home_score)
        d = mine + float(point) - theirs
        return "push" if d == 0 else ("won" if d > 0 else "lost")
    if market_key == "totals":
        if point is None:
            return None
        return grade_over_under(outcome, float(point), home_score + away_score)
    return None


# --------------------------------------------------------------------------- box scores
def _num(x) -> float | None:
    try:
        return float(str(x).strip().lstrip("+")) if str(x).strip() not in ("", "--") else None
    except ValueError:
        return None


def box_players(summary: dict) -> dict[str, list[dict]]:
    """{normalized name: [ {group, stats{key: raw}, dnp} ... ]} from an ESPN summary."""
    out: dict[str, list[dict]] = {}
    for team in (summary.get("boxscore") or {}).get("players", []):
        for g in team.get("statistics", []):
            keys = g.get("keys") or []
            gname = g.get("name") or ("pitching" if "fullInnings.partInnings" in keys else "batting")
            for a in g.get("athletes", []):
                stats = a.get("stats") or []
                nm = normalize_player(((a.get("athlete") or {}).get("displayName")) or "")
                if not nm:
                    continue
                out.setdefault(nm, []).append({
                    "group": gname, "stats": dict(zip(keys, stats)) if len(stats) == len(keys) else {},
                    "dnp": bool(a.get("didNotPlay")) or not stats})
    return out


def _made(raw: str) -> float | None:          # "3-7" -> 3 (made-attempted)
    m = re.match(r"^\s*(\d+)\s*-\s*\d+\s*$", str(raw))
    return float(m.group(1)) if m else _num(raw)


# market_key -> (sports, group or None, function(stats) -> value | None)
def _sum(*ks):
    def f(s):
        vals = [_num(s.get(k)) for k in ks]
        return None if any(v is None for v in vals) else sum(vals)
    return f


PROP_STATS = {
    "player_points": ({"NBA", "WNBA"}, None, _sum("points")),
    "player_rebounds": ({"NBA", "WNBA"}, None, _sum("rebounds")),
    "player_assists": ({"NBA", "WNBA"}, None, _sum("assists")),
    "player_threes": ({"NBA", "WNBA"}, None,
                      lambda s: _made(s.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted"))),
    "player_points_rebounds_assists": ({"NBA", "WNBA"}, None, _sum("points", "rebounds", "assists")),
    "player_pass_yds": ({"NFL"}, "passing", _sum("passingYards")),
    "player_rush_yds": ({"NFL"}, "rushing", _sum("rushingYards")),
    "player_reception_yds": ({"NFL"}, "receiving", _sum("receivingYards")),
    "player_receptions": ({"NFL"}, "receiving", _sum("receptions")),
    "player_pass_tds": ({"NFL"}, "passing", _sum("passingTouchdowns")),
    "player_shots_on_goal": ({"NHL"}, "skaters", _sum("shotsTotal")),
    "player_goals": ({"NHL"}, "skaters", _sum("goals")),
    "player_points_nhl": ({"NHL"}, "skaters", _sum("goals", "assists")),
    "pitcher_strikeouts": ({"MLB"}, "pitching", _sum("strikeouts")),
    "batter_hits": ({"MLB"}, "batting", _sum("hits")),
    "batter_home_runs": ({"MLB"}, "batting", _sum("homeRuns")),
    # batter_total_bases: ESPN's box score has no doubles/triples -> deliberately NOT supported
}
NHL_GROUPS = {"forwards", "defenses", "skaters"}


def prop_value(sport: str, market_key: str, player: str, players: dict) -> tuple[str, float | None]:
    """('ok', value) | ('void', None) player did not play | ('unsupported'|'missing'|'ambiguous', None)."""
    mk = "player_points_nhl" if (sport == "NHL" and market_key == "player_points") else market_key
    spec = PROP_STATS.get(mk)
    if not spec or sport not in spec[0]:
        return "unsupported", None
    _, group, fn = spec
    entries = players.get(normalize_player(player))
    if not entries:
        return "missing", None       # most likely a name mismatch: never treat as a DNP refund
    if sport == "NHL" and group == "skaters":
        entries = [e for e in entries if e["group"] in NHL_GROUPS]
    elif group:
        entries = [e for e in entries if e["group"] == group]
    if not entries:
        return "missing", None                                # played, but not in this stat group: don't guess
    if len(entries) > 1:
        return "ambiguous", None
    e = entries[0]
    if e["dnp"]:
        return "void", None
    v = fn(e["stats"])
    return ("ok", v) if v is not None else ("missing", None)


def grade_prop(sport: str, market_key: str, outcome: str, point, player: str, players: dict):
    """(result, note) for a player prop; result None = cannot grade."""
    status, v = prop_value(sport, market_key, player, players)
    if status == "ok":
        if point is None or outcome.strip().lower() not in ("over", "under"):
            return None, "unsupported prop shape"
        return grade_over_under(outcome, float(point), v), f"actual {v:g}"
    if status == "void":
        return "void", "player did not play"
    return None, {"unsupported": f"{market_key} can't be graded from ESPN box scores",
                  "missing": "player/stat not found in the box score",
                  "ambiguous": "name matched more than one box-score line"}[status]


# --------------------------------------------------------------------------- ESPN client
def team_matches(odds_name: str, competitor: dict) -> bool:
    t = competitor.get("team") or {}
    n = odds_name.strip().lower()
    if n == (t.get("displayName") or "").lower():
        return True
    mascot = (t.get("name") or "").lower()
    return bool(mascot) and n.endswith(" " + mascot)


class ESPN:
    """Tiny cached ESPN client; `fetch(url) -> dict` is injectable for tests."""

    def __init__(self, fetch=None):
        self._fetch = fetch or self._http
        self._cache: dict[str, dict] = {}
        self.calls = 0

    @staticmethod
    def _http(url: str) -> dict:
        r = requests.get(url, timeout=25, headers={"User-Agent": "ev-scanner-paper-tracker"})
        r.raise_for_status()
        return r.json()

    def get(self, url: str) -> dict:
        if url not in self._cache:
            self.calls += 1
            self._cache[url] = self._fetch(url)
        return self._cache[url]

    def scoreboard(self, sport: str, date_et: str) -> list[dict]:
        sp, lg = ESPN_LEAGUE[sport]
        extra = "&groups=80&limit=400" if sport == "NCAAF" else "&limit=300"
        return self.get(f"{ESPN_BASE}/{sp}/{lg}/scoreboard?dates={date_et}{extra}").get("events", [])

    def summary(self, sport: str, event_id: str) -> dict:
        sp, lg = ESPN_LEAGUE[sport]
        return self.get(f"{ESPN_BASE}/{sp}/{lg}/summary?event={event_id}")

    def find_game(self, sport: str, home: str, away: str, commence_utc: datetime) -> dict | None:
        """The ESPN event (id, completed, scores) for an Odds API game, or None."""
        best, best_dt = None, None
        base = commence_utc.astimezone(ET).date()
        for d in (base, base - timedelta(days=1), base + timedelta(days=1)):
            for e in self.scoreboard(sport, d.strftime("%Y%m%d")):
                comp = (e.get("competitions") or [{}])[0]
                cs = {c.get("homeAway"): c for c in comp.get("competitors", [])}
                if not cs.get("home") or not cs.get("away"):
                    continue
                if not (team_matches(home, cs["home"]) and team_matches(away, cs["away"])):
                    continue
                try:
                    start = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
                except (KeyError, ValueError):
                    continue
                gap = abs((start - commence_utc).total_seconds())
                if gap <= 12 * 3600 and (best is None or gap < best_dt):
                    st = (e.get("status") or {}).get("type") or {}
                    best, best_dt = {
                        "id": e["id"], "completed": bool(st.get("completed")),
                        "state": st.get("state"), "name": st.get("name"),
                        "home_score": _num(cs["home"].get("score")),
                        "away_score": _num(cs["away"].get("score"))}, gap
            if best:
                break
        return best


def grade_with_espn(espn: ESPN, bet: dict) -> tuple[str | None, str]:
    """Grade one ledger row. Returns (result, note); result None = not final / cannot grade yet.
    result in won|lost|push|void."""
    commence = datetime.fromisoformat(bet["commence_utc"].replace("Z", "+00:00"))
    sport = bet["sport"]
    if sport not in ESPN_LEAGUE:
        return None, f"no free grading source for {sport}"
    game = espn.find_game(sport, bet["home_team"], bet["away_team"], commence)
    if not game:
        return None, "game not found on ESPN"
    if game["name"] in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED"):
        return "void", f"game {game['name'][7:].lower()}"
    if not game["completed"]:
        return None, "game not final yet"
    if bet["market_key"] in ("h2h", "spreads", "totals"):
        if game["home_score"] is None or game["away_score"] is None:
            return None, "final score missing"
        if sport == "NHL" and bet["market_key"] == "h2h" and game["home_score"] == game["away_score"]:
            return None, "NHL tie score (shootout not reflected): not guessing"
        r = grade_main(bet["market_key"], bet["outcome"], bet["point"], bet["home_team"], bet["away_team"],
                       game["home_score"], game["away_score"])
        return r, (f"final {game['away_score']:g}-{game['home_score']:g}" if r else "unsupported market")
    players = box_players(espn.summary(sport, game["id"]))
    if not players:
        return None, "box score not available"
    return grade_prop(sport, bet["market_key"], bet["outcome"], bet["point"], bet["player"], players)


# --------------------------------------------------------------------------- optional Odds API fallback
def odds_api_scores(api, sport_key: str, days_from: int = 3) -> dict[str, dict]:
    """{event_id: {completed, home_score, away_score, home, away}} from /scores.
    COSTS 2 CREDITS per call (daysFrom set). `api` is evtool.api.OddsAPI."""
    data = api.get(f"/v4/sports/{sport_key}/scores", {"daysFrom": str(days_from), "dateFormat": "iso"})
    out = {}
    for g in data or []:
        sc = {s["name"]: _num(s.get("score")) for s in (g.get("scores") or [])}
        out[g["id"]] = {"completed": bool(g.get("completed")), "home": g.get("home_team"), "away": g.get("away_team"),
                        "home_score": sc.get(g.get("home_team")), "away_score": sc.get(g.get("away_team"))}
    return out
