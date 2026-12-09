"""Serialize Multando reports as RDS 0.1 objects.

* ``report_to_rds``: full Report (report.json). Carries SENSITIVE fields
  (plate) and RESTRICTED ones (evidence URLs), so only the reporter, the
  authorities and admins may receive it.
* ``report_to_public_rds``: Public Report (public-report.json) for the open
  feed. No plate, no reporter, no evidence, coarse location, time to the hour.
"""

import hashlib
import hmac
import unicodedata
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import __version__
from app.core.config import settings
from app.models.report import Report
from app.rds.taxonomy import (
    CHANNEL_TO_RDS,
    RDS_VERSION,
    SERVICE_TYPE_TO_RDS,
    STATUS_TO_RDS,
    VEHICLE_CLASS_TO_RDS,
    category_code,
    legal_references,
    standard_parent,
)

CLIENT_ID = "multando"
CLIENT_NAME = "Multando"

# Same coarsening as the public reports API (3 decimals, about 111 m).
PUBLIC_COORD_DECIMALS = 3
PUBLIC_PRECISION_M = 111

_EVIDENCE_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://multando.com/rds/evidence")


def _slug(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    )
    out = []
    for ch in ascii_text:
        if ch.isalnum():
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    return "".join(out).strip("-")


def jurisdiction_id(report: Report) -> str:
    """``co.bogota``-style id from the report's city, else its country."""
    city = report.city_rel
    country = (city.country_code if city else report.location_country or "").lower()
    if len(country) != 2 or not country.isalpha():
        country = "xx"
    city_name = city.name if city else report.location_city
    slug = _slug(city_name) if city_name else ""
    return f"{country}.{slug}" if slug else country


def _tz(report: Report):
    city = report.city_rel
    name = city.timezone if city and city.timezone else None
    if not name and (report.location_country or "").upper() == "CO":
        name = "America/Bogota"
    try:
        return ZoneInfo(name) if name else timezone.utc
    except ZoneInfoNotFoundError:
        return timezone.utc


