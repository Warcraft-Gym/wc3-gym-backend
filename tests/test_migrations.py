"""The migrations and the models must describe the same schema.

`alembic upgrade head` is the only thing that builds the schema, so a column added to
a model without a migration is missing from the table in production.
"""

import json
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import (
    Column,
    ForeignKeyConstraint,
    Index,
    column,
    create_engine,
    inspect,
    table,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from tests.migrate import downgrade_to, fresh_database, upgrade_to, upgrade_to_head
from tests.test_models import import_all_models

# The revision before the seasons table carries a score system
BEFORE_SCORE_SYSTEM = "658616cf0c2b"
# The revision before the w3c stats are unique per user, race and season
BEFORE_W3C_STATS_UNIQUE = "9f4b7c1d2ae5"
# The revision before the captains of a team season are their own rows
BEFORE_CAPTAIN_TABLE = "5f4a1a4d88d3"
# The revision before every app-owned Discord role is a binding row
BEFORE_ROLE_BINDINGS = "b3f9d7c21a48"
# The revision before a binding carries the seasons it reads
BEFORE_ROLE_SCOPE = "a1c7f4b09d36"
# The revision before an admin can hide a role
BEFORE_HIDDEN_ROLES = "b6d2f04a83c1"
# The revision before the season setting is spelled w3c
BEFORE_W3C_SEASON_KEY = "5f4a1a4d88d3"
# The revision before the fantasy tier lives on the season signup row
BEFORE_PER_SEASON_TIERS = "7764c747da5d"
BEFORE_USER_TIER_DROP = "d5e8b1c47a90"
# The revision before the tier count is derived from the cuts
BEFORE_COUNT_DROP = "c4d1e7f9a2b3"
# The revision before the ledger records where a season was read from
BEFORE_READ_FROM = "d7b3e5a91c26"
# The revision before a signup carries a draft position
BEFORE_DRAFT_POSITION = "c8e2a6d4f913"
BEFORE_DRAFT_EXCLUDED = "f3a8c71b0d24"
BEFORE_SEASON_FLAGS = "a5c9f2e71b48"
BEFORE_SOFT_BLOCKS = "160f8f7bf2d4"
# The revision before the seasons table is the event table
BEFORE_EVENT_RENAME = "f4b7c02e9a15"
# The rename itself, which leaves the seasons view behind until the next deploy
EVENT_RENAME = "1e0287eacccf"
# The revision before the rounds become event_round
BEFORE_EVENT_ROUND = "8cc6dd6d93eb"
# The rename itself, which leaves the two views behind until the contract drop
EVENT_ROUND = "96c0d36de81c"
# The revision before the Swiss, FFA and award rows
BEFORE_SWISS_ROWS = "b4e1c9a7d206"
# The revision before an event carries a parent and a series its feeders
BEFORE_EVENT_MODEL = "96c0d36de81c"
# The revision before every past KOTH night is an event of the KOTH league
BEFORE_KOTH_BACKFILL = "b3e7d1a5c904"
# The revision before a series names the entrant on each of its sides
BEFORE_SERIES_ENTRANTS = "a3f7c05b2e91"
# The backfill itself, the last revision the four koth_* tables live at
KOTH_BACKFILL = "a3f7c05b2e91"
# The revision before the old KOTH tables and the two views are dropped
BEFORE_KOTH_DROP = "c9f2b6a41d38"
# The revision before a KOTH night takes one entrant row per race
BEFORE_MULTI_ENTRY = "e7d4b1c6a539"
# The revision before a person holds battle tags in their own table
BEFORE_TAG_TABLE = "1e8e59906cec"
# The revision before users.battleTag is dropped
BEFORE_TAG_DROP = "e07324d2b4f9"
# The revision before every row under an event goes with it
BEFORE_EVENT_CASCADE = "55ae9f9d1db6"
# The revision before the event organizers
BEFORE_ORGANIZERS = "a6d3e9b14c27"
# The revision before the best-of per bracket part and the veto by best-of
BEFORE_CUP_BEST_OF = "a8d3e1f6c924"
# The revision before the stage seed source and the hidden seeds switch
BEFORE_SEED_CONTROLS = "b7d4e1a9c362"
# The revision before a race counts by its lifetime games
BEFORE_RACE_GAMES = "c7e2b9d4a613"
# The revision before a map names the modes it is played as
BEFORE_MAP_MODES = "e7b4f2a9c5d1"
# The revision before the placement bracket
BEFORE_PLACEMENT = "f3c8a1d6e027"
# The revision before the cup waitlist
BEFORE_WAITLIST = "d3a7f2c9b814"
# The revision before the cups took tables of their own
BEFORE_CUP_TABLES = "c4e8a2f7d915"
# The revision before a cup held its settings and its pins apart
BEFORE_CUP_SETTINGS = "a8e3c5f1d276"
# The revision before a cup could be played over rounds
BEFORE_CUP_ROUNDS = "c7d2e9a4f183"
# The revision before a cup could repeat on a rule
BEFORE_CUP_RECURRENCE = "d3b8f1a6c925"
# The revision before a cup lobby held its map
BEFORE_LOBBY_MAP = "e5c1a9d7b246"
# The revision before a cup could be a custom game
BEFORE_CUSTOM_GAME = "f2a6c3d8b417"
# The revision before the check-in was measured in minutes
BEFORE_CHECKIN_MINUTES = "c5f8e1b3d907"
# The revision before a runner could close the check-in by hand
BEFORE_CHECKIN_CLOSE = "d3a8f6c1b294"
# The revision before the settings rows only the old bot read are dropped
BEFORE_OLD_BOT_SETTINGS = "d47305003af9"
# The revision before each Discord role binding became a rule of one season
BEFORE_SEASON_RULES = "f4a9c2e7d138"
# The revision before a season signup stored when it was made
BEFORE_SIGNUP_TIME = "a9c4e7f2d816"


def comparable(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Whether autogenerate can tell this object apart from the database.

    An index over an expression reads back as text no dialect turns into the
    element the model holds, so alembic reports it as changed on every run.
    The natural keys are checked by the writes they refuse instead, in
    tests/test_natural_keys.py.

    SQLite reads no ON DELETE back off a key written on the column, and the
    event table takes its self reference that way: a table-level key needs a
    rebuild, which drops the expression index behind the event name and turns
    the league key into one the 4a downgrade cannot drop its column through.
    The clause is read off the DDL instead, in the test below this one.
    """
    if isinstance(obj, Index):
        return all(isinstance(part, Column) for part in obj.expressions)
    if isinstance(obj, ForeignKeyConstraint):
        return (obj.table.name, tuple(obj.column_keys)) != ("event", ("parent_id",))
    return True


def test_the_parent_key_of_an_event_clears_itself_when_the_parent_goes(
    tmp_path: Path,
) -> None:
    """The self reference carries ON DELETE SET NULL, which SQLite enforces
    and reflects nothing of, so the DDL and a delete are the two checks."""
    url = fresh_database(tmp_path, "parent")
    upgrade_to_head(url)

    engine = create_engine(url)
    with engine.connect() as connection:
        ddl = connection.scalar(
            text("SELECT sql FROM sqlite_master WHERE name = 'event'")
        )
    assert ddl is not None
    assert "parent_id INTEGER REFERENCES event (id) ON DELETE SET NULL" in ddl

    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys = ON"))
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round) "
                "VALUES (1, 'Autumn Cup', 1), (2, 'Autumn Qualifier', 1)"
            )
        )
        connection.execute(text("UPDATE event SET parent_id = 1 WHERE id = 2"))
        connection.execute(text("DELETE FROM event WHERE id = 1"))
        assert (
            connection.scalar(text("SELECT parent_id FROM event WHERE id = 2")) is None
        )


def test_a_migrated_database_matches_the_models(tmp_path: Path) -> None:
    import_all_models()
    url = fresh_database(tmp_path, "migrated")
    upgrade_to_head(url)

    engine = create_engine(url)
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"include_object": comparable}
        )
        differences = compare_metadata(context, SQLModel.metadata)

    assert differences == []


@pytest.mark.parametrize(
    "setting,expected",
    [
        ("helpstone", "helpstone"),
        ("standard", "standard"),
        (None, "standard"),  # no setting row, so the column default holds
    ],
)
def test_the_score_system_backfill_reads_the_settings_row(
    tmp_path: Path, setting: str | None, expected: str
) -> None:
    url = fresh_database(tmp_path, "backfill")
    upgrade_to(url, BEFORE_SCORE_SYSTEM)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO seasons (name, number_weeks, series_per_week) "
                "VALUES ('Season 1', 4, 2)"
            )
        )
        if setting is not None:
            connection.execute(
                text("INSERT INTO settings (key, value) VALUES ('score_system', :v)"),
                {"v": setting},
            )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        assert connection.scalars(text("SELECT score_system FROM event")).all() == [
            expected
        ]


def test_the_w3c_stats_dedupe_keeps_the_highest_id_of_each_key(tmp_path: Path) -> None:
    """The highest id is the row the last sync wrote, so it is the one to
    keep. A null race is one key, not one key per row."""
    url = fresh_database(tmp_path, "dedupe")
    upgrade_to(url, BEFORE_W3C_STATS_UNIQUE)

    engine = create_engine(url)
    with engine.begin() as connection:
        # A table construct, not text: Postgres needs the camelCase names quoted
        users = table(
            "users",
            *(
                column(c)
                for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
            ),
        )
        connection.execute(
            users.insert().values(
                id=1,
                name="P1",
                battleTag="P1#1111",
                discordTag="p1",
                discordId="1",
                race="HU",
            )
        )
        # id, user, race, season, mmr. Rows 1 to 3 share one key, and so do 5 and 6.
        for row in [
            (1, 1, "HU", 21, 1500),
            (2, 1, "HU", 21, 1600),
            (3, 1, "HU", 21, 1700),
            (4, 1, "OC", 21, 1400),
            (5, 1, None, 21, 1200),
            (6, 1, None, 21, 1300),
            (7, 1, "HU", 20, 1100),
        ]:
            connection.execute(
                text(
                    "INSERT INTO w3cstats (id, user_id, race, wc3_season, mmr) "
                    "VALUES (:id, :user_id, :race, :season, :mmr)"
                ),
                dict(zip(["id", "user_id", "race", "season", "mmr"], row, strict=True)),
            )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        kept = connection.execute(
            text("SELECT id, mmr FROM w3cstats ORDER BY id")
        ).all()
    assert kept == [(3, 1700), (4, 1400), (6, 1300), (7, 1100)]


def test_the_migrations_have_one_head() -> None:
    """Two heads mean two branches each added a migration and neither rebased; upgrade refuses that."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    assert len(ScriptDirectory.from_config(Config("alembic.ini")).get_heads()) == 1


def test_the_captain_slots_move_into_the_table_and_back(tmp_path: Path) -> None:
    """Three filled slots become three rows; a downgrade keeps the first three."""
    url = fresh_database(tmp_path, "captains")
    upgrade_to(url, BEFORE_CAPTAIN_TABLE)

    engine = create_engine(url)
    users = table(
        "users",
        *(
            column(c)
            for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
        ),
    )
    with engine.begin() as connection:
        for user_id in (1, 2, 3, 4):
            connection.execute(
                users.insert().values(
                    id=user_id,
                    name=f"P{user_id}",
                    battleTag=f"P{user_id}#111{user_id}",
                    discordTag=f"p{user_id}",
                    discordId=str(user_id),
                    race="HU",
                )
            )
        connection.execute(
            text(
                "INSERT INTO seasons (id, name, number_weeks, series_per_week) "
                "VALUES (1, 'Season 1', 4, 2)"
            )
        )
        connection.execute(text("INSERT INTO teams (id, name) VALUES (1, 'Alpha')"))
        connection.execute(
            text(
                "INSERT INTO team_season (team_id, season_id, coach_1_id, coach_2_id, "
                "coach_3_id) VALUES (1, 1, 3, 1, 3)"
            )
        )

    upgrade_to(url, "head")
    with engine.begin() as connection:
        # A user in two slots is one captain
        assert connection.execute(
            text("SELECT user_id FROM team_season_captain ORDER BY user_id")
        ).all() == [(1,), (3,)]
        connection.execute(
            text(
                "INSERT INTO team_season_captain (team_id, season_id, user_id) "
                "VALUES (1, 1, 2), (1, 1, 4)"
            )
        )

    downgrade_to(url, BEFORE_CAPTAIN_TABLE)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT coach_1_id, coach_2_id, coach_3_id FROM team_season")
        ).all() == [(1, 2, 3)]


def test_the_team_roles_and_the_captain_role_become_bindings(tmp_path: Path) -> None:
    """The column and the settings row seed the table; the downgrade puts the
    team roles back in the column."""
    url = fresh_database(tmp_path, "bindings")
    upgrade_to(url, BEFORE_ROLE_BINDINGS)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO teams (id, name, discord_role) VALUES (1, 'Alpha', '7788')"
            )
        )
        connection.execute(text("INSERT INTO teams (id, name) VALUES (2, 'Beta')"))
        connection.execute(
            text(
                "INSERT INTO settings (key, value) "
                "VALUES ('captain_coach_role', 'coach-role')"
            )
        )

    upgrade_to(url, BEFORE_SEASON_RULES)
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT kind, team_id, discord_role FROM discord_role_binding ORDER BY id"
            )
        ).all() == [("captain", None, "coach-role"), ("team", 1, "7788")]

    downgrade_to(url, BEFORE_ROLE_BINDINGS)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, discord_role FROM teams ORDER BY id")
        ).all() == [(1, "7788"), (2, None)]


