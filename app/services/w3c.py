import logging
import os
import urllib.parse
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import requests

from app.core.exceptions import ExternalServiceError, NotFoundError, W3CThrottledError
from app.models.enums import Race
from app.models.w3c_ladder_match import W3CLadderMatchCreate
from app.models.w3c_stats import W3CStatsCreate

if TYPE_CHECKING:
    from app.services.settings import SettingsService

logger = logging.getLogger(__name__)

# Seconds a w3champions call can hold the thread before it fails.
REQUEST_TIMEOUT = 10

# The w3champions API base, used when neither the setting nor the environment names one.
DEFAULT_BASE_URL = "https://website-backend.w3champions.com/api"

# What the admin reads when w3champions turns the sync away.
THROTTLED_MESSAGE = "W3Champions throttled the sync, try again in a few minutes"

# Matches per match search call, the largest page w3champions serves.
MATCH_PAGE_SIZE = 100

# The oldest w3champions season the match walk may step down to. The search
# needs a season id and w3champions publishes no season dates, so a window
# that reaches into an older season is walked, not looked up. The walk stops
# as soon as it sees a match older than the window, so this is the floor for
# a window the walk never reaches, not the usual depth.
WALK_FLOOR = 19

# One connection pool for every w3champions call, so a sync pays no new TCP handshake.
_session = requests.Session()


def _by_start_time(
    rows: dict[str, list[W3CLadderMatchCreate]],
) -> list[W3CLadderMatchCreate]:
    """Every parsed row of every page, oldest first."""
    return sorted(
        (row for match_rows in rows.values() for row in match_rows),
        key=lambda row: row.start_time,
    )


def _is_throttled(response: requests.Response) -> bool:
    """W3Champions turns a burst away with 429, or with 503 and a Retry-After."""
    if response.status_code == 429:
        return True
    return response.status_code == 503 and "Retry-After" in response.headers


