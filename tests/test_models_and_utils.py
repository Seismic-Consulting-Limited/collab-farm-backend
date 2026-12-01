import unittest
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

from pydantic import ValidationError

from app.models.disbursement_model import DisbursementStatus
from app.models.package_model import (
    FarmerPackageStatus,
    PackageCategory,
    PackageCurrentStatus,
    PackageFarmer,
    PackageReviewStatus,
    PackageStatus,
    PackageType,
)
from app.schemas.package_schema import PackageCreate
from app.services.package_service import PackageService
from app.utils.funding_plan import build_funding_plan, calculate_funding_progress
from app.utils.security import (
    create_refresh_token,
    decode_refresh_token,
    generate_otp,
    generate_reset_token,
    verify_reset_token,
)
from app.utils.settlement_dates import package_settlement_date
from app.utils.paystack import resolve_bank_code


def _valid_package_payload(**overrides) -> dict:
    farmer_1 = str(uuid.uuid4())
    farmer_2 = str(uuid.uuid4())
    payload = {
        "title": "Kano Maize Cycle 2026",
        "package_type": PackageType.STARTER,
        "category": PackageCategory.CROP_FARMING,
        "fund_amount": 500000.0,
        "start_date": date(2026, 5, 1),
        "end_date": date(2026, 11, 1),
        "funding_closes_on": date(2026, 4, 25),
        "minimum_funding_target": 250000.0,
        "maximum_investment": 250000.0,
        "minimum_investment": 25000.0,
        "expected_output": "12 tons of yellow maize",
        "expected_return_min": 12.0,
        "expected_return_max": 18.0,
        "farming_cycle": "Wet Season 2026",
        "short_description": "Input financing for vetted smallholder maize farmers.",
        "tenure_months": 6,
        "expected_roi": 15.0,
        "cooperative_share": 10.0,
        "whats_included": [{"item": "Fertilizer", "amount": 200000.0}],
        "farmers": [
            {"farmer_id": farmer_1, "allocated_amount": 300000.0},
            {"farmer_id": farmer_2, "allocated_amount": 200000.0},
        ],
    }
    payload.update(overrides)
    return payload


