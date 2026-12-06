# Paper-trading tracker

Honest, measurable record of whether the scanner's edges are real. **Paper only**: nothing is ever bet,
no sportsbook or exchange account is touched.

* **Ledger:** `data/paper_ledger.csv` (committed back to `main` by the workflow after every run).
  One row per bet: id, first-seen time, sport/event/market/selection/book, entry odds (after exchange fees),
  fair odds + edge % (power devig), quarter-Kelly stake on a notional $1,000 bankroll, closing fair price,
  CLV %, status, P&L. Same bet at the same book on later scans = same id (first entry kept, best price noted).
  DFS pick'em legs are not logged (no per-leg odds/Kelly).
* **CLV:** every later scan before the start refreshes the fair price of open bets (free, comes from the odds
  already pulled). `CLV % = (entry_decimal * closing_fair_prob - 1) * 100`, from the last scan before the start.
* **Grading:** ESPN public JSON (scoreboard + box score). **0 Odds API credits.** Moneyline, spread, total,
  NBA/WNBA points/rebounds/assists/threes/PRA, NFL pass/rush/receiving yds + receptions + pass TDs, NHL SOG/goals/points,
  MLB pitcher Ks/hits/HR. Not gradeable (marked `ungraded`, excluded from all numbers): MLB total bases and anything
  where the player/stat is not found in the box score. A player who did not play = `void` (stake refunded).
  Grading is retried for 7 days, never guessed.
* **Optional Odds API fallback** (main markets only, off by default): `python3 -m evtool.paper settle --odds-api-fallback`
  costs 2 credits per sport call (`/scores?daysFrom=3`).
* **Page:** `site/paper/index.html` -> https://jonesmgabe.github.io/ev-scanner/paper/ , rebuilt from the ledger on every run.

Run by hand: `python3 -m evtool.paper settle --ledger data/paper_ledger.csv --out /tmp/paper` (`page` = publish only).