def test_the_w3c_season_setting_is_renamed_and_renamed_back(tmp_path: Path) -> None:
    """The pinned row keeps its value; only the key is spelled w3c."""
    url = fresh_database(tmp_path, "season_key")
    upgrade_to(url, BEFORE_W3C_SEASON_KEY)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO settings (key, value) VALUES ('current_wc3_season', '21')"
            )
        )

    upgrade_to(url, "head")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT key, value FROM settings")).all() == [
            ("current_w3c_season", "21")
        ]

    downgrade_to(url, BEFORE_W3C_SEASON_KEY)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT key, value FROM settings")).all() == [
            ("current_wc3_season", "21")
        ]


def test_the_tier_backfill_picks_the_season_that_signed_up_every_tiered_player(
    tmp_path: Path,
) -> None:
    """set_fantasy_tiers nulls everyone outside the pool, so the season holding all
    tiered players is the one the last allocation wrote - not simply the newest."""
    url = fresh_database(tmp_path, "tiers")
    upgrade_to(url, BEFORE_PER_SEASON_TIERS)

    engine = create_engine(url)
    with engine.begin() as connection:
        users = table(
            "users",
            *(
                column(c)
                for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
            ),
            column("fantasy_tier"),
        )
        connection.execute(
            users.insert(),
            [
                {
                    "id": i,
                    "name": f"P{i}",
                    "battleTag": f"P{i}#1",
                    "discordTag": f"P{i}",
                    "discordId": str(i),
                    "race": "RANDOM",
                    "fantasy_tier": i,
                }
                for i in (1, 2)
            ],
        )
        for name in ("Covering", "Newer"):
            connection.execute(
                text(
                    "INSERT INTO seasons (name, number_weeks, series_per_week) "
                    f"VALUES ('{name}', 4, 2)"
                )
            )
        # Season 1 signed up both tiered players; season 2 is newer but signed up one
        connection.execute(
            text(
                "INSERT INTO user_season_signup (user_id, season_id, race) "
                "VALUES (1, 1, 'HU'), (2, 1, 'HU'), (1, 2, 'HU')"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT season_id, user_id, fantasy_tier FROM user_season_signup "
                "ORDER BY season_id, user_id"
            )
        ).all()
        assert rows == [(1, 1, 1), (1, 2, 2), (2, 1, None)]
        # Neither player has a synced MMR, so no cuts are rebuilt for either season
        assert connection.scalars(
            text("SELECT fantasy_tier_cuts FROM event")
        ).all() == [None, None]


def test_the_count_drop_rebuilds_the_cuts_from_the_tiers_and_the_mmr(
    tmp_path: Path,
) -> None:
    """Each cut opens the tier above at its lowest synced MMR, made strictly
    ascending past a player moved by hand, and the count comes back on downgrade."""
    url = fresh_database(tmp_path, "count-drop")
    upgrade_to(url, BEFORE_COUNT_DROP)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO seasons (name, number_weeks, series_per_week, fantasy_tiers) "
                "VALUES ('Cut', 4, 2, 3), ('Later', 4, 2, 6)"
            )
        )
        users = table(
            "users",
            *(
                column(c)
                for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
            ),
        )
        connection.execute(
            users.insert(),
            [
                {
                    "id": i,
                    "name": name,
                    "battleTag": f"{name}#1",
                    "discordTag": name,
                    "discordId": str(i),
                    "race": "RANDOM",
                }
                for i, name in enumerate("ABCD", start=1)
            ],
        )
        # C was moved up to tier 1 by hand with D's tier-2 MMR, so the tier-1 cut is
        # pushed one above the tier-2 cut; B's older season is ignored
        connection.execute(
            text(
                "INSERT INTO w3cstats (user_id, race, wc3_season, mmr) VALUES "
                "(1, 'HU', 25, 900), (2, 'HU', 25, 1100), (2, 'NE', 24, 800), "
                "(3, 'HU', 25, 1000), (4, 'HU', 25, 1000)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO user_season_signup (user_id, season_id, fantasy_tier, race) "
                "VALUES (1, 1, 3, 'HU'), (2, 1, 2, 'HU'), (3, 1, 1, 'HU'), (4, 1, 2, 'HU'), "
                "(1, 2, NULL, 'HU')"
            )
        )

    upgrade_to(url, "head")
    with engine.connect() as connection:
        assert "fantasy_tiers" not in {
            column["name"] for column in inspect(engine).get_columns("event")
        }
        cuts = connection.scalars(
            text("SELECT fantasy_tier_cuts FROM event ORDER BY id")
        ).all()
        # SQLite hands the JSON back as text
        assert [json.loads(c) if isinstance(c, str) else c for c in cuts] == [
            [1000, 1001],
            None,
        ]

    downgrade_to(url, BEFORE_COUNT_DROP)
    with engine.connect() as connection:
        assert connection.scalars(
            text("SELECT fantasy_tiers FROM seasons ORDER BY id")
        ).all() == [3, 6]


