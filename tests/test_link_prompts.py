"""Suggestions of an earlier player, and the notice of a tag taken by a verify.

Only a tag Battle.net verified joins an earlier player to a login unasked. A
login holding the sheet's tag unverified, a name-search guess, or the sheet's
Discord name gets a suggestion it answers once; a player two logins could be
is suggested to neither. An admin moving a tag never makes it verified. A
new walk-in tag whose name one member carries is suggested to that member.
"""

import io
import itertools
from collections.abc import Callable
from typing import Any

from httpx2 import Client
from sqlalchemy import select
from sqlmodel import col

from app.core.db import Session
from app.models.enums import EventKind, Race, SignupPolicy
from app.models.link_prompt import LinkPrompt
from app.models.relationships import DBUserSeasonSignup
from app.models.user import User
from app.models.user_battle_tag import UserBattleTag
from app.services.link_prompts import suggest
from tests.conftest import write_workbook
from tests.test_battlenet_link import finish
from tests.test_event_entrants import sign_up
from tests.test_events import add_event
from tests.test_season_import import SHEETS, _post
from tests.test_tag_routes import no_login_person


def _suggest(
    person_id: int, reason: str, tag: str | None = None, user_id: int | None = None
) -> None:
    with Session.begin() as session:
        person = session.get(User, person_id)
        assert person is not None
        suggest(session, person, reason, tag=tag, user_id=user_id)


