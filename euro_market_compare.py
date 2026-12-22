"""
Market cut: pick a primary bookmaker and compare Over/Under vs other books
(and optional AdmiralBet scrape) on the same line or within a close-line tolerance.

Primary board: OddsPapi multi-book props. Legacy screenshot board is fallback.
When a book only posts Over (N+ milestones), Under can be synthesized with an
assumed overround for gap display — real Unders are preferred when present.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from euro_admiralbet import load_admiralbet_lines
from euro_betathome import BOOK_SLUG as BOOK_BETATHOME
from euro_betathome import load_betathome_lines
from euro_rotowire import ROTO_SLUGS, lines_for_book, load_rotowire_lines
from euro_oddspapi import BOARD_PATH as ODDSPAPI_BOARD_PATH
from euro_oddspapi import BOOK_1XBET, BOOK_BET365, board_books, drop_finished_games, load_oddspapi_board
from euro_oddspapi import slate_local_date, tip_local_date
from euro_names import align_line, official_player, todays_event_labels
from euro_utils import DATA_DIR

BET365_BOARD_PATH = DATA_DIR / "bet365_points_board.json"
COMPARE_PATH = DATA_DIR / "market_value_compare.json"

BOOK_ADMIRAL = "admiralbet"
# Local scrape books (not OddsPapi) — same Points O/U shape for Market cut.
SCRAPE_BOOKS = (BOOK_ADMIRAL, BOOK_BETATHOME)
# Rotowire sportsbooks from the public Points table (American prices stored as decimal).
ROTO_BOOKS = ROTO_SLUGS
# Scrapes + Rotowire books are line sources outside the OddsPapi board.
EXTERNAL_BOOKS = SCRAPE_BOOKS + ROTO_BOOKS
# Market cut no longer compares these OddsPapi / scrape books.
MARKET_CUT_SKIP = frozenset({"22bet", "stake", "1x2online"})

DEFAULT_B365_MARGIN = 0.10  # synth Under overround when primary has Over only
DEFAULT_CLOSE_LINE_TOL = 1.0

# Over-gap flags (gap = primary_over - other_over). Negative = primary shorter.
MASSIVE_UNDERCUT = -0.20
MILD_UNDERCUT = -0.10
PRIMARY_LONGER = 0.10


def flag_over_gap(over_gap: float | None) -> str:
    """Label Over mispricing — not a bet tip, just how far the prices diverge."""
    if over_gap is None:
        return ""
    g = float(over_gap)
    if g <= MASSIVE_UNDERCUT:
        return "MASSIVE undercut"
    if g <= MILD_UNDERCUT:
        return "undercut"
    if g >= PRIMARY_LONGER:
        return "primary longer"
    return "close"


def _norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("'", "").replace("-", " ").replace(".", " ")
    s = re.sub(r"\b(jr|sr|iii|ii|iv)\b", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def synth_under_from_over(over_odds: float, margin: float = DEFAULT_B365_MARGIN) -> dict[str, float] | None:
    """
    Given one-sided Over odds and assumed two-way overround, back out Under.

    1/O + 1/U = 1 + margin  =>  U = 1 / (1 + margin - 1/O)
    """
    if over_odds is None or over_odds <= 1.0:
        return None
    p_over = 1.0 / float(over_odds)
    residual = (1.0 + float(margin)) - p_over
    if residual <= 0.05:
        return {
            "under_odds": None,
            "implied_over_pct": round(100.0 * p_over, 2),
            "implied_under_pct": None,
            "error": "over_implied_exceeds_book",
        }
    u = 1.0 / residual
    return {
        "under_odds": round(u, 3),
        "implied_over_pct": round(100.0 * p_over, 2),
        "implied_under_pct": round(100.0 * residual, 2),
        "error": None,
    }


def _normalize_board_shape(data: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    data = dict(data)
    if path is not None:
        data["path"] = str(path)
    if not data.get("games") and data.get("players"):
        data["games"] = [
            {
                "event": data.get("event") or "Props board",
                "tip_off": data.get("tip_off"),
                "players": data.get("players") or [],
            }
        ]
    return data


def load_bet365_board(path: Path | None = None) -> dict[str, Any]:
    """Legacy screenshot board only."""
    path = path or BET365_BOARD_PATH
    if not path.exists():
        return {"games": [], "players": [], "path": None, "source": None}
    data = json.loads(path.read_text(encoding="utf-8"))
    return drop_finished_games(_normalize_board_shape(data, path))


def _board_player_count(board: dict[str, Any] | None) -> int:
    if not board:
        return 0
    n = sum(len(g.get("players") or []) for g in (board.get("games") or []))
    if n:
        return n
    return len(board.get("players") or [])


def _board_fetched_at(board: dict[str, Any] | None) -> str:
    return str((board or {}).get("fetched_at") or "")


def _parse_tip_off(tip: object):
    from datetime import datetime, timezone

    if tip is None:
        return None
    s = str(tip).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def board_has_upcoming_games(
    board: dict[str, Any] | None,
    *,
    grace_hours: float = 6.0,
) -> bool:
    """True if any tip_off is still in the future (or tipped off within grace_hours)."""
    from datetime import datetime, timedelta, timezone

    if not board:
        return False
    now = datetime.now(timezone.utc)
    earliest = now - timedelta(hours=float(grace_hours))
    for g in board.get("games") or []:
        tip = _parse_tip_off(g.get("tip_off"))
        if tip is not None and tip >= earliest:
            return True
    return False


def load_props_board(*, prefer_oddspapi: bool = True) -> dict[str, Any]:
    """Pick the active Market cut board.

    Prefer bet365 RapidAPI / screenshot board when it is fresher *and still has
    upcoming tip-offs*. Never stick on finished Friday games when OddsPapi (or a
    newer bet365 refresh) already has the next round — even if
    EURO_PREFER_BET365_BOARD=1.
    """
    import os

    b365 = load_bet365_board()
    b365_n = _board_player_count(b365)
    op = load_oddspapi_board()
    op_n = _board_player_count(op)
    b365_upcoming = board_has_upcoming_games(b365)
    op_upcoming = board_has_upcoming_games(op)

    force_b365 = os.environ.get("EURO_PREFER_BET365_BOARD", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    # Forced bet365 only while that board still covers live/upcoming games.
    if force_b365 and b365_n > 0 and b365_upcoming:
        return b365
    # Stale prefer flag + finished games → fall through to OddsPapi if it has next slate
    if force_b365 and b365_n > 0 and not b365_upcoming and op_n > 0 and op_upcoming:
        return _normalize_board_shape(
            op, Path(op["path"]) if op.get("path") else ODDSPAPI_BOARD_PATH
        )

    if (
        b365_n > 0
        and b365_upcoming
        and _board_fetched_at(b365)
        and (
            not _board_fetched_at(op)
            or not op_upcoming
            or _board_fetched_at(b365) > _board_fetched_at(op)
        )
    ):
        return b365

    if prefer_oddspapi and op_n > 0:
        return _normalize_board_shape(
            op, Path(op["path"]) if op.get("path") else ODDSPAPI_BOARD_PATH
        )
    if b365_n > 0:
        return b365
    if op.get("stale_slate") or op.get("path"):
        return _normalize_board_shape(
            op, Path(op["path"]) if op.get("path") else ODDSPAPI_BOARD_PATH
        )
    return b365


def active_board_path(board: dict[str, Any] | None = None) -> Path | None:
    board = board or load_props_board()
    p = board.get("path")
    if p:
        return Path(p)
    if ODDSPAPI_BOARD_PATH.exists():
        return ODDSPAPI_BOARD_PATH
    if BET365_BOARD_PATH.exists():
        return BET365_BOARD_PATH
    return None


def iter_board_players(board: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Flatten all games into player dicts with event / tip_off attached."""
    board = board or load_props_board()
    out: list[dict[str, Any]] = []
    for g in board.get("games") or []:
        event = g.get("event") or board.get("event") or ""
        tip = g.get("tip_off") or board.get("tip_off")
        aligned_game = align_line(event=event, tip=tip)
        if aligned_game is None:
            # Past and future fixtures stay off Market cut.
            day = tip_local_date(tip)
            if day != slate_local_date():
                continue
        else:
            event = aligned_game["event"]
            tip = aligned_game["tip_off"]
        for p in g.get("players") or []:
            row = dict(p)
            person = align_line(
                event=event,
                team=row.get("team_hint") or row.get("team"),
                player=row.get("player"),
                tip=tip,
            )
            if person is not None:
                row["player"] = person["player"]
                if person.get("team"):
                    row["team_hint"] = person["team"]
            elif row.get("player"):
                row["player"] = official_player(row.get("player"))
            row["event"] = event
            row["tip_off"] = tip
            if not row.get("odds") and row.get("odds_by_book"):
                by_book = row["odds_by_book"]
                # Never borrow another book's ladder into legacy `odds` — that made
                # non-bet365 players look like bet365 offers in Market cut.
                if by_book.get(BOOK_BET365):
                    row["odds"] = dict(by_book[BOOK_BET365] or {})
            out.append(row)
    if not out and board.get("players"):
        for p in board["players"]:
            row = dict(p)
            row.setdefault("event", board.get("event") or "")
            row.setdefault("tip_off", board.get("tip_off"))
            out.append(row)
    return out