def test_the_users_tier_column_is_dropped_and_comes_back_on_downgrade(
    tmp_path: Path,
) -> None:
    url = fresh_database(tmp_path, "user-tier")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {column["name"] for column in inspect(engine).get_columns("users")}

    assert "fantasy_tier" not in columns()
    downgrade_to(url, BEFORE_USER_TIER_DROP)
    assert "fantasy_tier" in columns()


def test_a_binding_that_names_a_season_becomes_a_season_binding(tmp_path: Path) -> None:
    """The season a binding named is now its scope; one that named none reads the current season."""
    url = fresh_database(tmp_path, "role-scope")
    upgrade_to(url, BEFORE_ROLE_SCOPE)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO seasons (id, name, number_weeks, series_per_week) "
                "VALUES (1, 'Season 1', 4, 2)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO discord_role_binding (id, kind, season_id, discord_role) "
                "VALUES (1, 'gnl_participant', 1, 'gnl'), "
                "(2, 'captain', NULL, 'captain-role')"
            )
        )

    upgrade_to(url, BEFORE_SEASON_RULES)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, scope FROM discord_role_binding ORDER BY id")
        ).all() == [(1, "season"), (2, "current")]

    downgrade_to(url, BEFORE_ROLE_SCOPE)
    assert "scope" not in {
        column["name"] for column in inspect(engine).get_columns("discord_role_binding")
    }


def test_the_hidden_roles_table_is_created_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "hidden-roles")
    upgrade_to(url, BEFORE_SEASON_RULES)
    engine = create_engine(url)

    assert "discord_role_hidden" in inspect(engine).get_table_names()
    downgrade_to(url, BEFORE_HIDDEN_ROLES)
    assert "discord_role_hidden" not in inspect(engine).get_table_names()


def test_the_ledger_read_from_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "read-from")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("ladder_sync")}

    assert "read_from" in columns()
    downgrade_to(url, BEFORE_READ_FROM)
    assert "read_from" not in columns()


def test_the_signup_draft_position_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "draft-position")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("user_season_signup")}

    assert "draft_position" in columns()
    downgrade_to(url, BEFORE_DRAFT_POSITION)
    assert "draft_position" not in columns()


def test_the_signup_draft_excluded_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "draft-excluded")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("user_season_signup")}

    assert "draft_excluded" in columns()
    downgrade_to(url, BEFORE_DRAFT_EXCLUDED)
    assert "draft_excluded" not in columns()


def test_the_season_flags_default_on_and_are_dropped(tmp_path: Path) -> None:
    """A season that exists before the migration keeps signups and scheduling on."""
    url = fresh_database(tmp_path, "season-flags")
    upgrade_to(url, BEFORE_SEASON_FLAGS)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO seasons (name, series_per_round) VALUES ('Season 1', 2)")
        )

    upgrade_to(url, "head")
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT signups_open, scheduling_enabled FROM event")
        ).all() == [(True, True)]

    downgrade_to(url, BEFORE_SEASON_FLAGS)
    flags = {"signups_open", "scheduling_enabled"}
    assert not flags & {c["name"] for c in inspect(engine).get_columns("seasons")}


BLOCK = "user_block (user_id, weekdays, start_local, end_local) VALUES "


@pytest.mark.parametrize(
    "row",
    [
        BLOCK + "(1, 0, '09:00', '17:00')",
        BLOCK + "(1, 128, '09:00', '17:00')",
        BLOCK + "(1, 31, '09:00', '09:00')",
        "user_busy (user_id, first_day, last_day) VALUES (1, '2026-09-12', '2026-09-11')",
    ],
)
def test_the_soft_block_tables_refuse_a_bad_row_and_are_dropped(
    tmp_path: Path, row: str
) -> None:
    """A block past midnight and a one-day busy range are stored; no weekday,
    an unknown weekday bit, an empty block or a reversed range are refused."""
    url = fresh_database(tmp_path, "soft-blocks")
    upgrade_to_head(url)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            table(
                "users",
                *(
                    column(c)
                    for c in (
                        "id",
                        "name",
                        "discordTag",
                        "discordId",
                        "race",
                    )
                ),
            )
            .insert()
            .values(
                id=1,
                name="P1",
                discordTag="p1",
                discordId="1",
                race="HU",
            )
        )
        connection.execute(
            text(
                "INSERT INTO user_block (user_id, weekdays, start_local, end_local) "
                "VALUES (1, 127, '23:00', '01:30')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO user_busy (user_id, first_day, last_day) "
                "VALUES (1, '2026-09-12', '2026-09-12')"
            )
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text(f"INSERT INTO {row}"))

    downgrade_to(url, BEFORE_SOFT_BLOCKS)
    assert not {"user_block", "user_busy"} & set(inspect(engine).get_table_names())


def test_the_seasons_become_events_of_the_gnl_league(tmp_path: Path) -> None:
    """The rename keeps the ids, joins every event to one GNL league and gives
    each a round-robin stage; the seasons view still reads the rows, and the
    downgrade puts the table back."""
    url = fresh_database(tmp_path, "event-rename")
    upgrade_to(url, BEFORE_EVENT_RENAME)

    engine = create_engine(url)

    def columns(table: str) -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(table)}

    before = {table: columns(table) for table in ("seasons", "koth_events")}
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO seasons (id, name, series_per_round, map_rules) "
                "VALUES (17, 'Season 17', 2, 'fixed,loser,loser')"
            )
        )

    upgrade_to(url, EVENT_RENAME)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, name, kind, published, league_id FROM event")
        ).all() == [(17, "Season 17", "gnl", True, 1)]
        assert connection.execute(
            text("SELECT id, name, kind, entrant_kind FROM league ORDER BY id")
        ).all() == [(1, "GNL", "gnl", "drafted_teams"), (2, "KOTH", "koth", "solo")]
        assert connection.execute(
            text(
                "SELECT event_id, position, format, best_of, map_rules FROM event_stage"
            )
        ).all() == [(17, 1, "round_robin", 3, "fixed,loser,loser")]
        # The view stands in for the renamed table until B2 drops it
        assert connection.scalars(text("SELECT name FROM seasons")).all() == [
            "Season 17"
        ]

    assert columns("seasons") > before["seasons"]

    downgrade_to(url, BEFORE_EVENT_RENAME)
    with engine.connect() as connection:
        assert connection.scalars(text("SELECT id FROM seasons")).all() == [17]
    assert not {"league", "event_stage", "event_division", "event_entrant"} & set(
        inspect(engine).get_table_names()
    )
    # The event columns, league_id and koth_events.round_id went with it
    assert {table: columns(table) for table in before} == before


def test_the_seasons_view_is_dropped_and_comes_back_on_downgrade(
    tmp_path: Path,
) -> None:
    """The rename leaves the view for the running deploy; this drop takes it away."""
    url = fresh_database(tmp_path, "seasons-view")
    upgrade_to(url, "head")
    engine = create_engine(url)

    assert "seasons" not in inspect(engine).get_view_names()
    downgrade_to(url, EVENT_RENAME)
    assert "seasons" in inspect(engine).get_view_names()


def seed_rounds(url: str) -> None:
    """A season with two players and two teams, ready for rounds and matches."""
    engine = create_engine(url)
    users = table(
        "users",
        *(
            column(c)
            for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
        ),
    )
    with engine.begin() as connection:
        connection.execute(
            users.insert(),
            [
                {
                    "id": i,
                    "name": f"P{i}",
                    "battleTag": f"P{i}#1",
                    "discordTag": f"p{i}",
                    "discordId": str(i),
                    "race": "HU",
                }
                for i in (1, 2)
            ],
        )
        connection.execute(
            text("INSERT INTO teams (id, name) VALUES (1, 'Alpha'), (2, 'Beta')")
        )
        connection.execute(
            text(
                "INSERT INTO seasons (id, name, series_per_round) "
                "VALUES (17, 'Season 17', 2)"
            )
        )
    engine.dispose()


