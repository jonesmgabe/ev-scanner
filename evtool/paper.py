"""Paper-trading tracker: an honest, measurable record of whether the scanner's edges are real.

Every scan appends each flagged +EV bet to a CSV ledger committed in the repo
(data/paper_ledger.csv), sized at quarter-Kelly on a notional bankroll. Later scans
update the fair price of open bets so closing line value (CLV) can be computed at the
start of the game. After the game the bet is graded from free ESPN box scores (see
evtool/grading.py). Nothing here ever touches a sportsbook or exchange account.

  python3 -m evtool.paper settle --ledger data/paper_ledger.csv --out site/paper

Entry points used by site_run.py: update_from_scan(). Everything else is pure and tested.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from . import devig as dv
from . import grading

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]

FIELDS = [
    "id", "first_seen_utc", "last_seen_utc", "sport", "event", "event_id", "home_team", "away_team",
    "commence_utc", "market_key", "market", "selection", "outcome", "point", "player", "book_key", "book",
    "entry_decimal", "entry_american", "best_decimal", "fair_prob", "fair_american", "edge_pct", "kelly_pct",
    "stake", "fair_source", "close_fair_prob", "close_decimal", "close_at_utc", "clv_pct",
    "status", "result_note", "graded_at_utc", "pnl",
]
NUMERIC = {"point", "entry_decimal", "best_decimal", "fair_prob", "edge_pct", "kelly_pct", "stake",
           "close_fair_prob", "close_decimal", "clv_pct", "pnl"}
SETTLED = ("won", "lost", "push")          # count toward record, ROI and the bankroll curve
DEFAULTS = {"bankroll": 1000.0, "give_up_days": 7, "min_age_hours": 2,
            "my_books": ["draftkings", "fanduel", "williamhill_us", "espnbet"]}


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --------------------------------------------------------------------------- math (unit tested)
def bet_id(event_id: str, market_key: str, selection: str, book_key: str) -> str:
    """Stable id: the same bet at the same book on later scans dedupes to one row."""
    return hashlib.sha1(f"{event_id}|{market_key}|{selection}|{book_key}".encode()).hexdigest()[:12]


def prop_group_id(r: dict) -> str:
    """Same proposition across books (used for the 'best price per proposition' view)."""
    return f"{r['event_id']}|{r['market_key']}|{r['selection']}"


def stake_amount(kelly_pct: float, bankroll: float = 1000.0) -> float:
    """Dollar stake: the scanner's (already quarter-Kelly, capped) % of a fixed notional bankroll."""
    return round(max(0.0, kelly_pct) / 100.0 * bankroll, 2)


def clv_pct(entry_decimal: float, close_fair_prob: float) -> float:
    """Closing line value in %: the expected value of the entry price measured against the
    closing fair probability, (entry_decimal * close_fair_prob - 1) * 100. Positive means the
    market moved toward you (you beat the close); it is the entry price vs the de-vigged close."""
    return round((entry_decimal * close_fair_prob - 1.0) * 100.0, 3)


def pnl_for(result: str, stake: float, decimal_odds: float) -> float:
    if result == "won":
        return round(stake * (decimal_odds - 1.0), 2)
    if result == "lost":
        return round(-stake, 2)
    return 0.0                                  # push / void: stake returned


def expected_pnl(stake: float, edge_pct: float) -> float:
    return stake * edge_pct / 100.0


