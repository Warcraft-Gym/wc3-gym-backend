"""A score write posts the result card in the results channel once, and a
corrected score edits that post. The card hides the score and every game's
replay behind a spoiler, the third game too, so the count gives nothing away."""

from collections.abc import Callable
from typing import Any

import pytest
from httpx2 import Client

from app.core.db import Session
from app.models.series import Series
from app.models.series_cast import SeriesCast
from app.models.settings import Settings
from app.services import discord
from tests.test_discord_auth import SESSION
from tests.test_discord_cast_post import as_member, claim

RESULTS = f"{discord.API_URL}/channels/results/messages"
VOD = "https://youtu.be/abcDEF12345"


def report(
    client: Client, series_id: int, headers: dict[str, str], p1: int, p2: int
) -> None:
    resp = client.put(
        f"/player-series/{series_id}",
        headers=headers,
        data={
            "action": "score_updated",
            "player1_score": str(p1),
            "player2_score": str(p2),
        },
    )
    assert resp.status_code == 200, resp.text


@pytest.fixture
def results_channel() -> None:
    with Session.begin() as session:
        session.add(Settings(key="results_channel_id", value="results"))


def cast_before_the_result(
    client: Client, seeded: dict[str, Any], vod_url: str | None = None
) -> int:
    """P1's cast of the open series, claimed while it is still to play; its id."""
    series_id = seeded["series_open_id"]
    with Session.begin() as session:
        session.add(
            SeriesCast(
                series_id=series_id,
                user_id=seeded["player_ids"][0],
                channel_url="https://twitch.tv/gnlcaster",
                vod_url=vod_url,
            )
        )
    return client.get(f"/series/{series_id}/casts").json()[0]["id"]


def text(call: tuple[str, str, Any]) -> str:
    """The description of the card a call posted or edited."""
    return call[2]["embeds"][0]["description"]


def test_a_result_posts_once_and_a_correction_edits_it(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_URL", "https://gnl.test/")
    series_id = seeded["series_open_id"]
    with Session.begin() as session:
        assert session.get(Series, series_id)
        session.add(
            SeriesCast(
                series_id=series_id,
                channel_url="https://twitch.tv/gnlcaster",
                vod_url="https://www.twitch.tv/videos/123",
            )
        )
    headers = member("2")
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, headers, 2, 0)
    assert [call[:2] for call in discord_calls] == [("POST", RESULTS)]
    card = discord_calls[0][2]
    assert card["content"] == ""
    lines = card["embeds"][0]["description"].splitlines()
    assert lines[0] == "## SL · Season 1"
    assert lines[1].startswith("Round 1")
    assert lines[3] == "### Team Alpha (Alpha) vs Team Beta (Beta)"
    assert lines[4] == (
        "🇺🇸 **[P2](<https://gnl.test/player/P2%232222>)**"
        " vs 🇸🇪 **[P4](<https://gnl.test/player/P4%234444>)**"
    )
    assert lines[6] == "**Result** ||P2 2-0 P4||"
    replay = f"https://r2.test/development/replays/{series_id}"
    assert lines[7:10] == [
        f"Game 1 · ||[Download replay](<{replay}/game1.w3g>)||",
        f"Game 2 · ||[Download replay](<{replay}/game2.w3g>)||",
        "Game 3 · ||Game not played||",
    ]
    assert lines[11:13] == [
        "**VODs**",
        "- <https://www.twitch.tv/videos/123> · twitch.tv/gnlcaster",
    ]
    assert lines[14] == f"[Match page](<https://gnl.test/match/{seeded['match_id']}>)"
    assert card["embeds"][0]["footer"]["text"] == "MMR not synced yet"

    # The calls stay, because the fake numbers each post by the posts before it
    first = len(discord_calls)
    replay_uploaded(series_id, 3)
    report(client, series_id, headers, 2, 1)
    # The card is edited, and the note beside it names the player who changed it
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1"),
        ("POST", RESULTS),
    ]
    lines = discord_calls[first][2]["embeds"][0]["description"].splitlines()
    assert lines[6] == "**Result** ||P2 2-1 P4||"
    assert lines[9] == f"Game 3 · ||[Download replay](<{replay}/game3.w3g>)||"


def test_the_same_score_again_and_no_setting_post_nothing(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
) -> None:
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    assert discord_calls == []


