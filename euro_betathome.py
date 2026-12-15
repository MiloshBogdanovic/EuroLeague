"""
Bet-at-home EuroLeague player Points O/U scrape.

OddsPapi's bookmaker catalog does not include bet-at-home, and a live
EuroLeague basketball fixture does not return that book either. The sportsbook
lives in the sports2 iframe and feeds player markets over WAMP
(`wss://sportsapiem.bet-at-home.com/v2`).

We open each still-upcoming event's `/players` page on sports2, capture the
Players market-group INITIAL_DUMP, and write `data/betathome_lines.json` for
Market cut (book slug `betathome`). Finished fixtures are dropped on scrape
and again on load so last-round closing lines never stay on the board.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from euro_utils import DATA_DIR

LINES_PATH = DATA_DIR / "betathome_lines.json"
CAPTURE_PATH = DATA_DIR / "betathome_capture.json"

BOOK_SLUG = "betathome"

TOURNAMENT_ID = "305883765867769856"
TOURNAMENT_URL = (
    "https://sports2.bet-at-home.com/en/tournament-location/"
    f"basketball/8/europe/67/euroleague-2026-2027/{TOURNAMENT_ID}"
)

MARKET_MAP = {
    "Player Score Over/Under": "Points",
    "Player Assists Over/Under": "Assists",
    "Player Rebounds Over/Under": "TotalRebounds",
}

POINTS_TYPES = {"Player Score Over/Under"}

# sports2 card times are Europe/Belgrade (CET/CEST), e.g. "Today 17:00" = 16:00Z in winter.
LOCAL_TZ = ZoneInfo("Europe/Belgrade")
# Keep a fixture until this long after tip-off, then treat the card as last round.
FINISHED_GRACE = timedelta(hours=3)

_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_REL_RE = re.compile(r"\b(today|tomorrow|yesterday)\b", re.I)


def is_streamlit_cloud() -> bool:
    home = Path.home().as_posix()
    return home.startswith("/home/appuser") or bool(os.environ.get("STREAMLIT_SHARING_MODE"))


def playwright_ready() -> tuple[bool, str]:
    if is_streamlit_cloud():
        return False, "Bet-at-home scrape is local-only (not available on Streamlit Cloud)."
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False, "Playwright not installed. Locally: pip install playwright && playwright install chromium"
    return True, ""


def _players_url(event_path_or_url: str) -> str:
    """Normalize an event href to the sports2 `/players` page."""
    raw = (event_path_or_url or "").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        raw = "https://sports2.bet-at-home.com" + raw
    raw = raw.split("?")[0].rstrip("/")
    # strip trailing /main|/players|/all
    raw = re.sub(r"/(main|players|all|bet-builder)$", "", raw, flags=re.I)
    return raw + "/players"


def _event_id_from_url(url: str) -> str | None:
    m = re.search(r"/(\d{15,})(?:/|$)", url or "")
    return m.group(1) if m else None


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_fetched_at(value: object) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return _as_utc(dt)


def parse_event_kickoff(text: str, *, anchor: datetime | None = None) -> datetime | None:
    """Parse a sports2 card label into UTC.

    Examples: ``Today 17:00``, ``Tomorrow 20:30``, ``15/12 18:00``.
    ``Today`` / ``Tomorrow`` are relative to ``anchor`` (the scrape time).
    """
    raw = text or ""
    rel = _REL_RE.search(raw)
    dm = _DATE_RE.search(raw)
    tm = _TIME_RE.search(raw)
    if not rel and not dm:
        return None
    anchor_utc = _as_utc(anchor) or datetime.now(timezone.utc)
    local_anchor = anchor_utc.astimezone(LOCAL_TZ)
    hour, minute = (int(tm.group(1)), int(tm.group(2))) if tm else (0, 0)
    if rel:
        word = rel.group(1).lower()
        day = local_anchor.date()
        if word == "tomorrow":
            day += timedelta(days=1)
        elif word == "yesterday":
            day -= timedelta(days=1)
    else:
        day_n = int(dm.group(1))
        month_n = int(dm.group(2))
        year_raw = dm.group(3)
        if year_raw:
            year_n = int(year_raw)
            if year_n < 100:
                year_n += 2000
        else:
            year_n = local_anchor.year
        try:
            probe = datetime(year_n, month_n, day_n, tzinfo=LOCAL_TZ)
        except ValueError:
            return None
        if probe.date() < local_anchor.date() - timedelta(days=200):
            year_n += 1
        day = datetime(year_n, month_n, day_n).date()
    try:
        local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=LOCAL_TZ)
    except ValueError:
        return None
    return local.astimezone(timezone.utc)


def kickoff_still_open(kickoff: datetime | None, *, now: datetime | None = None) -> bool:
    """True when tip-off is still ahead or inside the short post-tip grace window."""
    kick = _as_utc(kickoff)
    if kick is None:
        return False
    current = _as_utc(now) or datetime.now(timezone.utc)
    return kick >= current - FINISHED_GRACE


def parse_players_dump(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn a Players INITIAL_DUMP `records` list into line rows."""
    markets: dict[str, dict[str, Any]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    offers: dict[str, float] = {}
    relations: list[tuple[str, str]] = []
    match_name = ""
    match_id = None

    for r in records or []:
        t = r.get("_type")
        if t == "MATCH":
            match_name = str(r.get("name") or r.get("shortName") or "")
            match_id = r.get("id")
        elif t == "MARKET":
            markets[str(r.get("id"))] = r
        elif t == "OUTCOME":
            outcomes[str(r.get("id"))] = r
        elif t == "BETTING_OFFER":
            oid = str(r.get("outcomeId") or "")
            odds = r.get("odds")
            if oid and odds is not None and r.get("isAvailable", True):
                try:
                    offers[oid] = float(odds)
                except (TypeError, ValueError):
                    pass
        elif t == "MARKET_OUTCOME_RELATION":
            mid = str(r.get("marketId") or "")
            oid = str(r.get("outcomeId") or "")
            if mid and oid:
                relations.append((mid, oid))

    by_key: dict[tuple[str, str, float], dict[str, Any]] = {}
    for mid, oid in relations:
        market = markets.get(mid)
        outcome = outcomes.get(oid)
        if not market or not outcome:
            continue
        btype = str(market.get("bettingTypeName") or outcome.get("typeName") or "")
        market_col = MARKET_MAP.get(btype)
        if not market_col:
            continue
        try:
            line = float(market.get("paramFloat1") if market.get("paramFloat1") is not None else outcome.get("paramFloat1"))
        except (TypeError, ValueError):
            continue
        player = (
            str(outcome.get("paramParticipantName1") or "").strip()
            or str(outcome.get("shortParamParticipantName1") or "").strip()
        )
        if not player:
            # Fallback: "Name Score Over/Under…" on market
            m = re.match(
                r"^(.+?)\s+(?:Score|Assists|Rebounds)\s+Over/Under",
                str(market.get("name") or ""),
                re.I,
            )
            player = (m.group(1).strip() if m else "")
        if not player:
            continue
        team = str(outcome.get("paramParentParticipantName1") or "").strip() or None
        side = str(outcome.get("headerName") or outcome.get("headerNameKey") or "").strip().lower()
        odds = offers.get(oid)
        if odds is None:
            continue
        key = (_norm_player(player), market_col, line)
        cell = by_key.setdefault(
            key,
            {
                "player": player,
                "team": team,
                "event_id": match_id,
                "event_name": match_name,
                "line": line,
                "under_odds": None,
                "over_odds": None,
                "market": market_col,
                "source": "wamp",
            },
        )
        if team and not cell.get("team"):
            cell["team"] = team
        if side.startswith("over"):
            cell["over_odds"] = odds
        elif side.startswith("under"):
            cell["under_odds"] = odds

    return [
        row
        for row in by_key.values()
        if row.get("line") is not None
        and (row.get("over_odds") is not None or row.get("under_odds") is not None)
    ]


def _norm_player(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def parse_players_dom_text(text: str, *, event_id: str | None = None) -> list[dict[str, Any]]:
    """Fallback parser for visible Players-tab copy."""
    rows: list[dict[str, Any]] = []
    # "Name Score Over/Under, Whole Match" then Over / Point|Assist|Rebound / Under / line / over / under
    pat = re.compile(
        r"(?P<player>[A-Za-zÀ-ÿ.'\-]+(?:\s+[A-Za-zÀ-ÿ.'\-]+){0,4})\s+"
        r"(?P<stat>Score|Assists|Rebounds)\s+Over/Under,\s*Whole Match\s+"
        r"Over\s+(?:Point|Assist|Rebound)\s+Under\s+"
        r"(?P<line>\d+(?:\.\d+)?)\s+"
        r"(?P<over>\d+(?:\.\d+)?)\s+"
        r"(?P<under>\d+(?:\.\d+)?)",
        re.I,
    )
    stat_map = {"score": "Points", "assists": "Assists", "rebounds": "TotalRebounds"}
    seen: set[tuple[str, str, float]] = set()
    for m in pat.finditer(text or ""):
        player = m.group("player").strip()
        market = stat_map[m.group("stat").lower()]
        line = float(m.group("line"))
        key = (_norm_player(player), market, line)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "player": player,
                "team": None,
                "event_id": event_id,
                "event_name": None,
                "line": line,
                "over_odds": float(m.group("over")),
                "under_odds": float(m.group("under")),
                "market": market,
                "source": "dom",
            }
        )
    return rows