def roi_stats(rows: list[dict]) -> dict:
    """Record / ROI / expected ROI / 95% CI for settled bets. ROI = profit / total staked."""
    g = [r for r in rows if r["status"] in SETTLED]
    w = sum(r["status"] == "won" for r in g)
    l = sum(r["status"] == "lost" for r in g)
    p = sum(r["status"] == "push" for r in g)
    staked = sum(r["stake"] for r in g)
    pnl = sum(r["pnl"] for r in g)
    out = {"n": len(g), "w": w, "l": l, "p": p, "staked": staked, "pnl": pnl,
           "roi": None, "exp_roi": None, "ci": None}
    if staked > 0:
        roi = pnl / staked
        out["roi"] = roi * 100
        out["exp_roi"] = sum(expected_pnl(r["stake"], r["edge_pct"]) for r in g) / staked * 100
        # ratio-estimator standard error of ROI
        se = math.sqrt(sum((r["pnl"] - roi * r["stake"]) ** 2 for r in g)) / staked
        out["ci"] = 1.96 * se * 100
    return out


def avg_clv(rows: list[dict]) -> tuple[float | None, int]:
    v = [r["clv_pct"] for r in rows if r.get("clv_pct") is not None]
    return (mean(v) if v else None), len(v)


def bankroll_curve(rows: list[dict], start: float) -> list[tuple[str, float]]:
    """[(commence_utc, bankroll)] after each settled bet, in game-start order."""
    pts, cur = [], start
    for r in sorted((r for r in rows if r["status"] in SETTLED), key=lambda r: (r["commence_utc"], r["id"])):
        cur += r["pnl"]
        pts.append((r["commence_utc"], round(cur, 2)))
    return pts


# --------------------------------------------------------------------------- ledger io
def _blank(v):
    return "" if v is None else v


def load_ledger(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists() or not path.read_text().strip():
        return []
    out = []
    with open(path, newline="") as fh:
        for raw in csv.DictReader(fh):
            r = {k: raw.get(k, "") for k in FIELDS}
            for k in NUMERIC:
                r[k] = float(r[k]) if r[k] not in ("", None) else None
            out.append(r)
    return out


def ledger_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator="\n")
    w.writeheader()
    for r in sorted(rows, key=lambda r: (r["commence_utc"], r["id"])):     # stable order = small diffs
        w.writerow({k: _blank(r.get(k)) for k in FIELDS})
    return buf.getvalue()


def save_ledger(path: Path, rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ledger_csv(rows))


# --------------------------------------------------------------------------- recording a scan
def update_from_scan(rows: list[dict], bets: list[dict], snapshots: list[dict], now: datetime,
                     bankroll: float = 1000.0) -> dict:
    """Mutates `rows` in place. bets = this scan's flagged bets (EVBet dicts, fresh, not carried);
    snapshots = fair prices for every priced outcome (+EV or not) from the same scan.
    Returns counters."""
    by_id = {r["id"]: r for r in rows}
    stats = {"new": 0, "seen_again": 0, "clv_updates": 0, "skipped_dfs": 0}
    created: set[str] = set()
    now_s = now.isoformat()
    for b in bets:
        if b.get("is_dfs") or b.get("kelly_pct") is None or not b.get("market_key"):
            stats["skipped_dfs"] += 1
            continue
        if parse_iso(b["commence_utc"]) <= now or b["ev_pct"] <= 0:
            continue
        rid = bet_id(b["event_id"], b["market_key"], b["selection"], b["book_key"])
        eff = float(b["effective_decimal"])
        if rid in by_id:
            r = by_id[rid]
            r["last_seen_utc"] = now_s
            if eff > (r["best_decimal"] or 0):
                r["best_decimal"] = eff            # keep the FIRST entry; just remember the best price seen
            stats["seen_again"] += 1
            continue
        r = {
            "id": rid, "first_seen_utc": now_s, "last_seen_utc": now_s, "sport": b["sport"], "event": b["event"],
            "event_id": b["event_id"], "home_team": b.get("home_team", ""), "away_team": b.get("away_team", ""),
            "commence_utc": b["commence_utc"], "market_key": b["market_key"], "market": b["market"],
            "selection": b["selection"], "outcome": b.get("outcome", ""), "point": b.get("point"),
            "player": b.get("player", ""), "book_key": b["book_key"], "book": b["book"],
            "entry_decimal": eff, "entry_american": b["book_american"], "best_decimal": eff,
            "fair_prob": b["fair_prob"], "fair_american": b["fair_american"], "edge_pct": b["ev_pct"],
            "kelly_pct": b["kelly_pct"], "stake": stake_amount(b["kelly_pct"], bankroll),
            "fair_source": b.get("fair_source", ""), "close_fair_prob": None, "close_decimal": None,
            "close_at_utc": "", "clv_pct": None, "status": "open", "result_note": "", "graded_at_utc": "", "pnl": None,
        }
        rows.append(r)
        by_id[rid] = r
        created.add(rid)
        stats["new"] += 1
    # closing-line tracking: every later scan before the start refreshes the fair price of open bets
    for s in snapshots:
        rid = bet_id(s["event_id"], s["market_key"], s["selection"], s["book_key"])
        r = by_id.get(rid)
        if not r or rid in created or r["status"] != "open" or parse_iso(r["commence_utc"]) <= now:
            continue
        r["close_fair_prob"] = float(s["fair_prob"])
        r["close_decimal"] = float(s["eff_decimal"])
        r["close_at_utc"] = now_s
        r["clv_pct"] = clv_pct(r["entry_decimal"], r["close_fair_prob"])
        if r["close_decimal"] > (r["best_decimal"] or 0):
            r["best_decimal"] = r["close_decimal"]
        stats["clv_updates"] += 1
    return stats


