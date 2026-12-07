"""Mapping from Multando's catalogues to the RDS 0.1 vocabularies.

RDS (Reports Data Standard, https://rds.dataschema.co) is the open standard for
citizen reports that Multando implements as a Client. This module is the
"tipo Multando -> código RDS" table the implementation package asks for.

Rules followed:
* Only exact matches use a public taxonomy code.
* Infractions with no public code use the ``x-multando.<code>`` namespace
  until the RDS taxonomy adds them. Never invent public codes.
* ``legal_references`` (Ley 769 de 2002, art. 131) are left out until the SDM
  delivers the official table of infraction codes.
"""

from app.models.enums import ReportSource, ReportStatus, VehicleCategory

RDS_VERSION = "0.1"
TAXONOMY_VERSION = "0.1"

# Infraction.code -> RDS category code.
INFRACTION_TO_RDS: dict[str, str] = {
    "SPD001": "traffic.moving.speeding",
    "DRK001": "x-multando.drunk_driving",
    "PRK001": "traffic.parking.prohibited_zone",
    "RLT001": "traffic.moving.red_light",
    "STP001": "x-multando.stop_sign",
    "LNE001": "x-multando.illegal_lane_change",
    "PHN001": "traffic.moving.phone_use",
    "SBT001": "x-multando.no_seatbelt",
    "HLM001": "traffic.moving.no_helmet",
    "DBL001": "traffic.parking.double",
    "SWK001": "traffic.moving.on_sidewalk",
    "WRG001": "traffic.moving.wrong_way",
    "OVT001": "x-multando.illegal_overtaking",
    "NLT001": "x-multando.no_lights_at_night",
    "ZBR001": "x-multando.blocking_crosswalk",
    "HRN001": "x-multando.horn_misuse",
    "SMK001": "traffic.vehicle.visible_emissions",
    "NIS001": "x-multando.no_mandatory_insurance",
    "EXP001": "x-multando.expired_plate",
    "OTH001": "other",
}

# Codes of older seeds that may still exist in some databases.
_LEGACY_INFRACTION_TO_RDS: dict[str, str] = {
    "SIG001": "traffic.moving.red_light",
    "OVR001": "x-multando.illegal_overtaking",
    "MNV001": "traffic.moving.dangerous_maneuver",
    "INT001": "traffic.moving.blocking_intersection",
}


def category_code(infraction_code: str) -> str:
    """RDS category code for a Multando infraction code."""
    code = INFRACTION_TO_RDS.get(infraction_code) or _LEGACY_INFRACTION_TO_RDS.get(
        infraction_code
    )
    if code:
        return code
    slug = "".join(c if c.isalnum() else "_" for c in infraction_code.lower())
    if not slug or not slug[0].isalpha():
        slug = f"c_{slug}"
    return f"x-multando.{slug}"


def infraction_codes_for_prefix(prefix: str) -> list[str]:
    """Multando infraction codes whose RDS code matches a category prefix."""
    prefix = prefix.strip().rstrip(".")
    all_codes = {**_LEGACY_INFRACTION_TO_RDS, **INFRACTION_TO_RDS}
    return [
        multando_code
        for multando_code, rds_code in all_codes.items()
        if rds_code == prefix or rds_code.startswith(prefix + ".")
    ]


# Multando's own lifecycle, expressed as RDS statuses.
STATUS_TO_RDS: dict[ReportStatus, str] = {
    ReportStatus.PENDING: "received",
    ReportStatus.COMMUNITY_VERIFIED: "under_review",
    ReportStatus.AUTHORITY_REVIEW: "under_review",
    ReportStatus.DISPUTED: "under_review",
    ReportStatus.APPROVED: "accepted",
    ReportStatus.VERIFIED: "accepted",
    ReportStatus.REJECTED: "rejected",
}


def rds_status_to_model(status: str) -> list[ReportStatus]:
    return [model for model, rds in STATUS_TO_RDS.items() if rds == status]


CHANNEL_TO_RDS: dict[ReportSource, str] = {
    ReportSource.MOBILE: "mobile_app",
    ReportSource.WEB: "web",
    ReportSource.WHATSAPP: "messaging",
    ReportSource.SDK: "api",
    ReportSource.TWITTER: "other",
}

# VehicleType.code -> RDS vehicle_class.
VEHICLE_CLASS_TO_RDS: dict[str, str] = {
    "CAR": "car",
    "MOTO": "motorcycle",
    "TAXI": "taxi",
    "BUS": "bus",
    "TRUCK": "truck",
    "VAN": "van",
    "BIKE": "bicycle",
    "SCOOTER": "scooter",
    "OTHER": "other",
    "PEDESTRIAN": "other",
    "DIPLOMATIC": "car",
}

SERVICE_TYPE_TO_RDS: dict[VehicleCategory, str] = {
    VehicleCategory.PRIVATE: "private",
    VehicleCategory.PUBLIC: "public",
    VehicleCategory.DIPLOMATIC: "diplomatic",
    VehicleCategory.EMERGENCY: "official",
    VehicleCategory.COMMERCIAL: "unknown",
}