def test_a_vod_pasted_after_the_result_edits_the_card_and_a_cleared_one_leaves_it(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    series_id = seeded["series_open_id"]
    cast_id = cast_before_the_result(client, seeded)
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    assert [call[:2] for call in discord_calls] == [("POST", RESULTS)]
    assert "**VODs**" not in text(discord_calls[0])

    # The caster pastes the VOD once the games are over
    first = len(discord_calls)
    as_member(monkeypatch, "1")
    vod = f"/series/{series_id}/casts/{cast_id}/vod"
    resp = client.put(vod, json={"vod_url": VOD}, headers=SESSION)
    assert resp.status_code == 200, resp.text
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1")
    ]
    assert f"**VODs**\n- <{VOD}> · P1" in text(discord_calls[first])

    first = len(discord_calls)
    resp = client.put(vod, json={"vod_url": None}, headers=SESSION)
    assert resp.status_code == 200, resp.text
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1")
    ]
    assert "**VODs**" not in text(discord_calls[first])


def test_a_vod_claim_after_the_result_edits_the_card(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    first = len(discord_calls)

    as_member(monkeypatch, "1")
    claim(client, series_id, vod_url=VOD)
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1")
    ]
    assert f"**VODs**\n- <{VOD}> · P1" in text(discord_calls[first])


def test_an_unclaim_after_the_result_drops_the_vod_from_the_card(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    series_id = seeded["series_open_id"]
    cast_id = cast_before_the_result(client, seeded, vod_url=VOD)
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    assert f"- <{VOD}> · P1" in text(discord_calls[0])
    first = len(discord_calls)

    as_member(monkeypatch, "1")
    resp = client.delete(f"/series/{series_id}/casts/{cast_id}", headers=SESSION)
    assert resp.status_code == 204, resp.text
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1")
    ]
    assert "**VODs**" not in text(discord_calls[first])


SITE = "https://gnl.test"
TWITCH = "https://twitch.tv/gnlcaster"
STREAM = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_the_card_asks_the_caster_for_a_vod_until_it_is_pasted(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRONTEND_URL", f"{SITE}/")
    series_id = seeded["series_open_id"]
    caster = member("1")
    resp = client.post(
        f"/series/{series_id}/casts", json={"channel_url": TWITCH}, headers=caster
    )
    assert resp.status_code == 201, resp.text
    (cast,) = resp.json()
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    assert [call[:2] for call in discord_calls] == [("POST", RESULTS)]
    assert text(discord_calls[0]).splitlines()[-3:] == [
        f"Casters: add your VOD on the [series page](<{SITE}/series/{series_id}>).",
        "",
        f"[Match page](<{SITE}/match/{seeded['match_id']}>)",
    ]

    first = len(discord_calls)
    resp = client.put(
        f"/series/{series_id}/casts/{cast['id']}/vod",
        json={"vod_url": VOD},
        headers=caster,
    )
    assert resp.status_code == 200, resp.text
    assert [call[:2] for call in discord_calls[first:]] == [
        ("PATCH", f"{RESULTS}/msg-1")
    ]
    assert "Casters:" not in text(discord_calls[first])


@pytest.mark.parametrize(
    "casts",
    [
        pytest.param([], id="no cast"),
        pytest.param([(False, TWITCH, None)], id="no account"),
        pytest.param([(True, TWITCH, VOD), (False, TWITCH, VOD)], id="every VOD"),
        pytest.param([(True, STREAM, None)], id="a stream is its own VOD"),
    ],
)
def test_the_card_asks_nobody_for_a_vod(
    client: Client,
    discord_calls: list,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    results_channel: None,
    monkeypatch: pytest.MonkeyPatch,
    casts: list[tuple[bool, str, str | None]],
) -> None:
    monkeypatch.setenv("FRONTEND_URL", SITE)
    series_id = seeded["series_open_id"]
    with Session.begin() as session:
        for held, channel, vod in casts:
            session.add(
                SeriesCast(
                    series_id=series_id,
                    user_id=seeded["player_ids"][0] if held else None,
                    channel_url=channel,
                    vod_url=vod,
                )
            )
    replay_uploaded(series_id, 1, 2)
    report(client, series_id, member("2"), 2, 0)
    assert [call[:2] for call in discord_calls] == [("POST", RESULTS)]
    assert "Casters:" not in text(discord_calls[0])