def _ts(value: datetime, tz, *, to_hour: bool = False) -> str:
    """RFC 3339 with an explicit offset, in the jurisdiction's time zone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(tz)
    if to_hour:
        value = value.replace(minute=0, second=0, microsecond=0)
    return value.isoformat(timespec="seconds")


def reporter_pseudonym(user_id: uuid.UUID) -> str:
    """Stable pseudonym per reporter. Not reversible without SECRET_KEY."""
    digest = hmac.new(
        settings.SECRET_KEY.encode(), f"rds-reporter:{user_id}".encode(), hashlib.sha256
    ).hexdigest()
    return f"mlt-{digest[:32]}"


def _language(report: Report) -> str:
    country = _country(report)
    return f"es-{country.upper()}" if len(country) == 2 else "es"


def _vehicle_subject(report: Report) -> dict | None:
    vehicle: dict = {}
    if report.vehicle_plate:
        plate = "".join(ch for ch in report.vehicle_plate.upper() if ch.isalnum())[:16]
        if plate:
            vehicle["plate"] = plate
            country = _country(report)
            if len(country) == 2 and country.isalpha():
                vehicle["plate_country"] = country.upper()
    if report.vehicle_type is not None:
        vehicle["vehicle_class"] = VEHICLE_CLASS_TO_RDS.get(report.vehicle_type.code, "other")
    if report.vehicle_category is not None:
        vehicle["service_type"] = SERVICE_TYPE_TO_RDS.get(report.vehicle_category, "unknown")
    if not vehicle:
        return None
    return {"type": "vehicle", "vehicle": vehicle, "privacy": "sensitive"}


def _country(report: Report) -> str:
    return (report.city_rel.country_code if report.city_rel else report.location_country) or ""


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _evidence(report: Report, tz, version: str) -> list[dict]:
    """Evidence objects.

    Only secure captures (hashed and HMAC-signed on the device, then checked
    by the server) carry ``sha256``: RDS defines it as a capture-time hash.
    Other evidence (WhatsApp, web, legacy uploads) was hashed on receipt, if
    at all. RDS 0.2 publishes it as ``integrity: "unverified"``; 0.1 has no
    way to express it, so it is left out.
    """
    items = []
    for ev in report.evidences or []:
        sha = (ev.image_hash or "").lower()
        item: dict = {
            "id": str(uuid.uuid5(_EVIDENCE_NAMESPACE, f"{report.id}:{ev.id}")),
            "media_type": ev.mime_type,
        }
        if ev.capture_verified and _is_sha256(sha):
            item["sha256"] = sha
            if version != "0.1":
                item["integrity"] = "sha256"
        elif version != "0.1":
            item["integrity"] = "unverified"
        else:
            continue
        item.update({"size_bytes": ev.file_size, "role": "primary", "privacy": "restricted"})
        if ev.url and ev.url.startswith(("http://", "https://")):
            item["url"] = ev.url
        if ev.created_at:
            item["captured_at"] = _ts(ev.created_at, tz)
        if ev.capture_verified:
            item["capture_device"] = {"kind": "phone", "app": CLIENT_NAME}
        items.append(item)
    return items


def _category(report: Report, version: str, *, public: bool = False) -> dict:
    category: dict = {"code": category_code(report.infraction.code, version)}
    if not public:
        category["taxonomy_version"] = version
        category["local_code"] = report.infraction.code
    refs = legal_references(report.infraction.code, _country(report))
    if refs:
        category["legal_references"] = refs
    return category


def report_to_rds(report: Report, version: str = RDS_VERSION) -> dict:
    """Full RDS Report. Contains sensitive and restricted data."""
    tz = _tz(report)
    location: dict = {
        "geometry": {"type": "Point", "coordinates": [report.longitude, report.latitude]},
    }
    address: dict = {}
    if report.location_address:
        address["formatted"] = report.location_address
    city_name = report.city_rel.name if report.city_rel else report.location_city
    if city_name:
        address["locality"] = city_name
    if report.city_rel and report.city_rel.state_province:
        address["admin_area"] = report.city_rel.state_province
    country = _country(report)
    if len(country) == 2 and country.isalpha():
        address["country"] = country.upper()
    if address:
        location["address"] = address

    doc: dict = {
        "rds_version": version,
        "id": str(report.id),
        "external_ids": [{"system": CLIENT_ID, "id": report.short_id}],
        "jurisdiction_id": jurisdiction_id(report),
        "category": _category(report, version),
        "title": report.infraction.name_es[:200],
        "language": _language(report),
        "occurred_at": _ts(report.incident_datetime, tz),
        "reported_at": _ts(report.created_at, tz),
        "location": location,
        "reporter": {"id": reporter_pseudonym(report.reporter_id), "type": "citizen"},
        "source": {
            "client_id": CLIENT_ID,
            "client_name": CLIENT_NAME,
            "client_version": __version__,
            "channel": CHANNEL_TO_RDS.get(report.source, "other"),
        },
        "status": STATUS_TO_RDS.get(report.status, "received"),
        "status_updated_at": _ts(report.updated_at or report.created_at, tz),
        "extensions": {
            CLIENT_ID: {
                "confidence_score": report.confidence_score,
                "community_verifications": report.verification_count,
                "community_rejections": report.rejection_count,
            }
        },
    }
    parent = standard_parent(doc["category"]["code"])
    if parent:
        doc["tags"] = [parent]
    subject = _vehicle_subject(report)
    if subject:
        doc["subjects"] = [subject]
    evidence = _evidence(report, tz, version)
    if evidence:
        doc["evidence"] = evidence
    if report.on_chain and report.tx_signature:
        doc["extensions"][CLIENT_ID]["solana_tx"] = report.tx_signature
    return doc


def report_to_public_rds(report: Report, version: str = RDS_VERSION) -> dict:
    """Privacy-scrubbed Public Report for the open data feed."""
    tz = _tz(report)
    lon = round(report.longitude, PUBLIC_COORD_DECIMALS)
    lat = round(report.latitude, PUBLIC_COORD_DECIMALS)
    location: dict = {
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "precision_m": PUBLIC_PRECISION_M,
    }
    city_name = report.city_rel.name if report.city_rel else report.location_city
    if city_name:
        location["address"] = {"locality": city_name}

    doc: dict = {
        "rds_version": version,
        "id": str(report.id),
        "jurisdiction_id": jurisdiction_id(report),
        "category": _category(report, version, public=True),
        "occurred_at": _ts(report.incident_datetime, tz, to_hour=True),
        "reported_at": _ts(report.created_at, tz, to_hour=True),
        "location": location,
        "status": STATUS_TO_RDS.get(report.status, "received"),
        "status_updated_at": _ts(report.updated_at or report.created_at, tz),
        "source_client_id": CLIENT_ID,
    }
    if report.vehicle_type is not None:
        doc["vehicle_class"] = VEHICLE_CLASS_TO_RDS.get(report.vehicle_type.code, "other")
    return doc


def public_feature(report: Report, version: str = RDS_VERSION) -> dict:
    """GeoJSON Feature for the public feed."""
    props = report_to_public_rds(report, version)
    geometry = props.pop("location")["geometry"]
    return {"type": "Feature", "id": props["id"], "geometry": geometry, "properties": props}
