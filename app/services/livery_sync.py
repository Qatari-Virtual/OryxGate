"""Add Crew Center `aircraft` rows for fleet liveries that have none.

See docs/upstream-integrations.md, "Fleet Livery Sync".
"""

from dataclasses import dataclass, field
from typing import Any, Protocol

SKIP_UNLISTED = "not in the Infinite Flight livery list"

_SELECT_ROWS = (
    "SELECT id, name, ifaircraftid, ifliveryid, liveryname, icao, rankreq, awardreq, codeshare "
    "FROM aircraft ORDER BY id"
)
_INSERT_ROW = (
    "INSERT INTO aircraft (name, ifaircraftid, liveryname, ifliveryid, rankreq, awardreq, "
    "codeshare, icao, status, notes) "
    "SELECT %s, %s, %s, %s, %s, %s, %s, %s, 0, '' FROM DUAL "
    "WHERE NOT EXISTS (SELECT 1 FROM aircraft WHERE LOWER(ifliveryid) = %s)"
)


class LiverySource(Protocol):
    async def list_organization_aircraft(self) -> list[dict[str, Any]]: ...

    async def list_liveries(self) -> list[dict[str, Any]]: ...


class AircraftTable(Protocol):
    async def fetch_all(self, query: str, params: Any = None) -> list[dict[str, Any]]: ...

    async def execute(self, query: str, params: Any = None) -> int: ...


@dataclass(frozen=True)
class NewAircraftRow:
    name: str
    ifaircraftid: str
    liveryname: str
    ifliveryid: str
    rankreq: int | None
    awardreq: int | None
    codeshare: int
    icao: str


@dataclass
class SyncReport:
    added: list[NewAircraftRow] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    """Livery ID and the reason it was not added."""


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


def _model_name(value: Any) -> str:
    """Infinite Flight renamed some models to "...ceo"; Crew Center rows keep the plain name."""
    return _key(value).removesuffix("ceo")


def _templates(rows: list[dict[str, Any]], column: str) -> dict[str, dict[str, Any]]:
    """The row each aircraft model copies from: a Qatar livery first, then the lowest id."""
    normalize = _model_name if column == "name" else _key
    templates: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: not _key(r["liveryname"]).startswith("qatar")):
        if _key(row["icao"]) not in ("", "xxxx"):
            templates.setdefault(normalize(row.get(column)), row)
    return templates


async def sync_liveries(
    source: LiverySource, table: AircraftTable, *, dry_run: bool = False
) -> SyncReport:
    """Insert the missing fleet liveries. A dry run only reports what it would insert."""
    fleet = await source.list_organization_aircraft()
    catalogue = {_key(item.get("id")): item for item in await source.list_liveries()}
    if not fleet or not catalogue:
        raise RuntimeError("Infinite Flight returned an empty fleet or livery list")

    rows = await table.fetch_all(_SELECT_ROWS)
    known = {_key(row["ifliveryid"]) for row in rows}
    by_model = _templates(rows, "ifaircraftid")
    by_name = _templates(rows, "name")
    in_use = {_key(item.get("aircraftId")) for item in fleet if item.get("status") != 1}

    report = SyncReport()
    for livery_id in sorted(in_use - known - {""}):
        item = catalogue.get(livery_id)
        if item is None:
            report.skipped.append((livery_id, SKIP_UNLISTED))
            continue
        template = by_model.get(_key(item.get("aircraftID"))) or by_name.get(
            _model_name(item.get("aircraftName"))
        )
        if template is None:
            report.skipped.append((livery_id, f"no ICAO code known for {item['aircraftName']}"))
            continue

        new = NewAircraftRow(
            name=item["aircraftName"],
            ifaircraftid=item["aircraftID"],
            liveryname=item["liveryName"],
            ifliveryid=item["id"],
            rankreq=template["rankreq"],
            awardreq=template["awardreq"],
            codeshare=template["codeshare"],
            icao=template["icao"],
        )
        if not dry_run:
            inserted = await table.execute(
                _INSERT_ROW,
                (
                    new.name,
                    new.ifaircraftid,
                    new.liveryname,
                    new.ifliveryid,
                    new.rankreq,
                    new.awardreq,
                    new.codeshare,
                    new.icao,
                    livery_id,
                ),
            )
            if not inserted:
                continue
        report.added.append(new)
    return report