# Back-compat alias
iter_bet365_players = iter_board_players


def _milestone_to_line(milestone: str) -> float | None:
    try:
        n = int(str(milestone).rstrip("+"))
    except ValueError:
        return None
    return float(n) - 0.5


def _line_to_milestone(line: float) -> str | None:
    try:
        f = float(line)
    except (TypeError, ValueError):
        return None
    if abs(f - int(f) - 0.5) < 1e-6:
        return f"{int(f) + 1}+"
    if abs(f - int(f)) < 1e-6:
        return f"{int(f)}+"
    return None


def _line_key(line: float) -> str:
    f = float(line)
    if abs(f - int(f)) < 1e-6:
        return str(int(f))
    return f"{f:g}"


def board_player_summary(
    board: dict[str, Any] | None = None,
    *,
    primary_book: str | None = None,
) -> list[dict[str, Any]]:
    """One row per input player (for the Market cut player list).

    When primary_book is set, only players with a real offer on that book are listed.
    Local scrape and Rotowire primaries are summarized from the line index.
    """
    board = board or load_props_board()
    if primary_book and primary_book in EXTERNAL_BOOKS:
        board_players = iter_board_players(board)
        by_name: dict[str, dict[str, Any]] = {}
        for q in _scrape_points_index(primary_book):
            name = q.get("player") or ""
            if not name:
                continue
            hint = q.get("team")
            event = q.get("event") or ""
            tip_off = q.get("tip_off")
            best = 0
            for p in board_players:
                score = _name_match_score(
                    name, p.get("player") or "", p.get("team_hint"), hint
                )
                if score > best:
                    best = score
                    # Only borrow the board label when that fixture is also today.
                    board_day = tip_local_date(p.get("tip_off"))
                    if board_day is None or board_day == slate_local_date():
                        event = p.get("event") or event
                        tip_off = p.get("tip_off") or tip_off
            key = _norm_name(name)
            row = by_name.setdefault(
                key,
                {
                    "event": event,
                    "tip_off": tip_off,
                    "player": name,
                    "team_hint": hint,
                    "books": primary_book,
                    "milestones": [],
                    "n_milestones": 0,
                },
            )
            # Keep strongest event match if we see the player again
            if best > 0 and not row.get("event"):
                row["event"] = event
                row["tip_off"] = tip_off
            ms = q.get("milestone")
            over = q.get("over")
            under = q.get("under")
            if ms is not None and over is not None:
                bit = f"{ms}@{over}"
                if under is not None:
                    bit += f"/U{under}"
                row["milestones"].append(bit)
        out = []
        for row in by_name.values():
            ms_list = sorted(
                row["milestones"],
                key=lambda s: int(str(s).split("@", 1)[0].rstrip("+") or 0),
            )
            out.append(
                {
                    **row,
                    "milestones": ", ".join(ms_list),
                    "n_milestones": len(ms_list),
                }
            )
        return sorted(
            out,
            key=lambda r: (r.get("event") or "", r.get("team_hint") or "", r.get("player") or ""),
        )

    rows = []
    for p in iter_board_players(board):
        if primary_book and not _quotes_for_book_on_player(p, primary_book):
            continue
        by_book = p.get("odds_by_book") or {}
        book_bits = [b for b, b_odds in sorted(by_book.items()) if b_odds]
        if primary_book:
            odds = by_book.get(primary_book) or (
                p.get("odds") if primary_book == BOOK_BET365 else {}
            ) or {}
        else:
            odds = p.get("odds") or {}
        rows.append(
            {
                "event": p.get("event"),
                "tip_off": p.get("tip_off"),
                "player": p.get("player"),
                "team_hint": p.get("team_hint"),
                "books": ", ".join(book_bits) if book_bits else (board.get("source") or "—"),
                "milestones": ", ".join(
                    f"{k}@{v}"
                    for k, v in sorted(odds.items(), key=lambda kv: int(str(kv[0]).rstrip("+")))
                ),
                "n_milestones": len(odds),
            }
        )
    return rows


def _player_tokens(name: str) -> set[str]:
    return {t for t in _norm_name(name).split() if len(t) > 1}


