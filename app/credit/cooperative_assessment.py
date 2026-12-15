
"""Transparent, rules-based cooperative assessment scoring.

The scoring weights and bands are the proposed CollabFarm framework. Inputs
that cannot be evidenced are reported as unavailable, never silently scored 0.
"""
from dataclasses import dataclass, asdict
from typing import Optional

WEIGHTS = {
    "harvest_coverage": 40,
    "repayment_history": 25,
    "data_completeness": 15,
    "cooperative_verified": 10,
    "cooperative_performance": 10,
}


@dataclass
class Component:
    points: Optional[float]
    maximum: int
    status: str
    explanation: str


def _band(score: float) -> str:
    if score >= 70:
        return "STRONG"
    if score >= 50:
        return "MODERATE"
    return "WEAK"


def assess_cooperative(
    *,
    harvest_revenue_low: Optional[float],
    amount_to_repay: Optional[float],
    settled_packages: Optional[int],
    overdue_packages: Optional[int],
    completeness_inputs: tuple[Optional[bool], ...],
    cooperative_verified: Optional[bool],
    completed_packages: Optional[int],
    total_packages: Optional[int],
) -> dict:
    """Calculate an advisory score. Unknown inputs produce an incomplete score.

    Completeness is assessed against exactly five caller-supplied Boolean checks.
    The API layer must define and disclose those checks before production use.
    """
    if len(completeness_inputs) != 5:
        raise ValueError("Exactly five completeness checks are required")

    if harvest_revenue_low is None or amount_to_repay is None:
        harvest = Component(
            None, 40, "UNAVAILABLE",
            "Estimated package returns and amount to repay are required."
        )
    elif harvest_revenue_low < 0 or amount_to_repay <= 0:
        raise ValueError(
            "Estimated returns must be non-negative and amount to repay must be positive"
        )
    else:
        coverage = harvest_revenue_low / amount_to_repay
        points = round(40 * min(coverage, 1.0), 2)
        harvest = Component(
            points, 40, "ASSESSED",
            f"Estimated package returns cover {coverage:.2f}x "
            "the estimated amount to repay."
        )

    if settled_packages is None or overdue_packages is None:
        repayment = Component(
            None, 25, "UNAVAILABLE", "Repayment history is incomplete."
        )
    elif settled_packages < 0 or overdue_packages < 0:
        raise ValueError("Package counts cannot be negative")
    elif settled_packages + overdue_packages == 0:
        repayment = Component(
            None, 25, "UNAVAILABLE",
            "No settled or overdue package history is available."
        )
    else:
        points = round(
            25 * settled_packages / (settled_packages + overdue_packages), 2
        )
        repayment = Component(
            points, 25, "ASSESSED",
            f"{settled_packages} settled and {overdue_packages} overdue "
            "packages were counted."
        )

    if any(value is None for value in completeness_inputs):
        completeness = Component(
            None, 15, "UNAVAILABLE",
            "One or more of the five completeness checks have not been evaluated."
        )
    else:
        present = sum(bool(value) for value in completeness_inputs)
        completeness = Component(
            present * 3, 15, "ASSESSED",
            f"{present} of 5 required completeness checks are present."
        )

    if cooperative_verified is None:
        verified = Component(
            None, 10, "UNAVAILABLE",
            "Cooperative verification status is unavailable."
        )
    else:
        verified = Component(
            10 if cooperative_verified else 0,
            10,
            "ASSESSED",
            "Cooperative verification is approved."
            if cooperative_verified
            else "Cooperative verification is not approved."
        )

    if completed_packages is None or total_packages is None:
        performance = Component(
            None, 10, "UNAVAILABLE",
            "Package completion data is unavailable."
        )
    elif (
        completed_packages < 0
        or total_packages < 0
        or completed_packages > total_packages
    ):
        raise ValueError("Package completion counts are invalid")
    elif total_packages == 0:
        performance = Component(
            None, 10, "UNAVAILABLE",
            "No package history is available to assess performance."
        )
    else:
        points = round(10 * completed_packages / total_packages, 2)
        performance = Component(
            points, 10, "ASSESSED",
            f"{completed_packages} of {total_packages} packages are completed."
        )

    components = {
        "harvest_coverage": harvest,
        "repayment_history": repayment,
        "data_completeness": completeness,
        "cooperative_verified": verified,
        "cooperative_performance": performance,
    }

    assessed = [item.points for item in components.values()]
    complete = all(value is not None for value in assessed)
    total = (
        round(sum(value for value in assessed if value is not None), 2)
        if complete else None
    )

    return {
        "score": total,
        "maximum_score": 100,
        "rating": _band(total) if total is not None else None,
        "assessment_status": "COMPLETE" if complete else "INCOMPLETE",
        "components": {
            key: asdict(value) for key, value in components.items()
        },
        "decision_note": (
            "Advisory assessment only. A human reviewer and the financial "
            "partner retain the final decision."
        ),
    }
