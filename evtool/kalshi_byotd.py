"""Kalshi NBA BYOTD / TD-Juice snapshot builder (free Kalshi public API only).

Writes a compact JSON snapshot of open Kalshi NBA triple-double (KXNBA3D),
double-double (KXNBA2D) and player points / rebounds / assists (KXNBAPTS / KXNBAREB / KXNBAAST) markets.
The static page web/byotd/index.html reads this file, because Kalshi's API does
not send CORS headers (browser requests from GitHub Pages are blocked) and also
rejects requests that carry an Origin header.

Uses only Kalshi's public, unauthenticated market-data endpoints. Never calls
The Odds API and never needs ODDS_API_KEY.

Usage:
  python3 -m evtool.kalshi_byotd --out site/byotd/data.json [--fallback web/byotd/data.json]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASES = (
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
)
SERIES = {"td": "KXNBA3D", "dd": "KXNBA2D", "pts": "KXNBAPTS", "reb": "KXNBAREB", "ast": "KXNBAAST"}
UA = "Mozilla/5.0 (compatible; ev-scanner byotd snapshot)"
# Kalshi sets occurrence_datetime about 3 hours after tip-off for NBA player props
# (checked against the ESPN schedule on Dec 22, 2026), so tip ~= occurrence - 3h.
TIP_OFFSET = timedelta(hours=3)


def _get(path: str, params: dict, timeout: float = 25) -> dict:
    qs = urllib.parse.urlencode(params)
    last = None
    for base in BASES:
        for attempt in range(3):
            req = urllib.request.Request(f"{base}{path}?{qs}", headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 429:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
            except Exception as e:  # network error, bad JSON
                last = e
                time.sleep(0.8)
    raise RuntimeError(f"Kalshi request failed: {path}?{qs}: {last}")


def fetch_series(series: str) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    for _ in range(50):
        params = {"series_ticker": series, "status": "open", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        d = _get("/markets", params)
        ms = d.get("markets") or []
        out.extend(ms)
        cursor = d.get("cursor") or ""
        if not cursor or not ms:
            break
    return out


def fetch_game_labels() -> dict[str, str]:
    labels: dict[str, str] = {}
    try:
        cursor = ""
        for _ in range(10):
            params = {"series_ticker": "KXNBAGAME", "status": "open", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            d = _get("/events", params)
            for e in d.get("events") or []:
                key = e["event_ticker"].split("-", 1)[-1]
                sub = (e.get("sub_title") or "").split(" (")[0].strip()
                if sub:
                    labels[key] = sub
            cursor = d.get("cursor") or ""
            if not cursor:
                break
    except Exception:
        pass
    return labels


def _cents(v) -> float | None:
    """Kalshi price -> cents. Supports *_dollars strings ('0.1200') and legacy integer cents."""
    if v is None or v == "":
        return None
    try:
        if isinstance(v, str) and "." in v:
            c = float(v) * 100
        else:
            c = float(v)
            if isinstance(v, str) and c <= 1 and "." in v:
                c *= 100
    except (TypeError, ValueError):
        return None
    return round(c, 1)


def _price(m: dict, side: str) -> float | None:
    v = m.get(f"yes_{side}_dollars")
    if v is None:
        v = m.get(f"yes_{side}")
    return _cents(v)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _player_id(m: dict) -> str:
    cs = m.get("custom_strike") or {}
    if cs.get("basketball_player"):
        return cs["basketball_player"]
    parts = m.get("ticker", "").split("-")
    return parts[2] if len(parts) > 2 else m.get("ticker", "")


def _player_name(m: dict) -> str:
    for k in ("yes_sub_title", "no_sub_title", "title"):
        v = (m.get(k) or "").strip()
        if v:
            return v.split(":")[0].strip()
    return "?"


def _game_key(m: dict) -> str:
    return m.get("event_ticker", "").split("-", 1)[-1]


def build_snapshot(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    raw = {k: fetch_series(s) for k, s in SERIES.items()}
    labels = fetch_game_labels()

    games: dict[str, dict] = {}
    players: dict[tuple[str, str], dict] = {}

    def game(m):
        g = _game_key(m)
        if g not in games:
            occ = _parse(m.get("occurrence_datetime") or m.get("expected_expiration_time"))
            tip = occ - TIP_OFFSET if occ else None
            label = labels.get(g)
            if not label:
                label = g[7:] if len(g) > 7 else g
            games[g] = {"key": g, "label": label, "tip_utc": _iso(tip), "tip_estimated": True}
        return g

    def player(m, g):
        k = (g, _player_id(m))
        if k not in players:
            players[k] = {"game": g, "id": k[1], "name": _player_name(m), "td": None, "dd": None,
                          "pts": {}, "reb": {}, "ast": {}}
        return players[k]

    for m in raw["td"]:
        if m.get("status") not in (None, "active", "open"):
            continue
        g = game(m)
        p = player(m, g)
        p["name"] = _player_name(m)
        p["td"] = {"bid": _price(m, "bid"), "ask": _price(m, "ask"), "ticker": m.get("ticker")}

    for m in raw["dd"]:
        if m.get("status") not in (None, "active", "open"):
            continue
        g = game(m)
        p = player(m, g)
        if p["name"] in ("?", ""):
            p["name"] = _player_name(m)
        p["dd"] = {"bid": _price(m, "bid"), "ask": _price(m, "ask"), "ticker": m.get("ticker")}

    for stat in ("pts", "reb", "ast"):
        for m in raw[stat]:
            if m.get("status") not in (None, "active", "open"):
                continue
            if m.get("strike_type") not in (None, "greater"):
                continue
            fs = m.get("floor_strike")
            if fs is None:
                continue
            n = int(round(float(fs) + 0.5))  # floor 7.5 => "8+"
            g = game(m)
            p = player(m, g)
            ask = _price(m, "ask")
            if ask is None or ask >= 100:  # no offer
                ask = None
            p[stat][str(n)] = [_price(m, "bid"), ask]

    plist = sorted(players.values(), key=lambda p: (p["game"], p["name"]))
    glist = sorted(games.values(), key=lambda g: (g["tip_utc"] or "", g["key"]))
    return {
        "generated_utc": _iso(now),
        "source": "Kalshi public market data API (no key)",
        "series": SERIES,
        "counts": {SERIES[k]: len(v) for k, v in raw.items()},
        "games": glist,
        "players": plist,
    }


def write_snapshot(out: Path, fallback: Path | None = None) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        snap = build_snapshot()
    except Exception as e:
        print(f"[byotd] Kalshi fetch failed: {e}", file=sys.stderr)
        if fallback and fallback.exists() and fallback.resolve() != out.resolve():
            shutil.copyfile(fallback, out)
            print(f"[byotd] kept fallback snapshot {fallback}", file=sys.stderr)
        elif out.exists():
            print(f"[byotd] kept existing {out}", file=sys.stderr)
        else:
            out.write_text(json.dumps({"generated_utc": None, "error": "Kalshi fetch failed",
                                       "games": [], "players": []}))
        return 1
    out.write_text(json.dumps(snap, separators=(",", ":")))
    n_td = sum(1 for p in snap["players"] if p["td"])
    n_dd = sum(1 for p in snap["players"] if p["dd"])
    print(f"[byotd] wrote {out}: {len(snap['games'])} games, {len(snap['players'])} players, "
          f"{n_td} triple-double markets, {n_dd} double-double markets, counts={snap['counts']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="web/byotd/data.json")
    ap.add_argument("--fallback", default="", help="snapshot to copy if Kalshi cannot be reached")
    a = ap.parse_args(argv)
    return write_snapshot(Path(a.out), Path(a.fallback) if a.fallback else None)


if __name__ == "__main__":
    sys.exit(main())
