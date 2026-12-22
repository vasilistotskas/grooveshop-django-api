import pytest

from tenant.validators import validate_blog_cover_crop_position_setting


@pytest.mark.parametrize("value", ["attention", "center", "entropy"])
def test_accepts_each_allowed_crop_position(value):
    assert validate_blog_cover_crop_position_setting(value) is True


@pytest.mark.parametrize(
    "value",
    ["", None, "centre", "top", "Attention", "CENTER", 0, False],
)
def test_refuses_any_other_value(value):
    assert validate_blog_cover_crop_position_setting(value) is False