def _prompts(client: Client, headers: dict[str, str]) -> list[dict[str, Any]]:
    resp = client.get("/users/me/prompts", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_the_login_holding_the_tag_sees_the_suggestion_and_accepting_joins(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person("Older#1234", "Old")
    _suggest(old, "sheet", tag="p1#1111")

    [prompt] = _prompts(client, member())
    assert (prompt["kind"], prompt["name"], prompt["tag"]) == (
        "suggest",
        "Old",
        "p1#1111",
    )
    assert _prompts(client, member("2")) == []

    resp = client.post(
        f"/users/me/prompts/{prompt['id']}", json={"accept": True}, headers=member()
    )

    assert resp.status_code == 200, resp.text
    assert {(t["tag"], t["verified"]) for t in resp.json()["tags"]} == {
        ("P1#1111", False),
        ("Older#1234", False),
    }
    with Session() as session:
        assert session.get(User, old) is None
    assert _prompts(client, member()) == []


def test_a_dismissed_suggestion_never_comes_back(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person()
    _suggest(old, "sheet", tag="P1#1111")
    [prompt] = _prompts(client, member())

    resp = client.post(
        f"/users/me/prompts/{prompt['id']}", json={"accept": False}, headers=member()
    )

    assert resp.status_code == 200, resp.text
    assert _prompts(client, member()) == []
    with Session() as session:
        assert session.get(User, old) is not None


def test_one_dismiss_closes_every_suggestion_of_the_player_to_the_login(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person()
    _suggest(old, "sheet", tag="P1#1111")
    _suggest(old, "discord", user_id=seeded["player_ids"][0])
    [prompt] = _prompts(client, member())
    assert prompt["tag"] == "P1#1111"

    resp = client.post(
        f"/users/me/prompts/{prompt['id']}", json={"accept": False}, headers=member()
    )

    assert resp.status_code == 200, resp.text
    assert _prompts(client, member()) == []


def test_a_player_two_logins_could_be_is_suggested_to_neither(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person()
    _suggest(old, "sheet", tag="P1#1111")
    _suggest(old, "discord", user_id=seeded["player_ids"][1])

    assert _prompts(client, member()) == []
    assert _prompts(client, member("2")) == []


def test_another_logins_prompt_cannot_be_answered(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person()
    _suggest(old, "sheet", tag="P1#1111")
    [prompt] = _prompts(client, member())

    resp = client.post(
        f"/users/me/prompts/{prompt['id']}", json={"accept": True}, headers=member("2")
    )

    assert resp.status_code == 404
    with Session() as session:
        assert session.get(User, old) is not None


def test_an_admin_move_leaves_the_tag_unverified(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    auth_headers: dict[str, str],
) -> None:
    p1, p2 = seeded["player_ids"][:2]
    with Session.begin() as session:
        row = session.scalars(
            select(UserBattleTag).where(col(UserBattleTag.user_id) == p1)
        ).one()
        row.bnet_account_id = "acc-1"
        tag_id = row.id

    resp = client.post(
        f"/users/{p1}/tags/{tag_id}/move", json={"to_user_id": p2}, headers=auth_headers
    )

    assert resp.status_code == 200, resp.text
    assert {(t["tag"], t["verified"]) for t in resp.json()["tags"]} >= {
        ("P1#1111", False)
    }


def _login(
    discord_id: str, tag: str, account: str | None = None, name: str | None = None
) -> int:
    with Session.begin() as session:
        user = User(
            name=name or f"login{discord_id}", discordId=discord_id, race=Race.HU
        )
        session.add(user)
        session.flush()
        assert user.id is not None
        session.add(
            UserBattleTag(
                user_id=user.id,
                tag=tag,
                source="signup",
                is_active=True,
                bnet_account_id=account,
            )
        )
        return user.id


def _history_book(**suggested: str) -> io.BytesIO:
    """The default workbook with P1 as an earlier player (no Discord), and a
    Suggested Tag column."""
    columns, rows = SHEETS["Players"]
    # a history workbook writes stand-ins where the sheet has no Discord account
    rows = [
        [*r[:3], "P1#GNL01", "gnl-p1", *r[5:]] if r[1] == "P1" else list(r)
        for r in rows
    ]
    sheets = dict(SHEETS)
    sheets["Players"] = (
        [*columns, "Suggested Tag"],
        [[*r, suggested.get(r[1])] for r in rows],
    )
    return write_workbook(sheets)


def _signed_up(user_id: int) -> bool:
    with Session() as session:
        return (
            session.scalars(
                select(DBUserSeasonSignup).where(
                    col(DBUserSeasonSignup.user_id) == user_id
                )
            ).first()
            is not None
        )


def test_an_import_suggests_a_player_whose_tag_a_login_holds_unverified(
    client: Client, auth_headers: dict[str, str], member: Callable[..., dict[str, str]]
) -> None:
    login = _login("900", "P1#1111")

    assert _post(client, _history_book(), auth_headers).status_code == 200

    assert not _signed_up(login)
    [prompt] = _prompts(client, member("900"))
    assert (prompt["name"], prompt["seasons"]) == ("P1", ["Season 9"])
    with Session() as session:
        person = session.get(User, prompt["person_id"])
        assert person is not None and person.battleTag is None


def test_an_import_joins_a_login_that_verified_the_tag(
    client: Client, auth_headers: dict[str, str], member: Callable[..., dict[str, str]]
) -> None:
    login = _login("900", "P1#1111", account="acc-1")

    assert _post(client, _history_book(), auth_headers).status_code == 200

    assert _signed_up(login)
    assert _prompts(client, member("900")) == []


def test_a_suggested_tag_is_a_suggestion_and_no_tag_row(
    client: Client, auth_headers: dict[str, str], member: Callable[..., dict[str, str]]
) -> None:
    _login("901", "Guess#4242")

    assert (
        _post(client, _history_book(P1="Guess#4242"), auth_headers).status_code == 200
    )

    [prompt] = _prompts(client, member("901"))
    assert (prompt["name"], prompt["tag"]) == ("P1", "Guess#4242")
    with Session() as session:
        reasons = session.scalars(select(col(LinkPrompt.reason))).all()
    assert reasons == ["probable"]


def test_verifying_the_tag_joins_the_player_a_sheet_suggestion_names(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    old = no_login_person("Older#1234", "Old")
    _suggest(old, "sheet", tag="P1#1111")
    guess = no_login_person("Guess#2222", "Guess")
    _suggest(guess, "probable", tag="P1#1111")

    status, body = finish(client, member(), "acc-1", "P1#1111")

    assert status == 200, body
    with Session() as session:
        assert session.get(User, old) is None
        assert session.get(User, guess) is not None


def test_reading_the_prompts_closes_nothing(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    _suggest(no_login_person(), "sheet", tag="P1#1111")

    first = _prompts(client, member())

    assert _prompts(client, member()) == first
    assert len(first) == 1


def _people_named(name: str) -> int:
    with Session() as session:
        return len(session.scalars(select(User).where(col(User.name) == name)).all())


def test_a_reimport_after_accept_joins_the_login_and_writes_no_second_player(
    client: Client, auth_headers: dict[str, str], member: Callable[..., dict[str, str]]
) -> None:
    login = _login("900", "P1#1111")
    assert _post(client, _history_book(), auth_headers).status_code == 200
    [prompt] = _prompts(client, member("900"))
    accepted = client.post(
        f"/users/me/prompts/{prompt['id']}",
        json={"accept": True},
        headers=member("900"),
    )
    assert accepted.status_code == 200, accepted.text

    assert _post(client, _history_book(), auth_headers).status_code == 200

    assert _signed_up(login)
    assert _people_named("P1") == 0
    assert _prompts(client, member("900")) == []


def test_a_reimport_after_dismiss_reuses_the_earlier_player(
    client: Client, auth_headers: dict[str, str], member: Callable[..., dict[str, str]]
) -> None:
    _login("900", "P1#1111")
    assert _post(client, _history_book(), auth_headers).status_code == 200
    [prompt] = _prompts(client, member("900"))
    client.post(
        f"/users/me/prompts/{prompt['id']}",
        json={"accept": False},
        headers=member("900"),
    )

    assert _post(client, _history_book(), auth_headers).status_code == 200

    assert _people_named("P1") == 1
    assert _prompts(client, member("900")) == []


_NIGHTS = itertools.count(1)


def _walk_in(client: Client, tag: str) -> int:
    """A guest signs the tag up to a new open KOTH night; the row it enters."""
    event = add_event(
        kind=EventKind.koth,
        signup_policy=SignupPolicy.anyone,
        name=f"Night {next(_NIGHTS)}",
    )
    resp = sign_up(client, event, verify=False, battle_tag=tag, race="NE")
    assert resp.status_code == 201, resp.text
    return resp.json()["user"]["id"]


def _rows() -> list[tuple[str, str, int | None, str | None, int | None, bool]]:
    """Every prompt row: kind, reason, user_id, tag, person_id, open."""
    with Session() as session:
        return [
            (p.kind, p.reason, p.user_id, p.tag, p.person_id, p.closed_at is None)
            for p in session.scalars(select(LinkPrompt).order_by(col(LinkPrompt.id)))
        ]


def test_a_walk_in_on_a_members_name_is_suggested_and_accepting_joins(
    client: Client, member: Callable[..., dict[str, str]]
) -> None:
    alpha = _login("901", "Alpha#1111", name="Alpha")

    walk_in = _walk_in(client, "Alpha#2222")

    assert _rows() == [("suggest", "name", alpha, "Alpha#2222", walk_in, True)]
    [prompt] = _prompts(client, member("901"))
    assert (prompt["kind"], prompt["tag"], prompt["person_id"], prompt["name"]) == (
        "suggest",
        "Alpha#2222",
        walk_in,
        "Alpha",
    )
    resp = client.post(
        f"/users/me/prompts/{prompt['id']}",
        json={"accept": True},
        headers=member("901"),
    )
    assert resp.status_code == 200, resp.text
    assert {t["tag"] for t in resp.json()["tags"]} == {"Alpha#1111", "Alpha#2222"}
    with Session() as session:
        assert session.get(User, walk_in) is None


def test_a_walk_in_no_member_is_named_for_writes_nothing(client: Client) -> None:
    _login("901", "Delta#1111", name="Delta")

    _walk_in(client, "Alpha#2222")

    assert _rows() == []


def test_a_walk_in_two_members_are_named_for_writes_nothing(client: Client) -> None:
    _login("901", "Alpha#1111", name="Alpha")
    _login("902", "Alpha#3333", name="Delta")

    _walk_in(client, "Alpha#2222")

    assert _rows() == []


def test_a_walk_in_named_for_a_player_with_no_login_writes_nothing(
    client: Client,
) -> None:
    no_login_person("Alpha#1111", "Alpha")

    _walk_in(client, "Alpha#2222")

    assert _rows() == []


def test_a_walk_in_name_matches_its_wildcards_as_text(client: Client) -> None:
    _login("901", "Abcd#1111", name="Delta")

    _walk_in(client, "Ab_d#2222")

    assert _rows() == []


def test_a_walk_in_finds_the_member_through_a_tag_they_hold(
    client: Client, member: Callable[..., dict[str, str]]
) -> None:
    alpha = _login("901", "Bravo#111", name="Alpha")

    walk_in = _walk_in(client, "Bravo#222")

    assert _rows() == [("suggest", "name", alpha, "Bravo#222", walk_in, True)]
    [prompt] = _prompts(client, member("901"))
    assert (prompt["tag"], prompt["person_id"]) == ("Bravo#222", walk_in)


def test_a_walk_in_finds_the_member_through_their_name_alone(client: Client) -> None:
    alpha = _login("901", "Zulu#1111", name="Alpha")

    walk_in = _walk_in(client, "Alpha#2222")

    assert _rows() == [("suggest", "name", alpha, "Alpha#2222", walk_in, True)]


def test_a_walk_in_name_that_only_starts_a_members_tag_writes_nothing(
    client: Client,
) -> None:
    _login("901", "Alpha#1111", name="Delta")

    _walk_in(client, "Al#2222")

    assert _rows() == []


def test_a_known_walk_in_tag_writes_no_second_prompt_and_not_me_stays_closed(
    client: Client, member: Callable[..., dict[str, str]]
) -> None:
    alpha = _login("901", "Alpha#1111", name="Alpha")
    walk_in = _walk_in(client, "Alpha#2222")

    assert _walk_in(client, "Alpha#2222") == walk_in
    [prompt] = _prompts(client, member("901"))
    resp = client.post(
        f"/users/me/prompts/{prompt['id']}",
        json={"accept": False},
        headers=member("901"),
    )
    assert resp.status_code == 200, resp.text
    assert _prompts(client, member("901")) == []
    assert _walk_in(client, "Alpha#2222") == walk_in

    assert _rows() == [("suggest", "name", alpha, "Alpha#2222", walk_in, False)]
