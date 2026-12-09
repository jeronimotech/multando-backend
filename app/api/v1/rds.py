"""RDS 0.1 endpoints (Reports Data Standard, https://rds.dataschema.co).

* ``GET /rds/categories``: how Multando's infraction types map to RDS codes.
* ``GET /rds/reports/{id}``: a report as a full RDS Report. It carries the
  plate and evidence URLs, so only the reporter and authorities may read it.
* ``GET /rds/feed/reports`` (+ ``.geojson``, ``/stats``): public open-data
  feed of privacy-scrubbed Public Reports, licensed CC BY 4.0.
"""

import base64
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import CurrentUser, DbSession
from app.api.v1.reports import _viewer_can_see_reporter
from app.core.rate_limit import limiter
from app.models import Report
from app.models.report import Infraction
from app.rds.serializers import (
    public_feature,
    report_to_public_rds,
    report_to_rds,
)
from app.rds.taxonomy import (
    RDS_VERSION,
    STATUS_TO_RDS,
    SUPPORTED_VERSIONS,
    category_code,
    infraction_codes_for_prefix,
    rds_status_to_model,
)

router = APIRouter(prefix="/rds", tags=["rds"])

FEED_LICENSE = "https://creativecommons.org/licenses/by/4.0/"
FEED_LIMIT = "60/minute"
RDS_STATUSES = (
    "submitted", "received", "under_review", "accepted", "in_progress", "resolved",
    "rejected", "duplicate", "referred", "withdrawn", "closed",
)


def _negotiate(response: Response, rds_version: str | None) -> str:
    """Pick the RDS version to serve (latest unless the client asks for another).

    Unsupported versions get 406. The chosen version goes in the header.
    """
    version = rds_version.strip() if rds_version else RDS_VERSION
    if version not in SUPPORTED_VERSIONS:
        raise HTTPException(
            status_code=status.HTTP_406_NOT_ACCEPTABLE,
            detail=f"Unsupported RDS version. Supported: {', '.join(SUPPORTED_VERSIONS)}",
        )
    response.headers["RDS-Version"] = version
    return version


def _load_options():
    return (
        selectinload(Report.infraction),
        selectinload(Report.vehicle_type),
        selectinload(Report.evidences),
        selectinload(Report.city_rel),
    )


@router.get("/categories")
async def rds_categories(
    db: DbSession,
    response: Response,
    rds_version: str | None = Header(default=None, alias="RDS-Version"),
) -> dict:
    """Mapping from Multando infraction types to RDS category codes."""
    version = _negotiate(response, rds_version)
    rows = (
        await db.execute(
            select(Infraction).where(Infraction.is_active.is_(True)).order_by(Infraction.sort_order, Infraction.id)
        )
    ).scalars().all()
    return {
        "rds_version": version,
        "taxonomy_version": version,
        "data": [
            {
                "local_code": inf.code,
                "name_es": inf.name_es,
                "name_en": inf.name_en,
                "code": category_code(inf.code, version),
                "in_public_taxonomy": not category_code(inf.code, version).startswith("x-"),
            }
            for inf in rows
        ],
    }


@router.get("/reports/{report_id}")
async def rds_report(
    report_id: UUID,
    db: DbSession,
    viewer: CurrentUser,
    response: Response,
    rds_version: str | None = Header(default=None, alias="RDS-Version"),
) -> dict:
    """A report as a full RDS 0.1 Report (reporter, authorities and admins only)."""
    version = _negotiate(response, rds_version)
    report = (
        await db.execute(select(Report).where(Report.id == report_id).options(*_load_options()))
    ).scalar_one_or_none()
    if report is None or not await _viewer_can_see_reporter(viewer, report, db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    return report_to_rds(report, version)


def _encode_cursor(report: Report) -> str:
    raw = f"{report.created_at.isoformat()}|{report.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        created, rid = base64.urlsafe_b64decode(padded).decode().split("|", 1)
        return datetime.fromisoformat(created), UUID(rid)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    try:
        min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox.split(","))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bbox must be minLon,minLat,maxLon,maxLat") from exc
    if not (-180 <= min_lon <= max_lon <= 180 and -90 <= min_lat <= max_lat <= 90):
        raise HTTPException(status_code=400, detail="bbox out of range")
    return min_lon, min_lat, max_lon, max_lat


async def _feed_query(
    db,
    *,
    since: datetime | None,
    until: datetime | None,
    updated_since: datetime | None,
    rds_status: str | None,
    category: str | None,
    bbox: str | None,
    version: str,
):
    filters = []
    if since:
        filters.append(Report.incident_datetime >= since)
    if until:
        filters.append(Report.incident_datetime < until)
    if updated_since:
        filters.append(Report.updated_at >= updated_since)
    if rds_status:
        if rds_status not in RDS_STATUSES:
            raise HTTPException(status_code=400, detail="Unknown RDS status")
        filters.append(Report.status.in_(rds_status_to_model(rds_status) or [None]))
    if category:
        codes = infraction_codes_for_prefix(category, version)
        filters.append(Infraction.code.in_(codes or ["__none__"]))
    if bbox:
        min_lon, min_lat, max_lon, max_lat = _parse_bbox(bbox)
        filters.extend(
            [
                Report.longitude >= min_lon,
                Report.longitude <= max_lon,
                Report.latitude >= min_lat,
                Report.latitude <= max_lat,
            ]
        )
    return select(Report).join(Report.infraction).where(*filters)