class TestModelsAndUtils(unittest.TestCase):
    def test_package_and_farmer_status_enums_reconciled(self):
        self.assertEqual(PackageStatus.PENDING.value, "PENDING")
        self.assertEqual(PackageStatus.ACTIVE.value, "ACTIVE")
        self.assertEqual(PackageStatus.CLOSED.value, "CLOSED")
        self.assertEqual(PackageStatus.DISBURSED.value, "DISBURSED")
        self.assertEqual(PackageStatus.COMPLETED.value, "COMPLETED")
        self.assertEqual(PackageCurrentStatus.CLOSED.value, "CLOSED")

        self.assertEqual(FarmerPackageStatus.PENDING.value, "PENDING")
        self.assertEqual(FarmerPackageStatus.ACTIVE.value, "ACTIVE")
        self.assertEqual(FarmerPackageStatus.DISBURSED.value, "DISBURSED")
        self.assertEqual(FarmerPackageStatus.COMPLETED.value, "COMPLETED")

    def test_package_farmer_cooperative_name_traversal(self):
        pf = PackageFarmer()
        self.assertIsNone(pf.cooperative_name)

        fake_pkg = SimpleNamespace(
            cooperative=SimpleNamespace(
                cooperative_profile=SimpleNamespace(
                    cooperative_name="Green Valley Farmers Coop"
                )
            )
        )
        pf.__dict__["package"] = fake_pkg
        self.assertEqual(pf.cooperative_name, "Green Valley Farmers Coop")

        pf.__dict__["package"] = SimpleNamespace(
            cooperative=SimpleNamespace(cooperative_profile=None)
        )
        self.assertIsNone(pf.cooperative_name)

    def test_package_current_status_mapping(self):
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.PENDING, PackageReviewStatus.PENDING_ADMIN
            ),
            PackageCurrentStatus.UNDER_REVIEW,
        )
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.PENDING, PackageReviewStatus.PENDING_COOPERATIVE
            ),
            PackageCurrentStatus.PENDING_COOPERATIVE,
        )
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.ACTIVE, PackageReviewStatus.APPROVED
            ),
            PackageCurrentStatus.APPROVED,
        )
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.CLOSED, PackageReviewStatus.APPROVED
            ),
            PackageCurrentStatus.CLOSED,
        )
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.DISBURSED, PackageReviewStatus.APPROVED
            ),
            PackageCurrentStatus.ONGOING,
        )
        self.assertEqual(
            PackageService._current_status(
                PackageStatus.COMPLETED, PackageReviewStatus.APPROVED
            ),
            PackageCurrentStatus.COMPLETED,
        )

    def test_package_create_validation_rules(self):
        valid = PackageCreate(**_valid_package_payload())
        self.assertEqual(valid.fund_amount, 500000.0)

        # Allocation mismatch
        with self.assertRaises(ValidationError):
            PackageCreate(
                **_valid_package_payload(
                    farmers=[
                        {"farmer_id": str(uuid.uuid4()), "allocated_amount": 100000.0}
                    ]
                )
            )

        # Duplicate farmers
        dup_id = str(uuid.uuid4())
        with self.assertRaises(ValidationError):
            PackageCreate(
                **_valid_package_payload(
                    farmers=[
                        {"farmer_id": dup_id, "allocated_amount": 250000.0},
                        {"farmer_id": dup_id, "allocated_amount": 250000.0},
                    ]
                )
            )

        # Funding closes on or after start_date
        with self.assertRaises(ValidationError):
            PackageCreate(
                **_valid_package_payload(
                    funding_closes_on=date(2026, 5, 1),
                    start_date=date(2026, 5, 1),
                )
            )

        # Below minimum fund amount for COMMERCIAL tier
        with self.assertRaises(ValidationError):
            PackageCreate(
                **_valid_package_payload(
                    package_type=PackageType.COMMERCIAL,
                    fund_amount=400.0,
                    minimum_funding_target=200.0,
                    maximum_investment=400.0,
                    minimum_investment=100.0,
                    farmers=[
                        {"farmer_id": str(uuid.uuid4()), "allocated_amount": 400.0}
                    ],
                )
            )

    def test_funding_plan_and_progress_across_categories(self):
        for category in (
            PackageCategory.CROP_FARMING,
            PackageCategory.FISHERY,
            PackageCategory.MIXED_FARMING,
            PackageCategory.LIVESTOCK,
            PackageCategory.POULTRY,
        ):
            plan = build_funding_plan(1000000.0, category)
            self.assertEqual(len(plan), 4)
            self.assertEqual(sum(t["share_percentage"] for t in plan), 100)
            self.assertAlmostEqual(sum(t["amount"] for t in plan), 1000000.0, places=2)

        t1_date = datetime(2026, 5, 10, tzinfo=timezone.utc)
        progress = calculate_funding_progress(
            amount=1000000.0,
            total_released=450000.0,
            release_events=[{"amount": 450000.0, "released_at": t1_date}],
            category=PackageCategory.CROP_FARMING,
        )
        self.assertEqual(progress["release_percentage"], 45.0)
        self.assertEqual(progress["tranches"][0]["status"], "completed")
        self.assertEqual(progress["tranches"][0]["passed_at"], t1_date)
        self.assertEqual(progress["tranches"][1]["status"], "in_progress")
        self.assertTrue(progress["tranches"][1]["is_current"])
        self.assertEqual(progress["tranches"][1]["released_amount"], 150000.0)

    def test_package_settlement_date_shifts_after_disbursement(self):
        pkg = SimpleNamespace(
            expected_payback_date=date(2026, 12, 1),
            tenure_months=6,
            disbursements=[],
        )
        self.assertEqual(package_settlement_date(pkg), date(2026, 12, 1))

        disbursed = SimpleNamespace(
            status=DisbursementStatus.DISBURSED,
            disbursement_date=datetime(2026, 4, 15, tzinfo=timezone.utc),
            farmer_id=uuid.uuid4(),
        )
        pkg.disbursements = [disbursed]
        self.assertEqual(package_settlement_date(pkg), date(2026, 10, 15))

    def test_security_tokens_and_otp(self):
        otp = generate_otp()
        self.assertEqual(len(otp), 6)
        self.assertTrue(otp.isdigit())

        reset_tok = generate_reset_token("farmer@collabfarm.test")
        self.assertEqual(verify_reset_token(reset_tok), "farmer@collabfarm.test")
        self.assertIsNone(verify_reset_token(reset_tok + "tampered"))

        uid = str(uuid.uuid4())
        refresh_tok = create_refresh_token(uid)
        self.assertEqual(decode_refresh_token(refresh_tok), uid)
        self.assertIsNone(decode_refresh_token("not-a-jwt"))

    def test_paystack_bank_code_resolution(self):
        self.assertEqual(resolve_bank_code("Access Bank"), "044")
        self.assertEqual(resolve_bank_code("gtbank"), "058")
        self.assertEqual(resolve_bank_code("Zenith Bank"), "057")
        self.assertEqual(resolve_bank_code("033"), "033")
        self.assertIsNone(resolve_bank_code("Unknown Martian Bank"))
