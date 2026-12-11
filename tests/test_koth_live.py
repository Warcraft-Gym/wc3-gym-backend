"""A KOTH night run by hand: the admin starts every series and enters the result.

The assertions read the board, because the board is what the run page and the
public dashboard draw. Each test pins one rule of the night: who wears the
crown, who stands where in line, and what the night refuses.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx2 import Client

from app.core.db import Session
from app.models.base import ident
from app.models.enums import Race
from app.models.series_game import DBSeriesGame
from app.models.user import User
from app.models.w3c_stats import W3CStats
from app.services.koth import legacy
from tests.test_awards import awarded
from tests.test_koth import silent_w3c
from tests.test_koth_night import LATER, NIGHT, enrol, entrants, open_night, sign_up
from tests.test_query_budget import count_statements

# Every signup asks W3Champions, so each test here answers for it
pytestmark = pytest.mark.usefixtures("quiet_w3c")


def bracket_ids(night: dict[str, Any]) -> list[int]:
    """The brackets of the night, the strongest first."""
    return [row["id"] for row in night["divisions"]]


def place(
    client: Client,
    headers: dict[str, str],
    night: dict[str, Any],
    tag: str,
    mmr: int,
    division_id: int,
    race: str = "HU",
) -> int:
    """One player entered by an admin and put in one bracket by hand."""
    return place_user(
        client, headers, night, enrol(tag, mmr, Race(race)), division_id, race
    )


def place_user(
    client: Client,
    headers: dict[str, str],
    night: dict[str, Any],
    user_id: int,
    division_id: int,
    race: str = "HU",
) -> int:
    """One more race row for a player who already exists."""
    resp = client.post(
        f"/events/{night['id']}/entrants/admin",
        json={"user_id": user_id, "race": race},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    entrant_id = resp.json()["id"]
    moved = client.put(
        f"/events/{night['id']}/entrants/{entrant_id}",
        json={"division_id": division_id},
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    return entrant_id


def start(
    client: Client, headers: dict[str, str], night_id: int, first: int, second: int
) -> Any:  # noqa: ANN401
    return client.post(
        f"/koth/nights/{night_id}/series",
        json={"entrant1_id": first, "entrant2_id": second},
        headers=headers,
    )


def board(client: Client, night_id: int) -> dict[str, Any]:
    resp = client.get(f"/koth/nights/{night_id}/board")
    assert resp.status_code == 200, resp.text
    return resp.json()


def only(payload: dict[str, Any], division_id: int) -> dict[str, Any]:
    """The one bracket of the board the test works in."""
    return next(row for row in payload["brackets"] if row["division_id"] == division_id)


def play(
    client: Client,
    headers: dict[str, str],
    night_id: int,
    first: int,
    second: int,
    winner: int = 1,
) -> dict[str, Any]:
    """Start a series between two rows and enter its result in one step."""
    opened = start(client, headers, night_id, first, second)
    assert opened.status_code == 201, opened.text
    series_id = _open_id(opened.json(), first)
    done = client.put(
        f"/koth/nights/{night_id}/series/{series_id}/result",
        json={"winner": winner},
        headers=headers,
    )
    assert done.status_code == 200, done.text
    return done.json()


def _open_id(payload: dict[str, Any], entrant_id: int) -> int:
    """The series the board shows on the table for the bracket of that row."""
    for row in payload["brackets"]:
        series = row["open_series"]
        if series and entrant_id in (
            series["side1"]["entrant_id"],
            series["side2"]["entrant_id"],
        ):
            return int(series["series_id"])
    raise AssertionError("no open series holds that row")


def king_of(payload: dict[str, Any], division_id: int) -> int | None:
    seat = only(payload, division_id)["king"]
    return seat["user_id"] if seat else None


def crowned(payload: dict[str, Any], division_id: int) -> int | None:
    """The race row that wears the crown of the bracket."""
    seat = only(payload, division_id)["king"]
    return seat["rows"][0]["entrant_id"] if seat else None


def line_of(payload: dict[str, Any], division_id: int) -> list[int]:
    return [seat["user_id"] for seat in only(payload, division_id)["queue"]]


def test_the_first_series_of_a_bracket_crowns_its_winner(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A bracket with no king crowns whoever wins its first series."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "One#1", 1700, top)
    second = place(client, auth_headers, night, "Two#2", 1700, top)

    payload = play(client, auth_headers, night["id"], first, second)

    assert king_of(payload, top) is not None
    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == first
    assert only(payload, top)["played"][0]["throne"] == "moved"


def test_the_crown_moves_when_the_king_plays_and_loses(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The reigning king keeps the crown until he loses a series himself."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "King#1", 1700, top)
    first = place(client, auth_headers, night, "First#2", 1700, top)
    challenger = place(client, auth_headers, night, "Next#3", 1700, top)
    crowned = play(client, auth_headers, night["id"], king, first)
    held = king_of(crowned, top)

    payload = play(client, auth_headers, night["id"], king, challenger, winner=2)

    assert king_of(payload, top) != held
    assert only(payload, top)["played"][0]["throne"] == "moved"


def test_a_side_game_leaves_the_crown_where_it_stands(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A series between two rows the king does not play changes no crown."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Hold#1", 1700, top)
    beaten = place(client, auth_headers, night, "Beat#2", 1700, top)
    third = place(client, auth_headers, night, "Side#3", 1700, top)
    fourth = place(client, auth_headers, night, "Game#4", 1700, top)
    crowned = play(client, auth_headers, night["id"], king, beaten)

    payload = play(client, auth_headers, night["id"], third, fourth)

    assert king_of(payload, top) == king_of(crowned, top)
    assert only(payload, top)["played"][0]["throne"] == "none"


def test_stepping_down_empties_the_throne_and_the_next_result_crowns(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """An empty throne is taken by the winner of the next series, whoever plays."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Down#1", 1700, top)
    beaten = place(client, auth_headers, night, "Lost#2", 1700, top)
    third = place(client, auth_headers, night, "Take#3", 1700, top)
    fourth = place(client, auth_headers, night, "Over#4", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)

    stepped = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/crown",
        json={"entrant_id": None},
        headers=auth_headers,
    )
    assert stepped.status_code == 200, stepped.text
    assert king_of(stepped.json(), top) is None

    payload = play(client, auth_headers, night["id"], third, fourth)

    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == third


