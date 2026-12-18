from fastapi import APIRouter, Response

from app.api.deps import edge_cache
from app.models.home import HomeSeries, UpcomingSeriesRow
from app.services import home

router = APIRouter(tags=["home"])


# The answer rides on every visit to the home page, so an empty field is left out
@router.get("/home/series", response_model_exclude_none=True)
def get_home_series(response: Response) -> HomeSeries:
    """The next booked, the claimed, the cast and the newest played series of
    the GNL.

    Four lists in one answer, all of GNL series only: `next`, `casts_upcoming`,
    `casts_recent` and `recent`. A row of the two played lists carries `games`,
    the most games its series can hold, and `replays` when it has a stored
    replay. They hold published events only and no draft pairing; the booked
    series of every event kind are in GET /home/series/upcoming. A field with
    no value is left out of the row, so a reader treats a missing key as null.
    """
    edge_cache(response, "running")  # series are booked and claimed through the day
    return home.series()


# Read from the hub's "All upcoming"; an empty field is left out, as on the hub
@router.get("/home/series/upcoming", response_model_exclude_none=True)
def get_upcoming_series(response: Response) -> list[UpcomingSeriesRow]:
    """Every booked series still to play, of every event kind, in time order.

    The hub row of each, with every claim on it in `casts`, so a caster claims
    a series from the list. Published events only, no draft pairing, at most
    100 rows.
    """
    edge_cache(response, "running")  # series are booked and claimed through the day
    return home.upcoming()