def test_the_rounds_become_event_round_and_everything_points_at_them(
    tmp_path: Path,
) -> None:
    """Each round keeps its number and joins the season's stage, a match on a
    playday with no round row gets one, and the match, the series and the
    availability answer all name their round. The old names still read through
    their views, and the downgrade puts season_rounds back."""
    url = fresh_database(tmp_path, "event-round")
    upgrade_to(url, BEFORE_EVENT_RENAME)
    seed_rounds(url)
    # The rename gives the season its league and its one round-robin stage
    upgrade_to(url, BEFORE_EVENT_ROUND)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO season_rounds (season_id, playday, start_date, end_date) "
                "VALUES (17, 1, '2026-01-05', '2026-01-11')"
            )
        )
        # Playday 2 has no round row of its own; the migration writes one
        connection.execute(
            text(
                "INSERT INTO matches (id, team1_id, team2_id, season_id, playday) "
                "VALUES (1, 1, 2, 17, 1), (2, 1, 2, 17, 2)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO series (id, match_id, player1_id, player2_id, "
                "host_player_id) VALUES (1, 2, 1, 2, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO user_season_availability (user_id, season_id, playday, "
                "available, set_by_user_id) VALUES (1, 17, 2, 0, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_events (id, name, event_date, is_active, "
                "bracket_1_threshold, bracket_2_threshold) "
                "VALUES (1, 'A night', '2026-02-03 19:00:00', 1, 1450, 1600)"
            )
        )

    upgrade_to(url, EVENT_ROUND)
    with engine.connect() as connection:
        stage = connection.scalar(
            text("SELECT id FROM event_stage WHERE event_id = 17")
        )
        # SQLite hands a date back as text, so the window is read as written.
        # The KOTH night above holds a round of its own, so the season's stage
        # names the rows this season plays.
        assert connection.execute(
            text(
                "SELECT number, stage_id, start_date FROM event_round "
                "WHERE stage_id = :stage ORDER BY number"
            ),
            {"stage": stage},
        ).all() == [(1, stage, "2026-01-05"), (2, stage, None)]
        rounds = {
            number: round_id
            for number, round_id in connection.execute(
                text("SELECT number, id FROM event_round WHERE stage_id = :stage"),
                {"stage": stage},
            )
        }
        assert connection.execute(
            text("SELECT id, round_id FROM matches ORDER BY id")
        ).all() == [(1, rounds[1]), (2, rounds[2])]
        assert connection.scalar(text("SELECT round_id FROM series")) == rounds[2]
        assert (
            connection.scalar(text("SELECT round_id FROM round_availability"))
            == rounds[2]
        )
        # The running deploy still reads both old names through their views
        assert connection.execute(
            text(
                "SELECT season_id, playday FROM season_rounds "
                "WHERE season_id = 17 ORDER BY playday"
            )
        ).all() == [(17, 1), (17, 2)]
        assert (
            connection.scalar(text("SELECT playday FROM user_season_availability")) == 2
        )
    # A night outlives the round it names, so the key clears the column
    assert [
        (key["referred_table"], key["options"].get("ondelete"))
        for key in inspect(engine).get_foreign_keys("koth_events")
    ] == [("event_round", "SET NULL")]

    downgrade_to(url, BEFORE_EVENT_ROUND)
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT season_id, playday, start_date FROM season_rounds "
                "ORDER BY playday"
            )
        ).all() == [(17, 1, "2026-01-05"), (17, 2, None)]
        assert (
            connection.scalar(text("SELECT count(*) FROM user_season_availability"))
            == 1
        )
    assert "event_round" not in inspect(engine).get_table_names()
    assert "round_id" not in {c["name"] for c in inspect(engine).get_columns("matches")}


def test_the_event_model_backfills_the_entrant_kind_and_the_gnl_format(
    tmp_path: Path,
) -> None:
    """An event enters what its league enters, and a GNL stage is its own
    format: the captains draft its series, which no round robin does."""
    url = fresh_database(tmp_path, "model")
    upgrade_to(url, BEFORE_EVENT_MODEL)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO league (id, name, kind, entrant_kind) "
                "VALUES (10, 'Gym Cups', 'custom', 'solo')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, league_id, kind) "
                "VALUES (1, 'Season 18', 2, "
                "(SELECT id FROM league WHERE name = 'GNL'), 'gnl'), "
                "(2, 'Autumn Cup', 1, 10, 'cup'), (3, 'Loose Cup', 1, NULL, 'cup')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_stage (event_id, position, format) VALUES "
                "(1, 1, 'round_robin'), (2, 1, 'round_robin')"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, entrant_kind, signup_policy, parent_id FROM event")
        ).all() == [
            (1, "drafted_teams", "members", None),
            (2, "solo", "members", None),
            (3, "solo", "members", None),
        ]
        assert connection.execute(
            text("SELECT event_id, format FROM event_stage ORDER BY event_id")
        ).all() == [(1, "gnl"), (2, "round_robin")]


def test_an_entrant_row_refuses_a_player_and_a_team_together(tmp_path: Path) -> None:
    """The check names one side per row: both filled or both empty is refused."""
    url = fresh_database(tmp_path, "entrant")
    upgrade_to_head(url)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round) "
                "VALUES (1, 'Autumn Cup', 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_entrant (event_id, user_id, race) VALUES (1, 7, 'HU')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_entrant (event_id, team_id, race) VALUES (1, 9, 'HU')"
            )
        )

    # Both sides filled, and neither side filled, are the two the check refuses
    for row in ("user_id, team_id, race) VALUES (1, 7, 9", "race) VALUES (1"):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text(f"INSERT INTO event_entrant (event_id, {row}, 'HU')")
            )


