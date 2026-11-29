"""Insert a small consistent league directly through the models.

Seeding goes through the Session, not through POST endpoints, so no test
setup depends on the write API or its auth.

The league: one season, two teams of two players, one match on playday 1
with two series. Series 1 is played (2-1, standard points 2 and 1),
series 2 has no result yet. One fantasy team with a bet on series 1, one
career stats row per player on team A, one map in the season pool, one
active KOTH event.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.achievements import ALL_PAID, DEFAULT_PAID
from app.models.base import ident
from app.models.enums import EntrantKind, LeagueKind, Race
from app.models.fantasy_bet import FantasyBet
from app.models.fantasy_team import FantasyTeam
from app.models.ladder_achievement import LadderAchievement, default_rows
from app.models.league import League
from app.models.map import Map
from app.models.match import Match
from app.models.player_career_stats import PlayerCareerStats
from app.models.relationships import DBEventRound, DBFantasyTeamPlayer, DBMapSeason
from app.models.season import Season
from app.models.series import Series
from app.models.settings import Settings
from app.models.team import Team
from app.models.team_season import DBTeamSeason
from app.models.user import User
from app.models.user_battle_tag import UserBattleTag
from app.models.user_team_season import DBUserTeamSeason


def verify_all() -> None:
    """Every active tag verified with Battle.net, as a player's own cup entry
    needs; a test that is not about the link calls it before players sign up."""
    from sqlalchemy import literal, update
    from sqlmodel import col

    from app.core.db import Session as DbSession

    with DbSession.begin() as session:
        session.execute(
            update(UserBattleTag)
            .where(
                col(UserBattleTag.is_active),
                col(UserBattleTag.bnet_account_id).is_(None),
            )
            .values(bnet_account_id=literal("acc-") + col(UserBattleTag.tag))
        )


def active(tag: str) -> list[UserBattleTag]:
    """A person's one tag row, active: `User(..., battle_tags=active("P1#1111"))`."""
    return [
        UserBattleTag(
            tag=tag,
            source="signup",
            is_active=True,
            first_seen=datetime(2026, 1, 1, tzinfo=UTC),
            last_seen=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]


def add_season(session: Session, rounds: int, **fields: Any) -> Season:  # noqa: ANN401
    """A season row plus the round rows that are its count. Build a season this
    way, never with `Season(...)` alone: nothing stores the count, so a season
    with no round rows has no rounds."""
    from app.services.seasons import fill_rounds

    row = Season(**fields)
    session.add(row)
    session.flush()
    fill_rounds(session, row, rounds)
    return row


def gnl_league_id() -> int:
    """The GNL league, found or made, for a season created through POST /events."""
    from app.core.db import Session as AppSession
    from app.services.seasons import gnl_league

    with AppSession.begin() as session:
        return ident(gnl_league(session))


def seed_league(session: Session) -> dict[str, Any]:
    rounds = 4
    league = League(
        name="Seed League",
        short_name="SL",
        kind=LeagueKind.gnl,
        entrant_kind=EntrantKind.drafted_teams,
    )
    session.add(league)
    session.flush()
    season = Season(
        name="Season 1",
        league_id=ident(league),
        entrant_kind=league.entrant_kind,
        series_per_round=2,
        start_date=date(2026, 1, 5),
        end_date=date(2026, 2, 27),
    )

    team_a = Team(name="Alpha", long_name="Team Alpha", league_id=ident(league))
    team_b = Team(name="Beta", long_name="Team Beta", league_id=ident(league))

    players = [
        User(
            name="P1",
            battle_tags=active("P1#1111"),
            discordTag="p1",
            discordId="1",
            race=Race.HU,
            mmr=1500,
            country="DE",
        ),
        User(
            name="P2",
            battle_tags=active("P2#2222"),
            discordTag="p2",
            discordId="2",
            race=Race.OC,
            mmr=1400,
            country="US",
        ),
        User(
            name="P3",
            battle_tags=active("P3#3333"),
            discordTag="p3",
            discordId="3",
            race=Race.NE,
            mmr=1600,
            country="FR",
        ),
        User(
            name="P4",
            battle_tags=active("P4#4444"),
            discordTag="p4",
            discordId="4",
            race=Race.UD,
            mmr=1300,
            country="SE",
        ),
    ]

    game_map = Map(name="Concealed Hill", shortname="CH")

    session.add_all([season, team_a, team_b, game_map, *players])
    session.flush()

    # The rounds a week apart, written before the series so each one names its
    # round through the round_link listener the way a live season does
    session.add_all(
        DBEventRound(
            season_id=ident(season),
            number=playday,
            start_date=season.start_date + timedelta(weeks=playday - 1),
            end_date=season.start_date + timedelta(weeks=playday - 1, days=6),
        )
        for playday in range(1, rounds + 1)
    )
    session.flush()

    session.add_all(
        [
            DBTeamSeason(team_id=ident(team_a), season_id=ident(season)),
            DBTeamSeason(team_id=ident(team_b), season_id=ident(season)),
            DBMapSeason(map_id=ident(game_map), season_id=ident(season)),
            DBUserTeamSeason(
                user_id=ident(players[0]),
                team_id=ident(team_a),
                season_id=ident(season),
            ),
            DBUserTeamSeason(
                user_id=ident(players[1]),
                team_id=ident(team_a),
                season_id=ident(season),
            ),
            DBUserTeamSeason(
                user_id=ident(players[2]),
                team_id=ident(team_b),
                season_id=ident(season),
            ),
            DBUserTeamSeason(
                user_id=ident(players[3]),
                team_id=ident(team_b),
                season_id=ident(season),
            ),
        ]
    )

    match = Match(
        team1_id=ident(team_a),
        team2_id=ident(team_b),
        season_id=ident(season),
        playday=1,
    )
    session.add(match)
    session.flush()

    series_played = Series(
        match_id=ident(match),
        date_time=datetime(2026, 1, 7, 19, 0),
        player1_id=ident(players[0]),
        player2_id=ident(players[2]),
        player1_score=2,
        player2_score=1,
        host_player_id=ident(players[0]),
    )
    series_open = Series(
        match_id=ident(match),
        player1_id=ident(players[1]),
        player2_id=ident(players[3]),
        host_player_id=ident(players[3]),
    )
    session.add_all([series_played, series_open])

    fantasy_team = FantasyTeam(
        name="The Optimists",
        season_id=ident(season),
        captain_id=ident(players[0]),
        drafted_team_id=team_a.id,
        drafted_race=Race.HU,
    )
    session.add(fantasy_team)
    session.flush()

    session.add_all(
        [
            FantasyBet(
                season_id=ident(season),
                series_id=ident(series_played),
                user_id=ident(players[0]),
                winner_id=ident(players[0]),
                bet_points=10,
            ),
            PlayerCareerStats(user_id=players[0].id, player_name="P1"),
            PlayerCareerStats(user_id=players[1].id, player_name="P2"),
            Settings(
                key="score_system", value="standard", description="Scoring system"
            ),
            Settings(key="KOTH_NIGHTBOT_TOKEN", value="test-nightbot-token"),
        ]
    )
    session.flush()
    # A real season is created with its achievement set
    session.add_all(default_rows(season.id))
    # The wc3.no rules too, so the legacy tests find their prices
    session.add_all(
        LadderAchievement(season_id=season.id, rule_id=rule_id, points=points)
        for rule_id, points in ALL_PAID.items()
        if rule_id not in DEFAULT_PAID
    )
    session.flush()

    return {
        "league_id": league.id,
        "season_id": season.id,
        "team_a_id": team_a.id,
        "team_b_id": team_b.id,
        "player_ids": [p.id for p in players],
        "match_id": match.id,
        "series_played_id": series_played.id,
        "series_open_id": series_open.id,
        "fantasy_team_id": fantasy_team.id,
        "map_id": game_map.id,
    }


def add_bets(session: Session, seeded: dict[str, Any], count: int) -> None:
    """More bets in the seeded season, one per new series of the seeded match.

    The database holds one bet per bettor and series, and one series per pair
    of players inside a match, so bets that pile up need a series and a match
    of their own. Every series repeats the played one, 2-1 to player 1, and
    every bet calls it right for 10 points.
    """
    players = seeded["player_ids"]
    matches = [
        Match(
            team1_id=seeded["team_a_id"],
            team2_id=seeded["team_b_id"],
            season_id=seeded["season_id"],
            playday=index + 2,
        )
        for index in range(count)
    ]
    session.add_all(matches)
    session.flush()
    series = [
        Series(
            match_id=ident(match),
            player1_id=players[0],
            player2_id=players[2],
            player1_score=2,
            player2_score=1,
            host_player_id=players[0],
        )
        for match in matches
    ]
    session.add_all(series)
    session.flush()
    session.add_all(
        [
            FantasyBet(
                season_id=seeded["season_id"],
                series_id=ident(one),
                user_id=players[1],
                winner_id=players[0],
                bet_points=10,
            )
            for one in series
        ]
    )


def add_fantasy_teams(seeded: dict[str, Any], count: int) -> None:
    """More fantasy teams in the seeded season.

    One captain holds one fantasy team per season, so every extra team is
    drafted by a captain of its own, and every one of them drafts the first
    seeded player, so a per-team fill of the drafted players is visible.
    """
    from app.core.db import Session as AppSession  # the factory, not the type

    with AppSession() as session:
        captains = [
            User(
                name=f"Extra cap {index}",
                battle_tags=active(f"ExtraCap{index}#9"),
                discordTag=f"extracap{index}",
                discordId=f"90{index}",
                race=Race.HU,
            )
            for index in range(count)
        ]
        session.add_all(captains)
        session.flush()
        teams = [
            FantasyTeam(
                name=f"Extra {index}",
                season_id=seeded["season_id"],
                captain_id=ident(captain),
                drafted_team_id=seeded["team_a_id"],
                drafted_race=Race.HU,
            )
            for index, captain in enumerate(captains)
        ]
        session.add_all(teams)
        session.flush()
        session.add_all(
            DBFantasyTeamPlayer(
                fantasy_team_id=ident(team), user_id=seeded["player_ids"][0]
            )
            for team in teams
        )
        session.commit()