def save_lines_payload(
    rows: list[dict[str, Any]],
    *,
    source: str = "playwright",
    events: list[dict[str, Any]] | None = None,
) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    clean: list[dict[str, Any]] = []
    by_market: dict[str, int] = {}
    for r in rows:
        player = (r.get("player") or "").strip()
        if not player or r.get("line") is None:
            continue
        market = str(r.get("market") or "Points")
        row = {
            "player": player,
            "team": (r.get("team") or "").strip() or None,
            "event_id": r.get("event_id"),
            "event_name": r.get("event_name"),
            "line": float(r["line"]),
            "under_odds": float(r["under_odds"]) if r.get("under_odds") is not None else None,
            "over_odds": float(r["over_odds"]) if r.get("over_odds") is not None else None,
            "market": market,
            "source": r.get("source") or source,
            "start_time": r.get("start_time"),
        }
        clean.append(row)
        by_market[market] = by_market.get(market, 0) + 1

    if not clean:
        if LINES_PATH.exists():
            raise RuntimeError("Bet-at-home scrape returned 0 rows; left previous file untouched.")
        raise RuntimeError("Bet-at-home scrape returned 0 rows.")

    payload = {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "competition": "Euroleague",
        "source": source,
        "url": TOURNAMENT_URL,
        "tournament_id": TOURNAMENT_ID,
        "events": events or [],
        "summary": {
            "row_count": len(clean),
            "by_market": by_market,
            "points": by_market.get("Points", 0),
            "events": len(events or []),
        },
        "lines": clean,
    }
    LINES_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    CAPTURE_PATH.write_text(
        json.dumps({**payload, "dom_lines": clean}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return LINES_PATH


def _kickoff_for_event(
    event: dict[str, Any],
    *,
    anchor: datetime | None,
) -> datetime | None:
    stored = parse_fetched_at(event.get("start_time"))
    if stored is not None:
        return stored
    return parse_event_kickoff(str(event.get("text") or event.get("event_name") or ""), anchor=anchor)


def _open_lines(
    rows: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    anchor: datetime | None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Drop lines whose fixture has already finished.

    A line with no kickoff is kept only when the snapshot itself is fresh
    (same local day as ``now``). Older undated dumps are last-round leftovers.
    """
    current = _as_utc(now) or datetime.now(timezone.utc)
    by_id: dict[str, datetime | None] = {}
    for ev in events or []:
        eid = str(ev.get("event_id") or "")
        if eid:
            by_id[eid] = _kickoff_for_event(ev, anchor=anchor)

    snapshot_is_fresh = False
    if anchor is not None:
        snapshot_is_fresh = anchor.astimezone(LOCAL_TZ).date() == current.astimezone(LOCAL_TZ).date()

    kept: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        eid = str(row.get("event_id") or "")
        kick = parse_fetched_at(row.get("start_time"))
        if kick is None and eid in by_id:
            kick = by_id[eid]
        if kick is None:
            if snapshot_is_fresh:
                kept.append(row)
            else:
                dropped += 1
            continue
        if kickoff_still_open(kick, now=current):
            kept.append(row)
        else:
            dropped += 1
    return kept, dropped


def load_betathome_lines() -> dict[str, Any]:
    for path in (LINES_PATH, CAPTURE_PATH):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rows = list(data.get("lines") or data.get("dom_lines") or [])
        events = list(data.get("events") or [])
        anchor = parse_fetched_at(data.get("fetched_at"))
        open_rows, dropped = _open_lines(rows, events, anchor=anchor)
        by_market: dict[str, int] = {}
        for r in open_rows:
            m = str(r.get("market") or "Points")
            by_market[m] = by_market.get(m, 0) + 1
        return {
            "fetched_at": data.get("fetched_at"),
            "source": data.get("source") or "file",
            "summary": {
                "row_count": len(open_rows),
                "by_market": by_market,
                "points": by_market.get("Points", 0),
                "dropped_finished": dropped,
                "stored_rows": len(rows),
            },
            "lines": open_rows,
            "events": events,
            "path": str(path),
        }
    return {
        "fetched_at": None,
        "source": None,
        "summary": {"row_count": 0, "by_market": {}, "dropped_finished": 0},
        "lines": [],
        "events": [],
        "path": None,
    }


def _extract_dump_from_wamp(payload: str) -> list[dict[str, Any]] | None:
    """Parse a WAMP RESULT frame that carries INITIAL_DUMP records."""
    try:
        data = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, list) or len(data) < 5:
        return None
    # CALL RESULT: [50, requestId, details, args, kwargs]
    body = data[4] if isinstance(data[4], dict) else None
    if not isinstance(body, dict):
        return None
    if body.get("messageType") != "INITIAL_DUMP":
        return None
    records = body.get("records")
    if not isinstance(records, list) or not records:
        return None
    # Prefer dumps that include player score markets
    if not any(
        str(r.get("bettingTypeName") or "") in POINTS_TYPES
        or str(r.get("typeName") or "") in POINTS_TYPES
        for r in records
        if isinstance(r, dict)
    ):
        # Still accept if MARKET names look like player score
        if not any(
            isinstance(r, dict)
            and r.get("_type") == "MARKET"
            and re.search(r"Score\s+Over/Under", str(r.get("name") or ""), re.I)
            for r in records
        ):
            return None
    return [r for r in records if isinstance(r, dict)]


async def fetch_player_points_async(
    wait_ms: int = 12000,
    *,
    max_events: int | None = None,
) -> dict[str, Any]:
    ok, reason = playwright_ready()
    if not ok:
        return {
            "saved_to": None,
            "error": reason,
            "summary": {"row_count": 0, "by_market": {}},
            "lines": [],
        }

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        return {
            "saved_to": None,
            "error": f"Playwright import failed: {exc}",
            "summary": {"row_count": 0, "by_market": {}},
            "lines": [],
        }

    steps: list[str] = []
    all_rows: list[dict[str, Any]] = []
    event_metas: list[dict[str, Any]] = []

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            return {
                "saved_to": None,
                "error": (
                    f"Playwright browser missing ({exc}). "
                    "Locally run: python -m playwright install chromium"
                ),
                "summary": {"row_count": 0, "by_market": {}},
                "lines": [],
            }

        context = await browser.new_context(
            locale="en-GB",
            viewport={"width": 1500, "height": 1100},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        dumps: list[list[dict[str, Any]]] = []

        def on_websocket(ws) -> None:
            if "sportsapiem" not in (ws.url or ""):
                return

            def on_frame(payload: str) -> None:
                recs = _extract_dump_from_wamp(payload)
                if recs:
                    dumps.append(recs)

            ws.on("framereceived", on_frame)

        page.on("websocket", on_websocket)

        try:
            await page.goto(TOURNAMENT_URL, wait_until="domcontentloaded", timeout=120000)
            await page.wait_for_timeout(max(wait_ms // 2, 5000))
            steps.append("goto_tournament")

            links = await page.evaluate(
                """() => {
                  const seen = new Set();
                  const out = [];
                  for (const a of document.querySelectorAll('a[href*="/event/"]')) {
                    let href = a.href || '';
                    if (!href) continue;
                    href = href.split('?')[0].replace(/\\/(main|players|all)$/i, '');
                    if (seen.has(href)) continue;
                    seen.add(href);
                    const text = (a.innerText || '').replace(/\\s+/g, ' ').trim();
                    out.push({href, text: text.slice(0, 120)});
                  }
                  return out;
                }"""
            )
            # Prefer real match titles over bare market-count links
            events: list[dict[str, str]] = []
            seen_ids: set[str] = set()
            for L in links or []:
                href = str(L.get("href") or "")
                eid = _event_id_from_url(href)
                if not eid or eid in seen_ids:
                    continue
                text = str(L.get("text") or "")
                if text.isdigit():
                    continue
                seen_ids.add(eid)
                events.append({"href": href, "text": text, "event_id": eid})

            scrape_now = datetime.now(timezone.utc)
            upcoming: list[dict[str, str]] = []
            skipped_finished = 0
            for ev in events:
                kick = parse_event_kickoff(str(ev.get("text") or ""), anchor=scrape_now)
                if kick is not None and not kickoff_still_open(kick, now=scrape_now):
                    skipped_finished += 1
                    continue
                if kick is not None:
                    ev["start_time"] = kick.strftime("%Y-%m-%dT%H:%M:%SZ")
                upcoming.append(ev)
            events = upcoming
            if max_events is not None:
                events = events[: max(0, int(max_events))]
            steps.append(f"events_{len(events)}")
            if skipped_finished:
                steps.append(f"skip_finished_{skipped_finished}")

            if not events:
                await browser.close()
                if skipped_finished:
                    return {
                        "saved_to": None,
                        "error": (
                            "Bet-at-home tournament page only listed fixtures that "
                            "have already tipped off. Nothing saved."
                        ),
                        "steps": steps,
                        "summary": {"row_count": 0, "by_market": {}, "dropped_finished": skipped_finished},
                        "lines": [],
                    }
                return {
                    "saved_to": None,
                    "error": "No Euroleague event links found on bet-at-home tournament page.",
                    "steps": steps,
                    "summary": {"row_count": 0, "by_market": {}},
                    "lines": [],
                }

            for ev in events:
                dumps.clear()
                players_url = _players_url(ev["href"])
                eid = ev["event_id"]
                try:
                    await page.goto(players_url, wait_until="domcontentloaded", timeout=90000)
                except Exception as exc:  # noqa: BLE001
                    steps.append(f"goto_fail_{eid}:{exc}")
                    continue

                # Wait for Players dump or DOM text
                deadline = max(wait_ms, 8000)
                got = False
                for _ in range(max(1, deadline // 500)):
                    if dumps:
                        got = True
                        break
                    body = await page.evaluate(
                        "() => (document.body && document.body.innerText) || ''"
                    )
                    if re.search(r"Score\s+Over/Under,\s*Whole Match", body or "", re.I):
                        got = True
                        break
                    await page.wait_for_timeout(500)

                event_rows: list[dict[str, Any]] = []
                if dumps:
                    # use the largest dump (full players set)
                    dumps.sort(key=len, reverse=True)
                    event_rows = parse_players_dump(dumps[0])
                    steps.append(f"wamp_{eid}_{len(event_rows)}")
                if not event_rows:
                    body = await page.evaluate(
                        "() => (document.body && document.body.innerText) || ''"
                    )
                    event_rows = parse_players_dom_text(body, event_id=eid)
                    for r in event_rows:
                        r["event_name"] = ev.get("text") or r.get("event_name")
                    steps.append(f"dom_{eid}_{len(event_rows)}")

                points_n = sum(1 for r in event_rows if r.get("market") == "Points")
                start_time = ev.get("start_time")
                event_metas.append(
                    {
                        "event_id": eid,
                        "url": players_url,
                        "text": ev.get("text"),
                        "start_time": start_time,
                        "rows": len(event_rows),
                        "points": points_n,
                    }
                )
                if start_time:
                    for r in event_rows:
                        r["start_time"] = start_time
                all_rows.extend(event_rows)

        finally:
            await browser.close()

    if not all_rows:
        return {
            "saved_to": None,
            "error": f"Bet-at-home scrape returned 0 player rows. steps={steps}",
            "steps": steps,
            "summary": {"row_count": 0, "by_market": {}},
            "lines": [],
        }

    try:
        path = save_lines_payload(all_rows, source="playwright", events=event_metas)
    except RuntimeError as exc:
        return {
            "saved_to": None,
            "error": str(exc),
            "steps": steps,
            "summary": {"row_count": 0, "by_market": {}},
            "lines": [],
        }

    points = sum(1 for r in all_rows if r.get("market") == "Points")
    by_market: dict[str, int] = {}
    for r in all_rows:
        m = str(r.get("market") or "Points")
        by_market[m] = by_market.get(m, 0) + 1

    return {
        "ok": True,
        "saved_to": str(path),
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "steps": steps,
        "summary": {
            "row_count": len(all_rows),
            "by_market": by_market,
            "points": points,
            "events": len(event_metas),
        },
        "lines": all_rows,
    }


def fetch_player_points(
    wait_ms: int = 12000,
    *,
    max_events: int | None = None,
) -> dict[str, Any]:
    """Sync wrapper for Streamlit / CLI."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        raise RuntimeError("Event loop running; use fetch_player_points_async")
    return asyncio.run(fetch_player_points_async(wait_ms=wait_ms, max_events=max_events))


if __name__ == "__main__":
    result = fetch_player_points()
    print(
        json.dumps(
            {
                k: result.get(k)
                for k in ("ok", "error", "saved_to", "fetched_at", "summary", "steps")
            },
            indent=2,
        )
    )
    if result.get("lines"):
        pts = [r for r in result["lines"] if r.get("market") == "Points"]
        print("sample points:", pts[:3])
