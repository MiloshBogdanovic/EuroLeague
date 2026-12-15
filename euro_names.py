"""
Map bookmaker team and player strings onto the EuroLeague schedule and game logs.

The schedule (`hometeam` / `awayteam`) and the log name (`LAST, FIRST`) are the
names the rest of the app uses. OddsPapi and the scrapes keep their own spellings
until this layer rewrites a row for Market cut.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from euro_utils import DATA_DIR

SLATE_TZ = ZoneInfo("Europe/Belgrade")
SEASON = 2026

# Book spellings that do not appear as a whole word in the official club name.
# Codes match schedule homecode / awaycode and the player-log Team column.
_ALIAS_PHRASES: dict[str, tuple[str, ...]] = {
    "TEL": ("maccabi",),
    "HTA": ("hapoel",),
    "ZAL": ("zalgiris",),
    "IST": ("anadolu", "efes"),
    "PAR": ("partizan",),
    "ULK": ("fenerbahce", "fener"),
    "VIR": ("virtus",),
    "ASV": ("asvel", "villeurbanne"),
    "PAM": ("valencia",),
    "DUB": ("dubai",),
    "MAD": ("real madrid",),
    "MUN": ("bayern",),
    "PRS": ("paris",),
    "OLY": ("olympiacos", "olympiakos"),
    "PAN": ("panathinaikos",),
    "RED": ("crvena", "zvezda", "red star"),
    "BAR": ("barcelona",),
    "BAS": ("baskonia",),
    "BES": ("besiktas",),
    "MIL": ("olimpia", "armani"),
}


def slate_local_date(now: datetime | None = None) -> date:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(SLATE_TZ).date()


def _norm(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("'", "").replace("-", " ").replace(".", " ")
    text = re.sub(r"\b(jr|sr|iii|ii|iv)\b", " ", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(value: object) -> list[str]:
    """Words plus glued initials so 'T.J.' matches the log name TJ."""
    parts = _norm(value).split()
    words = [t for t in parts if len(t) > 1]
    letters = [t for t in parts if len(t) == 1]
    if len(letters) >= 2:
        words.append("".join(letters))
    return words


@dataclass(frozen=True)
class Fixture:
    day: date
    home: str
    away: str
    home_code: str
    away_code: str
    tip_iso: str

    @property
    def label(self) -> str:
        return f"{self.day.isoformat()} · {self.home} vs {self.away}"

    def team_name(self, code: str) -> str:
        if code == self.home_code:
            return self.home
        if code == self.away_code:
            return self.away
        return ""


@dataclass(frozen=True)
class PlayerRec:
    api_name: str
    team_code: str
    last: tuple[str, ...]
    first: tuple[str, ...]


def _tip_iso(day: date, start: str) -> str:
    raw = (start or "").strip()
    try:
        hour_s, minute_s = raw.split(":", 1)
        clock = time(int(hour_s), int(minute_s))
    except (TypeError, ValueError):
        clock = time(12, 0)
    local = datetime.combine(day, clock, tzinfo=SLATE_TZ)
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_day(value: object) -> date | None:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


@lru_cache(maxsize=1)
def _catalog() -> tuple[tuple[Fixture, ...], dict[str, str], tuple[PlayerRec, ...]]:
    schedule_path = DATA_DIR / f"schedule_E{SEASON}.csv"
    logs_path = DATA_DIR / f"player_game_logs_{SEASON}.csv"
    fixtures: list[Fixture] = []
    names: dict[str, str] = {}
    if schedule_path.exists():
        with schedule_path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                day = _parse_day(row.get("date_parsed"))
                if day is None:
                    continue
                home_code = str(row.get("homecode") or "").strip().upper()
                away_code = str(row.get("awaycode") or "").strip().upper()
                home = str(row.get("hometeam") or "").strip()
                away = str(row.get("awayteam") or "").strip()
                if not home_code or not away_code or not home or not away:
                    continue
                names.setdefault(home_code, home)
                names.setdefault(away_code, away)
                fixtures.append(
                    Fixture(
                        day=day,
                        home=home,
                        away=away,
                        home_code=home_code,
                        away_code=away_code,
                        tip_iso=_tip_iso(day, str(row.get("startime") or "")),
                    )
                )
    players: list[PlayerRec] = []
    seen: set[tuple[str, str]] = set()
    if logs_path.exists():
        with logs_path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                api = str(row.get("Player") or "").strip()
                code = str(row.get("Team") or "").strip().upper()
                if not api or not code or (api, code) in seen:
                    continue
                seen.add((api, code))
                if "," in api:
                    last_raw, first_raw = api.split(",", 1)
                else:
                    parts = api.split()
                    last_raw = parts[-1] if parts else ""
                    first_raw = " ".join(parts[:-1])
                players.append(
                    PlayerRec(
                        api_name=api,
                        team_code=code,
                        last=tuple(_tokens(last_raw)),
                        first=tuple(_tokens(first_raw)),
                    )
                )
    return tuple(fixtures), names, tuple(players)


def clubs_in_text(*parts: object) -> list[str]:
    blob = " ".join(_norm(p) for p in parts if p)
    if not blob:
        return []
    found: list[str] = []
    for code, phrases in _ALIAS_PHRASES.items():
        if any(phrase in blob for phrase in phrases):
            found.append(code)
    return found


def fixture_for_clubs(codes: list[str], *, day: date | None = None) -> Fixture | None:
    """Official game for these clubs on `day` (default today). Other dates are skipped."""
    target = day or slate_local_date()
    wanted = [c for c in codes if c]
    if not wanted:
        return None
    fixtures, _, _ = _catalog()
    for fx in fixtures:
        if fx.day != target:
            continue
        pair = {fx.home_code, fx.away_code}
        if len(wanted) == 1 and wanted[0] in pair:
            return fx
        if len(wanted) >= 2 and set(wanted) == pair:
            return fx
    return None


def fixture_from_text(*parts: object, day: date | None = None) -> Fixture | None:
    codes = clubs_in_text(*parts)
    if len(codes) >= 2:
        for i, left in enumerate(codes):
            for right in codes[i + 1 :]:
                fx = fixture_for_clubs([left, right], day=day)
                if fx is not None:
                    return fx
        return None
    if len(codes) == 1:
        return fixture_for_clubs(codes, day=day)
    return None


def todays_event_labels(day: date | None = None) -> list[str]:
    target = day or slate_local_date()
    fixtures, _, _ = _catalog()
    return [fx.label for fx in fixtures if fx.day == target]


def official_player(name: object, team_code: str | None = None) -> str:
    """EuroLeague log name (`LAST, FIRST`) when the book string matches a roster name."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    book = set(_tokens(raw))
    if not book:
        return raw
    _, _, players = _catalog()
    pool = [p for p in players if not team_code or p.team_code == team_code]
    if team_code and not pool:
        pool = list(players)

    best: tuple[int, str] | None = None
    for rec in pool:
        if not rec.last or not set(rec.last) <= book:
            continue
        score = 50 + 10 * len(rec.last)
        if rec.first and set(rec.first) <= book:
            score += 40 + 5 * len(rec.first)
        elif rec.first and any(
            ft.startswith(bt) or bt.startswith(ft)
            for ft in rec.first
            for bt in book
            if min(len(ft), len(bt)) >= 2
        ):
            score += 15
        elif sum(1 for other in pool if other.last == rec.last) == 1:
            # One roster player with this surname (Chukwuma Julian Okeke → OKEKE, CHUMA).
            score += 10
        else:
            continue
        if team_code and rec.team_code == team_code:
            score += 25
        if best is None or score > best[0]:
            best = (score, rec.api_name)
    return best[1] if best else raw


def official_team(team_code: str) -> str:
    _, names, _ = _catalog()
    return names.get(team_code, "")


def align_line(
    *,
    event: object = None,
    team: object = None,
    player: object = None,
    tip: object = None,
    day: date | None = None,
) -> dict[str, str] | None:
    """Rewrite one quote onto today's official fixture, or return None.

    None means the quote belongs to another day (or no club could be tied to
    today's schedule). Callers should leave those rows out of Market cut.
    """
    _ = tip
    target = day or slate_local_date()
    fx = fixture_from_text(event, team, day=target)
    if fx is None:
        return None
    codes = clubs_in_text(team)
    team_code = codes[0] if codes and codes[0] in (fx.home_code, fx.away_code) else ""
    if not team_code and len(clubs_in_text(event)) == 1:
        team_code = clubs_in_text(event)[0]
    team_name = fx.team_name(team_code) if team_code else (str(team or "").strip())
    return {
        "event": fx.label,
        "tip_off": fx.tip_iso,
        "team": team_name or str(team or "").strip(),
        "team_code": team_code,
        "player": official_player(player, team_code or None),
    }
