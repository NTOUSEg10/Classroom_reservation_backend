import pytest
from pydantic import ValidationError

from app.campus_units import DEPARTMENT_PROGRAMS, STAFF_PROGRAM
from app.models import ProfileUpdate


def test_profile_accepts_a_listed_program_and_extended_year():
    data = ProfileUpdate.model_validate(
        {
            "affiliation": {
                "department": "航運管理學系",
                "program": "國際物流管理碩士在職專班",
                "year": 6,
                "class_name": " 夜間班 ",
            }
        }
    )
    assert data.affiliation.year == 6
    assert data.affiliation.class_name == "夜間班"
    assert len(DEPARTMENT_PROGRAMS) == 40


@pytest.mark.parametrize(
    "patch",
    [
        {"department": "工學院"},
        {"program": "不存在的學制"},
        {"department": "教育研究所", "program": "學士班"},
        {"year": None},
        {"year": 0},
        {"year": 2.5},
        {"year": "5"},
        {"class_name": " "},
        {"department": "師資培育中心", "program": STAFF_PROGRAM},
        {"role": "admin"},
    ],
)
def test_profile_rejects_invalid_academic_details(patch):
    student = {"department": "資訊工程學系", "program": "學士班", "year": 5}
    with pytest.raises(ValidationError):
        ProfileUpdate(affiliation={**student, **patch})


def test_staff_affiliation_and_legacy_contact_edit():
    staff = ProfileUpdate(
        affiliation={"department": "師資培育中心", "program": STAFF_PROGRAM}
    )
    assert (
        staff.affiliation.year is None and staff.affiliation.class_name is None
    )
    assert ProfileUpdate(name="更正姓名").affiliation is None