def _name_match_score(
    player: str,
    adm_player: str,
    adm_team: str | None = None,
    team_hint: str | None = None,
) -> int:
    target = _norm_name(player)
    pname = _norm_name(adm_player)
    if not target or not pname:
        return 0
    target_toks = _player_tokens(player)
    pt = _player_tokens(adm_player)
    last = target.split()[-1] if target else ""
    hint = _norm_name(team_hint or "")
    team = _norm_name(adm_team or "")
    team_ok = (not hint) or (hint in team)

    if pname == target:
        return 100 + (10 if team_ok else 0)
    if len(target_toks) >= 2 and (target in pname or pname in target):
        return 80 + (10 if team_ok else 0)
    if last and last in pname.split():
        overlap = len(target_toks & pt)
        if overlap >= 2:
            return 60 + 10 * overlap + (10 if team_ok else 0)
        if overlap == 1 and team_ok and hint:
            return 45
        return 0
    return 0


def _load_scrape_payload(book: str) -> dict[str, Any]:
    if book == BOOK_ADMIRAL:
        return load_admiralbet_lines()
    if book == BOOK_BETATHOME:
        return load_betathome_lines()
    if book in ROTO_BOOKS:
        payload = load_rotowire_lines()
        return {
            "lines": lines_for_book(book, payload),
            "fetched_at": payload.get("fetched_at"),
            "events": [],
            "summary": payload.get("summary") or {},
        }
    return {"lines": [], "fetched_at": None}


def _scrape_has_points(book: str) -> bool:
    payload = _load_scrape_payload(book)
    return any(
        str(r.get("market") or "") in ("Points", "Ukupno Poena", "Ukupno poena")
        for r in (payload.get("lines") or [])
    )


def _books_on_board(board: dict[str, Any] | None) -> list[str]:
    """Book slugs present on one board (OddsPapi or screenshot / Bet365 RapidAPI)."""
    if not board:
        return []
    books = board_books(board) if board.get("source") == "oddspapi" else []
    if books:
        return list(books)
    found: set[str] = set()
    for b in board.get("books") or []:
        found.add(str(b))
    for p in iter_board_players(board):
        found.update(str(b) for b in (p.get("odds_by_book") or {}))
        found.update(str(b) for b in (p.get("ou_by_book") or {}))
    if not found and board.get("source"):
        # Legacy / RapidAPI bet365 boards often only expose `odds`, not odds_by_book keys
        if board.get("source") in ("bet365 screenshots", "bet365 rapidapi", "screenshot"):
            found.add(BOOK_BET365)
        elif board.get("source"):
            found.add(BOOK_BET365)
    return sorted(found)


def available_compare_books(
    board: dict[str, Any] | None = None,
    *,
    include_admiral: bool = True,
    include_scrapes: bool | None = None,
) -> list[str]:
    """Books for Market cut pickers.

    Unions the active board with OddsPapi multi-book props when that snapshot
    exists — so Compare against still lists 1xBet / Superbet even if the active
    board is Bet365-only (RapidAPI backup / screenshots). Stake, 22bet, and
    1x2online are left out of Market cut.
    """
    board = board or load_props_board()
    books = [b for b in _books_on_board(board) if b not in MARKET_CUT_SKIP]

    # Supplemental OddsPapi catalog (may be stale vs active bet365 board)
    if board.get("source") != "oddspapi":
        op = load_oddspapi_board()
        if _board_player_count(op) > 0:
            for b in _books_on_board(op):
                if b not in books and b not in MARKET_CUT_SKIP:
                    books.append(b)

    want_scrapes = include_admiral if include_scrapes is None else include_scrapes
    if want_scrapes:
        for slug in EXTERNAL_BOOKS:
            if _scrape_has_points(slug) and slug not in books:
                books.append(slug)
    return [b for b in books if b not in MARKET_CUT_SKIP]


def _match_player_on_board(
    board: dict[str, Any],
    name: str,
    hint: str | None,
) -> dict[str, Any] | None:
    matched = None
    best = 0
    for p in iter_board_players(board):
        score = _name_match_score(
            name, p.get("player") or "", p.get("team_hint"), hint
        )
        if score > best:
            best = score
            matched = p
    return matched if matched is not None and best > 0 else None


