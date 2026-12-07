import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from starlette.requests import Request

from app import app as app_module
from app.db import get_async_session
from app.models.base import Base
from app.models.disbursement_model import DisbursementStatus
from app.models.user_model import UserRole, VerificationStatus
from app.services.disbursement_service import DisbursementService
from app.users import (
    cooperative_write_access,
    current_active_user,
    current_admin_user,
)
from app.utils.dependencies import require_approved_investor


def _make_user(
    *,
    role: UserRole,
    verification_status: VerificationStatus = VerificationStatus.APPROVED,
    is_active: bool = True,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        email=f"{role.value.lower()}@collabfarm.test",
        first_name="Test",
        last_name=role.value.title(),
        role=role,
        verification_status=verification_status,
        is_active=is_active,
        is_verified=True,
    )


def _make_request(method: str = "POST") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/packages/",
            "headers": [],
        }
    )


class TestSecurityAndConfig(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        app_module.app.dependency_overrides.clear()

    async def test_health_check(self):
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_app_security_defaults(self):
        self.assertFalse(app_module.app.debug)
        self.assertFalse(app_module.AUTO_CREATE_TABLES)
        self.assertNotIn("*", app_module.origins)
        self.assertIn("https://collab-farm-zeta.vercel.app", app_module.origins)

    async def test_lifespan_skips_create_tables_by_default(self):
        with (
            patch.object(app_module, "AUTO_CREATE_TABLES", False),
            patch.object(
                app_module, "create_db_and_tables", new_callable=AsyncMock
            ) as mock_create,
        ):
            async with app_module.lifespan(app_module.app):
                pass
            mock_create.assert_not_awaited()

    async def test_lifespan_creates_tables_when_explicitly_enabled(self):
        with (
            patch.object(app_module, "AUTO_CREATE_TABLES", True),
            patch.object(
                app_module, "create_db_and_tables", new_callable=AsyncMock
            ) as mock_create,
        ):
            async with app_module.lifespan(app_module.app):
                pass
            mock_create.assert_awaited_once()

    def test_alembic_models_registered_in_metadata(self):
        import app.models.complaint_model  # noqa: F401
        import app.models.cooperative_investment_model  # noqa: F401
        import app.models.disbursement_model  # noqa: F401
        import app.models.farmer_model  # noqa: F401
        import app.models.notification_model  # noqa: F401
        import app.models.agreement_model  # noqa: F401
        import app.models.audit_log_model  # noqa: F401
        import app.models.package_model  # noqa: F401
        import app.models.profile_model  # noqa: F401
        import app.models.settlement_model  # noqa: F401
        import app.models.user_model  # noqa: F401
        import app.models.wallet_model  # noqa: F401

        expected_tables = {
            "users",
            "oauth_account",
            "individual_profiles",
            "group_profiles",
            "cooperative_profiles",
            "farmers",
            "farms",
            "packages",
            "package_farmers",
            "investments",
            "wallets",
            "transactions",
            "disbursements",
            "disbursement_milestones",
            "settlements",
            "complaints",
            "complaint_messages",
            "complaint_actions",
            "notifications",
            "audit_logs",
            "investment_agreements",
        }
        self.assertTrue(expected_tables.issubset(set(Base.metadata.tables.keys())))

    async def test_disbursement_status_patch_rejects_non_admin(self):
        coop_user = _make_user(role=UserRole.COOPERATIVE)
        app_module.app.dependency_overrides[current_active_user] = lambda: coop_user

        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.patch(
                f"/disbursements/{uuid.uuid4()}/status",
                json={"status": "DISBURSED", "notes": "Attempting unauthorized update"},
            )

        self.assertEqual(response.status_code, 403)
        self.assertIn("Admin privileges required", response.json()["detail"])

    async def test_disbursement_status_patch_allows_admin(self):
        admin_user = _make_user(role=UserRole.ADMIN)
        disbursement_id = uuid.uuid4()
        fake_updated = SimpleNamespace(status=DisbursementStatus.DISBURSED)

        async def _fake_session():
            yield AsyncMock()

        app_module.app.dependency_overrides[current_admin_user] = lambda: admin_user
        app_module.app.dependency_overrides[get_async_session] = _fake_session

        with patch.object(
            DisbursementService,
            "update_status",
            new_callable=AsyncMock,
            return_value=fake_updated,
        ) as mock_update:
            transport = httpx.ASGITransport(app=app_module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.patch(
                    f"/disbursements/{disbursement_id}/status",
                    json={"status": "DISBURSED", "notes": "Approved tranche 1"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["new_status"], "DISBURSED")
        mock_update.assert_awaited_once()

    async def test_require_approved_investor_gate(self):
        for blocked_status in (
            VerificationStatus.NOT_SUBMITTED,
            VerificationStatus.PENDING,
            VerificationStatus.REJECTED,
        ):
            investor = _make_user(
                role=UserRole.INVESTOR, verification_status=blocked_status
            )
            with self.assertRaises(HTTPException) as ctx:
                await require_approved_investor(user=investor)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(
                ctx.exception.detail["code"], "PROFILE_VERIFICATION_REQUIRED"
            )

        approved = _make_user(
            role=UserRole.INVESTOR, verification_status=VerificationStatus.APPROVED
        )
        self.assertIs(await require_approved_investor(user=approved), approved)

    async def test_cooperative_write_access_gate(self):
        pending_coop = _make_user(
            role=UserRole.COOPERATIVE, verification_status=VerificationStatus.PENDING
        )
        # GET should be allowed while pending
        self.assertIs(
            await cooperative_write_access(_make_request("GET"), user=pending_coop),
            pending_coop,
        )
        # POST should be blocked while pending
        with self.assertRaises(HTTPException) as ctx:
            await cooperative_write_access(_make_request("POST"), user=pending_coop)
        self.assertEqual(ctx.exception.status_code, 403)

        # POST should succeed once approved
        approved_coop = _make_user(
            role=UserRole.COOPERATIVE, verification_status=VerificationStatus.APPROVED
        )
        self.assertIs(
            await cooperative_write_access(_make_request("POST"), user=approved_coop),
            approved_coop,
        )