def test_every_past_koth_night_becomes_an_event_of_the_koth_league(
    tmp_path: Path,
) -> None:
    """Two nights move onto the model: the second one keeps its three signups
    as two entrants, its two 1v1 matches as a chain, and drops its FFA."""
    url = fresh_database(tmp_path, "koth")
    upgrade_to(url, BEFORE_KOTH_BACKFILL)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round) "
                "VALUES (100, 'Season 18', 2)"
            )
        )
        connection.execute(
            text(
                'INSERT INTO users (id, name, "battleTag", "discordTag", '
                "\"discordId\", race) VALUES (7, 'React', 'React#21633', '', '', 'UD')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_events (id, name, event_date, is_active, "
                "bracket_1_threshold, bracket_2_threshold) VALUES "
                "(1, 'Season 18', '2025-12-24 00:00:00+00:00', 0, 1450, 1600), "
                "(2, 'Gym KOTH', '2025-12-27 00:00:00+00:00', 1, 1450, 1600)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_signups (id, event_id, twitch_username, "
                "battle_tag, w3c_name, race, mmr, bracket, is_king, is_active) VALUES "
                "(1, 2, 'BarrenTV', 'React#21633', 'React', 'UD', 1965, 3, 0, 1), "
                "(2, 2, 'NightD3vil08', 'NightDevil#21956', 'NightDevil', 'UD', "
                "1811, 3, 0, 1), "
                "(3, 2, 'NightD3vil08', 'nightdevil#21956', 'NightDevil', 'OC', "
                "1506, 2, 0, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_matches (id, event_id, bracket, game_mode, "
                "num_teams, winner_team_number) VALUES (1, 2, 3, '1v1', 2, 1), "
                "(2, 2, 3, '1v1', 2, 1), (3, 2, 3, 'FFA', 3, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_match_participants (match_id, signup_id, "
                "team_number) VALUES (1, 1, 1), (1, 2, 2), (2, 2, 1), (2, 1, 2), "
                "(3, 1, 1), (3, 2, 2), (3, 3, 3)"
            )
        )

    upgrade_to(url, KOTH_BACKFILL)

    with engine.connect() as connection:
        # The night named after a season that already exists is kept apart
        events = connection.execute(
            text(
                "SELECT e.id, e.name, e.kind, e.signup_policy, e.signups_open, "
                "l.short_name FROM event e LEFT JOIN league l ON l.id = e.league_id "
                "WHERE e.kind = 'koth' ORDER BY e.id"
            )
        ).all()
        assert [(row.name, row.signup_policy, row.short_name) for row in events] == [
            ("Season 18 2", "anyone", "KOTH"),
            ("Gym KOTH", "anyone", "KOTH"),
        ]
        assert [bool(row.signups_open) for row in events] == [False, True]
        first, second = (row.id for row in events)

        assert connection.execute(
            text(
                "SELECT event_id, format, best_of FROM event_stage "
                "WHERE event_id IN (:a, :b) ORDER BY event_id"
            ),
            {"a": first, "b": second},
        ).all() == [(first, "koth", 1), (second, "koth", 1)]

        # Each night is one round, played on the night's date, and stamped back
        rounds = connection.execute(
            text(
                "SELECT k.id, r.season_id, r.number, r.start_date FROM koth_events k "
                "JOIN event_round r ON r.id = k.round_id ORDER BY k.id"
            )
        ).all()
        assert [(row.id, row.season_id, row.number) for row in rounds] == [
            (1, first, 1),
            (2, second, 1),
        ]
        assert [str(row.start_date) for row in rounds] == ["2025-12-24", "2025-12-27"]

        # The brackets read strongest first, and keep the names players know
        assert connection.execute(
            text(
                "SELECT position, name, lower_bound FROM event_division "
                "WHERE event_id = :event ORDER BY position"
            ),
            {"event": second},
        ).all() == [(1, "Bracket 3", 1600), (2, "Bracket 2", 1450), (3, "Bracket 1", 0)]

        # The double race signup folds into the entrant of its higher MMR
        entrants = connection.execute(
            text(
                'SELECT u."battleTag" AS tag, e.race, e.mmr_at_seed, e.channel, '
                "d.name AS division FROM event_entrant e "
                "JOIN users u ON u.id = e.user_id "
                "JOIN event_division d ON d.id = e.division_id "
                "WHERE e.event_id = :event ORDER BY u.id"
            ),
            {"event": second},
        ).all()
        assert [tuple(row) for row in entrants] == [
            ("React#21633", "UD", 1965, "twitch", "Bracket 3"),
            ("NightDevil#21956", "UD", 1811, "twitch", "Bracket 3"),
        ]
        # The player nobody had a row for is created under his battle tag
        assert (
            connection.scalar(
                text('SELECT name FROM users WHERE "battleTag" = :tag'),
                {"tag": "NightDevil#21956"},
            )
            == "NightDevil#21956"
        )

        # The FFA plays no pair, so the chain is the two 1v1 matches
        chain = connection.execute(
            text(
                "SELECT s.id, s.sequence, s.slot1_from_series_id AS feeder, "
                'p1."battleTag" AS player1, p2."battleTag" AS player2, '
                "s.player1_score, s.player2_score, s.result_kind, g.winner_side "
                "FROM series s JOIN users p1 ON p1.id = s.player1_id "
                "JOIN users p2 ON p2.id = s.player2_id "
                "LEFT JOIN series_game g ON g.series_id = s.id "
                "ORDER BY s.sequence"
            )
        ).all()
        assert [
            (
                row.sequence,
                row.player1,
                row.player2,
                row.player1_score,
                row.player2_score,
                row.result_kind,
                row.winner_side,
            )
            for row in chain
        ] == [
            (1, "React#21633", "NightDevil#21956", 1, 0, "played", "A"),
            (2, "React#21633", "NightDevil#21956", 0, 1, "played", "B"),
        ]
        # The second series takes the winner of the first through its feeder
        assert chain[0].feeder is None
        assert chain[1].feeder == chain[0].id

    downgrade_to(url, BEFORE_KOTH_BACKFILL)

    with engine.connect() as connection:
        for table in ("event_stage", "event_round", "event_division", "series"):
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        assert connection.scalar(text("SELECT count(*) FROM series_game")) == 0
        assert connection.scalar(text("SELECT count(*) FROM event_entrant")) == 0
        # The GNL season the nights never touched is still there
        assert connection.execute(text("SELECT id FROM event")).all() == [(100,)]
        assert connection.execute(
            text("SELECT id, round_id FROM koth_events ORDER BY id")
        ).all() == [(1, None), (2, None)]
        assert connection.scalar(text("SELECT count(*) FROM koth_signups")) == 3
        assert connection.scalar(text("SELECT count(*) FROM koth_matches")) == 3


def test_a_series_takes_the_entrants_of_the_event_its_round_belongs_to(
    tmp_path: Path,
) -> None:
    """The backfill names each side's entrant through the event of the round.

    A series with no round, which is every GNL row, keeps both sides null, and
    the downgrade takes the three new columns back off.
    """
    url = fresh_database(tmp_path, "sides")
    upgrade_to(url, BEFORE_SERIES_ENTRANTS)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round) "
                "VALUES (1, 'Autumn Cup', 1)"
            )
        )
        connection.execute(
            text("INSERT INTO event_round (id, season_id, number) VALUES (5, 1, 1)")
        )
        connection.execute(
            text(
                "INSERT INTO event_entrant (id, event_id, user_id, race) "
                "VALUES (11, 1, 7, 'HU'), (12, 1, 8, 'OC')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO series (id, round_id, player1_id, player2_id, "
                "host_player_id) VALUES (21, 5, 7, 8, 7), (22, NULL, 7, 8, 7)"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, entrant1_id, entrant2_id FROM series ORDER BY id")
        ).all() == [(21, 11, 12), (22, None, None)]

    downgrade_to(url, BEFORE_SERIES_ENTRANTS)

    columns = inspect(engine)
    assert "entrant1_id" not in {row["name"] for row in columns.get_columns("series")}
    assert "note" not in {row["name"] for row in columns.get_columns("event_entrant")}
    assert "answered_at" not in {
        row["name"] for row in columns.get_columns("round_availability")
    }


def test_the_swiss_ffa_and_award_rows_are_added_and_dropped(tmp_path: Path) -> None:
    """The one expand migration of the sixth events deploy, both ways."""
    url = fresh_database(tmp_path, "swiss-rows")
    upgrade_to_head(url)
    engine = create_engine(url)

    def named(table_name: str) -> set[str]:
        return {row["name"] for row in inspect(engine).get_columns(table_name)}

    assert {"swiss_rounds", "points_by_place", "lobby_size"} <= named("event_stage")
    assert "group_no" in named("event_entrant")
    assert named("series_side") == {
        "series_id",
        "side_no",
        "user_id",
        "entrant_id",
        "place",
    }
    assert {"place", "title", "awarded_at"} <= named("event_award")

    downgrade_to(url, BEFORE_SWISS_ROWS)

    tables = set(inspect(engine).get_table_names())
    assert not {"series_side", "event_award"} & tables
    assert "swiss_rounds" not in named("event_stage")
    assert "group_no" not in named("event_entrant")


KOTH_TABLES = (
    "koth_events",
    "koth_signups",
    "koth_matches",
    "koth_match_participants",
)
VIEWS = ("season_rounds", "user_season_availability")


def test_the_old_koth_tables_and_the_two_views_are_dropped_and_come_back(
    tmp_path: Path,
) -> None:
    """A night with one signup, one match and one participant is dropped with
    its tables, and so are the views the renamed tables stood behind. The
    downgrade builds all six again, empty."""
    url = fresh_database(tmp_path, "koth-drop")
    upgrade_to(url, BEFORE_KOTH_DROP)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO koth_events (id, name, event_date, is_active, "
                "bracket_1_threshold, bracket_2_threshold) "
                "VALUES (1, 'Gym KOTH', '2026-02-03 19:00:00+00:00', 1, 1450, 1600)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_signups (id, event_id, twitch_username, battle_tag, "
                "w3c_name, race, mmr, bracket, is_king, is_active) "
                "VALUES (1, 1, 'BarrenTV', 'React#21633', 'React', 'UD', 1965, 3, 0, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_matches (id, event_id, bracket, game_mode, "
                "num_teams, winner_team_number) VALUES (1, 1, 3, '1v1', 2, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO koth_match_participants (id, match_id, signup_id, "
                "team_number) VALUES (1, 1, 1, 1)"
            )
        )
    assert set(VIEWS) <= set(inspect(engine).get_view_names())

    upgrade_to(url, "head")

    inspected = inspect(engine)
    assert not set(KOTH_TABLES) & set(inspected.get_table_names())
    assert not set(VIEWS) & set(inspected.get_view_names())

    downgrade_to(url, BEFORE_KOTH_DROP)

    inspected = inspect(engine)
    assert set(KOTH_TABLES) <= set(inspected.get_table_names())
    assert set(VIEWS) <= set(inspected.get_view_names())
    # The tables come back, the rows do not; the CSV copies hold those
    with engine.connect() as connection:
        for table_name in KOTH_TABLES:
            assert connection.scalar(text(f"SELECT count(*) FROM {table_name}")) == 0
    # A night outlives the round it names, so the key clears the column
    assert [
        (key["referred_table"], key["options"].get("ondelete"))
        for key in inspect(engine).get_foreign_keys("koth_events")
    ] == [("event_round", "SET NULL")]