def _quotes_for_book_any_board(
    player: dict[str, Any],
    book: str,
    *,
    supplemental_board: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Quotes for `book` on this player, falling back to OddsPapi board by name."""
    direct = _quotes_for_book_on_player(player, book)
    if direct:
        return direct
    if not supplemental_board or book in EXTERNAL_BOOKS:
        return []
    matched = _match_player_on_board(
        supplemental_board,
        player.get("player") or "",
        player.get("team_hint"),
    )
    if matched is None:
        return []
    return _quotes_for_book_on_player(matched, book)


def _quotes_for_book_on_player(player: dict[str, Any], book: str) -> list[dict[str, Any]]:
    """Line-level Over/Under quotes for one book on one board player."""
    by_line: dict[str, dict[str, Any]] = {}

    ou = (player.get("ou_by_book") or {}).get(book) or {}
    for lk, cell in ou.items():
        if not isinstance(cell, dict):
            continue
        try:
            line = float(lk)
        except (TypeError, ValueError):
            continue
        key = _line_key(line)
        by_line[key] = {
            "line": line,
            "milestone": cell.get("milestone") or _line_to_milestone(line),
            "over": float(cell["over"]) if cell.get("over") is not None else None,
            "under": float(cell["under"]) if cell.get("under") is not None else None,
            "has_real_under": bool(cell.get("has_real_under") or cell.get("under") is not None),
        }

    by_book = player.get("odds_by_book") or {}
    odds = by_book.get(book) or {}
    unders = (player.get("under_by_book") or {}).get(book) or {}
    # Legacy screenshot boards only store a single `odds` map (always bet365).
    # Multi-book OddsPapi boards must not fall back — that mislabeled other
    # books' ladders as the primary book and leaked non-primary players.
    if not odds and not by_book and book == BOOK_BET365 and player.get("odds"):
        odds = player.get("odds") or {}
    for ms, over in odds.items():
        line = _milestone_to_line(str(ms))
        if line is None:
            continue
        key = _line_key(line)
        cell = by_line.get(key) or {
            "line": line,
            "milestone": str(ms),
            "over": None,
            "under": None,
            "has_real_under": False,
        }
        if over is not None and cell["over"] is None:
            cell["over"] = float(over)
        if cell.get("milestone") is None:
            cell["milestone"] = str(ms)
        u = unders.get(ms)
        if u is not None:
            cell["under"] = float(u)
            cell["has_real_under"] = True
        by_line[key] = cell

    for ms, u in unders.items():
        line = _milestone_to_line(str(ms))
        if line is None:
            continue
        key = _line_key(line)
        cell = by_line.get(key) or {
            "line": line,
            "milestone": str(ms),
            "over": None,
            "under": None,
            "has_real_under": False,
        }
        if u is not None:
            cell["under"] = float(u)
            cell["has_real_under"] = True
        by_line[key] = cell

    return sorted(
        [
            q
            for q in by_line.values()
            if q.get("over") is not None or q.get("under") is not None
        ],
        key=lambda q: float(q["line"]),
    )


def _scrape_points_index(book: str) -> list[dict[str, Any]]:
    payload = _load_scrape_payload(book)
    events_by_id: dict[str, dict[str, Any]] = {}
    for ev in payload.get("events") or []:
        eid = str(ev.get("event_id") or "")
        if eid:
            events_by_id[eid] = ev
    out = []
    for r in payload.get("lines") or []:
        if str(r.get("market") or "") not in ("Points", "Ukupno Poena", "Ukupno poena"):
            continue
        try:
            line = float(r["line"])
        except (TypeError, ValueError, KeyError):
            continue
        ev = events_by_id.get(str(r.get("event_id") or "")) or {}
        event_name = r.get("event_name") or ev.get("event_name") or ev.get("text")
        tip = r.get("start_time") or ev.get("start_time")
        aligned = align_line(
            event=event_name,
            team=r.get("team"),
            player=r.get("player"),
            tip=tip,
        )
        # Only today's official fixture. A blank Bet-at-home card still resolves
        # through the club name; yesterday and tomorrow do not.
        if aligned is None:
            continue
        out.append(
            {
                "book": book,
                "player": aligned["player"],
                "team": aligned["team"],
                "event": aligned["event"],
                "tip_off": aligned["tip_off"],
                "line": line,
                "milestone": _line_to_milestone(line),
                "over": float(r["over_odds"]) if r.get("over_odds") is not None else None,
                "under": float(r["under_odds"]) if r.get("under_odds") is not None else None,
                "has_real_under": r.get("under_odds") is not None,
                "margin": r.get("margin"),
                "fetched_at": payload.get("fetched_at"),
            }
        )
    return out


def _admiral_points_index() -> list[dict[str, Any]]:
    """Back-compat alias."""
    return _scrape_points_index(BOOK_ADMIRAL)


def _best_scrape_quote(
    player: str,
    line: float,
    scrape_index: list[dict[str, Any]],
    team_hint: str | None,
    *,
    close_tol: float,
) -> tuple[dict[str, Any] | None, str]:
    """Best scrape quote for player near `line` → (quote, exact|close|far|none)."""
    scored: list[tuple[int, float, dict[str, Any]]] = []
    for r in scrape_index:
        score = _name_match_score(player, r.get("player") or "", r.get("team"), team_hint)
        if score <= 0:
            continue
        try:
            diff = abs(float(r["line"]) - float(line))
        except (TypeError, ValueError, KeyError):
            continue
        scored.append((score, diff, r))
    if not scored:
        return None, "none"
    scored.sort(key=lambda t: (-t[0], t[1]))
    _best_score, best_diff, best = scored[0]
    if best_diff < 1e-6:
        return best, "exact"
    if best_diff <= float(close_tol) + 1e-9:
        return best, "close"
    return best, "far"


def _best_admiral_quote(
    player: str,
    line: float,
    adm_index: list[dict[str, Any]],
    team_hint: str | None,
    *,
    close_tol: float,
) -> tuple[dict[str, Any] | None, str]:
    return _best_scrape_quote(player, line, adm_index, team_hint, close_tol=close_tol)


def _nearest_other_quote(
    primary_line: float,
    other_quotes: list[dict[str, Any]],
    *,
    close_tol: float,
) -> tuple[dict[str, Any] | None, str]:
    if not other_quotes:
        return None, "none"
    ranked = sorted(
        other_quotes,
        key=lambda q: abs(float(q["line"]) - float(primary_line)),
    )
    best = ranked[0]
    diff = abs(float(best["line"]) - float(primary_line))
    if diff < 1e-6:
        return best, "exact"
    if diff <= float(close_tol) + 1e-9:
        return best, "close"
    return best, "far"


def build_comparison(
    *,
    board: dict[str, Any] | None = None,
    primary_book: str | None = None,
    compare_books: list[str] | None = None,
    close_tol: float = DEFAULT_CLOSE_LINE_TOL,
    margin: float = DEFAULT_B365_MARGIN,
    include_admiral: bool = True,
    # Legacy aliases
    bet365_board: dict[str, Any] | None = None,
    admiral_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Compare primary_book vs other books on same / close Points lines.

    Emits one row per (player × primary line × other book) with Over/Under gaps.
    """
    _ = admiral_payload  # optional override unused — always load live admiral index
    board = board or bet365_board or load_props_board()
    books_on_board = available_compare_books(board, include_admiral=False)
    all_books = available_compare_books(board, include_admiral=include_admiral)

    # When active board is Bet365-only, still resolve 1xBet/Superbet/… from OddsPapi.
    supplemental = None
    if board.get("source") != "oddspapi":
        op = load_oddspapi_board()
        if _board_player_count(op) > 0:
            supplemental = op

    primary = primary_book or (
        BOOK_BET365 if BOOK_BET365 in all_books else (all_books[0] if all_books else BOOK_BET365)
    )
    others = [
        b
        for b in (compare_books if compare_books is not None else all_books)
        if b and b != primary
    ]
    if not others:
        others = [b for b in all_books if b != primary]

    scrape_needed = {
        b for b in [primary, *others] if b in EXTERNAL_BOOKS
    }
    scrape_indexes: dict[str, list[dict[str, Any]]] = {
        b: _scrape_points_index(b) for b in scrape_needed
    }
    adm_meta = load_admiralbet_lines() if BOOK_ADMIRAL in scrape_needed else {}
    bah_meta = load_betathome_lines() if BOOK_BETATHOME in scrape_needed else {}
    roto_meta = load_rotowire_lines() if any(b in ROTO_BOOKS for b in scrape_needed) else {}

    rows: list[dict[str, Any]] = []
    games = board.get("games") or []
    events = [g.get("event") for g in games if g.get("event")]

    def _emit_pair(
        *,
        name: str,
        hint: str | None,
        event: str,
        tip_off: Any,
        pq: dict[str, Any],
        other: str,
        oq: dict[str, Any],
        tier: str,
    ) -> None:
        p_line = float(pq["line"])
        p_over = pq.get("over")
        p_under = pq.get("under")
        p_real_u = bool(pq.get("has_real_under") and p_under is not None)
        synth = (
            synth_under_from_over(p_over, margin)
            if p_over is not None and not p_real_u
            else {}
        )
        synth_u = synth.get("under_odds") if synth else None
        primary_under_for_gap = p_under if p_real_u else synth_u
        o_line = float(oq["line"])
        o_over = oq.get("over")
        o_under = oq.get("under")
        o_real_u = bool(oq.get("has_real_under") and o_under is not None)
        line_diff = round(o_line - p_line, 1)

        over_gap = under_gap = None
        if tier in ("exact", "close") and p_over is not None and o_over is not None:
            over_gap = round(float(p_over) - float(o_over), 3)
        if (
            tier in ("exact", "close")
            and primary_under_for_gap is not None
            and o_under is not None
        ):
            under_gap = round(float(o_under) - float(primary_under_for_gap), 3)

        if tier == "exact":
            flag = flag_over_gap(over_gap)
        elif tier == "close":
            base = flag_over_gap(over_gap)
            flag = f"close line · {base}" if base else "close line"
        else:
            flag = ""

        scrape_side = primary if primary in EXTERNAL_BOOKS else (
            other if other in EXTERNAL_BOOKS else None
        )
        rows.append(
            {
                "event": event,
                "tip_off": tip_off,
                "player": name,
                "team_hint": hint,
                "primary_book": primary,
                "other_book": other,
                "milestone": pq.get("milestone") or oq.get("milestone"),
                "primary_line": p_line,
                "other_line": o_line,
                "line_diff": line_diff,
                "match_tier": tier,
                "exact_match": tier == "exact",
                "primary_over": p_over,
                "primary_under": p_under,
                "primary_under_real": p_real_u,
                "primary_synth_under": synth_u,
                "primary_under_used": primary_under_for_gap,
                "other_over": o_over,
                "other_under": o_under,
                "other_under_real": o_real_u,
                "over_gap": over_gap,
                "under_gap": under_gap,
                "flag": flag,
                "margin": margin,
                "primary_margin": pq.get("margin"),
                "other_margin": oq.get("margin"),
                "adm_team": (pq.get("team") if primary == scrape_side else oq.get("team"))
                if scrape_side
                else None,
                "adm_player": (pq.get("player") if primary == scrape_side else oq.get("player"))
                if scrape_side
                else None,
                "line": p_line,
                "b365_over": p_over if primary == BOOK_BET365 else None,
                "adm_over": o_over if other == BOOK_ADMIRAL else (
                    p_over if primary == BOOK_ADMIRAL else None
                ),
                "adm_under": o_under if other == BOOK_ADMIRAL else (
                    p_under if primary == BOOK_ADMIRAL else None
                ),
                "adm_line": o_line if other == BOOK_ADMIRAL else (
                    p_line if primary == BOOK_ADMIRAL else None
                ),
            }
        )

    def _match_board_player(name: str, hint: str | None):
        return _match_player_on_board(board, name, hint)

    if primary in EXTERNAL_BOOKS:
        # Anchor on a local scrape or Rotowire book; match each line to the others.
        for aq in scrape_indexes.get(primary) or []:
            name = aq.get("player") or ""
            hint = aq.get("team")
            matched_p = _match_board_player(name, hint)
            # The scrape line belongs to its own fixture. Do not relabel it with
            # a leftover board game from the previous round.
            event = aq.get("event") or ((matched_p.get("event") or "") if matched_p else "")
            tip_off = aq.get("tip_off") or (matched_p.get("tip_off") if matched_p else None)
            pq = {
                "line": aq["line"],
                "milestone": aq.get("milestone"),
                "over": aq.get("over"),
                "under": aq.get("under"),
                "has_real_under": aq.get("has_real_under"),
                "margin": aq.get("margin"),
                "team": aq.get("team"),
                "player": aq.get("player"),
            }
            for other in others:
                if other == primary:
                    continue
                if other in EXTERNAL_BOOKS:
                    oq, tier = _best_scrape_quote(
                        name,
                        float(pq["line"]),
                        scrape_indexes.get(other) or [],
                        hint,
                        close_tol=close_tol,
                    )
                else:
                    anchor = matched_p or {"player": name, "team_hint": hint}
                    quotes = _quotes_for_book_any_board(
                        anchor,
                        other,
                        supplemental_board=supplemental,
                    )
                    if not quotes and supplemental is not None and matched_p is None:
                        mp = _match_player_on_board(supplemental, name, hint)
                        if mp is not None:
                            quotes = _quotes_for_book_on_player(mp, other)
                    oq, tier = _nearest_other_quote(
                        float(pq["line"]),
                        quotes,
                        close_tol=close_tol,
                    )
                if oq is None or tier == "none":
                    continue
                _emit_pair(
                    name=name,
                    hint=hint,
                    event=event,
                    tip_off=tip_off,
                    pq=pq,
                    other=other,
                    oq=oq,
                    tier=tier,
                )
    else:
        for p in iter_board_players(board):
            name = p.get("player") or ""
            hint = p.get("team_hint")
            event = p.get("event") or ""
            tip_off = p.get("tip_off")
            primary_quotes = _quotes_for_book_any_board(
                p, primary, supplemental_board=supplemental
            )
            if not primary_quotes:
                continue

            other_quote_maps: dict[str, list[dict[str, Any]]] = {}
            for b in others:
                if b in EXTERNAL_BOOKS:
                    continue
                other_quote_maps[b] = _quotes_for_book_any_board(
                    p, b, supplemental_board=supplemental
                )

            for pq in primary_quotes:
                for other in others:
                    if other in EXTERNAL_BOOKS:
                        oq, tier = _best_scrape_quote(
                            name,
                            float(pq["line"]),
                            scrape_indexes.get(other) or [],
                            hint,
                            close_tol=close_tol,
                        )
                    else:
                        oq, tier = _nearest_other_quote(
                            float(pq["line"]),
                            other_quote_maps.get(other) or [],
                            close_tol=close_tol,
                        )
                    if oq is None or tier == "none":
                        continue
                    _emit_pair(
                        name=name,
                        hint=hint,
                        event=event,
                        tip_off=tip_off,
                        pq=pq,
                        other=other,
                        oq=oq,
                        tier=tier,
                    )

    exact_rows = [r for r in rows if r.get("match_tier") == "exact"]
    close_rows = [r for r in rows if r.get("match_tier") == "close"]
    far_rows = [r for r in rows if r.get("match_tier") == "far"]

    by_over = sorted(
        [r for r in exact_rows if r["over_gap"] is not None],
        key=lambda r: r["over_gap"],
    )
    by_under = sorted(
        [r for r in exact_rows if r["under_gap"] is not None],
        key=lambda r: abs(r["under_gap"]),
        reverse=True,
    )

    players_in = board_player_summary(board, primary_book=primary)
    board_path = active_board_path(board)
    board_mtime = None
    try:
        if board_path and board_path.exists():
            board_mtime = board_path.stat().st_mtime
    except OSError:
        board_mtime = None

    payload = {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "board_source": board.get("source") or "screenshot",
        "board_books": books_on_board,
        "primary_book": primary,
        "compare_books": others,
        "include_admiral": include_admiral,
        "bet365_events": events,
        "bet365_board_mtime": board_mtime,
        "board_path": str(board_path) if board_path else None,
        "admiral_fetched_at": adm_meta.get("fetched_at"),
        "betathome_fetched_at": bah_meta.get("fetched_at"),
        "rotowire_fetched_at": roto_meta.get("fetched_at"),
        "betathome_open_points": int(
            ((bah_meta or load_betathome_lines()).get("summary") or {}).get("points") or 0
        ),
        "slate_day": slate_local_date().isoformat(),
        "name_style": "euroleague-v1",
        "oddspapi_fetched_at": board.get("fetched_at") if board.get("source") == "oddspapi" else None,
        "b365_margin_assumed": margin,
        "close_line_tol": close_tol,
        "method": {
            "exact": "Same Points line on primary vs other book",
            "close": f"|other_line − primary_line| ≤ {close_tol}",
            "over_gap": "primary_over − other_over (negative = primary shorter)",
            "under_gap": "other_under − primary_under (real Under, else synth from margin)",
            "synth_under": "1/O + 1/U = 1 + margin when primary has no real Under",
        },
        "summary": {
            "games": len(games) or (1 if board.get("players") else 0),
            "input_players": len(players_in),
            "compare_rows": len(rows),
            "exact_half_line_matches": len(exact_rows),
            "close_line_matches": len(close_rows),
            "far_nearest": len(far_rows),
            "books": all_books,
            "primary_book": primary,
            "compare_books": others,
        },
        "input_players": players_in,
        "biggest_over_gaps": by_over[:20],
        "biggest_under_gaps": by_under[:20],
        "exact_matches": exact_rows,
        "close_matches": close_rows,
        "far_nearest": far_rows,
        "all_rows": rows,
    }
    return payload


def save_comparison(
    path: Path | None = None,
    *,
    primary_book: str | None = None,
    compare_books: list[str] | None = None,
    margin: float = DEFAULT_B365_MARGIN,
    close_tol: float = DEFAULT_CLOSE_LINE_TOL,
    include_admiral: bool = True,
) -> dict[str, Any]:
    path = path or COMPARE_PATH
    payload = build_comparison(
        primary_book=primary_book,
        compare_books=compare_books,
        margin=margin,
        close_tol=close_tol,
        include_admiral=include_admiral,
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        payload["saved_path"] = str(path)
    except OSError as exc:
        payload["saved_path"] = None
        payload["save_error"] = str(exc)
    return payload


def load_comparison(path: Path | None = None) -> dict[str, Any] | None:
    path = path or COMPARE_PATH
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def comparison_cache_is_fresh(
    payload: dict[str, Any] | None,
    *,
    margin: float,
    close_tol: float,
    primary_book: str | None = None,
    compare_books: list[str] | None = None,
) -> bool:
    if not payload:
        return False
    if str(payload.get("slate_day") or "") != slate_local_date().isoformat():
        return False
    if payload.get("name_style") != "euroleague-v1":
        return False
    if abs(float(payload.get("b365_margin_assumed") or 0) - margin) > 1e-6:
        return False
    if abs(float(payload.get("close_line_tol") or 0) - close_tol) > 1e-6:
        return False
    if primary_book and (payload.get("primary_book") or "") != primary_book:
        return False
    if compare_books is not None:
        cached = list(payload.get("compare_books") or [])
        if cached != list(compare_books):
            return False
    adm = load_admiralbet_lines()
    if (payload.get("admiral_fetched_at") or None) != (adm.get("fetched_at") or None):
        return False
    roto = load_rotowire_lines()
    if (payload.get("rotowire_fetched_at") or None) != (roto.get("fetched_at") or None):
        return False
    bah = load_betathome_lines()
    if (payload.get("betathome_fetched_at") or None) != (bah.get("fetched_at") or None):
        return False
    live_bah_points = int((bah.get("summary") or {}).get("points") or 0)
    cached_bah_points = payload.get("betathome_open_points")
    if cached_bah_points is None or int(cached_bah_points) != live_bah_points:
        return False
    board = load_props_board()
    if (payload.get("oddspapi_fetched_at") or None) != (
        board.get("fetched_at") if board.get("source") == "oddspapi" else None
    ):
        if board.get("source") == "oddspapi" or payload.get("oddspapi_fetched_at"):
            return False
    board_path = active_board_path(board)
    if board_path and board_path.exists():
        cached_mtime = payload.get("bet365_board_mtime")
        try:
            mtime = board_path.stat().st_mtime
        except OSError:
            mtime = None
        if cached_mtime is None or mtime is None or abs(float(cached_mtime) - float(mtime)) > 1e-3:
            return False
    summ = payload.get("summary") or {}
    if (
        int(summ.get("exact_half_line_matches") or 0) == 0
        and int(summ.get("close_line_matches") or 0) == 0
        and int(summ.get("input_players") or 0) > 0
    ):
        return False
    return True


def comparison_table_df(
    payload: dict[str, Any] | None = None,
    *,
    exact_only: bool = True,
    tier: str | None = None,
    other_book: str | None = None,
):
    """Return a pandas DataFrame for st.dataframe (exact/close/far/all)."""
    import pandas as pd

    payload = payload or load_comparison() or build_comparison()
    if tier is None:
        tier = "exact" if exact_only else "all"
    key = {
        "exact": "exact_matches",
        "close": "close_matches",
        "far": "far_nearest",
        "all": "all_rows",
    }.get(tier, "all_rows")
    rows = list(payload.get(key) or [])
    today = slate_local_date()
    rows = [
        r
        for r in rows
        if (tip_local_date(r.get("tip_off")) in (None, today))
    ]
    if other_book:
        rows = [r for r in rows if r.get("other_book") == other_book]
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    primary = payload.get("primary_book") or "primary"
    rename = {
        "primary_over": f"{primary}_over",
        "primary_under": f"{primary}_under",
        "primary_synth_under": f"{primary}_synth_under",
        "primary_under_used": f"{primary}_under_used",
        "over_gap": f"over_gap ({primary}-other)",
        "under_gap": "under_gap (otherU-primaryU)",
        "primary_line": "line",
    }
    cols = [
        "flag",
        "match_tier",
        "event",
        "player",
        "team_hint",
        "milestone",
        "primary_line",
        "other_book",
        "other_line",
        "line_diff",
        "primary_over",
        "other_over",
        "over_gap",
        "primary_under",
        "primary_synth_under",
        "primary_under_used",
        "other_under",
        "under_gap",
        "primary_margin",
        "other_margin",
        "primary_under_real",
        "other_under_real",
        "adm_team",
    ]
    cols = [c for c in cols if c in df.columns]
    out = df[cols].copy()
    for c in out.columns:
        if c in (
            "primary_line",
            "other_line",
            "line_diff",
            "primary_over",
            "other_over",
            "over_gap",
            "primary_under",
            "primary_synth_under",
            "primary_under_used",
            "other_under",
            "under_gap",
        ):
            out[c] = pd.to_numeric(out[c], errors="coerce").round(3)
    for c in ("primary_margin", "other_margin"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").round(4)
    out = out.rename(columns=rename)
    gap_col = f"over_gap ({primary}-other)"
    if gap_col in out.columns:
        out["_gap_sort"] = out[gap_col].fillna(0.0)
        out = out.sort_values(by=["_gap_sort"], ascending=True).drop(columns=["_gap_sort"])
    return out.reset_index(drop=True)


def decorate_flags(df):
    """Emoji flags for Streamlit (no Styler backgrounds)."""
    if df is None or df.empty or "flag" not in df.columns:
        return df
    out = df.copy()

    def _label(v: object) -> str:
        s = str(v or "")
        if not s:
            return ""
        if "MASSIVE" in s:
            return f"🔴 {s}"
        if s == "undercut" or s.endswith("· undercut"):
            return f"🟠 {s}"
        if "primary longer" in s or "B365 longer" in s:
            return f"🟢 {s}"
        if s.startswith("close line"):
            return f"🟡 {s}"
        if s == "close":
            return "close"
        return s

    out["flag"] = out["flag"].map(_label)
    return out


def style_gap_table(df):
    return decorate_flags(df)


# ---------------------------------------------------------------------------
# Odd H2H — two-book Over/Under arb scanner
# ---------------------------------------------------------------------------

DEFAULT_H2H_MIN_ODDS_SUM = 4.0


def stake_split(
    total_stake: float,
    over_odds: float,
    under_odds: float,
) -> dict[str, float | None]:
    """
    Split total bankroll so Over and Under pay the same.

    stake_O = T * (1/O) / (1/O + 1/U)
    stake_U = T * (1/U) / (1/O + 1/U)
    payout  = T / (1/O + 1/U)
    profit  = payout − T   (positive when 1/O + 1/U < 1)
    """
    try:
        o = float(over_odds)
        u = float(under_odds)
        t = float(total_stake)
    except (TypeError, ValueError):
        return {
            "stake_over": None,
            "stake_under": None,
            "payout": None,
            "profit": None,
            "roi_pct": None,
            "implied_sum": None,
        }
    if o <= 1.0 or u <= 1.0 or t <= 0:
        return {
            "stake_over": None,
            "stake_under": None,
            "payout": None,
            "profit": None,
            "roi_pct": None,
            "implied_sum": None,
        }
    io, iu = 1.0 / o, 1.0 / u
    s = io + iu
    payout = t / s
    stake_o = t * io / s
    stake_u = t * iu / s
    profit = payout - t
    return {
        "stake_over": round(stake_o, 2),
        "stake_under": round(stake_u, 2),
        "payout": round(payout, 2),
        "profit": round(profit, 2),
        "roi_pct": round(100.0 * profit / t, 2),
        "implied_sum": round(s, 4),
    }


def _book_quote_rows(
    board: dict[str, Any],
    book: str,
) -> list[dict[str, Any]]:
    """Flatten Points Over/Under quotes for one book (board or local scrape)."""
    rows: list[dict[str, Any]] = []
    if book in EXTERNAL_BOOKS:
        board_players = iter_board_players(board)
        for q in _scrape_points_index(book):
            name = q.get("player") or ""
            hint = q.get("team")
            event = ""
            tip_off = None
            best_score = 0
            for p in board_players:
                score = _name_match_score(
                    name, p.get("player") or "", p.get("team_hint"), hint
                )
                if score > best_score:
                    best_score = score
                    event = p.get("event") or ""
                    tip_off = p.get("tip_off")
            rows.append(
                {
                    "book": book,
                    "player": name,
                    "team_hint": hint,
                    "event": event if best_score > 0 else "",
                    "tip_off": tip_off if best_score > 0 else None,
                    "line": float(q["line"]),
                    "milestone": q.get("milestone"),
                    "over": q.get("over"),
                    "under": q.get("under"),
                    "has_real_under": bool(q.get("has_real_under")),
                }
            )
        return rows

    def _append_from(src_board: dict[str, Any]) -> int:
        n = 0
        for p in iter_board_players(src_board):
            for q in _quotes_for_book_on_player(p, book):
                rows.append(
                    {
                        "book": book,
                        "player": p.get("player") or "",
                        "team_hint": p.get("team_hint"),
                        "event": p.get("event") or "",
                        "tip_off": p.get("tip_off"),
                        "line": float(q["line"]),
                        "milestone": q.get("milestone"),
                        "over": q.get("over"),
                        "under": q.get("under"),
                        "has_real_under": bool(q.get("has_real_under")),
                    }
                )
                n += 1
        return n

    if _append_from(board) == 0 and board.get("source") != "oddspapi":
        op = load_oddspapi_board()
        if _board_player_count(op) > 0:
            _append_from(op)
    return rows


def _best_cross_book_quote(
    player: str,
    line: float,
    team_hint: str | None,
    other_rows: list[dict[str, Any]],
    *,
    close_tol: float,
) -> tuple[dict[str, Any] | None, str]:
    """Nearest same-player quote on the other book within close_tol (or far)."""
    scored: list[tuple[int, float, dict[str, Any]]] = []
    for r in other_rows:
        score = _name_match_score(
            player, r.get("player") or "", r.get("team_hint"), team_hint
        )
        if score <= 0:
            continue
        try:
            diff = abs(float(r["line"]) - float(line))
        except (TypeError, ValueError, KeyError):
            continue
        scored.append((score, diff, r))
    if not scored:
        return None, "none"
    scored.sort(key=lambda t: (-t[0], t[1]))
    _score, best_diff, best = scored[0]
    if best_diff < 1e-6:
        return best, "exact"
    if best_diff <= float(close_tol) + 1e-9:
        return best, "close"
    return best, "far"


def build_odds_h2h(
    *,
    board: dict[str, Any] | None = None,
    book_a: str,
    book_b: str,
    close_tol: float = DEFAULT_CLOSE_LINE_TOL,
    min_odds_sum: float = DEFAULT_H2H_MIN_ODDS_SUM,
    total_stake: float = 100.0,
    exact_or_close_only: bool = True,
) -> dict[str, Any]:
    """
    Scan two books for same/close Points lines and pick the best Over@one + Under@other
    combo (highest O+U). Rows with O+U ≥ min_odds_sum are kept; stake_split sizes the bankroll.

    True arb when implied_sum = 1/O + 1/U < 1 (guaranteed profit if both sides settle).
    """
    if not book_a or not book_b or book_a == book_b:
        return {
            "book_a": book_a,
            "book_b": book_b,
            "rows": [],
            "summary": {"pairs": 0, "arbs": 0, "error": "pick_two_distinct_books"},
        }

    board = board or load_props_board()
    rows_a = _book_quote_rows(board, book_a)
    rows_b = _book_quote_rows(board, book_b)

    # Deduplicate pairs: key = (norm_name, round(line_a,1), round(line_b,1), direction)
    seen: set[tuple] = set()
    out_rows: list[dict[str, Any]] = []

    def _consider(qa: dict[str, Any], qb: dict[str, Any], tier: str) -> None:
        if exact_or_close_only and tier not in ("exact", "close"):
            return
        combos: list[tuple[float, float, str, str, str, str]] = []
        # Over on A, Under on B
        if qa.get("over") is not None and qb.get("under") is not None:
            combos.append(
                (
                    float(qa["over"]),
                    float(qb["under"]),
                    book_a,
                    "over",
                    book_b,
                    "under",
                )
            )
        # Over on B, Under on A
        if qb.get("over") is not None and qa.get("under") is not None:
            combos.append(
                (
                    float(qb["over"]),
                    float(qa["under"]),
                    book_b,
                    "over",
                    book_a,
                    "under",
                )
            )
        if not combos:
            return
        # Highest combined odds
        combos.sort(key=lambda c: c[0] + c[1], reverse=True)
        o_odds, u_odds, o_book, _o_side, u_book, _u_side = combos[0]
        odds_sum = o_odds + u_odds
        if odds_sum + 1e-9 < float(min_odds_sum):
            return

        name = qa.get("player") or qb.get("player") or ""
        line_a = float(qa["line"])
        line_b = float(qb["line"])
        dedupe = (
            _norm_name(name),
            round(line_a, 1),
            round(line_b, 1),
            o_book,
            u_book,
        )
        if dedupe in seen:
            return
        seen.add(dedupe)

        stakes = stake_split(total_stake, o_odds, u_odds)
        implied = stakes.get("implied_sum")
        is_arb = implied is not None and float(implied) < 1.0 - 1e-9

        out_rows.append(
            {
                "event": qa.get("event") or qb.get("event") or "",
                "player": name,
                "team_hint": qa.get("team_hint") or qb.get("team_hint"),
                "match_tier": tier,
                "line_a": line_a,
                "line_b": line_b,
                "line_diff": round(line_b - line_a, 1),
                "milestone_a": qa.get("milestone"),
                "milestone_b": qb.get("milestone"),
                "over_book": o_book,
                "over_odds": o_odds,
                "under_book": u_book,
                "under_odds": u_odds,
                "odds_sum": round(odds_sum, 3),
                "implied_sum": implied,
                "is_arb": is_arb,
                "total_stake": float(total_stake),
                "stake_over": stakes.get("stake_over"),
                "stake_under": stakes.get("stake_under"),
                "payout": stakes.get("payout"),
                "profit": stakes.get("profit"),
                "roi_pct": stakes.get("roi_pct"),
                "book_a": book_a,
                "book_b": book_b,
                "a_over": qa.get("over"),
                "a_under": qa.get("under"),
                "b_over": qb.get("over"),
                "b_under": qb.get("under"),
            }
        )

    # Anchor on A, match into B
    for qa in rows_a:
        qb, tier = _best_cross_book_quote(
            qa.get("player") or "",
            float(qa["line"]),
            qa.get("team_hint"),
            rows_b,
            close_tol=close_tol,
        )
        if qb is None or tier == "none":
            continue
        _consider(qa, qb, tier)

    # Also anchor on B quotes that may not have been nearest from A's side
    # (e.g. B has extra lines). Skip if already covered via dedupe.
    for qb in rows_b:
        qa, tier = _best_cross_book_quote(
            qb.get("player") or "",
            float(qb["line"]),
            qb.get("team_hint"),
            rows_a,
            close_tol=close_tol,
        )
        if qa is None or tier == "none":
            continue
        _consider(qa, qb, tier)

    out_rows.sort(
        key=lambda r: (
            0 if r.get("is_arb") else 1,
            -(r.get("profit") or -1e9),
            -(r.get("odds_sum") or 0),
        )
    )

    arbs = [r for r in out_rows if r.get("is_arb")]
    return {
        "book_a": book_a,
        "book_b": book_b,
        "close_tol": close_tol,
        "min_odds_sum": min_odds_sum,
        "total_stake": total_stake,
        "rows": out_rows,
        "arb_rows": arbs,
        "summary": {
            "quotes_a": len(rows_a),
            "quotes_b": len(rows_b),
            "pairs": len(out_rows),
            "arbs": len(arbs),
            "exact": sum(1 for r in out_rows if r.get("match_tier") == "exact"),
            "close": sum(1 for r in out_rows if r.get("match_tier") == "close"),
        },
    }


def odds_h2h_table_df(
    payload: dict[str, Any] | None,
    *,
    arbs_only: bool = False,
):
    """DataFrame for Odd H2H Streamlit table."""
    import pandas as pd

    if not payload:
        return pd.DataFrame()
    rows = payload.get("arb_rows") if arbs_only else payload.get("rows")
    rows = rows or []
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    cols = [
        "is_arb",
        "match_tier",
        "event",
        "player",
        "team_hint",
        "line_a",
        "line_b",
        "line_diff",
        "over_book",
        "over_odds",
        "under_book",
        "under_odds",
        "odds_sum",
        "implied_sum",
        "stake_over",
        "stake_under",
        "payout",
        "profit",
        "roi_pct",
        "total_stake",
    ]
    cols = [c for c in cols if c in df.columns]
    out = df[cols].copy()
    for c in (
        "line_a",
        "line_b",
        "line_diff",
        "over_odds",
        "under_odds",
        "odds_sum",
        "implied_sum",
        "stake_over",
        "stake_under",
        "payout",
        "profit",
        "roi_pct",
    ):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").round(3)
    return out.reset_index(drop=True)


if __name__ == "__main__":
    payload = save_comparison()
    print(f"Wrote {COMPARE_PATH}")
    print("summary", payload["summary"])
    print("primary", payload.get("primary_book"), "vs", payload.get("compare_books"))
    print("\nBiggest primary-shorter Overs (exact):")
    for r in payload["biggest_over_gaps"][:12]:
        print(
            f"  {r['over_gap']:+.3f}  {r['player']:22} L{r['primary_line']} "
            f"{r['primary_book']} O={r['primary_over']}  "
            f"{r['other_book']} L{r['other_line']} O={r['other_over']} U={r['other_under']}"
        )