# --------------------------------------------------------------------------- settlement
def gradeable(r: dict) -> tuple[bool, str]:
    sport, mk = r["sport"], r["market_key"]
    if sport not in grading.ESPN_LEAGUE:
        return False, f"no free grading source for {sport}"
    if mk in ("h2h", "spreads", "totals"):
        return True, ""
    spec = grading.PROP_STATS.get("player_points_nhl" if (sport == "NHL" and mk == "player_points") else mk)
    if not spec or sport not in spec[0]:
        return False, f"{r['market']} can't be graded from free box scores"
    return True, ""


def _finish(r: dict, result: str, note: str, now: datetime) -> None:
    r["status"] = result
    r["result_note"] = note
    r["graded_at_utc"] = now.isoformat()
    r["pnl"] = pnl_for(result, r["stake"], r["entry_decimal"])


def settle(rows: list[dict], now: datetime, espn: grading.ESPN | None = None, cfg: dict | None = None,
           scores_fallback=None) -> dict:
    """Grade open bets whose game should be over. Never guesses: an ungradeable bet is retried
    for `give_up_days` and then marked `ungraded` (excluded from every performance number).
    scores_fallback(sport_label) -> {event_id: {...}} optional Odds API /scores source (main markets)."""
    pc = {**DEFAULTS, **(cfg or {})}
    espn = espn or grading.ESPN()
    out = {"graded": 0, "void": 0, "ungraded": 0, "waiting": 0, "errors": 0}
    fb_cache: dict[str, dict] = {}
    for r in rows:
        if r["status"] != "open":
            continue
        start = parse_iso(r["commence_utc"])
        if now < start + timedelta(hours=pc["min_age_hours"]):
            continue
        ok, why = gradeable(r)
        if not ok:
            _finish_ungraded(r, why, now); out["ungraded"] += 1
            continue
        try:
            result, note = grading.grade_with_espn(espn, r)
        except Exception as e:                           # network / unexpected payloads: retry next run
            result, note = None, f"grading error ({type(e).__name__})"
            out["errors"] += 1
        if result is None and scores_fallback and r["market_key"] in ("h2h", "spreads", "totals") \
                and now > start + timedelta(hours=24):
            try:
                scores = fb_cache.setdefault(r["sport"], scores_fallback(r["sport"]))
                g = scores.get(r["event_id"])
                if g and g["completed"] and g["home_score"] is not None and g["away_score"] is not None:
                    result = grading.grade_main(r["market_key"], r["outcome"], r["point"], r["home_team"],
                                                r["away_team"], g["home_score"], g["away_score"])
                    note = f"Odds API final {g['away_score']:g}-{g['home_score']:g}"
            except Exception as e:
                note = f"{note}; scores fallback error ({type(e).__name__})"
        if result:
            _finish(r, result, note, now)
            out["void" if result == "void" else "graded"] += 1
        elif now > start + timedelta(days=pc["give_up_days"]):
            _finish_ungraded(r, note, now); out["ungraded"] += 1
        else:
            r["result_note"] = note
            out["waiting"] += 1
    return out