@router.get("/feed/reports")
@limiter.limit(FEED_LIMIT)
async def rds_feed(
    request: Request,
    db: DbSession,
    response: Response,
    since: datetime | None = Query(default=None, description="occurred_at >= since"),
    until: datetime | None = Query(default=None, description="occurred_at < until"),
    updated_since: datetime | None = Query(default=None),
    status_: str | None = Query(default=None, alias="status"),
    category: str | None = Query(default=None, max_length=128, description="Prefix match on RDS category code"),
    bbox: str | None = Query(default=None, max_length=100, description="minLon,minLat,maxLon,maxLat"),
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    rds_version: str | None = Header(default=None, alias="RDS-Version"),
) -> dict:
    """Public reports as RDS 0.1 Public Reports (privacy-scrubbed)."""
    version = _negotiate(response, rds_version)
    query = await _feed_query(
        db,
        since=since,
        until=until,
        updated_since=updated_since,
        rds_status=status_,
        category=category,
        bbox=bbox,
        version=version,
    )
    if cursor:
        c_created, c_id = _decode_cursor(cursor)
        query = query.where(
            or_(
                Report.created_at < c_created,
                and_(Report.created_at == c_created, Report.id < c_id),
            )
        )
    query = (
        query.options(*_load_options())
        .order_by(Report.created_at.desc(), Report.id.desc())
        .limit(limit + 1)
    )
    rows = (await db.execute(query)).scalars().all()
    page, has_more = rows[:limit], len(rows) > limit

    body: dict = {
        "rds_version": version,
        "license": FEED_LICENSE,
        "last_updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": [report_to_public_rds(r, version) for r in page],
        "links": {},
    }
    if has_more and page:
        body["links"]["next"] = str(
            request.url.include_query_params(cursor=_encode_cursor(page[-1]))
        )
    response.headers["Link"] = f'<{FEED_LICENSE}>; rel="license"'
    return body


@router.get("/feed/reports.geojson")
@limiter.limit(FEED_LIMIT)
async def rds_feed_geojson(
    request: Request,
    db: DbSession,
    response: Response,
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    status_: str | None = Query(default=None, alias="status"),
    category: str | None = Query(default=None, max_length=128),
    bbox: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=500, ge=1, le=2000),
    rds_version: str | None = Header(default=None, alias="RDS-Version"),
) -> Response:
    """Public reports as a GeoJSON FeatureCollection."""
    version = _negotiate(response, rds_version)
    query = await _feed_query(
        db,
        since=since,
        until=until,
        updated_since=None,
        rds_status=status_,
        category=category,
        bbox=bbox,
        version=version,
    )
    query = query.options(*_load_options()).order_by(Report.created_at.desc()).limit(limit)
    rows = (await db.execute(query)).scalars().all()
    collection = {
        "type": "FeatureCollection",
        "rds_version": version,
        "license": FEED_LICENSE,
        "features": [public_feature(r, version) for r in rows],
    }
    return Response(
        content=json.dumps(collection, ensure_ascii=False),
        media_type="application/geo+json",
        headers={"RDS-Version": version, "Link": f'<{FEED_LICENSE}>; rel="license"'},
    )


@router.get("/feed/stats")
@limiter.limit(FEED_LIMIT)
async def rds_feed_stats(
    request: Request,
    db: DbSession,
    response: Response,
    rds_version: str | None = Header(default=None, alias="RDS-Version"),
) -> dict:
    """Aggregated public counts by RDS category and status."""
    version = _negotiate(response, rds_version)
    rows = (
        await db.execute(
            select(Infraction.code, Report.status, func.count(Report.id))
            .join(Report.infraction)
            .group_by(Infraction.code, Report.status)
        )
    ).all()
    by_category: dict[str, int] = {}
    by_status: dict[str, int] = {}
    total = 0
    for inf_code, model_status, count in rows:
        code = category_code(inf_code, version)
        rds_status = STATUS_TO_RDS.get(model_status, "received")
        by_category[code] = by_category.get(code, 0) + count
        by_status[rds_status] = by_status.get(rds_status, 0) + count
        total += count
    return {
        "rds_version": version,
        "license": FEED_LICENSE,
        "last_updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total": total,
        "by_category": dict(sorted(by_category.items())),
        "by_status": dict(sorted(by_status.items())),
    }
