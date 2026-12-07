import pytest

from scripts.sns_check import parse


def test_parses_and_masks_ghanaian_numbers() -> None:
    targets = parse(["mtn=+233 24 123 4567", "AT=+233-27-000-0001"])
    assert [t.network for t in targets] == ["MTN", "AT"]
    assert targets[0].number == "+233241234567"
    assert targets[0].masked == "+233*******67"
    assert "1234" not in targets[0].masked


@pytest.mark.parametrize(
    "arg",
    ["MTN=0241234567", "MTN=+447700900000", "MTN=+23324123", "+233241234567", "M1=+233241234567"],
)
def test_rejects_anything_else(arg: str) -> None:
    with pytest.raises(SystemExit):
        parse([arg])