def _finish_ungraded(r: dict, note: str, now: datetime) -> None:
    r["status"] = "ungraded"
    r["result_note"] = note
    r["graded_at_utc"] = now.isoformat()
    r["pnl"] = None


# --------------------------------------------------------------------------- views + page
def views(rows: list[dict], my_books: list[str]) -> dict[str, list[dict]]:
    """Three honest ways to count the same bets."""
    best: dict[str, dict] = {}
    for r in rows:
        k = prop_group_id(r)
        if k not in best or r["entry_decimal"] > best[k]["entry_decimal"]:
            best[k] = r
    return {
        "All flagged bets": rows,
        "My books (DK / FD / Caesars / ESPN BET)": [r for r in rows if r["book_key"] in my_books],
        "One bet per game/market (best price)": list(best.values()),
    }


def summarize(rows: list[dict]) -> dict:
    s = roi_stats(rows)
    s["tracked"] = len(rows)
    s["open"] = sum(r["status"] == "open" for r in rows)
    s["void"] = sum(r["status"] == "void" for r in rows)
    s["ungraded"] = sum(r["status"] == "ungraded" for r in rows)
    s["avg_edge"] = mean(r["edge_pct"] for r in rows) if rows else None
    s["clv"], s["clv_n"] = avg_clv(rows)
    return s


def group_by(rows: list[dict], key) -> list[tuple[str, dict]]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    return sorted(((k, summarize(v)) for k, v in groups.items()), key=lambda kv: -kv[1]["tracked"])


def _fmt(v, suffix="", dec=1, signed=False):
    if v is None:
        return "—"
    return f"{v:+.{dec}f}{suffix}" if signed else f"{v:.{dec}f}{suffix}"


def _money(v, signed=True):
    if v is None:
        return "—"
    s = f"{abs(v):,.2f}"
    return (("+" if v > 0 else "−" if v < 0 else "") if signed else ("−" if v < 0 else "")) + "$" + s


def _cls(v):
    return "" if v is None or v == 0 else ("pos" if v > 0 else "neg")


