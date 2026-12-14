"""A walk-in's new battle tag is asked about at W3Champions before it is written.

The public self signup of an `anyone` event, the Twitch chat command and the
open KOTH signup route ask about a tag no player holds. A tag W3Champions does
not know is refused and writes nothing; no answer takes the signup. A held tag,
a member's own signup and an organizer's hand-add ask nothing.
"""

from typing import Any

import pytest
from httpx2 import Client
from sqlalchemy import func
from sqlmodel import col, select

from app.core.db import Session
from app.models.base import ident
from app.models.enums import EventKind, Race, SignupPolicy
from app.models.user import User
from app.models.user_battle_tag import UserBattleTag
from app.services.koth.signup import SYNC_TIMEOUT
from app.services.w3c import W3CService
from tests.test_event_entrants import Member, entrants
from tests.test_event_entrants import sign_up as self_sign_up
from tests.test_events import add_event
from tests.test_koth_night import chat, open_night
from tests.test_koth_night import sign_up as chat_sign_up

# A KOTH signup asks W3Champions for a rating too; it knows nobody here
pytestmark = pytest.mark.usefixtures("quiet_w3c")

UNKNOWN = "W3Champions does not know Alpha#2222. Check the number after the #."


def w3c_answers(
    monkeypatch: pytest.MonkeyPatch, known: bool | None
) -> list[tuple[str, float]]:
    """W3Champions answers `known` for every tag; each ask comes back with its timeout."""
    asked: list[tuple[str, float]] = []

    def knows(self: W3CService, bnet_name: str) -> bool | None:
        # The app holds no transaction open while it waits on W3Champions
        assert Session.kw["bind"].pool.checkedout() == 0
        asked.append((bnet_name, self.timeout))
        return known

    monkeypatch.setattr(W3CService, "knows_player", knows)
    return asked


def holder(*tags: str, active: str | None = None) -> int:
    """A player who holds these tags, oldest first; `active` names the active one."""
    with Session.begin() as session:
        user = User(
            name=tags[0].split("#")[0], discordTag="", discordId="", race=Race.HU
        )
        session.add(user)
        session.flush()
        for tag in tags:
            session.add(
                UserBattleTag(
                    user_id=ident(user),
                    tag=tag,
                    source="signup",
                    is_active=tag == (active or tags[0]),
                )
            )
            session.flush()
        return ident(user)


def people() -> int:
    """How many player rows exist."""
    with Session.begin() as session:
        return session.scalar(select(func.count()).select_from(User)) or 0


def tag_rows(tag: str) -> int:
    """How many tag rows hold this tag, whatever its case."""
    with Session.begin() as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(UserBattleTag)
                .where(func.lower(col(UserBattleTag.tag)) == tag.lower())
            )
            or 0
        )


def walk_in_event() -> int:
    return add_event(kind=EventKind.koth, signup_policy=SignupPolicy.anyone)


