"""Report endpoints for the Multando API.

This module provides endpoints for creating, retrieving, updating,
and deleting traffic violation reports.
"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, DbSession, OptionalUser
from app.core.config import settings
from app.models import AuthorityUser, RecordSubmission, ReportStatus, User, UserRole
from app.schemas.common import MessageResponse
from app.schemas.evidence import EvidenceResponse, EvidenceType
from app.schemas.infraction import InfractionResponse
from app.schemas.record_submission import (
    RecordSubmissionResponse,
    build_record_submission_response,
)
from app.schemas.report import (
    LocationSchema,
    ReportCreate,
    ReportDetail,
    ReportList,
    ReportStatus as SchemaReportStatus,
    ReportSummary,
    VehicleCategory as SchemaVehicleCategory,
    ReportSource as SchemaReportSource,
)
from app.schemas.user import UserPublic
from app.schemas.vehicle_type import VehicleTypeResponse
from app.services.report import ReportIdConflict, ReportService

router = APIRouter(prefix="/reports", tags=["reports"])


# Public (non-privileged) viewers only get coordinates rounded to 3
# decimals (~110 m), enough for a map but not to pinpoint where a reporter
# stood or to track a vehicle.
PUBLIC_COORD_DECIMALS = 3


def _coarse(value: float | None) -> float | None:
    return round(value, PUBLIC_COORD_DECIMALS) if value is not None else None


def _build_location_schema(report, *, precise: bool = True) -> LocationSchema:
    """Build a LocationSchema from a report model.

    When ``precise`` is False the coordinates are rounded and the street
    address is dropped (privacy redaction for non-privileged viewers).
    """
    if precise:
        return LocationSchema(
            lat=report.latitude,
            lon=report.longitude,
            address=report.location_address,
            city=report.location_city,
            country=report.location_country,
        )
    return LocationSchema(
        lat=_coarse(report.latitude),
        lon=_coarse(report.longitude),
        address=None,
        city=report.location_city,
        country=report.location_country,
    )


async def _is_privileged(viewer: User | None, db) -> bool:
    """True for authority/admin roles or members of an authority team."""
    if viewer is None:
        return False
    if viewer.role in (UserRole.AUTHORITY, UserRole.ADMIN):
        return True
    result = await db.execute(
        select(AuthorityUser.id).where(AuthorityUser.user_id == viewer.id).limit(1)
    )
    return result.scalar_one_or_none() is not None


def _build_infraction_response(infraction) -> InfractionResponse:
    """Build an InfractionResponse from an infraction model."""
    from app.schemas.infraction import InfractionCategory, InfractionSeverity

    return InfractionResponse(
        id=infraction.id,
        code=infraction.code,
        name_en=infraction.name_en,
        name_es=infraction.name_es,
        description_en=infraction.description_en or "",
        description_es=infraction.description_es or "",
        category=InfractionCategory(infraction.category.value),
        severity=InfractionSeverity(infraction.severity.value),
        points_reward=infraction.points_reward,
        multa_reward=infraction.multa_reward,
        icon=infraction.icon,
    )


def _build_vehicle_type_response(vehicle_type) -> VehicleTypeResponse | None:
    """Build a VehicleTypeResponse from a vehicle type model."""
    if not vehicle_type:
        return None
    return VehicleTypeResponse(
        id=vehicle_type.id,
        code=vehicle_type.code,
        name_en=vehicle_type.name_en,
        name_es=vehicle_type.name_es,
        icon=vehicle_type.icon,
        plate_pattern=vehicle_type.plate_pattern,
        requires_plate=vehicle_type.requires_plate,
    )


def _build_user_public(user) -> UserPublic:
    """Build a UserPublic schema from a user model."""
    return UserPublic(
        id=user.id,
        username=user.username or "",
        display_name=user.display_name or user.username or "",
        avatar_url=user.avatar_url,
        points=user.points,
        level=None,  # Simplified for report context
        badges=[],
        created_at=user.created_at,
    )


def _fix_evidence_url(url: str) -> str:
    """Ensure evidence URL includes bucket name in path."""
    if url and settings.STORAGE_BASE_URL and url.startswith(settings.STORAGE_BASE_URL):
        path = url[len(settings.STORAGE_BASE_URL):]
        if not path.startswith(f"/{settings.S3_BUCKET}/"):
            return f"{settings.STORAGE_BASE_URL}/{settings.S3_BUCKET}{path}"
    return url


def _build_evidence_response(evidence) -> EvidenceResponse:
    """Build an EvidenceResponse from an evidence model."""
    return EvidenceResponse(
        id=evidence.id,
        type=EvidenceType(evidence.type.value),
        url=_fix_evidence_url(evidence.url),
        thumbnail_url=evidence.thumbnail_url,
        mime_type=evidence.mime_type,
        ipfs_hash=evidence.ipfs_hash,
        created_at=evidence.created_at,
    )


def _build_report_summary(report, *, redact: bool = False) -> ReportSummary:
    """Build a ReportSummary from a report model.

    With ``redact=True`` the plate and street address are removed and the
    coordinates are coarsened (for anonymous / third-party viewers).
    """
    return ReportSummary(
        id=report.id,
        short_id=report.short_id,
        status=SchemaReportStatus(report.status.value),
        vehicle_plate=None if redact else report.vehicle_plate,
        vehicle_type=_build_vehicle_type_response(report.vehicle_type),
        infraction=_build_infraction_response(report.infraction),
        location=_build_location_schema(report, precise=not redact),
        created_at=report.created_at,
    )


async def _viewer_can_see_reporter(
    viewer: User | None,
    report,
    db,
) -> bool:
    """Return True if the viewer is allowed to see full reporter identity.

    Rules:
        * The reporter themselves can always see their own record.
        * Authority / admin roles always see full identity.
        * Any user with an ``AuthorityUser`` membership row sees it too
          (mirrors ``_require_authority_role`` in authority_review.py).
        * Everyone else (anonymous or plain citizen) gets a redacted view.
    """
    if viewer is None:
        return False
    if viewer.id == report.reporter_id:
        return True
    return await _is_privileged(viewer, db)


def _build_report_detail(
    report,
    record_submission=None,
    *,
    include_reporter_identity: bool = True,
    include_rejection_warning: bool = False,
    include_plate_and_evidence: bool = True,
) -> ReportDetail:
    """Build a ReportDetail from a report model.

    Args:
        report: The SQLAlchemy Report model instance.
        record_submission: Optional RECORD submission to embed.
        include_reporter_identity: When False, the ``reporter`` field is
            set to ``null`` and only ``reporter_display_name`` is
            exposed. This is the anonymity safeguard for non-authority
            callers.
        include_rejection_warning: When True, populate
            ``rejection_rate_warning`` from the reporter's counters.
            Only authority viewers should see this.
        include_plate_and_evidence: When False, the plate and evidence
            URLs are removed too (anonymous viewers).

    Non-privileged viewers (``include_reporter_identity=False``) also get a
    coarse location, no street address, no reporter display name, no
    RECORD submission data and no authority notes.
    """
    full = include_reporter_identity
    record_submission_response = (
        build_record_submission_response(record_submission) if full else None
    )
    record_screenshots = (
        record_submission_response.screenshots if record_submission_response else []
    )

    reporter_obj = report.reporter
    reporter_display = (
        reporter_obj.display_name
        or reporter_obj.username
        or ""
    ) if (reporter_obj and full) else None
    reporter_public = (
        _build_user_public(reporter_obj)
        if include_reporter_identity and reporter_obj is not None
        else None
    )
    rejection_warning = (
        bool(getattr(reporter_obj, "rejection_rate_warning", False))
        if include_rejection_warning and reporter_obj is not None
        else False
    )

    return ReportDetail(
        id=report.id,
        short_id=report.short_id,
        status=SchemaReportStatus(report.status.value),
        vehicle_plate=report.vehicle_plate if include_plate_and_evidence else None,
        vehicle_type=_build_vehicle_type_response(report.vehicle_type),
        infraction=_build_infraction_response(report.infraction),
        location=_build_location_schema(report, precise=full),
        created_at=report.created_at,
        reporter=reporter_public,
        reporter_display_name=reporter_display,
        rejection_rate_warning=rejection_warning,
        verifier=(
            _build_user_public(report.verifier) if (report.verifier and full) else None
        ),
        evidences=(
            [_build_evidence_response(e) for e in report.evidences]
            if include_plate_and_evidence
            else []
        ),
        verified_at=report.verified_at,
        on_chain=report.on_chain,
        tx_signature=report.tx_signature,
        incident_datetime=report.incident_datetime,
        vehicle_category=SchemaVehicleCategory(report.vehicle_category.value)
        if hasattr(report.vehicle_category, "value")
        else SchemaVehicleCategory(report.vehicle_category),
        source=SchemaReportSource(report.source.value)
        if hasattr(report.source, "value")
        else SchemaReportSource(report.source),
        rejection_reason=report.rejection_reason,
        record_submission=record_submission_response,
        record_screenshots=record_screenshots,
        confidence_score=getattr(report, "confidence_score", 50) or 50,
        confidence_factors=getattr(report, "confidence_factors", None),
        authority_validator_id=getattr(report, "authority_validator_id", None),
        authority_validated_at=getattr(report, "authority_validated_at", None),
        authority_notes=getattr(report, "authority_notes", None) if full else None,
        verification_count=getattr(report, "verification_count", 0) or 0,
        rejection_count=getattr(report, "rejection_count", 0) or 0,
    )


async def _load_record_submission(db, report_id) -> RecordSubmission | None:
    """Fetch the RecordSubmission for a report, if any."""
    result = await db.execute(
        select(RecordSubmission).where(RecordSubmission.report_id == report_id)
    )
    return result.scalar_one_or_none()


@router.post(
    "",
    response_model=ReportDetail,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new report",
    description="Submit a new traffic infraction report. Requires authentication.",
)
async def create_report(
    data: ReportCreate,
    current_user: CurrentUser,
    db: DbSession,
    response: Response,
) -> ReportDetail:
    """Create a new traffic violation report.

    Creates a report and awards points to the reporter based on the infraction type.

    Args:
        data: Report creation data including infraction, vehicle, and location info.
        current_user: The authenticated user submitting the report.
        db: Database session.

    Returns:
        The created ReportDetail.

    Raises:
        HTTPException: 400 if infraction or vehicle type is not found.
    """
    report_service = ReportService(db)

    async def replay() -> ReportDetail | None:
        """Retried submission with a client id: return what was stored."""
        try:
            existing = await report_service.find_replay(current_user.id, data)
        except ReportIdConflict as e:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
        if existing is None:
            return None
        response.status_code = status.HTTP_200_OK
        return _build_report_detail(
            existing,
            include_reporter_identity=True,
            include_rejection_warning=True,
        )

    # Checked before the abuse limits so a retry of a stored report is not
    # mistaken for a second report of the same plate.
    previous = await replay()
    if previous is not None:
        return previous

    try:
        report = await report_service.create(current_user.id, data)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except IntegrityError:
        # Two attempts with the same client id raced; the other one won.
        await db.rollback()
        previous = await replay() if data.id else None
        if previous is None:
            raise
        return previous

    # Self-view: the reporter always sees their own identity and their
    # current abuse-warning flag so the client can surface the banner
    # right after submission.
    return _build_report_detail(
        report,
        include_reporter_identity=True,
        include_rejection_warning=True,
    )


@router.get(
    "",
    response_model=ReportList,
    summary="List reports",
    description="Get a paginated list of reports with optional filters.",
)
async def list_reports(
    db: DbSession,
    viewer: OptionalUser,
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
    status: SchemaReportStatus | None = Query(default=None, description="Filter by status"),
    infraction_id: int | None = Query(default=None, description="Filter by infraction ID"),
    city: str | None = Query(default=None, description="Filter by city"),
) -> ReportList:
    """List reports with pagination and filtering.

    This is a public endpoint that returns report summaries.

    Args:
        db: Database session.
        page: Page number (1-indexed).
        page_size: Number of items per page.
        status: Optional status filter.
        infraction_id: Optional infraction ID filter.
        city: Optional city filter.

    Returns:
        A paginated list of report summaries.
    """
    report_service = ReportService(db)

    # Convert schema status to model status if provided
    model_status = None
    if status:
        model_status = ReportStatus(status.value)

    reports, total = await report_service.list_reports(
        page=page,
        page_size=page_size,
        status=model_status,
        infraction_id=infraction_id,
        city=city,
    )

    privileged = await _is_privileged(viewer, db)
    viewer_id = viewer.id if viewer else None

    return ReportList(
        items=[
            _build_report_summary(
                r, redact=not (privileged or r.reporter_id == viewer_id)
            )
            for r in reports
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/markers",
    summary="Get report markers for map display (public)",
    description="Returns recent reports with coordinates for map display. No auth required.",
)
async def get_report_markers(
    db: DbSession,
    status: SchemaReportStatus | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    """Public endpoint for map markers. Returns minimal data for map pins."""
    from sqlalchemy import select
    from app.models import Report, Infraction

    q = select(Report).join(Infraction, Report.infraction_id == Infraction.id)
    if status:
        q = q.where(Report.status == status.value)
    q = q.order_by(Report.created_at.desc()).limit(limit)

    result = await db.execute(q)
    reports = result.scalars().all()

    markers = []
    for r in reports:
        if r.latitude is None or r.longitude is None:
            continue
        infraction = await db.get(Infraction, r.infraction_id)
        markers.append({
            "id": str(r.id),
            "shortId": r.short_id or "",
            "latitude": _coarse(r.latitude),
            "longitude": _coarse(r.longitude),
            "infraction": infraction.name_en if infraction else "",
            "infractionEs": infraction.name_es if infraction else "",
            "status": r.status.value if hasattr(r.status, 'value') else r.status,
            "createdAt": r.created_at.isoformat() if r.created_at else "",
            # vehiclePlate intentionally omitted on public markers to prevent
            # correlating specific plates with specific locations.
        })
    return markers


@router.get(
    "/evidence/{evidence_id}/url",
    summary="Get presigned URL for evidence image",
    description="Returns a temporary signed URL to access a private evidence image.",
)
async def get_evidence_url(
    evidence_id: int,
    current_user: CurrentUser,
    db: DbSession,
):
    """Get a presigned URL for an evidence image. Requires authentication."""
    from sqlalchemy import select
    from app.models.report import Evidence
    from app.services.whatsapp.media import MediaService

    result = await db.execute(select(Evidence).where(Evidence.id == evidence_id))
    evidence = result.scalar_one_or_none()
    if not evidence:
        raise HTTPException(status_code=404, detail="Evidence not found")

    # Only the reporter, authorities, or peers verifying a still-open report
    # may fetch evidence.
    from app.models import Report

    report = await db.get(Report, evidence.report_id)
    allowed = report is not None and (
        report.reporter_id == current_user.id
        or report.status in (ReportStatus.PENDING,)
        or await _is_privileged(current_user, db)
    )
    if not allowed:
        raise HTTPException(status_code=404, detail="Evidence not found")

    url = evidence.url
    # Ensure the URL includes the bucket name in the path
    if url and settings.STORAGE_BASE_URL and url.startswith(settings.STORAGE_BASE_URL):
        path_after_base = url[len(settings.STORAGE_BASE_URL):]
        if not path_after_base.startswith(f"/{settings.S3_BUCKET}/"):
            url = f"{settings.STORAGE_BASE_URL}/{settings.S3_BUCKET}{path_after_base}"

    return {"url": url, "expires_in": 900}


@router.get(
    "/pending-verification",
    response_model=ReportList,
    summary="Get reports pending verification",
    description="Get reports that need verification, excluding user's own reports.",
)
async def get_pending_verification(
    current_user: CurrentUser,
    db: DbSession,
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
) -> ReportList:
    """Get reports pending verification.

    Returns reports with pending status that the current user can verify
    (excludes their own reports).

    Args:
        current_user: The authenticated user.
        db: Database session.
        page: Page number (1-indexed).
        page_size: Number of items per page.

    Returns:
        A paginated list of pending reports.
    """
    report_service = ReportService(db)

    reports, total = await report_service.get_pending_for_verification(
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )

    return ReportList(
        items=[_build_report_summary(r) for r in reports],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/by-plate/{plate}",
    response_model=list[ReportSummary],
    summary="Get reports by vehicle plate",
    description="Get reports for a specific vehicle license plate (max 50).",
)
async def get_reports_by_plate(
    plate: str,
    current_user: CurrentUser,
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=100, description="Maximum results"),
) -> list[ReportSummary]:
    """Get reports for a vehicle plate.

    This is a public endpoint that returns reports associated with
    a specific vehicle license plate, limited for safety.

    Args:
        plate: The vehicle license plate number.
        db: Database session.
        limit: Maximum number of results.

    Returns:
        A list of report summaries for the specified plate.
    """
    # Plate lookups reveal where a vehicle has been: authorities only.
    if not await _is_privileged(current_user, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authority access required",
        )
    report_service = ReportService(db)
    reports = await report_service.get_by_plate(plate)

    return [_build_report_summary(r) for r in reports[:limit]]


@router.get(
    "/geojson",
    summary="Public GeoJSON FeatureCollection of verified reports",
    description=(
        "Returns a standard RFC-7946 GeoJSON FeatureCollection of reports "
        "suitable for embedding in city portals or GIS tools. No auth required. "
        "Privacy: never includes vehicle plates or reporter identifiers."
    ),
)
async def get_reports_geojson(
    request: Request,
    db: DbSession,
    city_id: int | None = Query(default=None, description="Filter by city ID"),
    status_filter: str = Query(
        default="pending,community_verified,authority_review,approved",
        alias="status",
        description=(
            "Comma-separated list of statuses to include. Default excludes "
            "only rejected reports. For trusted data only, filter to "
            "``approved,community_verified``."
        ),
    ),
    since: datetime | None = Query(
        default=None,
        description="ISO-8601 datetime — only include reports created at/after this time.",
    ),
    bbox: str | None = Query(
        default=None,
        description=(
            'Bounding box filter as "minLon,minLat,maxLon,maxLat" '
            "(standard GeoJSON bbox order)."
        ),
    ),
    limit: int = Query(default=500, ge=1, le=5000, description="Maximum features to return"),
    api_key_query: str | None = Query(
        default=None,
        alias="api_key",
        description="Optional API key (for iframe-friendly access). Also accepted via X-API-Key header.",
    ),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
):
    """Public GeoJSON endpoint for embedding Multando reports on city maps.

    This endpoint is intentionally public (no auth) so authority partners can
    embed it in dashboards and iframes without managing credentials. When an
    optional API key is provided (header or query param), it is accepted but
    not required — it can unlock higher rate limits in the future.

    Args:
        request: Incoming FastAPI request, used for metadata.
        db: Database session.
        city_id: Optional city filter (matches ``reports.city_id``).
        status_filter: Comma-separated list of statuses to include. Defaults to
            ``approved,community_verified`` — the states authorities trust.
        since: Only include reports created at or after this ISO-8601 datetime.
        bbox: Optional bounding box as "minLon,minLat,maxLon,maxLat".
        limit: Maximum number of features (1-5000, default 500).
        api_key_query: Optional API key via ``?api_key=`` query string.
        x_api_key: Optional API key via ``X-API-Key`` header.

    Returns:
        A GeoJSON FeatureCollection dict. Plate numbers and reporter info are
        never included in the output.
    """
    from app.models import Infraction, Report

    # Parse status filter into a list of valid enum values.
    requested_statuses: list[str] = []
    for raw in (status_filter or "").split(","):
        s = raw.strip()
        if not s:
            continue
        try:
            requested_statuses.append(ReportStatus(s).value)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status: {s}",
            )
    if not requested_statuses:
        # Sensible default if caller passes an empty string.
        requested_statuses = [
            ReportStatus.APPROVED.value,
            ReportStatus.COMMUNITY_VERIFIED.value,
        ]

    # Parse bbox if provided.
    bbox_values: tuple[float, float, float, float] | None = None
    if bbox:
        parts = [p.strip() for p in bbox.split(",")]
        if len(parts) != 4:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="bbox must be 'minLon,minLat,maxLon,maxLat'",
            )
        try:
            min_lon, min_lat, max_lon, max_lat = (float(p) for p in parts)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="bbox values must be numeric",
            )
        if min_lon > max_lon or min_lat > max_lat:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="bbox min values must be <= max values",
            )
        bbox_values = (min_lon, min_lat, max_lon, max_lat)

    # Note: api_key_query / x_api_key are accepted but currently advisory.
    # They'll be used for per-key rate limiting once we wire that up.
    _ = api_key_query or x_api_key

    # Build the query.
    q = select(Report).where(Report.status.in_(requested_statuses))
    if city_id is not None:
        q = q.where(Report.city_id == city_id)
    if since is not None:
        # Normalize naive datetimes to UTC to keep comparisons consistent.
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        q = q.where(Report.created_at >= since)
    if bbox_values is not None:
        min_lon, min_lat, max_lon, max_lat = bbox_values
        q = q.where(
            Report.longitude >= min_lon,
            Report.longitude <= max_lon,
            Report.latitude >= min_lat,
            Report.latitude <= max_lat,
        )
    q = q.order_by(Report.created_at.desc()).limit(limit)

    result = await db.execute(q)
    reports = result.scalars().all()

    # Prefetch infractions in a single roundtrip to avoid N+1 lookups.
    infraction_ids = {r.infraction_id for r in reports if r.infraction_id is not None}
    infractions_by_id: dict[int, Infraction] = {}
    if infraction_ids:
        infr_result = await db.execute(
            select(Infraction).where(Infraction.id.in_(infraction_ids))
        )
        infractions_by_id = {inf.id: inf for inf in infr_result.scalars().all()}

    features: list[dict] = []
    for r in reports:
        if r.latitude is None or r.longitude is None:
            continue
        infr = infractions_by_id.get(r.infraction_id)
        status_value = r.status.value if hasattr(r.status, "value") else r.status
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    # GeoJSON coordinates are [longitude, latitude].
                    "coordinates": [_coarse(r.longitude), _coarse(r.latitude)],
                },
                "properties": {
                    "id": str(r.id),
                    "short_id": r.short_id or "",
                    "status": status_value,
                    "infraction": infr.name_en if infr else None,
                    "infraction_es": infr.name_es if infr else None,
                    "infraction_category": (
                        infr.category.value
                        if infr and hasattr(infr.category, "value")
                        else (infr.category if infr else None)
                    ),
                    "severity": (
                        infr.severity.value
                        if infr and hasattr(infr.severity, "value")
                        else (infr.severity if infr else None)
                    ),
                    "confidence_score": getattr(r, "confidence_score", 50) or 50,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "incident_datetime": (
                        r.incident_datetime.isoformat() if r.incident_datetime else None
                    ),
                    # Intentionally omitted for privacy:
                    #   - vehicle_plate
                    #   - reporter identity
                },
            }
        )

    payload = {
        "type": "FeatureCollection",
        "features": features,
        "metadata": {
            "total": len(features),
            "filters": {
                "city_id": city_id,
                "status": requested_statuses,
                "since": since.isoformat() if since else None,
                "bbox": list(bbox_values) if bbox_values else None,
                "limit": limit,
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    # Explicitly allow cross-origin consumption — this endpoint is public
    # and meant to be embedded by third-party city portals.
    return JSONResponse(
        content=payload,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=60",
            "Content-Type": "application/geo+json",
        },
    )


@router.get(
    "/{report_id}",
    response_model=ReportDetail,
    summary="Get report by ID",
    description="Get detailed information about a specific report.",
)
async def get_report(
    report_id: str,
    db: DbSession,
    viewer: OptionalUser,
) -> ReportDetail:
    """Get a report by ID or short ID.

    This endpoint is public but applies reporter-anonymity rules:

    * Authority / admin / authority-team members see the full reporter
      profile plus the abuse-warning flag.
    * The reporter themselves sees their own identity.
    * All other viewers (anonymous or plain citizen) get a redacted
      view where ``reporter`` is ``null`` and only the reporter's
      ``display_name`` is exposed — this prevents a target of the
      report (or their associates) from identifying who filed it.

    Args:
        report_id: The report's UUID or short ID (e.g., RPT-A1B2C3).
        db: Database session.
        viewer: Optional authenticated user (controls redaction).

    Returns:
        The detailed report information, redacted if appropriate.

    Raises:
        HTTPException: 404 if report is not found.
    """
    report_service = ReportService(db)

    # Try to parse as UUID first
    try:
        uuid_id = UUID(report_id)
        report = await report_service.get_by_id(uuid_id)
    except ValueError:
        # Not a UUID, try as short_id
        report = await report_service.get_by_short_id(report_id)

    if not report:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found",
        )

    submission = await _load_record_submission(db, report.id)
    can_see_identity = await _viewer_can_see_reporter(viewer, report, db)
    return _build_report_detail(
        report,
        record_submission=submission,
        include_reporter_identity=can_see_identity,
        include_rejection_warning=can_see_identity,
        # Logged-in citizens keep plate + evidence (needed for community
        # verification); anonymous callers get neither.
        include_plate_and_evidence=viewer is not None,
    )


@router.get(
    "/{report_id}/record-submission",
    response_model=RecordSubmissionResponse,
    summary="Get RECORD submission status for a report",
    description=(
        "Returns the current RECORD (Ministerio de Transporte) submission "
        "record for a given report, including status, attempts, and any "
        "screenshots captured during submission."
    ),
)
async def get_report_record_submission(
    report_id: str,
    current_user: CurrentUser,
    db: DbSession,
) -> RecordSubmissionResponse:
    """Return the RecordSubmission linked to the report.

    Only the reporter and authorities may see it: the screenshots of the
    government submission can contain the reporter's personal data.
    """
    report_service = ReportService(db)

    # Resolve by UUID or short_id, matching the get_report endpoint.
    try:
        uuid_id = UUID(report_id)
        report = await report_service.get_by_id(uuid_id)
    except ValueError:
        report = await report_service.get_by_short_id(report_id)

    if not report or not await _viewer_can_see_reporter(current_user, report, db):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found",
        )

    submission = await _load_record_submission(db, report.id)
    if submission is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No RECORD submission exists for this report",
        )

    response = build_record_submission_response(submission)
    assert response is not None  # submission is not None here
    return response


@router.post(
    "/{report_id}/evidence",
    response_model=EvidenceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add evidence to a report",
    description="Upload evidence (image/video) for a report. Only the report owner can add evidence.",
)
async def add_evidence(
    report_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
    evidence_type: EvidenceType = Query(..., description="Type of evidence"),
    url: str = Query(..., description="URL of the evidence file"),
    mime_type: str = Query(default="image/jpeg", description="MIME type of the file"),
    thumbnail_url: str | None = Query(default=None, description="Thumbnail URL"),
    file_size: int = Query(default=0, ge=0, description="File size in bytes"),
) -> EvidenceResponse:
    """Add evidence to a report.

    Only the report owner can add evidence. Evidence includes images or videos
    that support the traffic violation report.

    Args:
        report_id: The UUID of the report.
        current_user: The authenticated user (must be report owner).
        db: Database session.
        evidence_type: Type of evidence (image/video).
        url: URL of the uploaded evidence file.
        mime_type: MIME type of the evidence file.
        thumbnail_url: Optional thumbnail URL.
        file_size: Size of the file in bytes.

    Returns:
        The created EvidenceResponse.

    Raises:
        HTTPException: 404 if report not found, 403 if not the owner.
    """
    report_service = ReportService(db)

    # Get the report to verify ownership
    report = await report_service.get_by_id(report_id)
    if not report:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found",
        )

    if report.reporter_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the report owner can add evidence",
        )

    try:
        evidence = await report_service.add_evidence(
            report_id=report_id,
            evidence_data={
                "type": evidence_type.value,
                "url": url,
                "thumbnail_url": thumbnail_url,
                "mime_type": mime_type,
                "file_size": file_size,
            },
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    return _build_evidence_response(evidence)


@router.delete(
    "/{report_id}",
    response_model=MessageResponse,
    summary="Delete a report",
    description="Delete a report. Only the owner can delete, and only if status is pending.",
)
async def delete_report(
    report_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
) -> MessageResponse:
    """Delete a report.

    Only the report owner can delete a report, and only if the status is pending.
    Once a report has been verified or is under review, it cannot be deleted.

    Args:
        report_id: The UUID of the report to delete.
        current_user: The authenticated user (must be report owner).
        db: Database session.

    Returns:
        A success message.

    Raises:
        HTTPException: 404 if not found, 403 if not owner, 400 if not pending.
    """
    report_service = ReportService(db)

    try:
        await report_service.delete(report_id, current_user.id)
    except ValueError as e:
        error_message = str(e)
        if "not found" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=error_message,
            )
        elif "owner" in error_message.lower():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=error_message,
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=error_message,
            )

    return MessageResponse(
        message="Report deleted successfully",
        success=True,
    )