def curve_svg(points: list[tuple[str, float]], start: float) -> str:
    W, H, PX, PY = 760, 240, 46, 20
    if len(points) < 1:
        return '<div class="empty">No settled bets yet. The curve starts after the first games are graded.</div>'
    ys = [start] + [p[1] for p in points]
    lo, hi = min(ys), max(ys)
    pad = max((hi - lo) * 0.1, 5)
    lo, hi = lo - pad, hi + pad
    n = len(ys)

    def X(i): return PX + (W - PX - 10) * (i / max(n - 1, 1))
    def Y(v): return PY + (H - 2 * PY) * (1 - (v - lo) / (hi - lo))

    path = " ".join(f"{'M' if i == 0 else 'L'}{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(ys))
    ticks = "".join(
        f'<line x1="{PX}" x2="{W - 10}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/>'
        f'<text x="{PX - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">${v:,.0f}</text>'
        for v in [lo + (hi - lo) * k / 4 for k in range(5)])
    col = "var(--acc)" if ys[-1] >= start else "var(--neg)"
    d0 = parse_iso(points[0][0]).astimezone(ET).strftime("%b %-d")
    d1 = parse_iso(points[-1][0]).astimezone(ET).strftime("%b %-d")
    return (f'<svg viewBox="0 0 {W} {H}" class="curve" role="img" aria-label="Bankroll curve">{ticks}'
            f'<line x1="{PX}" x2="{W - 10}" y1="{Y(start):.1f}" y2="{Y(start):.1f}" class="base"/>'
            f'<path d="{path}" fill="none" stroke="{col}" stroke-width="2.2" stroke-linejoin="round"/>'
            f'<circle cx="{X(n - 1):.1f}" cy="{Y(ys[-1]):.1f}" r="3.5" fill="{col}"/>'
            f'<text x="{PX}" y="{H - 4}">{d0}</text><text x="{W - 10}" y="{H - 4}" text-anchor="end">{d1}</text></svg>')


def _table(headers: list[str], body: list[list[str]], cls: str = "") -> str:
    th = "".join(f"<th{' class=num' if i else ''}>{h}</th>" for i, h in enumerate(headers))
    tr = "".join("<tr>" + "".join(f"<td{' class=num' if i else ''}>{c}</td>" for i, c in enumerate(row)) + "</tr>"
                 for row in body)
    return f'<div class="tw"><table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>'


def _summary_row(label: str, s: dict) -> list[str]:
    rec = f"{s['w']}-{s['l']}-{s['p']}"
    roi = _fmt(s["roi"], "%", signed=True)
    if s["ci"] is not None and s["n"] >= 2:
        roi += f' <span class="muted">±{s["ci"]:.0f}</span>'
    return [html.escape(label), str(s["tracked"]), rec, _money(s["staked"], False),
            f'<span class="{_cls(s["pnl"])}">{_money(s["pnl"])}</span>',
            f'<span class="{_cls(s["roi"])}">{roi}</span>', _fmt(s["exp_roi"], "%", signed=True),
            _fmt(s["avg_edge"], "%"), f'<span class="{_cls(s["clv"])}">{_fmt(s["clv"], "%", signed=True, dec=2)}</span>'
            + (f' <span class="muted">({s["clv_n"]})</span>' if s["clv_n"] else "")]


SUMMARY_HEAD = ["", "Bets", "W-L-P", "Staked", "Profit", "ROI ±95%", "Expected ROI", "Avg edge", "Avg CLV (n)"]


def group_table(rows: list[dict], key) -> str:
    return _table([""] + SUMMARY_HEAD[1:], [_summary_row(k, s) for k, s in group_by(rows, key)])


def render_page(rows: list[dict], now: datetime, cfg: dict | None = None, recent: int = 60) -> str:
    pc = {**DEFAULTS, **(cfg or {})}
    start = float(pc["bankroll"])
    vs = views(rows, pc["my_books"])
    allsum = summarize(rows)
    curve = bankroll_curve(rows, start)
    cur = curve[-1][1] if curve else start
    first = min((parse_iso(r["first_seen_utc"]) for r in rows), default=None)
    n = allsum["n"]
    if n < 100:
        verdict = (f"Only {n} settled bets so far. At typical odds, even a real 3–5% edge is invisible below a few "
                   f"hundred bets (see the ± column), so read average CLV first: it converges much faster than profit.")
    else:
        verdict = ("Compare ROI against Expected ROI and average CLV. If CLV is positive but ROI is negative the sample "
                   "may simply be unlucky; if CLV is near zero or negative the edges are probably not real.")
    cards = "".join(
        f'<div class="card"><div class="k">{k}</div><div class="v {c}">{v}</div></div>' for k, v, c in [
            ("Bankroll (start " + _money(start, False) + ")", _money(cur, False), _cls(cur - start)),
            ("Record W-L-P", f"{allsum['w']}-{allsum['l']}-{allsum['p']}", ""),
            ("ROI", _fmt(allsum["roi"], "%", signed=True), _cls(allsum["roi"])),
            ("Avg edge at entry", _fmt(allsum["avg_edge"], "%"), ""),
            ("Avg CLV", _fmt(allsum["clv"], "%", signed=True, dec=2), _cls(allsum["clv"])),
            ("Open / ungraded", f"{allsum['open']} / {allsum['ungraded']}", "")])
    recent_rows = sorted(rows, key=lambda r: r["first_seen_utc"], reverse=True)[:recent]

    def res(r):
        st = r["status"]
        if st in SETTLED:
            c = "pos" if st == "won" else "neg" if st == "lost" else ""
            return f'<span class="{c}">{st.upper()}</span> {_money(r["pnl"])}'
        return {"open": "open", "void": "void (refund)", "ungraded": "ungraded"}[st]

    body = []
    for r in recent_rows:
        et = parse_iso(r["commence_utc"]).astimezone(ET).strftime("%b %-d %-I:%M %p")
        body.append([f"<b>{html.escape(r['selection'])}</b><span class='sub'>{html.escape(r['event'])} · "
                     f"{html.escape(r['market'])} · {et} ET</span>", html.escape(r["book"]),
                     html.escape(r["entry_american"]), html.escape(r["fair_american"]), _fmt(r["edge_pct"], "%", dec=2),
                     f"${r['stake']:.0f}", _fmt(r["clv_pct"], "%", signed=True, dec=2), res(r),
                     f'<span class="muted">{html.escape(r["result_note"])}</span>'])
    recent_tbl = _table(["Bet", "Book", "Entry", "Fair", "Edge", "Stake", "CLV", "Result", "Note"], body, "recent")
    gen = now.astimezone(ET).strftime("%a %b %-d, %-I:%M %p ET")
    since = first.astimezone(ET).strftime("%b %-d, %Y") if first else "—"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex,nofollow">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Paper-trading results · +EV Scanner</title>
<style>
:root{{--bg:#0e1116;--panel:#161b22;--line:#262c36;--text:#e6edf3;--muted:#8b949e;--acc:#3fb950;--acc2:#58a6ff;--neg:#f85149}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;-webkit-text-size-adjust:100%}}
header,section,footer{{padding:0 28px;max-width:1100px;margin:0 auto}}
header{{padding-top:20px}}
h1{{margin:0;font-size:22px;font-weight:650}} h1 span{{color:var(--acc)}}
h2{{font-size:15px;margin:26px 0 8px}}
a{{color:var(--acc2)}} .muted,.sub{{color:var(--muted)}} .sub{{display:block;font-size:11.5px;font-weight:400;white-space:normal}}
.meta{{color:var(--muted);font-size:12.5px;margin-top:4px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:14px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 12px}}
.card .k{{color:var(--muted);font-size:11.5px}} .card .v{{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}}
.pos{{color:var(--acc)}} .neg{{color:var(--neg)}}
.note{{background:#1a2230;border:1px solid var(--line);border-radius:8px;padding:9px 12px;margin-top:12px;font-size:13px}}
.tw{{overflow-x:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px}}
table{{width:100%;border-collapse:collapse}}
th,td{{padding:7px 10px;text-align:left;border-bottom:1px solid var(--line);white-space:nowrap}}
th{{color:var(--muted);font-size:11.5px;text-transform:uppercase;letter-spacing:.3px;background:#1c222b}}
td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums}}
table.recent td:first-child{{white-space:normal;min-width:190px}}
.curve{{width:100%;height:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px}}
.curve text{{fill:var(--muted);font-size:11px}} .curve .grid{{stroke:#222a35}} .curve .base{{stroke:#586274;stroke-dasharray:4 4}}
.empty{{padding:26px;text-align:center;color:var(--muted);background:var(--panel);border:1px solid var(--line);border-radius:8px}}
footer{{color:var(--muted);font-size:12px;padding-bottom:30px;margin-top:22px}}
@media (max-width:700px){{header,section,footer{{padding:0 12px}} th,td{{padding:6px 6px;font-size:12.5px}}}}
</style></head><body>
<header><h1><span>+EV</span> Paper-trading results</h1>
<div class="meta"><a href="../">← Live +EV board</a> · <a href="ledger.csv">Download ledger (CSV)</a> · updated {gen} · tracking since {since}</div>
<div class="cards">{cards}</div>
<div class="note"><b>Paper only.</b> Nothing here was bet. Every +EV bet the scanner flags is logged once (first price seen), sized at quarter-Kelly on a fixed notional {_money(start, False)} bankroll, then graded from final scores/box scores. {html.escape(verdict)}</div>
</header>
<section><h2>Bankroll curve</h2>{curve_svg(curve, start)}</section>
<section><h2>Results, three ways of counting</h2>
{_table(SUMMARY_HEAD, [_summary_row(k, summarize(v)) for k, v in vs.items()])}
<div class="meta">The same proposition at several books counts once per book in the first row, so those rows are correlated; the third row keeps only the best price per game/market.</div></section>
<section><h2>By book</h2>{group_table(rows, lambda r: r["book"])}</section>
<section><h2>By market</h2>{group_table(rows, lambda r: r["sport"] + " " + r["market"])}</section>
<section><h2>Recent bets (newest {len(recent_rows)} of {len(rows)})</h2>{recent_tbl}</section>
<footer>Edge = power-devig fair probability vs the entry price (after exchange fees). CLV = entry price vs the de-vigged fair price on the last scan before the game started (the scanner runs a few times a day, so this is the last scan we saw, not the true close; bets never re-priced show —). Expected ROI = stake-weighted entry edge: actual ROI should drift toward it over many bets. ± is a 95% interval on ROI. Void = player did not play or game cancelled (stake refunded). Ungraded = the market can't be graded from free sources (for example MLB total bases), left out of every number. Profit is flat-stake on the notional bankroll, not compounded.</footer>
</body></html>
"""


def write_site(rows: list[dict], out: Path, now: datetime, cfg: dict | None = None) -> None:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_page(rows, now, cfg))
    (out / "ledger.csv").write_text(ledger_csv(rows))
    (out / "summary.json").write_text(json.dumps({"generated_utc": now.isoformat(),
                                                  **{k: v for k, v in summarize(rows).items()}}, indent=1))


# --------------------------------------------------------------------------- CLI
def _load_cfg(path: Path | None) -> dict:
    import ev
    cfg = ev.load_config(path or ROOT / "config.toml")
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["settle", "page"], help="settle = grade open bets then publish; page = publish only")
    ap.add_argument("--ledger", default="data/paper_ledger.csv")
    ap.add_argument("--out", default="site/paper")
    ap.add_argument("--config", default=None)
    ap.add_argument("--odds-api-fallback", action="store_true",
                    help="grade unresolved MAIN-market bets from the Odds API /scores (2 credits per sport); off by default")
    a = ap.parse_args(argv)
    cfg = _load_cfg(Path(a.config) if a.config else None)
    pc = cfg.get("paper", {})
    now = datetime.now(UTC)
    ledger = Path(a.ledger)
    rows = load_ledger(ledger)
    if a.cmd == "settle":
        fb = None
        if a.odds_api_fallback:
            from .api import OddsAPI
            api = OddsAPI(ROOT / cfg["api"].get("cache_dir", "cache"), cache_ttl_minutes=10, max_credits_per_run=6)
            fb = lambda sport: grading.odds_api_scores(api, cfg["sport_keys"][sport.lower()])   # noqa: E731
        espn = grading.ESPN()
        res = settle(rows, now, espn, pc, scores_fallback=fb)
        save_ledger(ledger, rows)
        print(json.dumps({"settle": res, "espn_http_calls": espn.calls,
                          "odds_api_credits": (api.usage.spent_this_run if a.odds_api_fallback else 0)}))
    write_site(rows, Path(a.out), now, pc)
    print(json.dumps({"ledger_rows": len(rows), "page": str(Path(a.out) / "index.html")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
