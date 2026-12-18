"""The profile links and the Discord avatar.

A player enters a Twitch or YouTube channel, never a video link. The avatar
comes from the Discord login, and the profile keeps the last one it saw.
"""

from typing import Any

import pytest
from pydantic import ValidationError

from app.models.user import ProfileUpdate, User, UserCreate, UserPublic, UserReduced
from app.services import casts
from app.services.users import UserService
from tests.conftest import Client
from tests.seed import active
from tests.test_discord_auth import SESSION, stub_login

AVATAR = "https://cdn.discordapp.com/avatars/1/abc.png"


@pytest.fixture
def player_one(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The Discord session of the seeded player with Discord id 1."""
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(UserService, "validate_battle_tag", lambda self, tag: True)
    monkeypatch.setattr(UserService, "update_w3c_stats_by_id", lambda self, uid: None)
    stub_login(monkeypatch, account={"id": "1", "username": "p1", "avatar": "abc"})
    return SESSION


@pytest.mark.parametrize(
    "value,expected",
    [
        ("gnlcaster", "https://twitch.tv/gnlcaster"),
        ("twitch.tv/gnlcaster", "https://twitch.tv/gnlcaster"),
        ("https://www.twitch.tv/gnlcaster", "https://www.twitch.tv/gnlcaster"),
        ("  ", None),
        ("", None),
        (None, None),
    ],
)
def test_a_twitch_channel_is_taken(value: str | None, expected: str | None) -> None:
    assert ProfileUpdate(twitch_url=value).twitch_url == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("@name", "https://youtube.com/@name"),
        ("youtube.com/@name", "https://youtube.com/@name"),
        ("https://m.youtube.com/c/name", "https://m.youtube.com/c/name"),
        ("", None),
    ],
)
def test_a_youtube_channel_is_taken(value: str, expected: str | None) -> None:
    assert ProfileUpdate(youtube_url=value).youtube_url == expected


@pytest.mark.parametrize(
    "value", ["twitch.tv/videos/1234", "youtube.com/@name", "example.com/gnl"]
)
def test_a_video_or_another_host_is_no_twitch_channel(value: str) -> None:
    with pytest.raises(ValidationError, match="A Twitch channel link is needed"):
        ProfileUpdate(twitch_url=value)


@pytest.mark.parametrize(
    "value",
    [
        "youtube.com/watch?v=abc",
        "https://youtube.com/live/abc",
        "youtu.be/abc",
        "twitch.tv/gnlcaster",
    ],
)
def test_a_video_or_another_host_is_no_youtube_channel(value: str) -> None:
    with pytest.raises(ValidationError, match="A YouTube channel link"):
        ProfileUpdate(youtube_url=value)


def test_a_member_saves_their_channels(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    resp = client.put(
        "/user-info",
        json={"twitch_url": "gnlcaster", "youtube_url": "@gnlcaster"},
        headers=player_one,
    )
    assert resp.status_code == 200, resp.text
    user = resp.json()["user"]
    assert user["twitch_url"] == "https://twitch.tv/gnlcaster"
    assert user["youtube_url"] == "https://youtube.com/@gnlcaster"

    read = client.get(f"/users/{user['id']}").json()
    assert read["twitch_url"] == "https://twitch.tv/gnlcaster"


def test_a_video_link_is_refused_on_the_profile(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    resp = client.put(
        "/user-info", json={"twitch_url": "twitch.tv/videos/7"}, headers=player_one
    )
    assert resp.status_code == 422, resp.text
    assert "not a video" in resp.text


def test_the_login_writes_the_avatar_once(
    client: Client,
    seeded: dict[str, Any],
    player_one: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[str | None] = []
    set_avatar = UserService.set_avatar

    def spy(self: UserService, user_id: int, avatar_url: str | None) -> None:
        written.append(avatar_url)
        set_avatar(self, user_id, avatar_url)

    monkeypatch.setattr(UserService, "set_avatar", spy)

    answer = client.get("/me", headers=player_one).json()
    assert answer["avatar"] == AVATAR
    assert answer["user"]["avatar_url"] == AVATAR
    assert written == [AVATAR]

    # the second login sees the same avatar and writes nothing
    assert client.get("/me", headers=player_one).json()["user"]["avatar_url"] == AVATAR
    assert written == [AVATAR]


def test_the_profile_channel_pre_fills_the_next_claim(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    user_id = seeded["player_ids"][0]
    assert casts.last_channel(user_id) is None

    client.post(
        f"/series/{seeded['series_open_id']}/casts",
        json={"channel_url": "twitch.tv/fromtheclaim"},
        headers=player_one,
    )
    assert casts.last_channel(user_id) == "https://twitch.tv/fromtheclaim"

    # A YouTube channel never pre-fills: a YouTube cast links the stream itself
    resp = client.put(
        "/user-info", json={"youtube_url": "@gnlcaster"}, headers=player_one
    )
    assert resp.status_code == 200, resp.text
    assert casts.last_channel(user_id) == "https://twitch.tv/fromtheclaim"

    # The profile's Twitch channel comes before the claims
    client.put("/user-info", json={"twitch_url": "gnlcaster"}, headers=player_one)
    assert casts.last_channel(user_id) == "https://twitch.tv/gnlcaster"


def test_a_youtube_channel_pre_fills_nothing(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    user_id = seeded["player_ids"][0]
    resp = client.put(
        "/user-info", json={"youtube_url": "@gnlcaster"}, headers=player_one
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        f"/series/{seeded['series_open_id']}/casts",
        json={"channel_url": "youtube.com/@gnlcaster"},
        headers=player_one,
    )
    assert resp.status_code == 201, resp.text
    assert casts.last_channel(user_id) is None


def claim(
    client: Client, seeded: dict[str, Any], session: dict[str, str], url: str
) -> None:
    resp = client.post(
        f"/series/{seeded['series_open_id']}/casts",
        json={"channel_url": url},
        headers=session,
    )
    assert resp.status_code == 201, resp.text


def profile_twitch(client: Client, seeded: dict[str, Any]) -> str | None:
    return client.get(f"/users/{seeded['player_ids'][0]}").json()["twitch_url"]


def test_the_first_twitch_claim_fills_an_empty_profile_channel(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    claim(client, seeded, player_one, "https://www.twitch.tv/GNLcaster/")
    assert profile_twitch(client, seeded) == "https://www.twitch.tv/GNLcaster/"


def test_a_claim_never_overwrites_the_profile_channel(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str]
) -> None:
    resp = client.put(
        "/user-info", json={"twitch_url": "gnlcaster"}, headers=player_one
    )
    assert resp.status_code == 200, resp.text
    claim(client, seeded, player_one, "twitch.tv/othercaster")
    assert profile_twitch(client, seeded) == "https://twitch.tv/gnlcaster"


@pytest.mark.parametrize(
    "url",
    [
        "youtube.com/@gnlcaster",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "twitch.tv/videos/2233445566",
    ],
)
def test_a_youtube_or_twitch_video_claim_fills_no_profile_channel(
    client: Client, seeded: dict[str, Any], player_one: dict[str, str], url: str
) -> None:
    claim(client, seeded, player_one, url)
    assert profile_twitch(client, seeded) is None


BAD_STORED = {
    "twitch_url": "https://www.twitch.tv/videos/123",
    "timezone": "Mars/Olympus",
}


@pytest.mark.parametrize("shape", [UserReduced, UserPublic])
def test_a_response_carries_a_bad_stored_link_or_zone(shape: type[UserReduced]) -> None:
    # The input validators sit on the input models, so a bad stored value never 500s a read
    user = User(
        id=7, name="p", battle_tags=active("p#1"), discordTag="p", discordId="7"
    )
    user.twitch_url, user.timezone = BAD_STORED["twitch_url"], BAD_STORED["timezone"]
    public = shape.from_user_reduced(user)
    assert (public.twitch_url, public.timezone) == (user.twitch_url, user.timezone)


@pytest.mark.parametrize("field", sorted(BAD_STORED))
def test_the_input_model_refuses_a_bad_link_or_zone(field: str) -> None:
    fields = {"name": "p", "battleTag": "p#1", "discordTag": "p", "discordId": "7"}
    with pytest.raises(ValidationError, match=field):
        UserCreate(race="HU", **fields, **{field: BAD_STORED[field]})