def test_a_past_koth_night_with_signups_closed_is_closed_by_the_upgrade(
    tmp_path: Path,
) -> None:
    """A past night with signups closed reads finished; tonight's night and a
    night still to come keep no stamp."""
    from sqlmodel import Session, col, select

    from app.models.season import Season
    from app.services.events import phase_of

    url = fresh_database(tmp_path, "closed-at")
    upgrade_to(url, BEFORE_MULTI_ENTRY)

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind, published, "
                "signups_open, starts_at) VALUES "
                "(1, 'Past night', 1, 'koth', true, false, '2025-12-24 00:00:00'), "
                "(2, 'Tonight', 1, 'koth', true, true, '2025-12-27 00:00:00'), "
                "(3, 'Next night', 1, 'koth', true, false, '2099-01-01 00:00:00')"
            )
        )

    upgrade_to(url, "head")

    with Session(engine) as session:
        stamped = {
            event.id: event.closed_at is not None
            for event in session.exec(select(Season).order_by(col(Season.id)))
        }
        assert stamped == {1: True, 2: False, 3: False}
        past = session.get(Season, 1)
        assert past is not None
        assert phase_of(session, past, counts=(2, 2, 2), last_stage=False) == (
            "finished"
        )


def test_the_tag_backfill_gives_each_real_tag_one_active_row(tmp_path: Path) -> None:
    """A stand-in tag gets no row, and a gnl- stand-in Discord id is cleared."""
    url = fresh_database(tmp_path, "tag-table")
    upgrade_to(url, BEFORE_TAG_TABLE)

    engine = create_engine(url)
    users = table(
        "users",
        *(
            column(c)
            for c in ("id", "name", "battleTag", "discordTag", "discordId", "race")
        ),
    )
    # id, battle tag, Discord tag, Discord id
    rows = [
        (1, "Member#1234", "member", "111"),
        (2, " Oldie#5678 ", "oldie#4321", "gnl-s12-17"),
        (3, "Nobody#GNL05", "Nobody#GNL05", "gnl-nobody-gnl05"),
        (4, "Fantasy_User#bettor#1234", "bettor#1234", ""),
        (5, "Review#4321", "", "999994321"),
        (6, "NoHash", "nohash", "222"),
    ]
    with engine.begin() as connection:
        for id_, tag, discord_tag, discord_id in rows:
            connection.execute(
                users.insert().values(
                    id=id_,
                    name=f"P{id_}",
                    battleTag=tag,
                    discordTag=discord_tag,
                    discordId=discord_id,
                    race="HU",
                )
            )
        connection.execute(
            text(
                "INSERT INTO w3c_ladder_matches (w3c_match_id, wc3_season, start_time, "
                "duration_s, won, user_id) VALUES "
                "('m1', 22, '2025-01-01 00:00:00', 600, true, 1), "
                "('m2', 22, '2025-01-01 00:00:00', 600, false, 6)"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        tag_rows = connection.execute(
            text(
                "SELECT user_id, tag, source, is_active FROM user_battle_tag "
                "ORDER BY user_id"
            )
        ).all()
        identity = connection.execute(
            text('SELECT id, "discordTag", "discordId" FROM users ORDER BY id')
        ).all()
        games = connection.execute(
            text(
                "SELECT m.user_id, t.tag FROM w3c_ladder_matches m "
                "LEFT JOIN user_battle_tag t ON t.id = m.battle_tag_id ORDER BY m.user_id"
            )
        ).all()

    assert [tuple(r) for r in tag_rows] == [
        (1, "Member#1234", "signup", True),
        (2, "Oldie#5678", "sheet", True),
    ]
    assert [tuple(r) for r in identity] == [
        (1, "member", "111"),
        (2, "oldie#4321", None),
        (3, None, None),
        (4, "bettor#1234", ""),
        (5, "", "999994321"),
        (6, "nohash", "222"),
    ]
    assert [tuple(r) for r in games] == [(1, "Member#1234"), (6, None)]


def test_the_tag_table_and_its_columns_are_dropped_on_downgrade(
    tmp_path: Path,
) -> None:
    """users.battleTag comes back from the active tag row, or a stand-in for a
    person with none, then the table goes."""
    url = fresh_database(tmp_path, "tag-table-down")
    upgrade_to_head(url)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO users (id, name, "discordTag", "discordId", race) '
                "VALUES (1, 'P1', NULL, NULL, 'HU'), (2, 'P2', NULL, NULL, 'HU')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO user_battle_tag (user_id, tag, source, is_active, "
                "first_seen, last_seen) VALUES "
                "(1, 'Old#1', 'sheet', false, '2025-01-01', '2025-01-01'), "
                "(1, 'P1#1', 'sheet', true, '2025-01-01', '2025-01-01')"
            )
        )

    downgrade_to(url, BEFORE_TAG_DROP)
    with engine.connect() as connection:
        assert connection.execute(
            text('SELECT id, "battleTag" FROM users ORDER BY id')
        ).all() == [(1, "P1#1"), (2, "Review#2")]

    downgrade_to(url, BEFORE_TAG_TABLE)

    inspector = inspect(engine)
    assert "user_battle_tag" not in inspector.get_table_names()
    assert "played_as" not in {
        c["name"] for c in inspector.get_columns("user_season_signup")
    }
    assert "battle_tag_id" not in {
        c["name"] for c in inspector.get_columns("w3c_ladder_matches")
    }
    with engine.connect() as connection:
        assert connection.execute(
            text('SELECT "discordTag", "discordId" FROM users WHERE id = 1')
        ).one() == ("", "")


# Each table holds a row of the event or of a row the event cascades to
UNDER_AN_EVENT = (
    "user_season_signup",
    "team_season_captain",
    "map_season",
    "event_round",
    "round_availability",
    "team_season",
    "user_team_season",
    "matches",
    "draft_series",
    "fantasy_teams",
    "fantasy_team_player",
)


def test_deleting_an_event_deletes_every_row_under_it(tmp_path: Path) -> None:
    """The database deletes them, so a delete that skips the models still
    leaves nothing behind; the people, the teams and the map stay. The
    downgrade puts back the keys that refused."""
    url = fresh_database(tmp_path, "event-cascade")
    upgrade_to_head(url)

    engine = create_engine(url)
    users = table("users", *(column(c) for c in ("id", "name", "race")))
    with engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.execute(text("PRAGMA foreign_keys = ON"))
        connection.execute(
            users.insert(),
            [{"id": i, "name": f"P{i}", "race": "HU"} for i in (1, 2)],
        )
        # The GNL league is the one the event rename writes
        connection.execute(
            text(
                "INSERT INTO teams (id, name, league_id) "
                "VALUES (1, 'Alpha', 1), (2, 'Beta', 1)"
            )
        )
        connection.execute(text("INSERT INTO maps (id, name) VALUES (1, 'Echo')"))
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round) "
                "VALUES (1, 'Season 1', 2)"
            )
        )
        for statement in (
            (
                "INSERT INTO user_season_signup (user_id, season_id, race) "
                "VALUES (1, 1, 'HU'), (2, 1, 'HU')"
            ),
            "INSERT INTO team_season (team_id, season_id) VALUES (1, 1), (2, 1)",
            (
                "INSERT INTO user_team_season (user_id, team_id, season_id) "
                "VALUES (1, 1, 1), (2, 2, 1)"
            ),
            (
                "INSERT INTO team_season_captain (team_id, season_id, user_id) "
                "VALUES (1, 1, 1)"
            ),
            "INSERT INTO map_season (map_id, season_id) VALUES (1, 1)",
            "INSERT INTO event_round (id, season_id, number) VALUES (1, 1, 1)",
            # An answer older than its round_id
            (
                "INSERT INTO round_availability (user_id, season_id, playday, "
                "available, set_by_user_id) VALUES (1, 1, 1, false, 1)"
            ),
            (
                "INSERT INTO matches (id, team1_id, team2_id, season_id, playday) "
                "VALUES (1, 1, 2, 1, 1)"
            ),
            (
                "INSERT INTO draft_series (match_id, player1_id, player2_id, "
                "host_player_id) VALUES (1, 1, 2, 1)"
            ),
            (
                "INSERT INTO fantasy_teams (id, name, season_id, captain_id) "
                "VALUES (1, 'Bets', 1, 2)"
            ),
            "INSERT INTO fantasy_team_player (fantasy_team_id, user_id) VALUES (1, 1)",
        ):
            connection.execute(text(statement))

        connection.execute(text("DELETE FROM event WHERE id = 1"))

        for table_name in UNDER_AN_EVENT:
            count = connection.scalar(text(f"SELECT count(*) FROM {table_name}"))
            assert count == 0, table_name
        for table_name, kept in (("users", 2), ("teams", 2), ("maps", 1)):
            assert connection.scalar(text(f"SELECT count(*) FROM {table_name}")) == kept

    downgrade_to(url, BEFORE_EVENT_CASCADE)
    assert [
        key["options"].get("ondelete")
        for key in inspect(engine).get_foreign_keys("team_season_captain")
        if key["constrained_columns"] == ["season_id"]
    ] == [None]


