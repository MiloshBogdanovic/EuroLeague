"""
Rotowire EuroLeague player Points props.

The public page embeds the Points table as JSON. Each sportsbook posts its own
line plus American Over/Under prices. This module reads that table, converts the
prices to decimal odds, and writes `data/rotowire_lines.json` for Market cut.

American conversion:
  -115 → 1 + 100/115 = 1.87
  +105 → 1 + 105/100 = 2.05
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import requests

from euro_names import slate_local_date
from euro_utils import DATA_DIR

PAGE_URL = "https://www.rotowire.com/betting/euro/player-props.php"
LINES_PATH = DATA_DIR / "rotowire_lines.json"

# Rotowire book key → Market cut slug. Prefixed so they stay distinct from OddsPapi.
ROTO_BOOKS: tuple[tuple[str, str, str], ...] = (
    ("betr", "roto_betr", "Betr"),
    ("draftkings", "roto_draftkings", "DraftKings"),
    ("fanduel", "roto_fanduel", "FanDuel"),
    ("mgm", "roto_mgm", "BetMGM"),
    ("betrivers", "roto_betrivers", "BetRivers"),
    ("caesars", "roto_caesars", "Caesars"),
    ("hardrock", "roto_hardrock", "Hard Rock"),
    ("thescore", "roto_thescore", "theScore"),
    ("circasports", "roto_circasports", "Circa Sports"),
)
ROTO_SLUGS = tuple(slug for _, slug, _ in ROTO_BOOKS)
ROTO_LABELS = {slug: label for _, slug, label in ROTO_BOOKS}

_DAY_RE = re.compile(r'const dayNBA = "(\d{4}-\d{2}-\d{2})"')
_POINTS_DATA_RE = re.compile(
    r'const prop = "pts";.*?data:\s*(\[.*?\])\s*,\s*theme:',
    re.DOTALL,
)


def american_to_decimal(value: object) -> float | None:
    """Convert an American price to decimal odds, rounded to 2 places."""
    if value is None:
        return None
    text = str(value).strip().replace("+", "").replace(",", "")
    if not text or text in {"-", "—"}:
        return None
    try:
        american = float(text)
    except ValueError:
        return None
    if american == 0:
        return None
    if american < 0:
        decimal = 1.0 + (100.0 / abs(american))
    else:
        decimal = 1.0 + (american / 100.0)
    if decimal <= 1.0:
        return None
    return round(decimal, 2)


def two_way_margin(over: float | None, under: float | None) -> float | None:
    """Book overround on a two-way Points line: 1/Over + 1/Under − 1."""
    if over is None or under is None:
        return None
    if over <= 1.0 or under <= 1.0:
        return None
    return round((1.0 / float(over)) + (1.0 / float(under)) - 1.0, 4)


def _parse_points_table(html: str) -> tuple[str | None, list[dict[str, Any]]]:
    day_match = _DAY_RE.search(html)
    day = day_match.group(1) if day_match else None
    data_match = _POINTS_DATA_RE.search(html)
    if not data_match:
        return day, []
    rows = json.loads(data_match.group(1))
    if not isinstance(rows, list):
        return day, []
    return day, [r for r in rows if isinstance(r, dict)]


def _event_name(row: dict[str, Any]) -> str:
    team = str(row.get("TeamName") or "").strip()
    opp = str(row.get("opp") or "").strip().lstrip("@").strip()
    if team and opp:
        return f"{team} vs {opp}"
    return team or opp


def lines_from_rows(rows: list[dict[str, Any]], *, slate_day: str | None) -> list[dict[str, Any]]:
    """Flatten the Points table into one row per player × sportsbook."""
    out: list[dict[str, Any]] = []
    for row in rows:
        player = str(row.get("name") or "").strip()
        if not player:
            first = str(row.get("firstName") or "").strip()
            last = str(row.get("lastName") or "").strip()
            player = f"{first} {last}".strip()
        if not player:
            continue
        team = str(row.get("TeamName") or row.get("team") or "").strip()
        event_name = _event_name(row)
        for key, slug, label in ROTO_BOOKS:
            raw_line = row.get(f"{key}_pts")
            if raw_line in (None, ""):
                continue
            try:
                line = float(raw_line)
            except (TypeError, ValueError):
                continue
            over_am = row.get(f"{key}_ptsOver")
            under_am = row.get(f"{key}_ptsUnder")
            over = american_to_decimal(over_am)
            under = american_to_decimal(under_am)
            if over is None and under is None:
                continue
            out.append(
                {
                    "book": slug,
                    "book_label": label,
                    "roto_book": key,
                    "player": player,
                    "team": team,
                    "roto_team": row.get("team"),
                    "opp": row.get("opp"),
                    "event_name": event_name,
                    "event_id": str(row.get("gameID") or ""),
                    "market": "Points",
                    "line": line,
                    "over_american": None if over_am in (None, "") else str(over_am),
                    "under_american": None if under_am in (None, "") else str(under_am),
                    "over_odds": over,
                    "under_odds": under,
                    "margin": two_way_margin(over, under),
                    "slate_day": slate_day,
                }
            )
    return out


def fetch_player_points(*, timeout: float = 40.0) -> dict[str, Any]:
    """Download the Rotowire Points table and save decimal lines."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
    }
    try:
        resp = requests.get(PAGE_URL, headers=headers, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        return {"error": f"Rotowire fetch failed: {exc}", "ok": False}

    slate_day, rows = _parse_points_table(resp.text)
    lines = lines_from_rows(rows, slate_day=slate_day)
    if not lines:
        return {
            "error": "Rotowire Points table had no priced lines.",
            "ok": False,
            "slate_day": slate_day,
        }

    books = sorted({str(r["book"]) for r in lines})
    payload = {
        "source": "rotowire",
        "url": PAGE_URL,
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "slate_day": slate_day,
        "books": books,
        "lines": lines,
        "summary": {
            "players": len({r["player"] for r in lines}),
            "row_count": len(lines),
            "points": len(lines),
            "books": books,
            "with_margin": sum(1 for r in lines if r.get("margin") is not None),
        },
        "ok": True,
    }
    LINES_PATH.parent.mkdir(parents=True, exist_ok=True)
    LINES_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def load_rotowire_lines() -> dict[str, Any]:
    """Load saved Rotowire lines. Yesterday's table is hidden."""
    empty = {"lines": [], "fetched_at": None, "slate_day": None, "summary": {}}
    if not LINES_PATH.exists():
        return empty
    try:
        payload = json.loads(LINES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    today = slate_local_date().isoformat()
    slate = str(payload.get("slate_day") or "")
    lines = list(payload.get("lines") or [])
    if slate and slate != today:
        payload = dict(payload)
        payload["lines"] = []
        payload["stale_slate"] = True
        summary = dict(payload.get("summary") or {})
        summary["row_count"] = 0
        summary["points"] = 0
        summary["dropped_stale"] = len(lines)
        payload["summary"] = summary
        return payload
    return payload


def lines_for_book(book: str, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    data = payload if payload is not None else load_rotowire_lines()
    return [r for r in (data.get("lines") or []) if r.get("book") == book]


if __name__ == "__main__":
    result = fetch_player_points()
    if result.get("error"):
        print(result["error"])
        raise SystemExit(1)
    summary = result.get("summary") or {}
    print(
        f"Rotowire {result.get('slate_day')} · "
        f"{summary.get('players')} players · {summary.get('row_count')} lines · "
        f"books={', '.join(summary.get('books') or [])}"
    )
    sample = next(
        (
            r
            for r in result.get("lines") or []
            if r.get("under_american") == "-115" or r.get("over_american") == "-115"
        ),
        None,
    )
    if sample:
        side = "under" if sample.get("under_american") == "-115" else "over"
        print(
            f"sample -115 → {sample.get(side + '_odds')} · "
            f"{sample.get('player')} {sample.get('book_label')} {sample.get('line')}"
        )
