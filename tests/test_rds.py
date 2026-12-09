"""RDS 0.1 conformance (Core) for the report serializers.

The schemas in tests/fixtures/rds/<version> are copies of
https://rds.dataschema.co/schemas/<version>/*.json and
taxonomy/<version>/categories.json.
"""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from app.models.city import City
from app.models.enums import (
    EvidenceType,
    InfractionCategory,
    ReportSource,
    ReportStatus,
    VehicleCategory,
)
from app.models.report import Evidence, Infraction, Report, VehicleType
from app.rds.serializers import (
    public_feature,
    report_to_public_rds,
    report_to_rds,
    reporter_pseudonym,
)
from app.rds.taxonomy import (
    INFRACTION_TO_RDS,
    STATUS_TO_RDS,
    category_code,
    infraction_codes_for_prefix,
)

FIXTURES = Path(__file__).parent / "fixtures" / "rds"
VERSIONS = ("0.1", "0.2", "0.3")


def _validator(name: str, version: str = "0.2") -> Draft202012Validator:
    base = f"https://rds.dataschema.co/schemas/{version}/"
    schemas = {
        f: json.loads((FIXTURES / version / f).read_text())
        for f in ("common.json", "report.json", "status-event.json", "public-report.json")
    }
    registry = Registry().with_resources(
        (base + f, Resource.from_contents(s)) for f, s in schemas.items()
    )
    return Draft202012Validator(schemas[name], registry=registry)