def test_the_organizer_tables_and_event_columns_are_added_and_dropped(
    tmp_path: Path,
) -> None:
    url = fresh_database(tmp_path, "organizers")
    upgrade_to_head(url)
    engine = create_engine(url)

    def event_columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("event")}

    tables = {"organizer_grant", "organizer_request", "event_organizer"}
    assert tables <= set(inspect(engine).get_table_names())
    assert {"entrant_min", "cancelled_at"} <= event_columns()

    downgrade_to(url, BEFORE_ORGANIZERS)
    assert not tables & set(inspect(engine).get_table_names())
    assert not {"entrant_min", "cancelled_at"} & event_columns()


def test_the_best_of_plan_and_the_veto_switch_are_added_and_dropped(
    tmp_path: Path,
) -> None:
    url = fresh_database(tmp_path, "cup_best_of")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns(table: str) -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(table)}

    assert "best_of_by_round" in columns("event_stage")
    assert "veto_by_best_of" in columns("event")

    downgrade_to(url, BEFORE_CUP_BEST_OF)
    assert "best_of_by_round" not in columns("event_stage")
    assert "veto_by_best_of" not in columns("event")


def test_the_race_games_floor_and_the_history_stamp_are_added_and_dropped(
    tmp_path: Path,
) -> None:
    url = fresh_database(tmp_path, "race_games")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns(table: str) -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(table)}

    assert "race_games_min" in columns("event")
    assert "w3c_history_through" in columns("users")

    downgrade_to(url, BEFORE_RACE_GAMES)
    assert "race_games_min" not in columns("event")
    assert "w3c_history_through" not in columns("users")


def test_the_map_modes_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "map_modes")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("maps")}

    assert "modes" in columns()
    downgrade_to(url, BEFORE_MAP_MODES)
    assert "modes" not in columns()


def test_the_placement_lives_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "placement")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("event_stage")}

    assert "placement_lives" in columns()
    downgrade_to(url, BEFORE_PLACEMENT)
    assert "placement_lives" not in columns()


def test_the_stage_seed_source_and_the_hide_switch_are_added_and_dropped(
    tmp_path: Path,
) -> None:
    url = fresh_database(tmp_path, "seed_controls")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns(table: str) -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(table)}

    assert "seed_source" in columns("event_stage")
    assert "hide_seeds" in columns("event")

    downgrade_to(url, BEFORE_SEED_CONTROLS)
    assert "seed_source" not in columns("event_stage")
    assert "hide_seeds" not in columns("event")


def test_the_waitlist_column_is_added_and_dropped(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "waitlist")
    upgrade_to_head(url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("event_entrant")}

    assert "waitlisted_at" in columns()
    downgrade_to(url, BEFORE_WAITLIST)
    assert "waitlisted_at" not in columns()


def test_the_cup_tables_take_the_test_cups_and_leave_every_other_series(
    tmp_path: Path,
) -> None:
    """The draws and the teams of the cups made while testing go; a KOTH
    night keeps its series and a league team stays. The downgrade gives the
    invitations back their table on `teams`."""
    url = fresh_database(tmp_path, "cup_tables")
    upgrade_to(url, BEFORE_CUP_TABLES)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Night', 1, 'koth'), (2, 'Cup', 1, 'cup')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_round (id, season_id, number) "
                "VALUES (10, 1, 1), (20, 2, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO series (id, round_id, host_player_id) "
                "VALUES (1, 10, 0), (2, 20, 0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO teams (id, name, event_id, league_id) "
                "VALUES (5, 'Cup Team', 2, NULL), "
                "(6, 'League Team', NULL, (SELECT id FROM league WHERE name = 'GNL'))"
            )
        )
        connection.execute(
            text("INSERT INTO team_season (team_id, season_id) VALUES (5, 2)")
        )
        connection.execute(
            text(
                "INSERT INTO event_entrant (id, event_id, team_id, user_id) "
                "VALUES (30, 2, 5, NULL), (31, 2, NULL, 7)"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        assert connection.execute(text("SELECT id FROM series")).all() == [(1,)]
        assert connection.execute(text("SELECT id FROM teams")).all() == [(6,)]
        assert connection.execute(text("SELECT id FROM event_entrant")).all() == [(31,)]
        assert (
            connection.execute(text("SELECT count(*) FROM team_season")).scalar() == 0
        )
    tables = set(inspect(engine).get_table_names())
    assert {"cup_series", "cup_team", "cup_team_member", "cup_team_invite"} <= tables
    assert "team_invite" not in tables
    # every team names its league again, and the cup column is gone
    teams = {c["name"]: c for c in inspect(engine).get_columns("teams")}
    assert "event_id" not in teams
    assert teams["league_id"]["nullable"] is False

    downgrade_to(url, BEFORE_CUP_TABLES)
    tables = set(inspect(create_engine(url)).get_table_names())
    assert "team_invite" in tables
    assert "event_id" in {
        c["name"] for c in inspect(create_engine(url)).get_columns("teams")
    }
    assert not {"cup_series", "cup_team", "cup_series_game"} & tables


def test_a_cup_takes_its_settings_and_its_pins_and_gives_them_back(
    tmp_path: Path,
) -> None:
    """A cup that holds divisions reads them as its choice, and a player it
    placed by hand holds both pins; the downgrade folds them back."""
    url = fresh_database(tmp_path, "cup_settings")
    upgrade_to(url, BEFORE_CUP_SETTINGS)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) VALUES "
                "(1, 'Split Cup', 1, 'cup'), (2, 'Plain Cup', 1, 'cup'), "
                "(3, 'Night', 1, 'koth')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_division (id, event_id, position, name) "
                "VALUES (1, 1, 1, 'Top'), (2, 3, 1, 'Bracket 1')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event_entrant (id, event_id, user_id, manual_placement) "
                "VALUES (10, 1, 7, 1), (11, 2, 8, 0), (12, 3, 9, 1)"
            )
        )

    upgrade_to(url, "head")

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT event_id, uses_divisions FROM cup_settings ORDER BY event_id")
        ).all() == [(1, True), (2, False)]
        assert connection.execute(
            text("SELECT entrant_id, division_pinned, seed_pinned FROM cup_entrant_pin")
        ).all() == [(10, True, True)]

    downgrade_to(url, BEFORE_CUP_SETTINGS)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, manual_placement FROM event_entrant ORDER BY id")
        ).all() == [(10, True), (11, False), (12, True)]
    tables = set(inspect(create_engine(url)).get_table_names())
    assert not {"cup_settings", "cup_entrant_pin"} & tables


def test_the_cup_rounds_come_and_go(tmp_path: Path) -> None:
    """The rounds tables and the points table arrive empty, a cup's settings
    stay, and the downgrade takes them away again."""
    url = fresh_database(tmp_path, "cup_rounds")
    upgrade_to(url, BEFORE_CUP_ROUNDS)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Cup', 1, 'cup')"
            )
        )
        connection.execute(
            text("INSERT INTO cup_settings (event_id, uses_divisions) VALUES (1, 0)")
        )

    upgrade_to(url, "head")

    tables = set(inspect(engine).get_table_names())
    assert {"cup_leg", "cup_leg_stage", "cup_leg_checkin"} <= tables
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT event_id, points_by_place FROM cup_settings")
        ).all() == [(1, None)]

    downgrade_to(url, BEFORE_CUP_ROUNDS)
    tables = set(inspect(create_engine(url)).get_table_names())
    assert not {"cup_leg", "cup_leg_stage", "cup_leg_checkin"} & tables
    assert "points_by_place" not in {
        c["name"] for c in inspect(create_engine(url)).get_columns("cup_settings")
    }


def test_the_recurring_cups_come_and_go(tmp_path: Path) -> None:
    """The rule and occurrence tables arrive empty, and the downgrade takes
    them away while the cups stay."""
    url = fresh_database(tmp_path, "cup_recurrence")
    upgrade_to(url, BEFORE_CUP_RECURRENCE)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Cup', 1, 'cup')"
            )
        )

    upgrade_to(url, "head")
    assert {"cup_recurrence", "cup_occurrence"} <= set(
        inspect(engine).get_table_names()
    )

    downgrade_to(url, BEFORE_CUP_RECURRENCE)
    tables = set(inspect(create_engine(url)).get_table_names())
    assert not {"cup_recurrence", "cup_occurrence"} & tables
    with create_engine(url).connect() as connection:
        assert connection.execute(text("SELECT id FROM event")).all() == [(1,)]