def test_a_self_signup_with_a_tag_w3champions_does_not_know_writes_nothing(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = w3c_answers(monkeypatch, known=False)
    event = walk_in_event()
    before = people()

    resp = self_sign_up(client, event, battle_tag=" Alpha#2222 ", race="NE")

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": UNKNOWN}
    assert asked == [("Alpha#2222", SYNC_TIMEOUT)]
    assert (people(), tag_rows("Alpha#2222")) == (before, 0)
    assert entrants(client, event) == []


def test_the_refusal_names_the_one_player_who_holds_a_tag_of_that_name(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name before the # matches without case; two holders name nobody."""
    w3c_answers(monkeypatch, known=False)
    event = walk_in_event()
    holder("Alpha#1111")
    holder("Alphabet#4444")
    before = people()

    one = self_sign_up(client, event, battle_tag="Alpha#2222")
    folded = self_sign_up(client, event, battle_tag="alpha#2222")
    holder("ALPHA#3333")
    two = self_sign_up(client, event, battle_tag="Alpha#2222")

    assert one.status_code == 400, one.text
    assert one.json() == {
        "error": "W3Champions does not know Alpha#2222. Did you mean Alpha#1111?"
    }
    assert folded.json() == {
        "error": "W3Champions does not know alpha#2222. Did you mean Alpha#1111?"
    }
    assert two.status_code == 400, two.text
    assert two.json() == {"error": UNKNOWN}
    assert (people(), tag_rows("Alpha#2222")) == (before + 1, 0)
    assert entrants(client, event) == []


def test_a_player_with_several_tags_of_that_name_is_named_by_the_active_one(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The active tag when it has that name, else the oldest tag of that name."""
    w3c_answers(monkeypatch, known=False)
    event = walk_in_event()
    holder("Alpha#1111", "Alpha#5555", active="Alpha#5555")
    holder("Beta#7777", "Omega#6666", "Omega#1111", active="Beta#7777")

    alpha = self_sign_up(client, event, battle_tag="Alpha#2222")
    omega = self_sign_up(client, event, battle_tag="Omega#2222")

    assert alpha.json() == {
        "error": "W3Champions does not know Alpha#2222. Did you mean Alpha#5555?"
    }
    assert omega.json() == {
        "error": "W3Champions does not know Omega#2222. Did you mean Omega#6666?"
    }


def test_a_chat_line_with_a_tag_w3champions_does_not_know_answers_the_refusal(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat form answers the refusal as its one line; the JSON form as a 400."""
    asked = w3c_answers(monkeypatch, known=False)
    night = open_night(client, auth_headers)
    before = people()

    line = chat(client, "Alpha%232222%20human")
    json_form = chat_sign_up(client, "Alpha#2222", "alpha", "human")

    assert line.status_code == 200, line.text
    assert line.text == UNKNOWN
    assert json_form.status_code == 400, json_form.text
    assert json_form.json() == {"error": UNKNOWN}
    assert asked == [("Alpha#2222", SYNC_TIMEOUT)] * 2
    assert (people(), tag_rows("Alpha#2222")) == (before, 0)
    assert entrants(client, night["id"]) == []


def test_the_open_koth_signup_route_refuses_a_tag_w3champions_does_not_know(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route that takes a typed tag with no token holds the same rule."""
    asked = w3c_answers(monkeypatch, known=False)
    night = open_night(client, auth_headers)
    before = people()

    resp = client.post(
        "/koth/signups",
        json={
            "client_token": "",
            "twitch_username": "alpha",
            "battle_tag": "Alpha#2222",
        },
    )

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": UNKNOWN}
    assert asked == [("Alpha#2222", SYNC_TIMEOUT)]
    assert (people(), tag_rows("Alpha#2222")) == (before, 0)
    assert entrants(client, night["id"]) == []


@pytest.mark.parametrize("known", [True, None])
def test_the_open_koth_signup_route_takes_a_known_tag_and_no_answer(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    known: bool | None,
) -> None:
    asked = w3c_answers(monkeypatch, known=known)
    night = open_night(client, auth_headers)

    resp = client.post(
        "/koth/signups",
        json={
            "client_token": "",
            "twitch_username": "alpha",
            "battle_tag": "Alpha#2222",
        },
    )

    assert resp.status_code == 201, resp.text
    assert asked == [("Alpha#2222", SYNC_TIMEOUT)]
    assert tag_rows("Alpha#2222") == 1
    assert len(entrants(client, night["id"])) == 1


@pytest.mark.parametrize(
    "event,body,refusal",
    [
        ({"signups_open": False}, {}, "Signups are closed for this event"),
        ({"published": False}, {}, "Signups are closed for this event"),
        ({}, {"race": None}, "Name the race you sign up on"),
    ],
)
def test_the_signups_own_refusals_come_first_and_ask_nothing(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, Any],
    body: dict[str, Any],
    refusal: str,
) -> None:
    """A closed event, a draft and a missing race refuse as before the check."""
    asked = w3c_answers(monkeypatch, known=False)
    event_id = add_event(
        kind=EventKind.koth, signup_policy=SignupPolicy.anyone, **event
    )

    resp = self_sign_up(client, event_id, battle_tag="Alpha#2222", **body)

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": refusal}
    assert asked == []
    assert tag_rows("Alpha#2222") == 0


def test_no_answer_from_w3champions_takes_the_walk_in_at_both_doors(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signup never fails because W3Champions is down."""
    asked = w3c_answers(monkeypatch, known=None)
    night = open_night(client, auth_headers)
    before = people()

    site = self_sign_up(client, night["id"], battle_tag="Gamma#3333", race="HU")
    line = chat(client, "Delta%234444%20human")

    assert site.status_code == 201, site.text
    assert line.status_code == 200, line.text
    assert line.text.startswith("streamer is signed up")
    assert asked == [("Gamma#3333", SYNC_TIMEOUT), ("Delta#4444", SYNC_TIMEOUT)]
    assert people() == before + 2
    assert (tag_rows("Gamma#3333"), tag_rows("Delta#4444")) == (1, 1)
    tags = [row["user"]["battleTag"] for row in entrants(client, night["id"])]
    assert tags == ["Gamma#3333", "Delta#4444"]


def test_a_tag_w3champions_knows_signs_up_at_both_doors(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = w3c_answers(monkeypatch, known=True)
    night = open_night(client, auth_headers)

    site = self_sign_up(client, night["id"], battle_tag="Known#1234", race="HU")
    line = chat(client, "Sure%235678%20human")

    assert site.status_code == 201, site.text
    assert site.json()["user"]["battleTag"] == "Known#1234"
    assert line.text.startswith("streamer is signed up")
    assert asked == [("Known#1234", SYNC_TIMEOUT), ("Sure#5678", SYNC_TIMEOUT)]
    tags = [row["user"]["battleTag"] for row in entrants(client, night["id"])]
    assert tags == ["Known#1234", "Sure#5678"]


def test_a_tag_a_player_holds_is_never_asked_about(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The held tag finds its player at both doors, whatever its case."""
    asked = w3c_answers(monkeypatch, known=False)
    night = open_night(client, auth_headers)
    holder("Held#1111")
    holder("Kept#2222")
    before = people()

    site = self_sign_up(client, night["id"], battle_tag="held#1111", race="HU")
    line = chat(client, "Kept%232222%20human")

    assert site.status_code == 201, site.text
    assert line.text.startswith("streamer is signed up")
    assert asked == []
    assert people() == before
    tags = [row["user"]["battleTag"] for row in entrants(client, night["id"])]
    assert tags == ["Held#1111", "Kept#2222"]


def test_a_tag_of_the_wrong_shape_is_refused_by_its_shape_first(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = w3c_answers(monkeypatch, known=False)

    resp = self_sign_up(client, walk_in_event(), battle_tag="Alpha#12")

    assert resp.status_code == 400, resp.text
    assert "Name#1234" in resp.json()["error"]
    assert asked == []


def test_an_organizer_adds_a_tag_w3champions_does_not_know(
    client: Client, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-add is the organizer's word, so it asks nothing."""
    asked = w3c_answers(monkeypatch, known=False)
    event = walk_in_event()
    before = people()

    resp = client.post(
        f"/events/{event}/entrants/admin",
        json={"battle_tag": "Alpha#2222", "race": "HU"},
        headers=auth_headers,
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["user"]["battleTag"] == "Alpha#2222"
    assert asked == []
    assert (people(), tag_rows("Alpha#2222")) == (before + 1, 1)
    assert [row["user"]["battleTag"] for row in entrants(client, event)] == [
        "Alpha#2222"
    ]


def test_a_members_own_signup_and_a_members_event_never_ask(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a walk-in names a tag to write: a member enters as their own row."""
    asked = w3c_answers(monkeypatch, known=False)
    walk_in = walk_in_event()
    members_cup = add_event(kind=EventKind.cup, name="Members Cup")
    before = people()

    own = self_sign_up(client, walk_in, member("1"))
    typed = self_sign_up(client, members_cup, member("2"), battle_tag="Alpha#2222")

    assert own.status_code == 201, own.text
    assert own.json()["user"]["battleTag"] == "P1#1111"
    assert typed.status_code == 201, typed.text
    assert typed.json()["user"]["battleTag"] == "P2#2222"
    assert asked == []
    assert (people(), tag_rows("Alpha#2222")) == (before, 0)