def test_an_admin_passes_the_crown_to_a_row_of_the_same_bracket(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The crown moves to the named row, and it never leaves its own bracket."""
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    king = place(client, auth_headers, night, "Pass#1", 1700, top)
    beaten = place(client, auth_headers, night, "Take#2", 1700, top)
    outside = place(client, auth_headers, night, "Else#3", 1500, middle)
    play(client, auth_headers, night["id"], king, beaten)

    passed = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/crown",
        json={"entrant_id": beaten},
        headers=auth_headers,
    )

    assert passed.status_code == 200, passed.text
    assert only(passed.json(), top)["king"]["rows"][0]["entrant_id"] == beaten
    refused = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/crown",
        json={"entrant_id": outside},
        headers=auth_headers,
    )
    assert refused.status_code == 400, refused.text


def test_a_king_who_was_removed_and_put_back_is_an_ordinary_row(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A row that left loses the crown and does not take it back on return."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Gone#1", 1700, top)
    beaten = place(client, auth_headers, night, "Stay#2", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)

    left = client.delete(
        f"/koth/nights/{night['id']}/entrants/{king}", headers=auth_headers
    )
    assert left.status_code == 200, left.text
    assert crowned(left.json(), top) == beaten

    back = client.post(
        f"/koth/nights/{night['id']}/entrants/{king}/restore", headers=auth_headers
    )

    assert back.status_code == 200, back.text
    assert crowned(back.json(), top) == beaten
    assert (
        line_of(back.json(), top)[-1] == only(back.json(), top)["queue"][-1]["user_id"]
    )


def test_changing_the_winner_moves_the_crown_and_the_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A corrected result crowns the other side and sends the other one last."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Wrong#1", 1700, top)
    second = place(client, auth_headers, night, "Right#2", 1700, top)
    waiting = place(client, auth_headers, night, "Wait#3", 1700, top)
    played = play(client, auth_headers, night["id"], first, second)
    series_id = only(played, top)["played"][0]["series_id"]

    changed = client.put(
        f"/koth/nights/{night['id']}/series/{series_id}/result",
        json={"winner": 2},
        headers=auth_headers,
    )

    assert changed.status_code == 200, changed.text
    payload = changed.json()
    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == second
    line = [seat["rows"][0]["entrant_id"] for seat in only(payload, top)["queue"]]
    assert line == [waiting, first]


def test_the_loser_stands_last_in_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The beaten row goes to the end; the winner leaves the line as king."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Won#1", 1700, top)
    second = place(client, auth_headers, night, "Lost#2", 1700, top)
    third = place(client, auth_headers, night, "Third#3", 1700, top)

    payload = play(client, auth_headers, night["id"], first, second)

    line = [seat["rows"][0]["entrant_id"] for seat in only(payload, top)["queue"]]
    assert line == [third, second]


def test_a_bracket_holds_one_series_on_the_table(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A second start answers 409 while the first series carries no result."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Busy#1", 1700, top)
    second = place(client, auth_headers, night, "Busy#2", 1700, top)
    third = place(client, auth_headers, night, "Busy#3", 1700, top)
    fourth = place(client, auth_headers, night, "Busy#4", 1700, top)
    assert start(client, auth_headers, night["id"], first, second).status_code == 201

    second_start = start(client, auth_headers, night["id"], third, fourth)

    assert second_start.status_code == 409, second_start.text
    assert "series on the table" in second_start.json()["error"]


def test_a_start_refuses_two_rows_of_one_player(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A player who signed up on two races in one bracket plays nobody but others."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    user_id = enrol("Both#1", 1700)
    with Session.begin() as session:
        session.add(
            W3CStats(user_id=user_id, race=Race.NE, wc3_season=20, games=50, mmr=1700)
        )
    human = place_user(client, auth_headers, night, user_id, top)
    elf = place_user(client, auth_headers, night, user_id, top, race="NE")

    refused = start(client, auth_headers, night["id"], human, elf)

    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == "A player cannot play himself"


def test_a_start_refuses_two_brackets_and_a_row_that_left(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Both rows play in one bracket, and a row that left plays nothing."""
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    first = place(client, auth_headers, night, "Here#1", 1700, top)
    other = place(client, auth_headers, night, "There#2", 1500, middle)
    second = place(client, auth_headers, night, "Here#3", 1700, top)

    refused = start(client, auth_headers, night["id"], first, other)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == "Both players must stand in the same bracket"
    client.delete(f"/koth/nights/{night['id']}/entrants/{second}", headers=auth_headers)

    assert start(client, auth_headers, night["id"], first, second).status_code == 400


def test_the_queue_reorders_one_bracket_and_leaves_the_others(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The drag writes the seeds of its own bracket, first in line first."""
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    first = place(client, auth_headers, night, "Drag#1", 1700, top)
    second = place(client, auth_headers, night, "Drag#2", 1700, top)
    third = place(client, auth_headers, night, "Drag#3", 1700, top)
    other = place(client, auth_headers, night, "Keep#4", 1500, middle)

    moved = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/queue",
        json={"entrant_ids": [third, first, second]},
        headers=auth_headers,
    )

    assert moved.status_code == 200, moved.text
    line = [seat["rows"][0]["entrant_id"] for seat in only(moved.json(), top)["queue"]]
    assert line == [third, first, second]
    assert [
        seat["rows"][0]["entrant_id"] for seat in only(moved.json(), middle)["queue"]
    ] == [other]


def test_cancel_takes_an_unplayed_series_off_and_removes_a_played_one(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """An open series is deleted, and so is a played one, with its record."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Off#1", 1700, top)
    second = place(client, auth_headers, night, "Off#2", 1700, top)
    opened = start(client, auth_headers, night["id"], first, second)
    series_id = _open_id(opened.json(), first)

    gone = client.delete(
        f"/koth/nights/{night['id']}/series/{series_id}", headers=auth_headers
    )

    assert gone.status_code == 200, gone.text
    assert only(gone.json(), top)["open_series"] is None
    played = play(client, auth_headers, night["id"], first, second)
    kept = only(played, top)["played"][0]["series_id"]
    removed = client.delete(
        f"/koth/nights/{night['id']}/series/{kept}", headers=auth_headers
    )
    assert removed.status_code == 200, removed.text
    assert only(removed.json(), top)["played"] == []
    assert client.get(f"/series/{kept}").status_code == 404


def test_the_defender_shows_only_while_the_bracket_has_no_king(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The king of the last closed night is a hint on the same bracket, no rule."""
    first_night = open_night(client, auth_headers)
    top = bracket_ids(first_night)[0]
    champion = place(client, auth_headers, first_night, "Hold#1", 1700, top)
    rival = place(client, auth_headers, first_night, "Fell#2", 1700, top)
    play(client, auth_headers, first_night["id"], champion, rival)
    with Session() as session:
        holder = ident(session.scalars(_by_tag("Hold#1")).one())
        other = ident(session.scalars(_by_tag("Fell#2")).one())
    closed = client.post(
        f"/koth/nights/{first_night['id']}/close", headers=auth_headers
    )
    assert closed.status_code == 200, closed.text

    night = open_night(client, auth_headers, starts_at=LATER)
    tonight_top = bracket_ids(night)[0]
    back = place_user(client, auth_headers, night, holder, tonight_top)
    place_user(client, auth_headers, night, other, tonight_top)

    payload = board(client, night["id"])
    assert only(payload, tonight_top)["defender"]["entrant_id"] == back

    crowned = play(client, auth_headers, night["id"], back, back + 1)
    assert only(crowned, tonight_top)["defender"] is None


def test_closing_the_night_deletes_the_series_on_the_table(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The open series of every bracket goes, and the closed board still reads."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Shut#1", 1700, top)
    second = place(client, auth_headers, night, "Shut#2", 1700, top)
    third = place(client, auth_headers, night, "Shut#3", 1700, top)
    play(client, auth_headers, night["id"], first, second)
    assert start(client, auth_headers, night["id"], first, third).status_code == 201

    closed = client.post(f"/koth/nights/{night['id']}/close", headers=auth_headers)

    assert closed.status_code == 200, closed.text
    payload = board(client, night["id"])
    assert payload["closed"] is True
    settled = client.get(f"/koth/nights/{night['id']}/board").headers["Cache-Control"]
    assert settled == "public, s-maxage=3600, stale-while-revalidate=86400"
    assert only(payload, top)["open_series"] is None
    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == first
    assert len(only(payload, top)["played"]) == 1


def test_a_closed_night_takes_no_write(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Every live write of the night refuses once the night is closed."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Late#1", 1700, top)
    second = place(client, auth_headers, night, "Late#2", 1700, top)
    client.post(f"/koth/nights/{night['id']}/close", headers=auth_headers)

    refused = start(client, auth_headers, night["id"], first, second)

    assert refused.status_code == 400, refused.text


def test_the_board_carries_the_night_and_its_edge_headers(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The header counts the night, and the read is cached at the edge."""
    silent_w3c(monkeypatch)
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Head#1", 1700, top)
    place(client, auth_headers, night, "Head#2", 1700, top)
    unplaced = client.post(
        f"/events/{night['id']}/entrants/admin",
        json={"user_id": enrol("Wait#3", 1200), "race": "OC"},
        headers=auth_headers,
    )
    assert unplaced.status_code == 201, unplaced.text

    resp = client.get(f"/koth/nights/{night['id']}/board")

    assert resp.status_code == 200, resp.text
    assert resp.headers["Cache-Control"] == "public, s-maxage=15"  # live
    assert resp.headers["Access-Control-Allow-Origin"] == "*"
    payload = resp.json()
    assert payload["night_id"] == night["id"]
    assert payload["name"] == night["name"]
    assert payload["closed"] is False
    assert payload["entrant_count"] == 3
    assert payload["series_count"] == 0
    assert len(payload["brackets"]) == 3
    assert [row["entrant_id"] for row in payload["unplaced"]] == [unplaced.json()["id"]]
    assert payload["unplaced"][0]["mmr"] is None
    assert only(payload, top)["queue"][0]["rows"][0]["entrant_id"] == first
    same = client.get("/koth/board")
    assert same.json()["night_id"] == night["id"]


def test_the_board_of_thirty_rows_is_small_and_costs_a_fixed_read(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The dashboard polls this read, so it grows with no statement per row."""
    night = open_night(client, auth_headers)
    brackets = bracket_ids(night)
    rows = [
        place(
            client,
            auth_headers,
            night,
            f"Full{number}#{number}",
            1700,
            brackets[number % 3],
        )
        for number in range(30)
    ]
    play(client, auth_headers, night["id"], rows[0], rows[3])

    with count_statements() as ten:
        small = client.get(f"/koth/nights/{night['id']}/board")
    for number in range(30, 60):
        place(
            client,
            auth_headers,
            night,
            f"More{number}#{number}",
            1700,
            brackets[number % 3],
        )
    with count_statements() as sixty:
        client.get(f"/koth/nights/{night['id']}/board")

    assert small.status_code == 200, small.text
    # 30 rows of distinct names and one played series read 4391 bytes over 11
    # statements, the crown events of the brackets among them
    assert len(small.content) < 5000
    assert ten[0] == sixty[0] == 11


def test_a_save_that_turns_no_result_around_leaves_the_crown(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A rematch moves the crown; saving a field of the older series moves nothing."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Again#1", 1700, top)
    second = place(client, auth_headers, night, "Again#2", 1700, top)
    one = play(client, auth_headers, night["id"], first, second)
    series_id = only(one, top)["played"][0]["series_id"]
    rematch = play(client, auth_headers, night["id"], first, second, winner=2)
    crowned = king_of(rematch, top)

    saved = client.put(
        f"/series/{series_id}", json={"date_time": LATER}, headers=auth_headers
    )

    assert saved.status_code == 200, saved.text
    assert king_of(board(client, night["id"]), top) == crowned


def test_an_empty_throne_survives_a_save_of_an_old_series(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A king who stepped down takes no crown back when his series is saved again."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Left#1", 1700, top)
    beaten = place(client, auth_headers, night, "Fell#2", 1700, top)
    played = play(client, auth_headers, night["id"], king, beaten)
    series_id = only(played, top)["played"][0]["series_id"]
    stepped = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/crown",
        json={"entrant_id": None},
        headers=auth_headers,
    )
    assert stepped.status_code == 200, stepped.text

    saved = client.put(
        f"/series/{series_id}", json={"date_time": LATER}, headers=auth_headers
    )

    assert saved.status_code == 200, saved.text
    assert king_of(board(client, night["id"]), top) is None


def test_the_public_board_hides_a_night_that_is_not_published(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A draft night is the admin's own, so the public read answers not found."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Draft#1", 1700, top)
    second = place(client, auth_headers, night, "Draft#2", 1700, top)
    hidden = client.put(
        f"/events/{night['id']}", json={"published": False}, headers=auth_headers
    )
    assert hidden.status_code == 200, hidden.text

    resp = client.get(f"/koth/nights/{night['id']}/board")

    assert resp.status_code == 404, resp.text
    opened = start(client, auth_headers, night["id"], first, second)
    assert opened.status_code == 201, opened.text


def test_every_live_write_takes_an_admin_and_nobody_else(
    client: Client,
    auth_headers: dict[str, str],
    member: Any,  # noqa: ANN401
    seeded: dict[str, Any],
) -> None:
    """Each write of the night answers 401 with no token and 403 to a member."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Shut#1", 1700, top)
    second = place(client, auth_headers, night, "Shut#2", 1700, top)
    writes = [
        ("post", f"/koth/nights/{night['id']}/series"),
        ("delete", f"/koth/nights/{night['id']}/series/1"),
        ("put", f"/koth/nights/{night['id']}/series/1/result"),
        ("put", f"/koth/nights/{night['id']}/brackets/{top}/queue"),
        ("put", f"/koth/nights/{night['id']}/brackets/{top}/crown"),
        ("put", f"/koth/nights/{night['id']}/bounds"),
        ("delete", f"/koth/nights/{night['id']}/entrants/{first}"),
        ("post", f"/koth/nights/{night['id']}/entrants/{first}/restore"),
    ]

    for method, path in writes:
        anonymous = client.request(method, path, json={})
        assert anonymous.status_code == 401, f"{path}: {anonymous.text}"
        refused = client.request(method, path, json={}, headers=member("7"))
        assert refused.status_code == 403, f"{path}: {refused.text}"

    payload = board(client, night["id"])
    assert payload["series_count"] == 0
    assert len(line_of(payload, top)) == 2
    assert only(payload, top)["left"] == []
    assert start(client, auth_headers, night["id"], first, second).status_code == 201


def test_the_king_loses_on_his_second_race_row_and_the_crown_moves(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The crown follows the player, so it moves on whichever race row he plays."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    user_id = enrol("Two#1", 1700)
    with Session.begin() as session:
        session.add(
            W3CStats(user_id=user_id, race=Race.NE, wc3_season=20, games=50, mmr=1700)
        )
    human = place_user(client, auth_headers, night, user_id, top)
    elf = place_user(client, auth_headers, night, user_id, top, race="NE")
    first = place(client, auth_headers, night, "One#2", 1700, top)
    second = place(client, auth_headers, night, "Three#3", 1700, top)

    play(client, auth_headers, night["id"], human, first)
    payload = play(client, auth_headers, night["id"], elf, second, winner=2)

    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == second
    assert only(payload, top)["played"][0]["throne"] == "moved"


def test_a_king_who_withdraws_through_the_shared_route_frees_the_throne(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A king who leaves forfeits to the first in line, who keeps the crown."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Away#1", 1700, top)
    first = place(client, auth_headers, night, "Here#2", 1700, top)
    second = place(client, auth_headers, night, "There#3", 1700, top)
    play(client, auth_headers, night["id"], king, first)

    legacy.withdraw("Away#1")

    # The beaten row went last, so the first in line is the other one
    assert crowned(board(client, night["id"]), top) == second

    back = client.post(
        f"/koth/nights/{night['id']}/entrants/{king}/restore", headers=auth_headers
    )
    assert back.status_code == 200, back.text
    assert crowned(back.json(), top) == second


def test_a_king_moved_to_another_bracket_frees_the_throne_he_left(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A wearer who stands in another bracket is an empty throne, not a block."""
    night = open_night(client, auth_headers)
    top, second_bracket = bracket_ids(night)[0], bracket_ids(night)[1]
    king = place(client, auth_headers, night, "Moved#1", 1700, top)
    first = place(client, auth_headers, night, "Stays#2", 1700, top)
    third = place(client, auth_headers, night, "Also#3", 1700, top)
    play(client, auth_headers, night["id"], king, first)

    moved = client.put(
        f"/events/{night['id']}/entrants/{king}",
        json={"division_id": second_bracket},
        headers=auth_headers,
    )
    assert moved.status_code == 200, moved.text

    assert king_of(board(client, night["id"]), top) is None
    payload = play(client, auth_headers, night["id"], first, third)
    assert only(payload, top)["king"]["rows"][0]["entrant_id"] == first


def test_a_played_series_stays_in_its_bracket_after_a_row_moves(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A series lists under the bracket it was played in, wherever its rows stand."""
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    winner = place(client, auth_headers, night, "Won#1", 1700, top)
    loser = place(client, auth_headers, night, "Lost#2", 1700, top)
    play(client, auth_headers, night["id"], winner, loser)

    moved = client.put(
        f"/events/{night['id']}/entrants/{winner}",
        json={"division_id": middle, "manual_placement": True},
        headers=auth_headers,
    )

    assert moved.status_code == 200, moved.text
    payload = board(client, night["id"])
    assert [
        (row["winner"]["entrant_id"], row["loser"]["entrant_id"])
        for row in only(payload, top)["played"]
    ] == [(winner, loser)]
    assert [row["division_id"] for row in payload["brackets"] if row["played"]] == [top]


def test_a_running_series_stays_on_its_table_after_a_row_moves(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The bracket keeps its open series and both sides, and the result goes in."""
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    first = place(client, auth_headers, night, "Table#1", 1700, top)
    second = place(client, auth_headers, night, "Table#2", 1700, top)
    opened = start(client, auth_headers, night["id"], first, second)
    assert opened.status_code == 201, opened.text
    series_id = only(opened.json(), top)["open_series"]["series_id"]

    moved = client.put(
        f"/events/{night['id']}/entrants/{second}",
        json={"division_id": middle, "manual_placement": True},
        headers=auth_headers,
    )

    assert moved.status_code == 200, moved.text
    table = only(board(client, night["id"]), top)["open_series"]
    assert table["series_id"] == series_id
    assert (table["side1"]["entrant_id"], table["side2"]["entrant_id"]) == (
        first,
        second,
    )
    done = client.put(
        f"/koth/nights/{night['id']}/series/{series_id}/result",
        json={"winner": 1},
        headers=auth_headers,
    )
    assert done.status_code == 200, done.text
    assert only(done.json(), top)["open_series"] is None
    assert [row["series_id"] for row in only(done.json(), top)["played"]] == [series_id]


def test_a_signup_after_a_result_takes_a_seed_nobody_holds(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A result renumbers the line, so the next signup still stands alone at its end."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Won#1", 1700, top)
    second = place(client, auth_headers, night, "Lost#2", 1700, top)
    play(client, auth_headers, night["id"], first, second)

    late = place(client, auth_headers, night, "Late#3", 1700, top)

    rows = [row for row in entrants(client, night["id"]) if row["division_id"] == top]
    seeds = [row["seed"] for row in rows]
    assert len(seeds) == len(set(seeds)), rows
    assert late in [row["id"] for row in rows]
    queue = only(board(client, night["id"]), top)["queue"]
    assert [row["entrant_id"] for row in queue[-1]["rows"]] == [late]


def set_bounds(
    client: Client, headers: dict[str, str], night: dict[str, Any], values: list[int]
) -> Any:  # noqa: ANN401
    """Name every bracket of the night, strongest first, with its new bound."""
    return client.put(
        f"/koth/nights/{night['id']}/bounds",
        json={
            "bounds": [
                {"division_id": division_id, "lower_bound": bound}
                for division_id, bound in zip(bracket_ids(night), values, strict=True)
            ]
        },
        headers=headers,
    )


def chat(client: Client, night: dict[str, Any], tag: str, mmr: int) -> int:
    """One rated player through the chat door: the cut places him, no admin."""
    enrol(tag, mmr)
    resp = sign_up(client, tag, "streamer", "human")
    assert resp.status_code == 200, resp.text
    return next(
        row["id"]
        for row in entrants(client, night["id"])
        if row["user"]["battleTag"] == tag
    )


def test_a_new_bound_keeps_every_bracket_row_its_crown_and_its_series(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The bound moves in place: no bracket is written again, nothing is lost."""
    night = open_night(client, auth_headers)
    top, middle, low = bracket_ids(night)
    first = place(client, auth_headers, night, "Keep#1", 1700, top)
    second = place(client, auth_headers, night, "Keep#2", 1700, top)
    played = play(client, auth_headers, night["id"], first, second)
    crowned = king_of(played, top)
    series_id = only(played, top)["played"][0]["series_id"]

    resp = set_bounds(client, auth_headers, night, [1800, 1500, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["division_id"] for row in payload["brackets"]] == [top, middle, low]
    assert [row["name"] for row in payload["brackets"]] == [
        "Bracket 3",
        "Bracket 2",
        "Bracket 1",
    ]
    assert [row["lower_bound"] for row in payload["brackets"]] == [1800, 1500, 0]
    assert king_of(payload, top) == crowned
    assert only(payload, top)["played"][0]["series_id"] == series_id


def test_a_rated_row_falls_to_its_new_bracket_at_the_end_of_the_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A new bound cuts the rated rows again, exactly as a signup cuts them."""
    night = open_night(client, auth_headers)
    _, middle, low = bracket_ids(night)
    standing = place(client, auth_headers, night, "Stand#1", 1200, low)
    moving = chat(client, night, "Drop#2222", 1500)
    assert [
        row["rows"][0]["entrant_id"]
        for row in only(board(client, night["id"]), middle)["queue"]
    ] == [moving]

    resp = set_bounds(client, auth_headers, night, [1600, 1550, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert only(payload, middle)["queue"] == []
    assert [row["rows"][0]["entrant_id"] for row in only(payload, low)["queue"]] == [
        standing,
        moving,
    ]


def test_a_hand_placed_row_and_an_unplaced_row_ignore_a_new_bound(
    client: Client,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    seeded: dict[str, Any],
) -> None:
    """The cut touches neither a row an admin placed nor a row it never took."""
    silent_w3c(monkeypatch)
    night = open_night(client, auth_headers)
    top, _, low = bracket_ids(night)
    pinned = place(client, auth_headers, night, "Pin#1", 1500, top)
    waiting = client.post(
        f"/events/{night['id']}/entrants/admin",
        json={"user_id": enrol("Wait#2", 1200), "race": "OC"},
        headers=auth_headers,
    )
    assert waiting.status_code == 201, waiting.text

    resp = set_bounds(client, auth_headers, night, [1600, 1550, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["rows"][0]["entrant_id"] for row in only(payload, top)["queue"]] == [
        pinned
    ]
    assert only(payload, low)["queue"] == []
    assert [row["entrant_id"] for row in payload["unplaced"]] == [waiting.json()["id"]]


def test_a_king_whose_row_falls_leaves_an_empty_throne(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A crown never travels between brackets, so the cut empties the throne."""
    night = open_night(client, auth_headers)
    _, middle, low = bracket_ids(night)
    king = chat(client, night, "Crown#1111", 1500)
    rival = chat(client, night, "Rival#2222", 1500)
    play(client, auth_headers, night["id"], king, rival)
    assert king_of(board(client, night["id"]), middle) is not None

    resp = set_bounds(client, auth_headers, night, [1600, 1550, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert king_of(payload, middle) is None
    assert king_of(payload, low) is None
    assert [row["rows"][0]["entrant_id"] for row in only(payload, low)["queue"]] == [
        king,
        rival,
    ]


def test_a_new_bound_leaves_the_series_on_the_table_where_it_stands(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A row in a running series keeps its bracket, also after the result."""
    night = open_night(client, auth_headers)
    _, middle, low = bracket_ids(night)
    king = chat(client, night, "Busy#1111", 1500)
    rival = chat(client, night, "Busy#2222", 1500)
    free = chat(client, night, "Free#3333", 1500)
    opened = start(client, auth_headers, night["id"], king, rival)
    assert opened.status_code == 201, opened.text
    series_id = _open_id(opened.json(), king)

    resp = set_bounds(client, auth_headers, night, [1600, 1550, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert only(payload, middle)["open_series"]["series_id"] == series_id
    assert [row["rows"][0]["entrant_id"] for row in only(payload, low)["queue"]] == [
        free
    ]

    done = client.put(
        f"/koth/nights/{night['id']}/series/{series_id}/result",
        json={"winner": 1},
        headers=auth_headers,
    )

    assert done.status_code == 200, done.text
    payload = done.json()
    assert crowned(payload, middle) == king
    assert [row["rows"][0]["entrant_id"] for row in only(payload, middle)["queue"]] == [
        rival
    ]
    assert [row["rows"][0]["entrant_id"] for row in only(payload, low)["queue"]] == [
        free
    ]


def test_a_played_series_stays_in_its_bracket_after_a_new_bound(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The cut moves both rows; the series they played stays where it was played."""
    night = open_night(client, auth_headers)
    _, middle, low = bracket_ids(night)
    winner = chat(client, night, "Fall#1111", 1500)
    loser = chat(client, night, "Fall#2222", 1500)
    play(client, auth_headers, night["id"], winner, loser)

    resp = set_bounds(client, auth_headers, night, [1600, 1550, 0])

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["rows"][0]["entrant_id"] for row in only(payload, low)["queue"]] == [
        winner,
        loser,
    ]
    assert [
        (row["winner"]["entrant_id"], row["loser"]["entrant_id"])
        for row in only(payload, middle)["played"]
    ] == [(winner, loser)]
    assert only(payload, low)["played"] == []


def test_a_cancelled_series_leaves_its_rows_where_the_bound_found_them(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Taking the series off the table moves neither row; only a bounds save does."""
    night = open_night(client, auth_headers)
    _, middle, low = bracket_ids(night)
    first = chat(client, night, "Off#1111", 1500)
    second = chat(client, night, "Off#2222", 1500)
    opened = start(client, auth_headers, night["id"], first, second)
    assert opened.status_code == 201, opened.text
    series_id = _open_id(opened.json(), first)
    assert set_bounds(client, auth_headers, night, [1600, 1550, 0]).status_code == 200

    resp = client.delete(
        f"/koth/nights/{night['id']}/series/{series_id}", headers=auth_headers
    )

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["rows"][0]["entrant_id"] for row in only(payload, middle)["queue"]] == [
        first,
        second,
    ]
    assert only(payload, low)["queue"] == []


def test_the_bounds_a_night_refuses(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The bounds keep the order of the brackets and the weakest opens at 0."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    for values in (
        [1600, 1600, 0],
        [1400, 1500, 0],
        [1600, 1500, 200],
        [1600, 1500, -5],
    ):
        resp = set_bounds(client, auth_headers, night, values)
        assert resp.status_code == 400, f"{values}: {resp.text}"
        assert "error" in resp.json(), resp.text
    one = {"division_id": top, "lower_bound": 1600}
    for body in ({"bounds": [one]}, {"bounds": [one, one, one]}):
        named = client.put(
            f"/koth/nights/{night['id']}/bounds", json=body, headers=auth_headers
        )
        assert named.status_code == 400, named.text

    assert [row["lower_bound"] for row in board(client, night["id"])["brackets"]] == [
        1600,
        1450,
        0,
    ]


def test_a_bound_above_the_column_range_is_refused(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A bound the int4 column cannot hold is refused before any write."""
    night = open_night(client, auth_headers)

    resp = set_bounds(client, auth_headers, night, [3_000_000_000, 1450, 0])

    assert resp.status_code == 422, resp.text
    assert "lower_bound" in resp.json()["error"], resp.text
    assert [row["lower_bound"] for row in board(client, night["id"])["brackets"]] == [
        1600,
        1450,
        0,
    ]


def test_a_night_opens_with_no_bound_above_the_column_range(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The open refuses such a bound too, so no night is left half written."""
    resp = client.post(
        "/koth/nights",
        json={"starts_at": NIGHT, "lower_bounds": [0, 1450, 3_000_000_000]},
        headers=auth_headers,
    )

    assert resp.status_code == 422, resp.text
    assert "lower_bounds" in resp.json()["error"], resp.text
    open_night(client, auth_headers)


def test_a_closed_night_takes_no_new_bound(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A night that is over is read only, bounds among everything else."""
    night = open_night(client, auth_headers)
    closed = client.post(f"/koth/nights/{night['id']}/close", headers=auth_headers)
    assert closed.status_code == 200, closed.text

    resp = set_bounds(client, auth_headers, night, [1800, 1500, 0])

    assert resp.status_code == 400, resp.text


def test_a_played_row_names_the_side_that_won(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The board says which side won, so a correction needs no series read."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Side#1", 1700, top)
    second = place(client, auth_headers, night, "Side#2", 1700, top)

    one = play(client, auth_headers, night["id"], first, second)
    two = play(client, auth_headers, night["id"], first, second, winner=2)

    assert only(one, top)["played"][0]["winner_side"] == 1
    assert only(two, top)["played"][0]["winner_side"] == 2
    series_id = only(two, top)["played"][0]["series_id"]
    turned = client.put(
        f"/koth/nights/{night['id']}/series/{series_id}/result",
        json={"winner": 1},
        headers=auth_headers,
    )
    assert turned.status_code == 200, turned.text
    assert only(turned.json(), top)["played"][0]["winner_side"] == 1


def _by_tag(tag: str) -> Any:  # noqa: ANN401
    from sqlmodel import col, select

    return select(User).where(col(User.battleTag) == tag)


def test_game_one_follows_every_score_change(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The board, the series route and a clear all keep game 1 on the series
    score; a clear takes the game away, as on a series never scored."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Game#1", 1700, top)
    second = place(client, auth_headers, night, "Game#2", 1700, top)
    played = play(client, auth_headers, night["id"], first, second)
    series_id = only(played, top)["played"][0]["series_id"]

    def game_one() -> str | None:
        with Session() as session:
            game = session.get(DBSeriesGame, (series_id, 1))
            return game.winner_side if game else None

    assert game_one() == "A"
    turned = client.put(
        f"/series/{series_id}",
        json={"player1_score": 0, "player2_score": 1},
        headers=auth_headers,
    )
    assert turned.status_code == 200, turned.text
    assert game_one() == "B"
    cleared = client.put(
        f"/series/{series_id}?force=true",
        json={"player1_score": None, "player2_score": None},
        headers=auth_headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert game_one() is None
    assert client.get(f"/events/{night['id']}").json()["archived"] is False


def test_a_night_a_day_old_is_not_tonight_and_the_next_open_closes_it(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A night nobody closed expires; opening the next one closes and pays it."""
    started = datetime.now(tz=UTC) - timedelta(hours=25)
    old = open_night(client, auth_headers, starts_at=started.isoformat())
    top = bracket_ids(old)[0]
    king = place(client, auth_headers, old, "Old#1", 1700, top)
    rival = place(client, auth_headers, old, "Rival#2", 1700, top)
    play(client, auth_headers, old["id"], king, rival)

    assert client.get("/koth/board").json()["error"] == "No KOTH event is open"
    assert awarded(old["id"]) == []

    new = open_night(client, auth_headers)

    assert client.get(f"/events/{old['id']}").json()["closed_at"] is not None
    assert [(place, title) for _, place, title in awarded(old["id"])] == [
        (1, "Champion"),
        (2, "Runner-up"),
    ]
    assert client.get("/koth/board").json()["night_id"] == new["id"]


def test_a_night_that_has_not_expired_refuses_the_next_open(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    started = datetime.now(tz=UTC) - timedelta(hours=23)
    open_night(client, auth_headers, starts_at=started.isoformat())
    resp = client.post("/koth/nights", json={"starts_at": LATER}, headers=auth_headers)
    assert resp.status_code == 409
    assert resp.json()["error"] == "Close the open KOTH event first."


def test_a_withdraw_with_signups_off_goes_through(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    member: Any,  # noqa: ANN401
) -> None:
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    row = place(client, auth_headers, night, "Leave#1", 1700, top)
    with Session.begin() as session:
        user = session.get(User, entrants(client, night["id"])[0]["user"]["id"])
        assert user is not None
        user.discordId = "9001"
    shut = client.put(
        f"/events/{night['id']}", json={"signups_open": False}, headers=auth_headers
    )
    assert shut.status_code == 200, shut.text

    gone = client.delete(f"/events/{night['id']}/entrants/me", headers=member("9001"))

    assert gone.status_code == 204, gone.text
    assert [
        one["entrant_id"] for one in only(board(client, night["id"]), top)["left"]
    ] == [row]


def test_a_withdraw_from_a_series_on_the_table_forfeits_it(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Quit#1", 1700, top)
    second = place(client, auth_headers, night, "Wins#2", 1700, top)
    assert start(client, auth_headers, night["id"], first, second).status_code == 201

    legacy.withdraw("Quit#1")

    payload = board(client, night["id"])
    bracket = only(payload, top)
    assert bracket["open_series"] is None
    (played,) = bracket["played"]
    assert played["forfeit"] is True
    assert played["winner"]["entrant_id"] == second
    assert played["loser"]["entrant_id"] == first
    assert crowned(payload, top) == second


def test_a_king_who_leaves_with_a_line_crowns_the_challenger_by_forfeit(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Crown#1", 1700, top)
    beaten = place(client, auth_headers, night, "Lost#2", 1700, top)
    waiting = place(client, auth_headers, night, "Next#3", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)

    left = client.delete(
        f"/koth/nights/{night['id']}/entrants/{king}", headers=auth_headers
    )

    assert left.status_code == 200, left.text
    bracket = only(left.json(), top)
    assert bracket["played"][0]["forfeit"] is True
    assert bracket["played"][0]["winner"]["entrant_id"] == waiting
    assert bracket["played"][0]["throne"] == "moved"
    assert crowned(left.json(), top) == waiting
    assert bracket["open_series"] is None


def test_a_king_who_leaves_an_empty_line_leaves_the_throne_empty(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Solo#1", 1700, top)
    beaten = place(client, auth_headers, night, "Gone#2", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)
    legacy.withdraw("Gone#2")

    legacy.withdraw("Solo#1")

    bracket = only(board(client, night["id"]), top)
    assert bracket["king"] is None
    assert len(bracket["played"]) == 1


def test_a_running_night_still_offers_the_member_a_signup(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    member: Any,  # noqa: ANN401
) -> None:
    """A played series keeps the member home's Sign up while signups stand open."""
    from tests.test_events import my_events

    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "One#1", 1700, top)
    second = place(client, auth_headers, night, "Two#2", 1700, top)
    play(client, auth_headers, night["id"], first, second)

    row = my_events(client, member())[night["id"]]
    assert (row["phase"], row["action"]) == ("running", "sign_up")

    closed = client.post(f"/koth/nights/{night['id']}/close", headers=auth_headers)
    assert closed.status_code == 200, closed.text
    assert my_events(client, member())[night["id"]]["action"] == "view"


def test_the_board_names_the_battle_tag_only_where_two_players_share_a_name(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Two players of one name read apart by the full tag; a name of its own
    sends no tag, because the stream polls the board."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Twin#1", 1700, top)
    second = place(client, auth_headers, night, "Twin#2", 1700, top)
    place(client, auth_headers, night, "Solo#3", 1700, top)
    payload = play(client, auth_headers, night["id"], first, second)

    bracket = only(payload, top)
    assert bracket["king"]["battle_tag"] == "Twin#1"
    assert bracket["played"][0]["loser"]["battle_tag"] == "Twin#2"
    tags = {seat["name"]: seat.get("battle_tag") for seat in bracket["queue"]}
    assert tags == {"Twin": "Twin#2", "Solo": None}


def played_ids(payload: dict[str, Any], division_id: int) -> list[int]:
    """The played series of a bracket, oldest first."""
    return [row["series_id"] for row in reversed(only(payload, division_id)["played"])]


def remove(
    client: Client,
    headers: dict[str, str],
    night_id: int,
    series_id: int,
    preview: bool = False,
) -> dict[str, Any]:
    resp = client.delete(
        f"/koth/nights/{night_id}/series/{series_id}",
        params={"preview": preview},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def flip(
    client: Client,
    headers: dict[str, str],
    night_id: int,
    series_id: int,
    winner: int,
    preview: bool = False,
) -> dict[str, Any]:
    resp = client.put(
        f"/koth/nights/{night_id}/series/{series_id}/result",
        params={"preview": preview},
        json={"winner": winner},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_removing_the_newest_result_hands_the_crown_back(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The beaten king wears the crown again, and the line stays as it stood."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Back#1", 1700, top)
    beaten = place(client, auth_headers, night, "Lost#2", 1700, top)
    taker = place(client, auth_headers, night, "Take#3", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)
    taken = play(client, auth_headers, night["id"], king, taker, winner=2)
    assert crowned(taken, top) == taker

    payload = remove(client, auth_headers, night["id"], played_ids(taken, top)[-1])

    assert crowned(payload, top) == king
    assert len(played_ids(payload, top)) == 1
    # nobody went to the end: the taker stands back in line where his seat was
    assert line_of(payload, top) == [king_of(taken, top), line_of(taken, top)[0]]


def test_removing_an_older_result_crowns_whoever_the_rest_crown(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Without the first result the side game after it took an empty throne."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Old#1", 1700, top)
    beaten = place(client, auth_headers, night, "Gone#2", 1700, top)
    third = place(client, auth_headers, night, "Side#3", 1700, top)
    fourth = place(client, auth_headers, night, "Game#4", 1700, top)
    play(client, auth_headers, night["id"], king, beaten)
    after = play(client, auth_headers, night["id"], third, fourth)
    assert crowned(after, top) == king

    payload = remove(client, auth_headers, night["id"], played_ids(after, top)[0])

    assert crowned(payload, top) == third
    assert only(payload, top)["played"][0]["throne"] == "moved"


def test_a_crown_passed_by_hand_stays_through_a_fix(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The pass sits after the removed series, so the walk still ends on it."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Hand#1", 1700, top)
    heir = place(client, auth_headers, night, "Heir#2", 1700, top)
    played = play(client, auth_headers, night["id"], king, heir)
    passed = client.put(
        f"/koth/nights/{night['id']}/brackets/{top}/crown",
        json={"entrant_id": heir},
        headers=auth_headers,
    )
    assert passed.status_code == 200, passed.text

    payload = remove(client, auth_headers, night["id"], played_ids(played, top)[0])

    assert crowned(payload, top) == heir


def test_turning_an_older_result_around_crowns_whoever_the_results_crown(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """With the first result turned, the second never met the king."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Turn#1", 1700, top)
    second = place(client, auth_headers, night, "Over#2", 1700, top)
    third = place(client, auth_headers, night, "Late#3", 1700, top)
    play(client, auth_headers, night["id"], first, second)
    after = play(client, auth_headers, night["id"], first, third, winner=2)
    assert crowned(after, top) == third

    payload = flip(client, auth_headers, night["id"], played_ids(after, top)[0], 2)

    assert crowned(payload, top) == second
    assert only(payload, top)["played"][0]["throne"] == "none"


def test_a_preview_answers_the_fix_and_saves_nothing(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Both writes take preview, which answers the board the fix gives."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Look#1", 1700, top)
    taker = place(client, auth_headers, night, "Peek#2", 1700, top)
    taken = play(client, auth_headers, night["id"], king, taker, winner=2)
    series_id = played_ids(taken, top)[0]

    gone = remove(client, auth_headers, night["id"], series_id, preview=True)
    turned = flip(client, auth_headers, night["id"], series_id, 1, preview=True)

    assert played_ids(gone, top) == []
    assert crowned(turned, top) == king
    stored = board(client, night["id"])
    assert played_ids(stored, top) == [series_id]
    assert crowned(stored, top) == taker
    assert only(stored, top)["played"][0]["winner"]["entrant_id"] == taker


def test_a_koth_series_plays_one_fixed_game(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A night's stage names no map rules, so its best of one plays one game, not three."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "One#1", 1700, top)
    second = place(client, auth_headers, night, "Two#2", 1700, top)
    played = only(play(client, auth_headers, night["id"], first, second), top)
    series_id = played["played"][0]["series_id"]

    resp = client.get(f"/series/{series_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["rules"] == {"map_rules": "fixed", "best_of": 1}


def test_clearing_a_night_removes_every_series_and_crown_and_keeps_the_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A test run is wiped in one write: no series, no king, every signup in line."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Wipe#1", 1700, top)
    second = place(client, auth_headers, night, "Wipe#2", 1700, top)
    third = place(client, auth_headers, night, "Wipe#3", 1700, top)
    played = play(client, auth_headers, night["id"], first, second)
    series_id = played_ids(played, top)[0]
    opened = start(client, auth_headers, night["id"], first, third)
    assert opened.status_code == 201, opened.text

    anonymous = client.delete(f"/koth/nights/{night['id']}/series")
    cleared = client.delete(f"/koth/nights/{night['id']}/series", headers=auth_headers)

    assert anonymous.status_code in (401, 403), anonymous.text
    assert cleared.status_code == 200, cleared.text
    bracket = only(cleared.json(), top)
    assert (bracket["played"], bracket["open_series"], bracket["king"]) == (
        [],
        None,
        None,
    )
    assert len(bracket["queue"]) == 3
    assert client.get(f"/series/{series_id}").status_code == 404


def add_result(
    client: Client,
    headers: dict[str, str],
    night_id: int,
    winner: int,
    loser: int,
    preview: bool = False,
) -> Any:  # noqa: ANN401
    return client.post(
        f"/koth/nights/{night_id}/results",
        params={"preview": preview},
        json={"winner_id": winner, "loser_id": loser},
        headers=headers,
    )


def test_an_added_result_crowns_by_the_results_and_moves_nobody_in_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A beat B goes in as the newest result: the empty throne goes to A, the line stays."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Add#1", 1700, top)
    second = place(client, auth_headers, night, "Add#2", 1700, top)
    third = place(client, auth_headers, night, "Add#3", 1700, top)
    before = line_of(board(client, night["id"]), top)

    peek = add_result(client, auth_headers, night["id"], second, third, preview=True)
    added = add_result(client, auth_headers, night["id"], second, third)

    assert peek.status_code == 201, peek.text
    assert played_ids(board(client, night["id"]), top) == played_ids(added.json(), top)
    assert added.status_code == 201, added.text
    bracket = only(added.json(), top)
    assert crowned(added.json(), top) == second
    assert bracket["played"][0]["throne"] == "moved"
    assert [user for user in line_of(added.json(), top)] == [
        user for user in before if user != king_of(added.json(), top)
    ]
    assert first in [
        row["entrant_id"] for seat in bracket["queue"] for row in seat["rows"]
    ]


def test_an_added_result_lands_before_the_series_on_the_table(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The series still on the table is played after the result entered now."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    first = place(client, auth_headers, night, "Live#1", 1700, top)
    second = place(client, auth_headers, night, "Live#2", 1700, top)
    third = place(client, auth_headers, night, "Live#3", 1700, top)
    fourth = place(client, auth_headers, night, "Live#4", 1700, top)
    opened = start(client, auth_headers, night["id"], first, second)
    assert opened.status_code == 201, opened.text

    added = add_result(client, auth_headers, night["id"], third, fourth)
    assert added.status_code == 201, added.text
    done = play_open(client, auth_headers, night["id"], _open_id(added.json(), first))

    assert only(added.json(), top)["open_series"] is not None
    assert [
        row["winner"]["entrant_id"] for row in reversed(only(done, top)["played"])
    ] == [third, first]


def friendly(
    client: Client, headers: dict[str, str], night_id: int, winner: int, loser: int
) -> dict[str, Any]:
    """Add a played game that is not for the crown."""
    resp = client.post(
        f"/koth/nights/{night_id}/results",
        json={"winner_id": winner, "loser_id": loser, "friendly": True},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_a_friendly_moves_no_crown_and_earns_no_place(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A friendly on an empty throne crowns nobody, a king who loses one keeps
    the crown, and a player who only played friendlies takes no award."""
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    guest = enrol("Fun#1", 1700, Race.HU)
    side = place_user(client, auth_headers, night, guest, top)
    king = place(client, auth_headers, night, "Fun#2", 1700, top)
    rival = place(client, auth_headers, night, "Fun#3", 1700, top)

    empty = friendly(client, auth_headers, night["id"], side, king)
    assert crowned(empty, top) is None
    assert only(empty, top)["played"][0]["throne"] == "none"
    assert only(empty, top)["played"][0]["friendly"] is True

    play(client, auth_headers, night["id"], king, rival)
    beaten = friendly(client, auth_headers, night["id"], side, king)
    assert crowned(beaten, top) == king

    closed = client.post(f"/koth/nights/{night['id']}/close", headers=auth_headers)
    assert closed.status_code == 200, closed.text
    assert [place for _, place, _ in awarded(night["id"])] == [1, 2]
    assert guest not in [user for user, _, _ in awarded(night["id"])]


def test_turning_a_friendly_around_keeps_it_friendly_and_the_line(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top = bracket_ids(night)[0]
    king = place(client, auth_headers, night, "Turn#1", 1700, top)
    rival = place(client, auth_headers, night, "Turn#2", 1700, top)
    third = place(client, auth_headers, night, "Turn#3", 1700, top)
    play(client, auth_headers, night["id"], king, rival)
    added = friendly(client, auth_headers, night["id"], third, king)
    before = line_of(added, top)

    turned = client.put(
        f"/koth/nights/{night['id']}/series/{only(added, top)['played'][0]['series_id']}/result",
        json={"winner": 2},
        headers=auth_headers,
    )

    assert turned.status_code == 200, turned.text
    newest = only(turned.json(), top)["played"][0]
    assert newest["friendly"] is True
    assert newest["winner"]["entrant_id"] == king
    assert crowned(turned.json(), top) == king
    assert line_of(turned.json(), top) == before


def test_a_friendly_between_two_brackets_is_the_nights_and_crowns_nobody(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    first = place(client, auth_headers, night, "Across#1", 1700, top)
    other = place(client, auth_headers, night, "Across#2", 1500, middle)

    added = friendly(client, auth_headers, night["id"], first, other)

    assert [row["winner"]["entrant_id"] for row in added["friendlies"]] == [first]
    assert added["friendlies"][0]["friendly"] is True
    assert all(not row["played"] for row in added["brackets"])
    assert crowned(added, top) is None and crowned(added, middle) is None
    series_id = added["friendlies"][0]["series_id"]
    turned = client.put(
        f"/koth/nights/{night['id']}/series/{series_id}/result",
        json={"winner": 2},
        headers=auth_headers,
    )
    assert turned.status_code == 200, turned.text
    assert turned.json()["friendlies"][0]["winner"]["entrant_id"] == other
    assert crowned(turned.json(), middle) is None
    gone = client.delete(
        f"/koth/nights/{night['id']}/series/{series_id}", headers=auth_headers
    )
    assert gone.status_code == 200, gone.text
    assert gone.json()["friendlies"] == []


def test_an_added_result_takes_two_rows_of_one_bracket(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    night = open_night(client, auth_headers)
    top, middle = bracket_ids(night)[0], bracket_ids(night)[1]
    first = place(client, auth_headers, night, "Cross#1", 1700, top)
    other = place(client, auth_headers, night, "Cross#2", 1500, middle)

    refused = add_result(client, auth_headers, night["id"], first, other)

    assert refused.status_code == 400, refused.text


def play_open(
    client: Client, headers: dict[str, str], night_id: int, series_id: int
) -> dict[str, Any]:
    """Enter side 1 as the winner of the series on the table."""
    done = client.put(
        f"/koth/nights/{night_id}/series/{series_id}/result",
        json={"winner": 1},
        headers=headers,
    )
    assert done.status_code == 200, done.text
    return done.json()
