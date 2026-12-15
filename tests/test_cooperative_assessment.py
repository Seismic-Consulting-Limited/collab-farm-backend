import pytest
from app.credit.cooperative_assessment import assess_cooperative


def base(**overrides):
    values = dict(
        harvest_revenue_low=120,
        amount_to_repay=100,
        settled_packages=3,
        overdue_packages=1,
        completeness_inputs=(True, True, True, True, True),
        cooperative_verified=True,
        completed_packages=4,
        total_packages=5,
    )
    values.update(overrides)
    return assess_cooperative(**values)


def test_calculates_full_score_and_band():
    result = base()
    assert result["score"] == 91.75
    assert result["rating"] == "STRONG"
    assert result["assessment_status"] == "COMPLETE"


def test_missing_harvest_inputs_do_not_become_zero():
    result = base(harvest_revenue_low=None, amount_to_repay=None)
    assert result["score"] is None
    assert result["assessment_status"] == "INCOMPLETE"
    assert result["components"]["harvest_coverage"]["points"] is None


def test_no_repayment_history_is_unavailable_not_zero():
    result = base(settled_packages=0, overdue_packages=0)
    assert result["components"]["repayment_history"]["points"] is None
    assert result["score"] is None


def test_completeness_requires_five_checks():
    with pytest.raises(ValueError):
        base(completeness_inputs=(True, False))


def test_rating_bands():
    assert base(harvest_revenue_low=0, amount_to_repay=100,
                settled_packages=0, overdue_packages=1,
                completeness_inputs=(False, False, False, False, False),
                cooperative_verified=False, completed_packages=0,
                total_packages=1)["rating"] == "WEAK"