def _taxonomy_codes(version: str) -> set[str]:
    codes: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("code"), str):
                codes.add(node["code"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads((FIXTURES / version / "categories.json").read_text()))
    return codes


def _report(**overrides) -> Report:
    city = City(
        id=1, name="Bogotá", country_code="CO", state_province="Cundinamarca",
        latitude=4.6097, longitude=-74.0817, timezone="America/Bogota",
    )
    infraction = Infraction(
        id=63, code="PRK001", name_en="Illegal parking", name_es="Estacionamiento ilegal",
        category=InfractionCategory.PARKING,
    )
    created = datetime(2026, 12, 7, 13, 13, 5, tzinfo=timezone.utc)
    report = Report(
        id=uuid.UUID("5d0e8a71-2f4b-4c9e-8a13-7b6c5d4e3f21"),
        short_id="MLT-ABC123",
        reporter_id=uuid.UUID("11111111-2222-3333-4444-555555555555"),
        source=ReportSource.MOBILE,
        infraction=infraction,
        vehicle_plate="abc-123",
        vehicle_type=VehicleType(id=1, code="CAR", name_en="Car", name_es="Carro"),
        vehicle_category=VehicleCategory.PRIVATE,
        latitude=4.648912,
        longitude=-74.061234,
        location_address="Calle 72 # 10-34",
        location_city="Bogotá",
        location_country="CO",
        city_rel=city,
        incident_datetime=datetime(2026, 12, 7, 13, 12, 40, tzinfo=timezone.utc),
        status=ReportStatus.PENDING,
        confidence_score=72,
        verification_count=2,
        rejection_count=0,
        on_chain=False,
        evidences=[
            Evidence(
                id=10, type=EvidenceType.IMAGE, url="https://storage.multando.com/e/10.jpg",
                mime_type="image/jpeg", file_size=123456, capture_verified=True,
                image_hash="a" * 64, created_at=created,
            ),
            # Legacy upload without a hash: must be left out.
            Evidence(
                id=11, type=EvidenceType.IMAGE, url="https://storage.multando.com/e/11.jpg",
                mime_type="image/jpeg", file_size=1000, capture_verified=False,
                image_hash=None, created_at=created,
            ),
        ],
    )
    report.created_at = created
    report.updated_at = created
    for key, value in overrides.items():
        setattr(report, key, value)
    return report


def _errors(validator, doc) -> list[str]:
    return [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(doc)]


@pytest.mark.parametrize("version", VERSIONS)
def test_full_report_validates_against_rds_schema(version):
    doc = report_to_rds(_report(), version)
    assert _errors(_validator("report.json", version), doc) == []
    assert doc["rds_version"] == version
    assert doc["jurisdiction_id"] == "co.bogota"
    assert doc["category"]["code"] == "traffic.parking.prohibited_zone"
    assert doc["location"]["geometry"]["coordinates"] == [-74.061234, 4.648912]
    assert doc["occurred_at"] == "2026-12-07T08:12:40-05:00"
    assert doc["subjects"][0]["vehicle"]["plate"] == "ABC123"
    assert doc["subjects"][0]["privacy"] == "sensitive"
    assert doc["evidence"][0]["sha256"] == "a" * 64
    assert doc["category"]["legal_references"][0]["code"] == "C02"


def test_evidence_integrity_by_version():
    v01 = report_to_rds(_report(), "0.1")["evidence"]
    v02 = report_to_rds(_report(), "0.2")["evidence"]
    # 0.1 cannot express evidence without a capture-time hash.
    assert len(v01) == 1 and "integrity" not in v01[0]
    assert [e.get("integrity") for e in v02] == ["sha256", "unverified"]
    assert "sha256" not in v02[1]


def test_hash_computed_on_receipt_is_not_a_capture_hash():
    report = _report()
    report.evidences[0].capture_verified = False
    assert "evidence" not in report_to_rds(report, "0.1")
    assert report_to_rds(report, "0.2")["evidence"][0]["integrity"] == "unverified"


def test_legal_reference_only_for_confirmed_codes_in_colombia():
    assert report_to_rds(_report())["category"]["legal_references"][0]["jurisdiction_id"] == "co"
    other = _report()
    other.infraction.code = "SPD001"
    assert "legal_references" not in report_to_rds(other)["category"]
    abroad = _report(city_rel=None, location_country="DO")
    assert "legal_references" not in report_to_rds(abroad)["category"]


def test_overtaking_uses_public_code_from_0_2():
    assert category_code("OVT001", "0.1") == "x-multando.illegal_overtaking"
    assert category_code("OVT001", "0.2") == "traffic.moving.illegal_overtaking"
    assert category_code("OVT001", "0.3") == "traffic.moving.illegal_overtaking"


@pytest.mark.parametrize(
    ("infraction", "v02", "v03"),
    [
        ("DRK001", "x-multando.drunk_driving", "traffic.moving.impaired_driving"),
        ("STP001", "x-multando.stop_sign", "traffic.moving.stop_sign"),
        ("LNE001", "x-multando.illegal_lane_change", "traffic.moving.illegal_lane_change"),
        ("SBT001", "x-multando.no_seatbelt", "traffic.moving.no_seatbelt"),
        ("NLT001", "x-multando.no_lights_at_night", "traffic.moving.no_lights"),
        ("ZBR001", "x-multando.blocking_crosswalk", "traffic.moving.blocking_crosswalk"),
        ("HRN001", "x-multando.horn_misuse", "traffic.moving.horn_misuse"),
        ("NIS001", "x-multando.no_mandatory_insurance", "traffic.vehicle.no_mandatory_insurance"),
    ],
)
def test_codes_proposed_by_multando_are_public_from_0_3(infraction, v02, v03):
    assert category_code(infraction, "0.2") == v02
    assert category_code(infraction, "0.3") == v03


def test_0_3_only_keeps_expired_plate_private():
    private = {c for c in (category_code(code, "0.3") for code in INFRACTION_TO_RDS) if c.startswith("x-")}
    assert private == {"x-multando.expired_plate"}


def test_reporter_is_a_stable_pseudonym():
    doc = report_to_rds(_report())
    reporter_id = doc["reporter"]["id"]
    assert reporter_id == reporter_pseudonym(uuid.UUID("11111111-2222-3333-4444-555555555555"))
    assert "11111111" not in reporter_id
    assert "contact" not in doc["reporter"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("model_status", list(ReportStatus))
def test_every_status_and_infraction_validates(model_status, version):
    validator = _validator("report.json", version)
    public_validator = _validator("public-report.json", version)
    for code in INFRACTION_TO_RDS:
        report = _report(status=model_status)
        report.infraction.code = code
        assert _errors(validator, report_to_rds(report, version)) == [], code
        assert _errors(public_validator, report_to_public_rds(report, version)) == [], code


@pytest.mark.parametrize("version", VERSIONS)
def test_public_report_has_no_private_data(version):
    doc = report_to_public_rds(_report(), version)
    assert _errors(_validator("public-report.json", version), doc) == []
    flat = json.dumps(doc)
    assert "ABC123" not in flat and "abc-123" not in flat
    assert "Calle 72" not in flat
    assert "reporter" not in doc and "evidence" not in doc
    assert doc["location"]["geometry"]["coordinates"] == [-74.061, 4.649]
    assert doc["occurred_at"] == "2026-12-07T08:00:00-05:00"


def test_public_feature_is_geojson():
    feature = public_feature(_report())
    assert feature["type"] == "Feature"
    assert feature["geometry"]["type"] == "Point"
    assert "location" not in feature["properties"]


def test_report_without_city_or_plate_still_validates():
    report = _report(city_rel=None, vehicle_plate=None, vehicle_type=None, evidences=[])
    doc = report_to_rds(report)
    assert _errors(_validator("report.json"), doc) == []
    assert doc["jurisdiction_id"] == "co.bogota"


@pytest.mark.parametrize("version", VERSIONS)
def test_public_codes_exist_in_rds_taxonomy(version):
    taxonomy = _taxonomy_codes(version)
    for multando_code in INFRACTION_TO_RDS:
        rds_code = category_code(multando_code, version)
        if not rds_code.startswith("x-"):
            assert rds_code in taxonomy, f"{multando_code} -> {rds_code}"


def test_unknown_infraction_gets_a_local_code():
    assert category_code("NEW-01") == "x-multando.new_01"
    assert category_code("9XX") == "x-multando.c_9xx"


def test_category_prefix_matching():
    assert set(infraction_codes_for_prefix("traffic.parking")) >= {"PRK001", "DBL001"}
    assert "SPD001" not in infraction_codes_for_prefix("traffic.parking")
    assert infraction_codes_for_prefix("traffic.park") == []


def test_all_model_statuses_are_mapped():
    assert set(STATUS_TO_RDS) == set(ReportStatus)


def test_retried_submission_matches_stored_report():
    from app.schemas.report import ReportCreate
    from app.services.report import _same_submission

    report = _report()
    data = ReportCreate(
        id=report.id,
        infraction_id=report.infraction_id or 63,
        vehicle_plate="ABC-123",
        incident_datetime=report.incident_datetime,
        location={"lat": report.latitude, "lon": report.longitude},
    )
    report.infraction_id = data.infraction_id
    assert _same_submission(report, data)
    assert not _same_submission(report, data.model_copy(update={"vehicle_plate": "XYZ999"}))
    assert not _same_submission(report, data.model_copy(update={"infraction_id": 64}))


@pytest.mark.parametrize("version", VERSIONS)
def test_private_codes_carry_their_standard_parent(version):
    taxonomy = _taxonomy_codes(version)
    for multando_code in INFRACTION_TO_RDS:
        report = _report()
        report.infraction.code = multando_code
        doc = report_to_rds(report, version)
        if doc["category"]["code"].startswith("x-"):
            assert doc["tags"][0] in taxonomy, multando_code
        else:
            assert "tags" not in doc
