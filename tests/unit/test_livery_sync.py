"""Unit tests for the fleet livery sync."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.livery_sync import sync_liveries

A321 = "model-a321"


def row(row_id: int, livery_id: str, model: str = A321, **extra: Any) -> dict[str, Any]:
    return {
        "id": row_id,
        "ifaircraftid": model,
        "ifliveryid": livery_id,
        "liveryname": "Generic",
        "icao": "A321",
        "rankreq": 1,
        "awardreq": 2,
        "codeshare": 1,
        **extra,
    }


def livery(livery_id: str, model: str = A321, name: str = "Qatar Airways") -> dict[str, str]:
    return {"id": livery_id, "aircraftID": model, "aircraftName": "Airbus A321", "liveryName": name}


def client(fleet: list[str], liveries: list[dict[str, str]]) -> AsyncMock:
    mock = AsyncMock()
    mock.list_organization_aircraft.return_value = [
        {"aircraftId": livery_id, "status": 0} for livery_id in fleet
    ]
    mock.list_liveries.return_value = liveries
    return mock


def database(rows: list[dict[str, Any]]) -> AsyncMock:
    mock = AsyncMock()
    mock.fetch_all.return_value = rows
    mock.execute.return_value = 1
    return mock


async def test_adds_a_missing_fleet_livery_once_as_inactive() -> None:
    db = database(
        [row(1, "other"), row(2, "qatar-old", liveryname="Qatar", codeshare=0, rankreq=3)]
    )
    api = client(["NEW", "new", "other"], [livery("new"), livery("unused")])

    report = await sync_liveries(api, db)

    assert [item.ifliveryid for item in report.added] == ["new"]
    assert report.skipped == []
    db.execute.assert_awaited_once()
    query, params = db.execute.await_args.args
    assert query.startswith("INSERT INTO aircraft")
    assert "WHERE NOT EXISTS" in query
    # name, model, livery name, livery id, rank, award, codeshare, icao, duplicate check
    assert params == ("Airbus A321", A321, "Qatar Airways", "new", 3, 2, 0, "A321", "new")


async def test_existing_liveries_match_regardless_of_case() -> None:
    db = database([row(1, "ABC")])

    report = await sync_liveries(client(["abc"], [livery("abc")]), db)

    assert report.added == []
    db.execute.assert_not_awaited()


async def test_dry_run_writes_nothing() -> None:
    db = database([row(1, "other")])

    report = await sync_liveries(client(["new"], [livery("new")]), db, dry_run=True)

    assert [item.ifliveryid for item in report.added] == ["new"]
    db.execute.assert_not_awaited()


async def test_skips_what_it_cannot_fill_in() -> None:
    db = database([row(1, "other"), row(2, "x", model="model-new", icao="XXXX")])
    api = client(["unlisted", "no-type"], [livery("no-type", model="model-new")])

    report = await sync_liveries(api, db)

    assert report.added == []
    assert dict(report.skipped) == {
        "unlisted": "not in the Infinite Flight livery list",
        "no-type": "no ICAO code known for Airbus A321",
    }
    db.execute.assert_not_awaited()


async def test_ignores_deleted_aircraft() -> None:
    api = client([], [livery("new")])
    api.list_organization_aircraft.return_value = [{"aircraftId": "new", "status": 1}]

    report = await sync_liveries(api, database([row(1, "other")]))

    assert report.added == [] and report.skipped == []


async def test_a_row_added_meanwhile_is_not_reported() -> None:
    db = database([row(1, "other")])
    db.execute.return_value = 0

    report = await sync_liveries(client(["new"], [livery("new")]), db)

    assert report.added == []


@pytest.mark.parametrize("empty", ["fleet", "liveries"])
async def test_an_empty_upstream_list_is_an_error(empty: str) -> None:
    api = client(
        [] if empty == "fleet" else ["new"], [] if empty == "liveries" else [livery("new")]
    )

    with pytest.raises(RuntimeError):
        await sync_liveries(api, database([]))


async def test_a_ceo_model_copies_the_row_with_the_plain_name() -> None:
    db = database([row(1, "other", name="Airbus A321")])
    renamed = livery("new", model="model-ceo") | {"aircraftName": "Airbus A321ceo"}

    report = await sync_liveries(client(["new"], [renamed]), db)

    assert [(item.icao, item.name) for item in report.added] == [("A321", "Airbus A321ceo")]