class W3CService:
    def __init__(
        self,
        settings_app_service: "SettingsService | None" = None,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self.settings_app_service = settings_app_service
        # A caller that answers a chat message waits less than a sync job
        self.timeout = timeout

    def _setting(self, key: str) -> str | None:
        """A settings value, or None when the row is absent."""
        if not self.settings_app_service:
            return None
        try:
            return self.settings_app_service.get_by_key(key).value
        except NotFoundError:
            return None

    def base_url(self) -> str:
        """The w3champions API base: the setting, then the environment, then the default."""
        url = self._setting("w3c_url") or os.getenv("W3C_URL") or DEFAULT_BASE_URL
        # Configuration written before the base URL split stored the players endpoint.
        return url.rstrip("/").removesuffix("/players")

    def latest_season(self) -> int:
        """The newest season w3champions lists."""
        seasons = self.send_request(url=f"{self.base_url()}/ladder/seasons")
        return max(int(season["id"]) for season in seasons)

    def current_season(self) -> int:
        """The configured season, or the newest one w3champions lists."""
        season = self._setting("current_w3c_season")
        return int(season) if season else self.latest_season()

    def validate_player(self, bnet_name: str) -> bool:
        """
        Validate that a player exists on W3Champions.
        Uses the /players endpoint which is simpler and doesn't require season info.
        Returns True if player exists, False otherwise.
        """
        try:
            result = self.send_request(
                url=f"{self.base_url()}/players/{urllib.parse.quote(bnet_name)}",
            )
            # If we get a successful response, the player exists
            return result is not None
        except Exception as e:
            logger.debug(f"Player validation failed for {bnet_name}: {e!s}")
            return False

    def knows_player(self, bnet_name: str) -> bool | None:
        """Whether W3Champions knows this battle tag: True on 200, False on 404.

        Any other answer is no answer, None: a timeout, a network error, a
        throttle or another status. It never raises for those.
        """
        url = f"{self.base_url()}/players/{urllib.parse.quote(bnet_name, safe='')}"
        try:
            # A redirect is no answer, so only a plain 404 refuses a player
            response = _session.get(url, timeout=self.timeout, allow_redirects=False)
        except requests.exceptions.RequestException as error:
            logger.info(f"W3Champions gave no answer about {bnet_name}: {error!s}")
            return None
        if response.status_code == 404:
            logger.info(f"W3Champions does not know {bnet_name}")
        return {200: True, 404: False}.get(response.status_code)

    def participated_seasons(self, bnet_name: str) -> list[int]:
        """The W3C seasons the player took part in on the main gateway."""
        found = self.send_request(
            url=f"{self.base_url()}/players/{urllib.parse.quote(bnet_name)}"
        )
        if not isinstance(found, dict):
            return []
        return sorted(
            {
                int(season["id"])
                for season in found.get("participatedInSeasons") or []
                if isinstance(season, dict) and season.get("id") is not None
            }
        )

    def country(self, bnet_name: str) -> str | None:
        """The flag w3champions shows for this player: the one the player picked,
        else the country w3champions places them in."""
        found = self.send_request(
            url=f"{self.base_url()}/personal-settings/{urllib.parse.quote(bnet_name)}"
        )
        if not isinstance(found, dict):
            return None
        return found.get("countryCode") or found.get("location") or None

    def get_player_stats(
        self, bnet_name: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        season_to_fetch = (
            season_override if season_override is not None else self.current_season()
        )

        param = {"gateWay": 20, "season": season_to_fetch}
        result = self.send_request(
            url=f"{self.base_url()}/players/{urllib.parse.quote(bnet_name)}/game-mode-stats",
            params=param,
        )
        if not result:
            # A season the player did not play is an empty answer, not a failure
            logger.debug(f"no stats found for player {bnet_name} on w3c")
            return []
        stats: list[W3CStatsCreate] = []
        for gmode_stats in result:
            if gmode_stats.get("gameMode") and gmode_stats.get("gameMode") == 1:
                stats.append(
                    W3CStatsCreate(
                        wc3_season=gmode_stats.get("season"),
                        wins=gmode_stats.get("wins"),
                        losses=gmode_stats.get("losses"),
                        games=gmode_stats.get("games"),
                        mmr=gmode_stats.get("mmr"),
                        winrate=gmode_stats.get("winrate"),
                        race=self.get_race_enum(gmode_stats.get("race")),
                        league=gmode_stats.get("leagueOrder"),
                    )
                )
        return stats

    def get_player_matches(
        self, battle_tag: str, seasons: Sequence[tuple[int, datetime]]
    ) -> tuple[list[W3CLadderMatchCreate], dict[int, bool]]:
        """The matches of these w3champions seasons, each read from its own `since`.

        Answers the matches, and per season whether it was read to its end. A
        throttle carries what was read before it on the refusal it raises.
        """
        rows: dict[str, list[W3CLadderMatchCreate]] = {}
        complete: dict[int, bool] = {}
        for season, since in seasons:
            try:
                complete[season] = self._page_season(battle_tag, season, since, rows)[1]
            except W3CThrottledError as refusal:
                # The seasons already read are worth keeping, so they ride out
                # with the refusal. The season it cut short names none.
                refusal.fetched = (_by_start_time(rows), complete)
                raise
        return _by_start_time(rows), complete

    def walk_player_matches(
        self,
        battle_tag: str,
        season: int,
        since: datetime,
        floor: int = WALK_FLOOR,
    ) -> tuple[list[W3CLadderMatchCreate], dict[int, bool]]:
        """Every 1v1 match this player started at or after `since`.

        Pages the season newest first and steps down a season at a time until
        a page older than `since` is seen, or `floor` is reached. This is the
        first read of a window, which has no stored match to name the
        w3champions seasons it sits in.

        `floor` is what stops a window whose matches the walk never finds. A
        window that names its own start is stopped by `since` long before it,
        so a lower floor costs nothing on a window inside stored history.
        """
        rows: dict[str, list[W3CLadderMatchCreate]] = {}
        complete: dict[int, bool] = {}
        for current in range(season, min(floor, season) - 1, -1):
            if current < 0:
                break
            older, complete[current] = self._page_season(
                battle_tag, current, since, rows
            )
            # A season with no match says nothing about the ones below it, so
            # only a page older than `since` ends the walk before the cap
            if older:
                break
        return _by_start_time(rows), complete

    def _page_season(
        self,
        battle_tag: str,
        season: int,
        since: datetime,
        rows: dict[str, list[W3CLadderMatchCreate]],
    ) -> tuple[bool, bool]:
        """Page one season into `rows`. Answers whether a match older than
        `since` was seen, and whether the season was read that far or to its end.

        Matches are keyed by their w3champions id, so a match that arrives at
        the head between two calls cannot land twice.
        """
        offset = 0
        while True:
            body = self.send_request(
                url=f"{self.base_url()}/matches/search",
                params={
                    "playerId": battle_tag,
                    "gateway": 20,
                    "gameMode": 1,
                    "season": season,
                    "pageSize": MATCH_PAGE_SIZE,
                    "offset": offset,
                },
            )
            page = (body or {}).get("matches") or []
            if not page:
                return False, True
            oldest = None
            for match in page:
                parsed = self.parse_match(match)
                if not parsed:
                    continue
                rows[match["id"]] = parsed
                start = parsed[0].start_time
                oldest = start if oldest is None else min(oldest, start)
            if oldest is not None and oldest < since:
                return True, True
            if len(page) < MATCH_PAGE_SIZE:
                return False, True
            offset += len(page)

    def parse_match(self, match: dict[str, Any]) -> list[W3CLadderMatchCreate]:
        """One row per player of a 1v1 match. Anything else answers nothing.

        Each side keeps both races: the one selected, which is what the
        league scores by, and the one played, which resolves a random pick.
        """
        players = [
            team["players"][0]
            for team in match.get("teams") or []
            if team.get("players")
        ]
        if len(players) != 2:
            return []
        start_time = datetime.fromisoformat(match["startTime"]).astimezone(UTC)
        return [
            W3CLadderMatchCreate(
                battleTag=player["battleTag"],
                w3c_match_id=match["id"],
                wc3_season=match["season"],
                start_time=start_time,
                duration_s=match["durationInSeconds"],
                map_name=match.get("mapName"),
                race=self.get_race_enum(player.get("race")),
                played_race=self._played_race(player),
                opp_battletag=opponent.get("battleTag"),
                opp_race=self.get_race_enum(opponent.get("race")),
                opp_played_race=self._played_race(opponent),
                won=bool(player.get("won")),
                mmr_before=player.get("oldMmr"),
                mmr_after=player.get("currentMmr"),
            )
            for player, opponent in zip(players, reversed(players), strict=True)
        ]

    def _played_race(self, player: dict[str, Any]) -> Race | None:
        """The race the player played: the random pick when the pick is known."""
        race = self.get_race_enum(player.get("race"))
        if race is Race.RANDOM:
            return self.get_race_enum(player.get("rndRace")) or Race.RANDOM
        return race

    def get_race_enum(self, race_int: int | None) -> Race | None:
        if race_int is None:
            return None
        race_mapping = {0: Race.RANDOM, 8: Race.UD, 1: Race.HU, 4: Race.NE, 2: Race.OC}
        race = race_mapping.get(race_int)
        return race

    def send_request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> Any:  # noqa: ANN401  # the w3champions body has no fixed shape
        try:
            # Send the request
            response = _session.get(url, params=params, timeout=self.timeout)

            if _is_throttled(response):
                raise W3CThrottledError(THROTTLED_MESSAGE)

            # Check the status code
            if response.status_code in [200, 201]:
                try:
                    return response.json()  # Parse JSON response
                except ValueError:
                    raise ExternalServiceError(response.text)
            raise ExternalServiceError(
                f"Request failed with status code {response.status_code}: {response.text}"
            )

        except requests.exceptions.RequestException as e:
            # Handle network-related errors
            raise ExternalServiceError(f"An exception occurred: {e!s}")