def test_the_lobby_map_comes_and_goes(tmp_path: Path) -> None:
    """A cup series takes a lobby map column, empty, and gives it back."""
    url = fresh_database(tmp_path, "lobby_map")
    upgrade_to(url, BEFORE_LOBBY_MAP)
    upgrade_to(url, "head")
    columns = {c["name"] for c in inspect(create_engine(url)).get_columns("cup_series")}
    assert "lobby_map_id" in columns
    downgrade_to(url, BEFORE_LOBBY_MAP)
    columns = {c["name"] for c in inspect(create_engine(url)).get_columns("cup_series")}
    assert "lobby_map_id" not in columns


def test_the_custom_game_switch_comes_and_goes(tmp_path: Path) -> None:
    """Every cup's settings take the custom game switch, off, and give it back."""
    url = fresh_database(tmp_path, "custom_game")
    upgrade_to(url, BEFORE_CUSTOM_GAME)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Cup', 1, 'cup')"
            )
        )
        connection.execute(
            text("INSERT INTO cup_settings (event_id, uses_divisions) VALUES (1, 0)")
        )

    upgrade_to(url, "head")
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT event_id, custom_game FROM cup_settings")
        ).all() == [(1, False)]

    downgrade_to(url, BEFORE_CUSTOM_GAME)
    assert "custom_game" not in {
        c["name"] for c in inspect(create_engine(url)).get_columns("cup_settings")
    }


def test_the_check_in_minutes_follow_the_days_and_come_and_go(tmp_path: Path) -> None:
    """The opening is the days in minutes and a blank one stays blank, no event
    closes early, and a cup over rounds takes early check-in; the downgrade
    takes both columns away."""
    url = fresh_database(tmp_path, "checkin_minutes")
    upgrade_to(url, BEFORE_CHECKIN_MINUTES)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind, checkin_days) "
                "VALUES (1, 'Season', 1, 'gnl', 3), (2, 'Open', 1, 'gnl', NULL), "
                "(3, 'Cup', 1, 'cup', 2)"
            )
        )
        connection.execute(text("INSERT INTO cup_leg (event_id, number) VALUES (3, 1)"))

    upgrade_to(url, "head")
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id, checkin_opens_minutes, checkin_closes_minutes, "
                "early_checkin FROM event ORDER BY id"
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        (1, 4320, None, False),
        (2, None, None, False),
        (3, 2880, None, True),
    ]

    downgrade_to(url, BEFORE_CHECKIN_MINUTES)
    columns = {c["name"] for c in inspect(create_engine(url)).get_columns("event")}
    assert not {"checkin_opens_minutes", "checkin_closes_minutes"} & columns


def test_the_check_in_close_stamps_start_null_and_come_and_go(tmp_path: Path) -> None:
    """An event and a round of a cup that exist before the migration read no
    close; the downgrade takes both columns away."""
    url = fresh_database(tmp_path, "checkin_close")
    upgrade_to(url, BEFORE_CHECKIN_CLOSE)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Cup', 1, 'cup')"
            )
        )
        connection.execute(text("INSERT INTO cup_leg (event_id, number) VALUES (1, 1)"))

    upgrade_to(url, "head")
    with engine.connect() as connection:
        stamps = [
            connection.execute(text(f"SELECT checkin_closed_at FROM {name}")).all()
            for name in ("event", "cup_leg")
        ]
    assert stamps == [[(None,)], [(None,)]]

    downgrade_to(url, BEFORE_CHECKIN_CLOSE)
    inspector = inspect(create_engine(url))
    for name in ("event", "cup_leg"):
        columns = {c["name"] for c in inspector.get_columns(name)}
        assert "checkin_closed_at" not in columns


def test_the_old_bot_settings_go_and_every_other_setting_stays(tmp_path: Path) -> None:
    """The six keys only the old bot read are deleted; the rows the app reads
    stay, and the downgrade puts nothing back."""
    url = fresh_database(tmp_path, "old_bot_settings")
    upgrade_to(url, BEFORE_OLD_BOT_SETTINGS)
    old = [
        "captain_coach_role",
        "admin_role",
        "signup_channel_id",
        "dashboard_channel_id",
        "fantasy_dashboard_channel_id",
        "scheduling_channel_id",
    ]
    kept = ["results_channel_id", "content_channel_id", "discord_invite_url"]
    engine = create_engine(url)
    with engine.begin() as connection:
        for key in old + kept:
            connection.execute(
                text("INSERT INTO settings (key, value) VALUES (:key, '1')"),
                {"key": key},
            )

    upgrade_to(url, "head")
    with engine.connect() as connection:
        keys = connection.execute(text("SELECT key FROM settings ORDER BY key")).all()
    assert [key for (key,) in keys] == sorted(kept)

    downgrade_to(url, BEFORE_OLD_BOT_SETTINGS)
    with engine.connect() as connection:
        keys = connection.execute(text("SELECT key FROM settings ORDER BY key")).all()
    assert [key for (key,) in keys] == sorted(kept)


def test_each_binding_becomes_a_rule_of_one_season(tmp_path: Path) -> None:
    """A binding of the current or every season moves into the current GNL
    season, a season binding keeps its season, and what no season can hold
    goes; the downgrade marks every rule a synced season binding."""
    url = fresh_database(tmp_path, "season-rules")
    upgrade_to(url, BEFORE_SEASON_RULES)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) VALUES "
                "(1, 'Season 1', 2, 'gnl'), (2, 'Season 2', 2, 'gnl')"
            )
        )
        connection.execute(
            text("INSERT INTO settings (key, value) VALUES ('current_gnl_season', '2')")
        )
        connection.execute(
            text(
                "INSERT INTO teams (id, name, league_id) VALUES "
                "(1, 'Alpha', (SELECT id FROM league WHERE name = 'GNL')), "
                "(2, 'Beta', (SELECT id FROM league WHERE name = 'GNL'))"
            )
        )
        connection.execute(
            text("INSERT INTO team_season (team_id, season_id) VALUES (1, 2)")
        )
        connection.execute(
            text(
                "INSERT INTO discord_role_binding "
                "(id, kind, scope, season_id, team_id, discord_role, synced) VALUES "
                "(1, 'team', 'all', NULL, 1, 'alpha', TRUE), "
                "(2, 'team', 'current', NULL, 2, 'beta', TRUE), "
                "(3, 'gnl_participant', 'season', 1, NULL, 'season-1', FALSE), "
                "(4, 'captain', 'current', NULL, NULL, 'captains', TRUE), "
                "(5, 'fantasy', 'current', NULL, NULL, 'fantasy', FALSE), "
                "(6, 'champion', 'season', 1, NULL, 'champions', TRUE)"
            )
        )
        connection.execute(
            text("INSERT INTO discord_role_hidden (discord_role) VALUES ('muted')")
        )

    upgrade_to_head(url)
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT id, kind, season_id, team_id, discord_role "
                "FROM discord_role_binding ORDER BY id"
            )
        ).all() == [
            (1, "team", 2, 1, "alpha"),
            (3, "gnl_participant", 1, None, "season-1"),
            (5, "fantasy", 2, None, "fantasy"),
        ]
    columns = {
        column["name"] for column in inspect(engine).get_columns("discord_role_binding")
    }
    assert not {"scope", "synced"} & columns
    assert "discord_role_hidden" not in inspect(engine).get_table_names()

    downgrade_to(url, BEFORE_SEASON_RULES)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT id, scope, synced FROM discord_role_binding ORDER BY id")
        ).all() == [(1, "season", 1), (3, "season", 1), (5, "season", 1)]
    assert "discord_role_hidden" in inspect(engine).get_table_names()


def test_a_signup_made_before_the_time_was_stored_has_none(tmp_path: Path) -> None:
    url = fresh_database(tmp_path, "signup-time")
    upgrade_to(url, BEFORE_SIGNUP_TIME)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO event (id, name, series_per_round, kind) "
                "VALUES (1, 'Season 1', 2, 'gnl')"
            )
        )
        connection.execute(
            text("INSERT INTO users (id, name, race) VALUES (1, 'P1', 'HU')")
        )
        connection.execute(
            text(
                "INSERT INTO user_season_signup (user_id, season_id, race) "
                "VALUES (1, 1, 'HU')"
            )
        )

    upgrade_to_head(url)

    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT user_id, signed_up_at FROM user_season_signup")
        ).all()
    assert [tuple(row) for row in stored] == [(1, None)]
    downgrade_to(url, BEFORE_SIGNUP_TIME)
    columns = {c["name"] for c in inspect(engine).get_columns("user_season_signup")}
    assert "signed_up_at" not in columns
