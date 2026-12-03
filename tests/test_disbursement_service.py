import unittest
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.notification_model import Notification
from app.models.settlement_model import Settlement, SettlementStatus
from app.schemas.disbursement_schema import DisbursementStatusUpdateSchema
from app.services.disbursement_service import (
    DisbursementService,
    _calculate_growth_pct,
)


def _scalar_result(value):
    result = MagicMock()
    result.scalar_one.return_value = value
    return result


def _one_result(value):
    result = MagicMock()
    result.one.return_value = value
    return result


class TestDisbursementService(unittest.IsolatedAsyncioTestCase):
    def test_calculate_growth_pct_edge_cases(self):
        self.assertEqual(_calculate_growth_pct(150.0, 100.0), 50.0)
        self.assertEqual(_calculate_growth_pct(75.0, 100.0), -25.0)
        self.assertEqual(_calculate_growth_pct(50.0, 0.0), 100.0)
        self.assertEqual(_calculate_growth_pct(0.0, 0.0), 0.0)

    async def test_get_metrics_computes_real_period_growth(self):
        session = AsyncMock()
        # Query order in DisbursementService.get_metrics:
        # 1. total_disbursed = 125_000
        # 2. prior_total_disbursed = 100_000 -> +25.0%
        # 3. pending (amount=40_000, count=2)
        # 4. this_month_amount = 25_000
        # 5. last_month_amount = 20_000 -> +25.0%
        # 6. total_count = 7
        session.execute.side_effect = [
            _scalar_result(125000.0),
            _scalar_result(100000.0),
            _one_result((40000.0, 2)),
            _scalar_result(25000.0),
            _scalar_result(20000.0),
            _scalar_result(7),
        ]

        metrics = await DisbursementService(session).get_metrics(uuid.uuid4())
        self.assertEqual(metrics.total_disbursed, 125000.0)
        self.assertEqual(metrics.total_disbursed_growth_pct, 25.0)
        self.assertEqual(metrics.pending_disbursement_amount, 40000.0)
        self.assertEqual(metrics.pending_disbursement_count, 2)
        self.assertEqual(metrics.this_month_amount, 25000.0)
        self.assertEqual(metrics.this_month_growth_pct, 25.0)
        self.assertEqual(metrics.total_disbursements_count, 7)

    async def test_get_metrics_zero_state_returns_zero_growth(self):
        session = AsyncMock()
        session.execute.side_effect = [
            _scalar_result(0.0),
            _scalar_result(0.0),
            _one_result((0.0, 0)),
            _scalar_result(0.0),
            _scalar_result(0.0),
            _scalar_result(0),
        ]

        metrics = await DisbursementService(session).get_metrics(uuid.uuid4())
        self.assertEqual(metrics.total_disbursed_growth_pct, 0.0)
        self.assertEqual(metrics.this_month_growth_pct, 0.0)

    async def test_update_status_to_disbursed_creates_settlement_and_notifications(self):
        disbursement_id = uuid.uuid4()
        package_id = uuid.uuid4()
        coop_id = uuid.uuid4()
        farmer_id = uuid.uuid4()
        investor_id = uuid.uuid4()
        admin_id = uuid.uuid4()

        disbursement = Disbursement(
            id=disbursement_id,
            package_id=package_id,
            cooperative_id=coop_id,
            farmer_id=farmer_id,
            tranche_number=1,
            tranche_name="Tranche 1",
            amount=150000.0,
            transaction_reference="DSB-TEST000001",
            status=DisbursementStatus.PENDING,
        )

        disb_res = MagicMock()
        disb_res.scalars.return_value.first.return_value = disbursement

        sibling_res = MagicMock()
        sibling_res.scalars.return_value.all.return_value = [disbursement]

        coop_res = MagicMock()
        coop_res.unique.return_value.scalars.return_value.first.return_value = None

        no_settlement_res = MagicMock()
        no_settlement_res.scalars.return_value.first.return_value = None

        investors_res = MagicMock()
        investors_res.scalars.return_value.all.return_value = [investor_id]

        session = AsyncMock()
        session.add = MagicMock()
        session.execute.side_effect = [
            disb_res,
            sibling_res,
            coop_res,
            no_settlement_res,
            investors_res,
        ]
        session.scalar.return_value = "Ogun Cassava Package"

        admin = SimpleNamespace(id=admin_id)
        payload = DisbursementStatusUpdateSchema(
            status=DisbursementStatus.DISBURSED,
            notes="Tranche 1 released",
        )

        service = DisbursementService(session)
        service._get_wallet_balances = AsyncMock(
            return_value={"available_balance": 500000.0}
        )
        updated = await service.update_status(
            disbursement_id=disbursement_id,
            payload=payload,
            admin_user=admin,
        )

        self.assertEqual(updated.status, DisbursementStatus.DISBURSED)
        self.assertEqual(updated.recorded_by_id, admin_id)
        self.assertEqual(updated.notes, "Tranche 1 released")
        self.assertIsNotNone(updated.disbursement_date)

        added_objects = [call.args[0] for call in session.add.call_args_list]
        settlements = [obj for obj in added_objects if isinstance(obj, Settlement)]
        notifications = [obj for obj in added_objects if isinstance(obj, Notification)]

        self.assertEqual(len(settlements), 1)
        self.assertEqual(settlements[0].status, SettlementStatus.ONGOING)
        self.assertEqual(settlements[0].amount_settled, Decimal("150000.0"))
        self.assertEqual(settlements[0].disbursement_id, disbursement_id)

        recipient_ids = {n.recipient_id for n in notifications}
        self.assertEqual(recipient_ids, {coop_id, investor_id})
        session.commit.assert_awaited_once()
        session.refresh.assert_awaited_once_with(disbursement)
