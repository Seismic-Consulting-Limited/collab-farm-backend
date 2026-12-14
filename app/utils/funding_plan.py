from typing import Iterable, Optional


_FUNDING_PLANS = {
    "CROP_FARMING": [
        ("T1 Project preparation & planting", 40, "Approved land preparation, supplier deposits, seeds and initial planting inputs", ["Cooperative accountability agreement signed", "Supplier quotations verified", "Farmer participation agreements signed"]),
        ("T2 Crop maintenance", 35, "Released after evidence confirms planting and early crop care milestones", ["Planting report with photos and GPS", "Input delivery receipts uploaded", "Field inspection completed"]),
        ("T3 Harvest", 25, "Harvesting, storage and other agreed post-harvest expenses", ["Crop maintenance report approved", "Storage arrangements confirmed"]),
    ],
    "FISHERY": [
        ("T1 Pond preparation & stocking", 40, "Prepare ponds, water systems, fingerlings and initial feed before stocking", ["Cooperative accountability agreement signed", "Pond inspection approved", "Fingerling supplier verified", "Farmer participation agreements signed"]),
        ("T2 Feed and fish care", 35, "Support feed, water quality management and fish health during the cycle", ["Stocking quantities and receipts recorded", "Growth and mortality report submitted", "Water quality and pond inspection approved"]),
        ("T3 Harvest and sale", 25, "Fund harvest, handling, storage and market delivery", ["Harvest weights verified", "Sales or buyer delivery records submitted"]),
    ],
    "MIXED_FARMING": [
        ("T1 Farm setup and inputs", 40, "Prepare land, animal housing, seeds, young stock and initial inputs", ["Cooperative accountability agreement signed", "Land and housing inspection approved", "Supplier quotations verified", "Farmer participation agreements signed"]),
        ("T2 Growing and husbandry", 35, "Support crop care, animal health and ongoing farm operations", ["Input delivery receipts uploaded", "Crop and livestock progress report submitted", "Field or animal health inspection approved"]),
        ("T3 Harvest and processing", 25, "Support crop harvest, animal sale, storage and agreed processing", ["Harvest or sales quantities verified", "Storage or processing records submitted"]),
    ],
    "LIVESTOCK": [
        ("T1 Housing and stock preparation", 40, "Prepare animal housing, fencing, water and purchase approved stock", ["Cooperative accountability agreement signed", "Housing and fencing inspection approved", "Stock supplier verified", "Farmer participation agreements signed"]),
        ("T2 Feed, health and rearing", 35, "Provide feed, vaccinations, veterinary support and rearing care", ["Stock delivery and count recorded", "Weight or herd progress report submitted", "Veterinary and animal health inspection approved"]),
        ("T3 Sale and closeout", 25, "Prepare animals for sale and record proceeds and final costs", ["Sale weights and buyer records verified", "Final livestock and cost reconciliation submitted"]),
    ],
    "POULTRY": [
        ("T1 Housing and brooding setup", 40, "Prepare poultry housing, biosecurity, approved chicks and starter feed", ["Cooperative accountability agreement signed", "Poultry house and biosecurity inspection approved", "Chick supplier verified", "Farmer participation agreements signed"]),
        ("T2 Growing and flock care", 35, "Support feed, vaccines and flock health through the grow-out period", ["Chick delivery count recorded", "Flock mortality and growth report submitted", "Veterinary or farm inspection approved"]),
        ("T3 Processing and sale", 25, "Support agreed processing, transport and market delivery", ["Sale or processing quantities verified", "Buyer and delivery records submitted"]),
    ],
}


def build_funding_plan(amount: float, category=None) -> list[dict]:
    """Build the platform-fixed funding plan for a farming category."""
    category_value = getattr(category, "value", category)
    category_key = str(category_value or "CROP_FARMING").upper()
    tranches = _FUNDING_PLANS.get(category_key, _FUNDING_PLANS["CROP_FARMING"])
    plan = [
        {
            "tranche": title,
            "share_percentage": share,
            "amount": round(amount * share / 100, 2),
            "description": description,
            "released_after": conditions,
        }
        for title, share, description, conditions in tranches
    ]
    if plan:
        plan[-1]["amount"] = round(
            amount - sum(item["amount"] for item in plan[:-1]), 2
        )
    return plan


def calculate_funding_progress(
    amount: float,
    total_released: float,
    release_events: Optional[Iterable[dict]] = None,
    category=None,
) -> dict:
    """Allocate released package funds across fixed tranches and find crossing dates."""
    plan = build_funding_plan(amount, category)
    capped_released = min(max(float(total_released or 0), 0.0), max(amount, 0.0))
    events = [
        event for event in (release_events or []) if event.get("released_at") is not None
    ]
    events.sort(key=lambda event: event["released_at"].timestamp())
    crossing_dates = {}
    cumulative_event_amount = 0.0
    cumulative_threshold = 0.0
    event_index = 0
    for tranche in plan:
        cumulative_threshold += tranche["amount"]
        while event_index < len(events) and cumulative_event_amount < cumulative_threshold:
            event = events[event_index]
            cumulative_event_amount += float(event.get("amount", 0) or 0)
            event_index += 1
            if cumulative_event_amount >= cumulative_threshold:
                crossing_dates[tranche["tranche"]] = event["released_at"]
                break

    tranches = []
    cumulative_start = 0.0
    current_stage = "All tranches released"
    for tranche in plan:
        tranche_amount = float(tranche["amount"])
        cumulative_end = cumulative_start + tranche_amount
        tranche_released = min(
            max(capped_released - cumulative_start, 0.0), tranche_amount
        )
        passed = capped_released >= cumulative_end
        if passed:
            tranche_status = "completed"
        elif tranche_released > 0:
            tranche_status = "in_progress"
            if current_stage == "All tranches released":
                current_stage = tranche["tranche"]
        else:
            tranche_status = "pending"
            if current_stage == "All tranches released":
                current_stage = tranche["tranche"]

        tranches.append(
            {
                **tranche,
                "released_amount": round(tranche_released, 2),
                "status": tranche_status,
                "passed": passed,
                "passed_at": crossing_dates.get(tranche["tranche"]),
            }
        )
        cumulative_start = cumulative_end

    return {
        "total_released": round(float(total_released or 0), 2),
        "release_percentage": (
            round(capped_released / amount * 100, 2) if amount > 0 else 0.0
        ),
        "current_stage": current_stage,
        "tranches": [
            {**tranche, "is_current": tranche["tranche"] == current_stage}
            for tranche in tranches
        ],
    }
