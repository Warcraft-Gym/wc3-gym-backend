"""A reported result keeps its replays: the browser puts one file per game in the bucket,
the report confirms them, one row per slot."""

import itertools
from collections.abc import Callable
from typing import Any

import pytest
from httpx2 import Client, Response

from app.services import blob
from app.services.replays import MAX_BYTES
from tests.conftest import REPLAY_BYTES


def report(
    client: Client, series_id: int, headers: dict[str, str], p1: int = 2, p2: int = 0
) -> Response:
    return client.put(
        f"/player-series/{series_id}",
        headers=headers,
        data={
            "action": "score_updated",
            "player1_score": str(p1),
            "player2_score": str(p2),
        },
    )


def test_a_report_keeps_its_replays(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1, 2)
    resp = report(client, series_id, member("2"))
    assert resp.status_code == 200, resp.text
    stored = resp.json()["replays"]
    assert [r["game_no"] for r in stored] == [1, 2]
    assert all(blob_store[r["url"]] == REPLAY_BYTES for r in stored)
    assert all(r["uploaded_by"] and r["uploaded_at"] for r in stored)

    listed = client.get(f"/matches/{resp.json()['match_id']}/replays")
    assert listed.status_code == 200, listed.text
    assert listed.json() == stored


def test_a_player_gets_an_upload_link_and_a_stranger_does_not(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    series_id = seeded["series_open_id"]
    path = f"/player-series/{series_id}/replays/1/upload-url"
    resp = client.post(path, headers=member("2"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["url"].endswith(f"/replays/{series_id}/game1.w3g")
    resp = client.post(path, headers=member("9"))
    assert resp.status_code in (403, 404), resp.text


def test_one_replay_is_replaced_after_the_result(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    series_id = seeded["series_open_id"]
    headers = member("2")
    path = f"/player-series/{series_id}/replays/2"

    resp = client.put(path, headers=headers)
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "Report the result first"}

    replay_uploaded(series_id, 1, 2)
    assert report(client, series_id, headers).status_code == 200
    replay_uploaded(series_id, 2, data=REPLAY_BYTES + b"\1")
    resp = client.put(path, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["game_no"] == 2
    assert blob_store[resp.json()["url"]] == REPLAY_BYTES + b"\1"

    resp = client.put(f"/player-series/{series_id}/replays/3", headers=headers)
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "This series had 2 games"}


def test_a_replay_moves_to_a_free_game(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    """The file changes place, so game 3 keeps its own key and game 2 holds nothing."""
    series_id = seeded["series_open_id"]
    headers = member("2")
    replay_uploaded(series_id, 1)
    replay_uploaded(series_id, 2, data=REPLAY_BYTES + b"\2")
    before = report(client, series_id, headers).json()["replays"]
    assert len(blob_store) == 2

    resp = client.put(f"/player-series/{series_id}/replays/2/move/3", headers=headers)
    assert resp.status_code == 200, resp.text
    moved = resp.json()
    assert [r["game_no"] for r in moved] == [1, 3]
    assert moved[1]["url"].endswith(f"/replays/{series_id}/game3.w3g")
    assert blob_store[moved[1]["url"]] == REPLAY_BYTES + b"\2"
    assert len(blob_store) == 2
    assert moved[1]["uploaded_at"] == before[1]["uploaded_at"]
    assert moved[1]["uploaded_by"] == before[1]["uploaded_by"]


def test_two_replays_swap(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    """The two files change place, and so do the uploader and the time of each."""
    series_id = seeded["series_open_id"]
    headers = member("2")
    replay_uploaded(series_id, 1)
    replay_uploaded(series_id, 2, data=REPLAY_BYTES + b"\2")
    reported = report(client, series_id, headers)
    assert reported.status_code == 200, reported.text
    # the other player claims game 2, so the two rows carry different uploaders
    other = client.put(f"/player-series/{series_id}/replays/2", headers=member("4"))
    assert other.status_code == 200, other.text
    before = [reported.json()["replays"][0], other.json()]

    resp = client.put(f"/player-series/{series_id}/replays/1/move/2", headers=headers)
    assert resp.status_code == 200, resp.text
    swapped = resp.json()
    assert [r["game_no"] for r in swapped] == [1, 2]
    assert blob_store[swapped[0]["url"]] == REPLAY_BYTES + b"\2"
    assert blob_store[swapped[1]["url"]] == REPLAY_BYTES
    assert len(blob_store) == 2
    assert before[0]["uploaded_by"] != before[1]["uploaded_by"]
    assert swapped[0]["uploaded_by"] == before[1]["uploaded_by"]
    assert swapped[1]["uploaded_by"] == before[0]["uploaded_by"]


def test_a_failed_swap_puts_both_files_back(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second store of a swap fails, so both files and both rows stay as they were."""
    from app.services import r2

    series_id = seeded["series_open_id"]
    headers = member("2")
    replay_uploaded(series_id, 1)
    replay_uploaded(series_id, 2, data=REPLAY_BYTES + b"\2")
    reported = report(client, series_id, headers).json()
    files = dict(blob_store)

    store, calls = r2.store, itertools.count()

    def flaky(key: str, data: bytes) -> None:
        # the move's own second store fails; the restore stores that follow go through
        if next(calls) == 1:
            raise RuntimeError("the bucket refused the file")
        store(key, data)

    monkeypatch.setattr(r2, "store", flaky)
    resp = client.put(f"/player-series/{series_id}/replays/1/move/2", headers=headers)
    assert resp.status_code == 500, resp.text
    # two stores of the swap, then the two that put the pair back
    assert next(calls) == 4
    assert blob_store == files
    listed = client.get(f"/matches/{reported['match_id']}/replays")
    assert listed.json() == reported["replays"]


def test_an_admin_on_neither_side_moves_a_replay(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The open series is P2 against P4, and P3 administers the site."""
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1, 2)
    assert report(client, series_id, member("2")).status_code == 200

    headers = member("3")
    monkeypatch.setenv("ADMIN_DISCORD_IDS", "3")
    resp = client.put(f"/player-series/{series_id}/replays/2/move/3", headers=headers)

    assert resp.status_code == 200, resp.text
    assert [r["game_no"] for r in resp.json()] == [1, 3]


def test_a_move_is_refused(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
) -> None:
    """The same game, a game outside the best-of, an empty game, and another player."""
    series_id = seeded["series_open_id"]
    headers = member("2")
    replay_uploaded(series_id, 1, 2)
    assert report(client, series_id, headers).status_code == 200

    path = f"/player-series/{series_id}/replays"
    for target, error in (
        ("1/move/1", "Pick a different game"),
        ("1/move/4", "Game number must be between 1 and 3"),
        ("3/move/1", "Game 3 has no replay"),
    ):
        resp = client.put(f"{path}/{target}", headers=headers)
        assert resp.status_code == 400, resp.text
        assert resp.json() == {"error": error}
    # the open series is P2 against P4, so P1 may not move its replays
    resp = client.put(f"{path}/1/move/3", headers=member("1"))
    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_series"}


def test_a_file_that_is_not_a_replay_is_left_out(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    replay_uploaded: Callable[..., None],
) -> None:
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1)
    replay_uploaded(series_id, 2, data=b"replay")
    resp = report(client, series_id, member("2"))
    assert resp.status_code == 200, resp.text
    assert [r["game_no"] for r in resp.json()["replays"]] == [1]
    assert resp.json()["replays_missing"] == [2]
    assert client.get(f"/series/{series_id}").json()["player1_score"] == 2


def test_a_replay_over_ten_megabytes_is_dropped(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    """A file the browser put in the bucket is deleted when it is too big to be a replay."""
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1)
    replay_uploaded(series_id, 2, data=REPLAY_BYTES + b"\0" * MAX_BYTES)
    resp = report(client, series_id, member("2"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["replays_missing"] == [2]
    assert len(blob_store) == 1


def test_an_upload_link_is_signed_only_for_a_game_of_a_series(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """A Bo3 signs three keys, so game 4 is refused."""
    series_id = seeded["series_open_id"]
    resp = client.post(
        f"/player-series/{series_id}/replays/3/upload-url", headers=member("2")
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        f"/player-series/{series_id}/replays/4/upload-url", headers=member("2")
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "Game number must be between 1 and 3"


def test_the_replays_of_a_missing_match(client: Client) -> None:
    assert client.get("/matches/999999/replays").status_code == 404


def test_a_series_answers_its_replays_in_game_order_with_no_token(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    series_id = seeded["series_open_id"]
    replay_uploaded(series_id, 1, 2, 3)
    reported = report(client, series_id, member("2"), p1=2, p2=1)
    assert reported.status_code == 200, reported.text

    resp = client.get(f"/series/{series_id}/replays")
    assert resp.status_code == 200, resp.text
    listed = resp.json()
    assert [r["game_no"] for r in listed] == [1, 2, 3]
    assert listed == reported.json()["replays"]
    assert all(blob_store[r["url"]] == REPLAY_BYTES for r in listed)


def test_a_series_with_no_replay_answers_an_empty_list(
    client: Client, seeded: dict[str, Any]
) -> None:
    """A series that is not there answers the same empty list."""
    for series_id in (seeded["series_played_id"], 999999):
        resp = client.get(f"/series/{series_id}/replays")
        assert resp.status_code == 200, resp.text
        assert resp.json() == []


def test_the_replays_of_a_series_are_cached_at_the_edge(
    client: Client, seeded: dict[str, Any]
) -> None:
    resp = client.get(f"/series/{seeded['series_played_id']}/replays")
    assert resp.headers["cache-control"] == (
        "public, s-maxage=120, stale-while-revalidate=600"
    )
    # this client sends no Origin, and the copy the edge stores must still read in a browser
    assert resp.headers["access-control-allow-origin"] == "*"


def test_a_deleted_series_or_season_drops_its_replays_from_the_store(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    from app.api.deps import season_service, series_service

    # each series reported by one of its own players
    for series_id, discord_id in (
        (seeded["series_open_id"], "2"),
        (seeded["series_played_id"], "1"),
    ):
        replay_uploaded(series_id, 1, 2)
        resp = report(client, series_id, member(discord_id))
        assert resp.status_code == 200, resp.text
    assert len(blob_store) == 4

    series_service.delete(seeded["series_open_id"])
    assert len(blob_store) == 2
    season_service.delete(seeded["season_id"])
    assert blob_store == {}


def test_a_deleted_team_drops_its_logo_and_its_replays(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    blob_store: dict[str, bytes],
    replay_uploaded: Callable[..., None],
) -> None:
    from app.api.deps import team_service
    from app.core.db import Session
    from app.models.team import Team

    replay_uploaded(seeded["series_open_id"], 1, 2)
    resp = report(client, seeded["series_open_id"], member("2"))
    assert resp.status_code == 200, resp.text
    with Session.begin() as session:
        team = session.get(Team, seeded["team_a_id"])
        assert team
        team.icon_url = blob.put_icon("teams/a", b"\x89PNG\r\n\x1a\n" + b"0" * 8)
    assert len(blob_store) == 3

    team_service.delete(seeded["team_a_id"])
    assert blob_store == {}
