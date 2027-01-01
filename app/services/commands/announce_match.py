"""/announcematch: a GNL match of one week announced in the channel.

The command of the earlier bot: both team roles and every series' players
tagged, the host marked, the week's starting map, the way to Home for
scheduling, veto and result, and the links to the rules and the week on the
GNL website. Running it again for the same match edits the post it made
instead of posting another.
"""

from typing import Any

from app.core.config import frontend_url
from app.core.query import QueryUtil
from app.models.match import MatchPublic
from app.services import admins, discord_roles
from app.services.commands.base import PRIVATE, PUBLIC, Services, caller, options_of
from app.services.commands.veto import ping
from app.services.maps import MapService
from app.services.matches import MatchService
from app.services.seasons import SeasonService
from app.services.series import SeriesService
from app.services.teams import TeamService
from app.services.users import UserService

NAME = "announcematch"
# The GNL website, which carries the rules and each week of the schedule
SITE = "https://warcraft-gym.com"

COMMAND: dict[str, Any] = {
    "name": NAME,
    "description": "Announce a scheduled match",
    "options": [
        {"type": 4, "name": "weeknum", "description": "Week number", "required": True},
        {
            "type": 3,
            "name": "team1name",
            "description": "Team 1 name",
            "required": True,
        },
        {
            "type": 3,
            "name": "team2name",
            "description": "Team 2 name",
            "required": True,
        },
    ],
}

ONLY_CAPTAINS = "This command is only allowed for captains/coaches or admins!"


def _named(team: Any, typed: str) -> bool:  # noqa: ANN401
    """Whether the team goes by the typed name, short or long, without case."""
    wanted = typed.strip().lower()
    return team is not None and wanted in {
        (team.name or "").lower(),
        (team.long_name or "").lower(),
    }


def find_match(season_id: int, week: int, team1: str, team2: str) -> MatchPublic | None:
    """The match of that week between the two named teams, in either order."""
    query = QueryUtil.parse_query(f"season_id == {season_id} and playday == {week}")
    return next(
        (
            match
            for match in MatchService().search(query)
            if (_named(match.team1, team1) and _named(match.team2, team2))
            or (_named(match.team1, team2) and _named(match.team2, team1))
        ),
        None,
    )


def _tag(team: Any, roles: dict[int, str]) -> str:  # noqa: ANN401
    """The team's Discord role tagged, or its name when no role is bound to it."""
    role = roles.get(team.id) if team is not None else None
    return f"<@&{role}>" if role else f"**{team.name if team else '?'}**"


def card(match_id: int) -> dict[str, Any]:
    """The announcement of the match, built from what the app holds now, so an
    edit carries every change since the first post."""
    match = MatchService().get(match_id)
    seasons = SeasonService(
        user_app_service=UserService(), map_app_service=MapService()
    )
    season = seasons.get(int(match.season_id or 0))
    week = match.playday
    window = next((r for r in season.rounds if r.playday == week), None)
    dates = (
        f"{window.start_date:%a %d %b} - {window.end_date:%a %d %b}"
        if window is not None and window.start_date and window.end_date
        else "this week"
    )
    roles = discord_roles.team_roles(season.id)
    lines = [
        (
            f"**Match ID: {match.id}** - **{match.team1.name if match.team1 else '?'}"
            f" vs {match.team2.name if match.team2 else '?'}**"
        ),
        "",
        (
            f"We have our {season.name} Week {week} match-ups scheduled ({dates})"
            f" between {_tag(match.team1, roles)} and {_tag(match.team2, roles)}"
        ),
        "* indicates host",
    ]
    # Game 1 plays the round's map, as the veto reads it; an older fixture names its own
    start = (
        MapService().get(window.map_id)
        if window is not None and window.map_id is not None
        else match.fixed_map
    )
    if start is not None:
        lines += [
            "",
            f"STARTING MAP FOR WEEK {week} IS {start.name or start.shortname}",
        ]
    lines.append("")
    series = SeriesService().search(QueryUtil.parse_query(f"match_id == {match.id}"))
    for one in series:
        p1, p2 = ping(one.player1), ping(one.player2)
        if one.host_player_id is not None and one.host_player_id == one.player1_id:
            p1 += " *"
        elif one.host_player_id is not None and one.host_player_id == one.player2_id:
            p2 += " *"
        lines.append(f"{p1} vs {p2}")
    site = frontend_url()
    home = f": [Home](<{site}/>)" if site else "."
    lines += [
        "",
        (
            "Players selected for a Bo3 must contact opponents and schedule a match"
            f" ({dates}). Declare your race choice. Book your time, do the map veto"
            f" and report the result with replays in the app{home}"
        ),
        "",
        (
            "Matches can be scheduled anytime during the week. If a caster is"
            " available, they will stream your match. Announce games ASAP."
        ),
        "",
        f"Rules & Map Pool: [GNL Rules](<{SITE}/gnl/rules>)",
        f"Schedule: [Week {week}](<{SITE}/gnl/schedule/{week}>)",
    ]
    # Both teams and every player are tagged, as the earlier bot did
    return {
        "content": "\n".join(lines),
        "allowed_mentions": {"parse": ["users", "roles"]},
    }


def _allowed(discord_id: str, season_id: int) -> bool:
    """An admin, or a captain of a team of the season."""
    if admins.is_admin(discord_id):
        return True
    return any(
        season == season_id
        for _, season in TeamService(user_app_service=UserService()).captain_seats(
            discord_id
        )
    )


def subject(payload: dict[str, Any]) -> int | None:
    """The id of the match the command names, for the post it made."""
    season_id = discord_roles.current_season()
    if season_id is None:
        return None
    options = options_of(payload)
    match = find_match(
        season_id,
        int(options["weeknum"]),
        str(options["team1name"]),
        str(options["team2name"]),
    )
    return match.id if match is not None else None


def run(payload: dict[str, Any], services: Services) -> tuple[dict[str, Any], bool]:
    """/announcematch weeknum team1name team2name: the announcement, posted in
    the channel, or the earlier post of the match edited."""
    # The post table builds this module's card, so it is read when the command runs
    from app.services import discord_posts

    season_id = discord_roles.current_season()
    if season_id is None:
        return {"content": "No current season configured."}, PRIVATE
    discord_id, _ = caller(payload)
    if not _allowed(discord_id, season_id):
        return {"content": ONLY_CAPTAINS}, PRIVATE
    options = options_of(payload)
    week = int(options["weeknum"])
    team1, team2 = str(options["team1name"]), str(options["team2name"])
    match = find_match(season_id, week, team1, team2)
    if match is None:
        return {
            "content": f"Match not found for week {week} between {team1} and {team2}."
        }, PRIVATE
    posted = discord_posts.posts_of(match.id, (NAME,))
    if not posted:
        return card(match.id), PUBLIC
    # Every post of the match follows, and the reply links the one of this channel
    discord_posts.refresh_series(match.id, (NAME,))
    here = next(
        (post for post in posted if post.channel_id == payload.get("channel_id")),
        posted[0],
    )
    return {"content": f"Previous Message updated! {discord_posts.link(here)}"}, PRIVATE
