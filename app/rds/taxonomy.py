"""Mapping from Multando's catalogues to the RDS vocabularies (0.1–0.3).

RDS (Reports Data Standard, https://rds.dataschema.co) is the open standard for
citizen reports that Multando implements as a Client. This module is the
"tipo Multando -> código RDS" table the implementation package asks for.

Rules followed:
* Only exact matches use a public taxonomy code.
* Infractions with no public code use the ``x-multando.<code>`` namespace
  until the RDS taxonomy adds them. Never invent public codes.
* ``legal_references`` (Ley 769 de 2002, art. 131) only where the SDM has
  confirmed the code. C02 ("estacionar en sitios prohibidos", written C.2 in
  the Manual) covers both prohibited-zone and double parking.
"""

from app.models.enums import ReportSource, ReportStatus, VehicleCategory

SUPPORTED_VERSIONS = ("0.1", "0.2", "0.3")
RDS_VERSION = "0.3"  # served by default; clients may ask for 0.1 or 0.2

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

# Closest standard parent for each private code. The taxonomy asks clients
# to send it (in ``tags``) so receivers that do not know x-multando can still
# route the report.
X_MULTANDO_PARENTS: dict[str, str] = {
    "x-multando.drunk_driving": "traffic.moving",
    "x-multando.stop_sign": "traffic.moving",
    "x-multando.illegal_lane_change": "traffic.moving",
    "x-multando.no_seatbelt": "traffic.moving",
    "x-multando.illegal_overtaking": "traffic.moving",
    "x-multando.no_lights_at_night": "traffic.moving",
    "x-multando.blocking_crosswalk": "traffic.moving",
    "x-multando.horn_misuse": "traffic.moving",
    "x-multando.no_mandatory_insurance": "traffic.vehicle",
    "x-multando.expired_plate": "traffic.vehicle",
}


def standard_parent(code: str) -> str | None:
    """Closest standard code for a private ``x-multando.*`` code."""
    if not code.startswith("x-"):
        return None
    return X_MULTANDO_PARENTS.get(code, "other")


# Codes that each RDS version added to the public taxonomy, replacing our
# private ones. A version applies its own overrides and every earlier one.
_V02_OVERRIDES: dict[str, str] = {
    "OVT001": "traffic.moving.illegal_overtaking",
    "OVR001": "traffic.moving.illegal_overtaking",
}
# 0.3: the eight codes Multando proposed (jeronimotech/rds#2).
_V03_OVERRIDES: dict[str, str] = {
    "DRK001": "traffic.moving.impaired_driving",
    "STP001": "traffic.moving.stop_sign",
    "LNE001": "traffic.moving.illegal_lane_change",
    "SBT001": "traffic.moving.no_seatbelt",
    "NLT001": "traffic.moving.no_lights",
    "ZBR001": "traffic.moving.blocking_crosswalk",
    "HRN001": "traffic.moving.horn_misuse",
    "NIS001": "traffic.vehicle.no_mandatory_insurance",
}
_OVERRIDES_BY_VERSION: tuple[tuple[str, dict[str, str]], ...] = (
    ("0.2", _V02_OVERRIDES),
    ("0.3", _V03_OVERRIDES),
)

# Colombian infraction codes confirmed by the SDM (rev. 2 of the package).
_C02 = {
    "jurisdiction_id": "co",
    "code": "C02",
    "source": "Ley 769 de 2002, art. 131",
    "description": "Estacionar un vehículo en sitios prohibidos",
}
LEGAL_REFERENCES_CO: dict[str, list[dict]] = {
    "PRK001": [_C02],
    "DBL001": [_C02],
}

# Codes of older seeds that may still exist in some databases.
_LEGACY_INFRACTION_TO_RDS: dict[str, str] = {
    "SIG001": "traffic.moving.red_light",
    "OVR001": "x-multando.illegal_overtaking",
    "MNV001": "traffic.moving.dangerous_maneuver",
    "INT001": "traffic.moving.blocking_intersection",
}


def _table(version: str) -> dict[str, str]:
    table = {**_LEGACY_INFRACTION_TO_RDS, **INFRACTION_TO_RDS}
    for since, overrides in _OVERRIDES_BY_VERSION:
        if _version_key(version) >= _version_key(since):
            table.update(overrides)
    return table


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def category_code(infraction_code: str, version: str = RDS_VERSION) -> str:
    """RDS category code for a Multando infraction code."""
    code = _table(version).get(infraction_code)
    if code:
        return code
    slug = "".join(c if c.isalnum() else "_" for c in infraction_code.lower())
    if not slug or not slug[0].isalpha():
        slug = f"c_{slug}"
    return f"x-multando.{slug}"


def legal_references(infraction_code: str, country_code: str | None) -> list[dict]:
    if (country_code or "").upper() != "CO":
        return []
    return [dict(ref) for ref in LEGAL_REFERENCES_CO.get(infraction_code, [])]


def infraction_codes_for_prefix(prefix: str, version: str = RDS_VERSION) -> list[str]:
    """Multando infraction codes whose RDS code matches a category prefix."""
    prefix = prefix.strip().rstrip(".")
    return [
        multando_code
        for multando_code, rds_code in _table(version).items()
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
