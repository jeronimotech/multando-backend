"""Regressions for enum mismatches that broke production paths silently."""

import re
from pathlib import Path

import pytest

from app.models import enums as model_enums
from app.models.enums import UserRole as ModelRole
from app.schemas.user import UserRole as SchemaRole, profile_role

APP = Path(__file__).resolve().parents[1] / "app"


def test_every_referenced_model_enum_member_exists():
    """EvidenceType.PHOTO made inline evidence fail (caught and dropped)."""
    missing = []
    for path in APP.rglob("*.py"):
        for name, member in re.findall(r"\b(EvidenceType|ReportStatus|ReportSource|VehicleCategory)\.([A-Z_]+)\b", path.read_text()):
            if not hasattr(getattr(model_enums, name), member):
                missing.append(f"{path.relative_to(APP)}: {name}.{member}")
    assert not missing, missing


@pytest.mark.parametrize("role", list(ModelRole))
def test_profile_role_accepts_every_model_role(role):
    """GET /users/me returned 500 for citizens (role 'citizen' is not a schema role)."""
    assert isinstance(profile_role(role), SchemaRole)


def test_citizen_is_a_user():
    assert profile_role(ModelRole.CITIZEN) is SchemaRole.USER
    assert profile_role(ModelRole.ADMIN) is SchemaRole.ADMIN
