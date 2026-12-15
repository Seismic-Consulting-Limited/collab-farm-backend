import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.notification_model import Notification
from app.models.package_model import Package, PackageReviewStatus, PackageStatus
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.user_model import User, UserRole, VerificationStatus
from app.models.wallet_model import Wallet
from app.services import wallet_service
from tests.conftest import (
    build_package_payload,
    create_cooperative_profile_in_db,
    create_farmer_in_db,
    create_user_in_db,
    login_headers,
)


@pytest.mark.asyncio
async def test_auth_register_otp_login_refresh_logout_flow(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    sent_emails: list,
):
    # 1. Register a new investor account
    reg_res = await async_client.post(
        "/auth/register",
        json={
            "email": "ada.investor@collabfarm.com",
            "password": "StrongPassword123!",
            "confirm_password": "StrongPassword123!",
            "first_name": "Ada",
            "last_name": "Okafor",
            "phone_number": "08011112222",
            "role": "INVESTOR",
        },
    )
    assert reg_res.status_code == 201, reg_res.text
    reg_body = reg_res.json()
    assert reg_body["access_token"]
    assert reg_body["refresh_token"]
    assert reg_body["user"]["is_verified"] is False

    # Verify welcome & OTP emails were queued/sent
    subjects = [mail["subject"] for mail in sent_emails]
    assert any("Welcome" in s for s in subjects)
    assert any("Verify Your Email" in s for s in subjects)

    # Read generated 6-digit OTP from DB
    user = (
        await db_session.execute(
            select(User).where(User.email == "ada.investor@collabfarm.com")
        )
    ).unique().scalar_one()
    assert user.email_otp and len(user.email_otp) == 6

    # 2. Wrong OTP should fail
    bad_otp_res = await async_client.post(
        "/auth/verify-otp",
        json={"email": "ada.investor@collabfarm.com", "otp": "000000"},
    )
    assert bad_otp_res.status_code == 400

    # 3. Valid OTP verifies account and clears stored OTP
    ok_otp_res = await async_client.post(
        "/auth/verify-otp",
        json={"email": "ada.investor@collabfarm.com", "otp": user.email_otp},
    )
    assert ok_otp_res.status_code == 200, ok_otp_res.text
    assert ok_otp_res.json()["status"] == "success"

    await db_session.refresh(user)
    assert user.is_verified is True
    assert user.email_otp is None

    # 4. Login via OAuth2 form data
    login_res = await async_client.post(
        "/auth/login",
        data={
            "username": "ada.investor@collabfarm.com",
            "password": "StrongPassword123!",
        },
    )
    assert login_res.status_code == 200, login_res.text
    login_body = login_res.json()
    assert login_body["user"]["is_verified"] is True
    assert login_body["role"] == "INVESTOR"

    # 5. Refresh token exchange
    refresh_res = await async_client.post(
        "/auth/refresh",
        json={"refresh_token": login_body["refresh_token"]},
    )
    assert refresh_res.status_code == 200, refresh_res.text
    new_access = refresh_res.json()["access_token"]
    assert new_access

    bad_refresh = await async_client.post(
        "/auth/refresh",
        json={"refresh_token": "invalid.token.value"},
    )
    assert bad_refresh.status_code == 401

    # 6. Logout requires valid bearer token
    unauth_logout = await async_client.post("/auth/logout")
    assert unauth_logout.status_code == 401

    auth_logout = await async_client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {new_access}"},
    )
    assert auth_logout.status_code == 200
    assert auth_logout.json()["status"] == "success"


@pytest.mark.asyncio
async def test_kyc_approval_gates_investor_and_cooperative(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session,
        email="admin.kyc@collabfarm.com",
        role=UserRole.ADMIN,
    )
    investor = await create_user_in_db(
        db_session,
        email="unverified.investor@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.NOT_SUBMITTED,
    )
    cooperative = await create_user_in_db(
        db_session,
        email="unverified.coop@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.NOT_SUBMITTED,
    )

    admin_hdrs = await login_headers(async_client, "admin.kyc@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "unverified.investor@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "unverified.coop@collabfarm.com")

    # 1. Investor is blocked from wallet & dashboard before KYC approval,
    #    but ANY authenticated role (unapproved investor, cooperative, admin) can resolve bank accounts.
    for hdrs in (inv_hdrs, coop_hdrs, admin_hdrs):
        resolve_res = await async_client.post(
            "/wallet/resolve-account",
            headers=hdrs,
            json={"account_number": "0123456789", "bank_code": "044"},
        )
        assert resolve_res.status_code == 200, resolve_res.text
        assert resolve_res.json()["account_number"] == "0123456789"
        assert resolve_res.json()["account_name"]

    blocked_wallet = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert blocked_wallet.status_code == 403
    assert blocked_wallet.json()["detail"]["code"] == "PROFILE_VERIFICATION_REQUIRED"

    # Submit investor KYC -> PENDING (still blocked until admin approves)
    submit_inv = await async_client.post(
        "/onboard/profile/individual-investor",
        headers=inv_hdrs,
        data={
            "id_number": "NIN-9988776655",
            "nationality": "Nigerian",
            "address": "14 Victoria Island, Lagos",
        },
        files={"id_file": ("nin.pdf", b"%PDF-1.4 mock id", "application/pdf")},
    )
    assert submit_inv.status_code == 201, submit_inv.text

    still_blocked = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert still_blocked.status_code == 403
    assert still_blocked.json()["detail"]["verification_status"] == "pending"

    # Admin sees pending investor and approves
    pending_investors = await async_client.get(
        "/admin/investors/pending", headers=admin_hdrs
    )
    assert pending_investors.status_code == 200
    assert pending_investors.json()["total"] == 1

    approve_inv = await async_client.patch(
        f"/admin/investors/{investor.id}/verification",
        headers=admin_hdrs,
        json={"approved": True, "note": "NIN verified"},
    )
    assert approve_inv.status_code == 200, approve_inv.text
    assert approve_inv.json()["verification_status"] == "approved"

    # Investor wallet is now accessible
    wallet_ok = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert wallet_ok.status_code == 200, wallet_ok.text

    # 2. Cooperative submits KYC -> PENDING (GET allowed, POST blocked)
    submit_coop = await async_client.post(
        "/onboard/profile/cooperative",
        headers=coop_hdrs,
        data={
            "cooperative_name": "Kano Agro Growers Coop",
            "year_established": "2018",
            "registration_number": "COOP-KN-2018-042",
            "phone_number": "08033334444",
            "address": "22 Zaria Road, Kano",
            "lga": "Tarauni",
            "state": "Kano",
            "account_number": "0123456789",
            "bank_name": "Access Bank",
            "account_name": "Kano Agro Growers Coop",
        },
        files={
            "registration_certificate_file": (
                "cert.pdf",
                b"%PDF-1.4 cert",
                "application/pdf",
            ),
            "proof_of_address_file": (
                "poa.pdf",
                b"%PDF-1.4 poa",
                "application/pdf",
            ),
        },
    )
    assert submit_coop.status_code == 201, submit_coop.text

    # Read allowed while pending
    coop_list = await async_client.get("/packages/", headers=coop_hdrs)
    assert coop_list.status_code == 200

    # Write blocked while pending
    farmer = await create_farmer_in_db(db_session, cooperative_id=cooperative.id)
    blocked_pkg = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id),
    )
    assert blocked_pkg.status_code == 403
    assert "pending admin review" in blocked_pkg.json()["detail"].lower()

    # Admin approves cooperative -> write now succeeds
    pending_coops = await async_client.get(
        "/admin/cooperatives/pending", headers=admin_hdrs
    )
    assert pending_coops.status_code == 200
    assert pending_coops.json()["total"] == 1

    approve_coop = await async_client.patch(
        f"/admin/cooperatives/{cooperative.id}/verification",
        headers=admin_hdrs,
        json={"approved": True, "note": "CAC & bank verified"},
    )
    assert approve_coop.status_code == 200, approve_coop.text
    assert approve_coop.json()["verification_status"] == "approved"

    created_pkg = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id),
    )
    assert created_pkg.status_code == 201, created_pkg.text


@pytest.mark.asyncio
async def test_package_review_negotiation_propose_accept_and_reject(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session, email="admin.pkg@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.pkg@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_user_in_db(
        db_session,
        email="inv.pkg@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(db_session, cooperative_id=coop.id)

    admin_hdrs = await login_headers(async_client, "admin.pkg@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.pkg@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.pkg@collabfarm.com")

    # 1. Cooperative creates package -> PENDING_ADMIN & hidden from investors
    create_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id, title="Initial Ginger Package", expected_roi=18.0),
    )
    assert create_res.status_code == 201, create_res.text
    pkg_id = create_res.json()["id"]
    assert create_res.json()["review_status"] == PackageReviewStatus.PENDING_ADMIN.value
    assert create_res.json()["status"] == PackageStatus.PENDING.value

    hidden_res = await async_client.get(f"/packages/{pkg_id}", headers=inv_hdrs)
    assert hidden_res.status_code == 404

    # 2. Admin lists pending packages & proposes edits -> PENDING_COOPERATIVE
    pending_res = await async_client.get("/admin/packages/pending", headers=admin_hdrs)
    assert pending_res.status_code == 200
    assert pending_res.json()["total"] == 1

    proposed_payload = build_package_payload(
        farmer.id,
        title="Revised Ginger Package",
        expected_roi=20.0,
    )
    propose_res = await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={
            "action": "PROPOSE_EDITS",
            "note": "Adjust ROI to 20% to match regional benchmark.",
            "changes": proposed_payload,
        },
    )
    assert propose_res.status_code == 200, propose_res.text
    assert propose_res.json()["review_status"] == PackageReviewStatus.PENDING_COOPERATIVE.value
    assert propose_res.json()["proposed_changes"]["expected_roi"] == 20.0

    # 3. Cooperative accepts proposed edits -> APPROVED & ACTIVE & visible to investors
    accept_res = await async_client.patch(
        f"/packages/{pkg_id}/review-response",
        headers=coop_hdrs,
        json={"accept_edits": True, "note": "Agreed with updated terms"},
    )
    assert accept_res.status_code == 200, accept_res.text
    accepted = accept_res.json()
    assert accepted["review_status"] == PackageReviewStatus.APPROVED.value
    assert accepted["status"] == PackageStatus.ACTIVE.value
    assert accepted["title"] == "Revised Ginger Package"
    assert accepted["expected_roi"] == 20.0
    assert accepted["proposed_changes"] is None

    visible_res = await async_client.get(f"/packages/{pkg_id}", headers=inv_hdrs)
    assert visible_res.status_code == 200, visible_res.text

    # 4. Second package: cooperative declines proposed edits -> REJECTED
    pkg2_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id, title="Second Package"),
    )
    pkg2_id = pkg2_res.json()["id"]

    await async_client.patch(
        f"/admin/packages/{pkg2_id}/review",
        headers=admin_hdrs,
        json={
            "action": "PROPOSE_EDITS",
            "note": "Lower share",
            "changes": build_package_payload(farmer.id, title="Second Package Edited"),
        },
    )
    decline_res = await async_client.patch(
        f"/packages/{pkg2_id}/review-response",
        headers=coop_hdrs,
        json={"accept_edits": False, "note": "Terms do not work for us"},
    )
    assert decline_res.status_code == 200
    assert decline_res.json()["review_status"] == PackageReviewStatus.REJECTED.value


@pytest.mark.asyncio
async def test_wallet_funding_and_investment_accounting(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session, email="admin.fin@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.fin@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.fin@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(db_session, cooperative_id=coop.id)

    admin_hdrs = await login_headers(async_client, "admin.fin@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.fin@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.fin@collabfarm.com")

    # Create and approve a 500,000 NGN package
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id, fund_amount=500000.0),
    )
    pkg_id = pkg_res.json()["id"]
    approve_res = await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE", "note": "Looks good"},
    )
    assert approve_res.status_code == 200

    # Mock Paystack HTTP calls inside wallet_service
    real_async_client = httpx.AsyncClient

    init_resp = MagicMock()
    init_resp.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://checkout.paystack.com/test123"},
    }
    verify_resp = MagicMock()
    verify_resp.json.return_value = {
        "status": True,
        "data": {"status": "success", "amount": 60000000},
    }

    mock_paystack = AsyncMock()
    mock_paystack.__aenter__.return_value = mock_paystack
    mock_paystack.__aexit__.return_value = None
    mock_paystack.post.return_value = init_resp
    mock_paystack.get.return_value = verify_resp

    with patch.object(wallet_service.httpx, "AsyncClient", return_value=mock_paystack):
        # 1. Initialize funding of 600,000 NGN
        fund_res = await async_client.post(
            "/wallet/fund/initialize",
            headers=inv_hdrs,
            json={"amount": 600000.0},
        )
        assert fund_res.status_code == 200, fund_res.text
        reference = fund_res.json()["reference"]
        assert fund_res.json()["checkout_url"].startswith("https://checkout.paystack.com/")

        # 2. Verify funding -> credits available_balance once
        verify_res = await async_client.get(
            f"/wallet/verify/{reference}", headers=inv_hdrs
        )
        assert verify_res.status_code == 200, verify_res.text

        # Re-verifying the same reference must be idempotent (no double credit)
        verify_again = await async_client.get(
            f"/wallet/verify/{reference}", headers=inv_hdrs
        )
        assert verify_again.status_code == 200

    overview_before = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert overview_before.status_code == 200
    assert float(overview_before.json()["available_balance"]) == 600000.0
    assert float(overview_before.json()["locked_funds"]) == 0.0

    # 3. Attempting to invest below package fund_amount or above balance fails
    too_low = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 100000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert too_low.status_code == 400

    too_high = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 700000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert too_high.status_code == 400

    # 4. Invest 500,000 NGN -> available_balance drops to 100,000, locked_funds -> 500,000
    invest_res = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert invest_res.status_code == 201, invest_res.text
    investment_id = invest_res.json()["id"]

    overview_after = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert float(overview_after.json()["available_balance"]) == 100000.0
    assert float(overview_after.json()["locked_funds"]) == 500000.0

    # 5. Duplicate active investment in same package is rejected
    dup_inv = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert dup_inv.status_code == 400

    # 6. Transactions ledger and investment progress reflect accounting
    txs_res = await async_client.get("/wallet/transactions", headers=inv_hdrs)
    assert txs_res.status_code == 200
    tx_types = {tx["type"] for tx in txs_res.json()}
    assert {"Deposit", "Investment"}.issubset(tx_types)

    progress_res = await async_client.get(
        f"/investments/{investment_id}/progress", headers=inv_hdrs
    )
    assert progress_res.status_code == 200
    progress_body = progress_res.json()
    assert progress_body["amount_invested"] == 500000.0
    assert progress_body["expected_profit"] == 75000.0
    assert progress_body["expected_settlement_amount"] == 575000.0

    # Verify funding notification was stored
    notifs = (
        await db_session.execute(
            select(Notification).where(Notification.recipient_id == investor.id)
        )
    ).scalars().all()
    assert any(n.notification_type == "WALLET_DEPOSIT_COMPLETED" for n in notifs)
    assert real_async_client is httpx.AsyncClient


@pytest.mark.asyncio
async def test_disbursement_to_settlement_confirmation_and_rejection(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    admin = await create_user_in_db(
        db_session, email="admin.stl@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.stl@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Settlement Test Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Settlement Test Coop Account",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.stl@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(db_session, cooperative_id=coop.id)

    admin_hdrs = await login_headers(async_client, "admin.stl@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.stl@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.stl@collabfarm.com")

    # 1. Cooperative creates package -> NO full-total disbursement is created; admin approves
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id, fund_amount=500000.0),
    )
    pkg_id = uuid.UUID(pkg_res.json()["id"])
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # Verify zero disbursements exist before any tranche is requested
    initial_disbs = (
        await db_session.execute(
            select(Disbursement).where(Disbursement.package_id == pkg_id)
        )
    ).scalars().all()
    assert initial_disbs == []

    # Seed investor wallet directly via Paystack verify shortcut or DB + invest
    from app.models.wallet_model import Wallet

    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=500000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()

    inv_res = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert inv_res.status_code == 201, inv_res.text

    # 2. Cooperative requests Tranche 1 (40% = 200,000 NGN) -> auto-disburses individual tranche & creates ONGOING Settlement
    t1_req = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": str(pkg_id)},
    )
    assert t1_req.status_code == 201, t1_req.text
    assert t1_req.json()["tranche_amount"] == 200000.0

    disbursement = (
        await db_session.execute(
            select(Disbursement).where(Disbursement.package_id == pkg_id)
        )
    ).scalar_one()
    assert disbursement.status == DisbursementStatus.DISBURSED
    assert disbursement.tranche_number == 1
    assert float(disbursement.amount) == 200000.0

    # 3. Cooperative cannot update disbursement status (403)
    coop_disb = await async_client.patch(
        f"/disbursements/{disbursement.id}/status",
        headers=coop_hdrs,
        json={"status": "DISBURSED", "notes": "Unauthorized attempt"},
    )
    assert coop_disb.status_code == 403

    # Admin can update tranche disbursement notes/status
    admin_disb = await async_client.patch(
        f"/disbursements/{disbursement.id}/status",
        headers=admin_hdrs,
        json={"status": "DISBURSED", "notes": "Tranche 1 released"},
    )
    assert admin_disb.status_code == 200, admin_disb.text
    assert admin_disb.json()["new_status"] == "DISBURSED"

    # Disbursement metrics reflect ONLY the individual tranche amount (200k, not 500k total!)
    metrics_res = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert metrics_res.status_code == 200
    assert metrics_res.json()["total_disbursed"] == 200000.0
    assert metrics_res.json()["this_month_amount"] == 200000.0
    assert metrics_res.json()["pending_disbursement_amount"] == 0.0
    assert metrics_res.json()["total_disbursed_growth_pct"] == 100.0
    assert metrics_res.json()["this_month_growth_pct"] == 100.0

    settlement = (
        await db_session.execute(
            select(Settlement).where(Settlement.disbursement_id == disbursement.id)
        )
    ).scalar_one()
    assert settlement.status == SettlementStatus.ONGOING

    # 4. Admin cannot confirm receipt or pay investors before cooperative reports return
    premature_confirm = await async_client.patch(
        f"/settlements/{settlement.id}/confirm-receipt",
        headers=admin_hdrs,
        json={"received": True, "note": "Too early"},
    )
    assert premature_confirm.status_code == 409

    premature_pay = await async_client.post(
        f"/settlements/{settlement.id}/pay-investors",
        headers=admin_hdrs,
    )
    assert premature_pay.status_code == 400

    # 5. Cooperative reports returned funds -> REVIEWING (even via legacy /status with SETTLED!)
    report_res = await async_client.patch(
        f"/settlements/{settlement.id}/status",
        headers=coop_hdrs,
        json={"status": "SETTLED", "note": "Harvest proceeds remitted via NIP ref #9941"},
    )
    assert report_res.status_code == 200, report_res.text
    assert report_res.json()["new_status"] == "REVIEWING"

    # Cooperative CANNOT self-confirm receipt (403)
    coop_confirm = await async_client.patch(
        f"/settlements/{settlement.id}/confirm-receipt",
        headers=coop_hdrs,
        json={"received": True, "note": "Self approve attempt"},
    )
    assert coop_confirm.status_code == 403

    # Admin sees settlement in dedicated pending-verification queue
    pending_queue = await async_client.get(
        "/settlements/pending-verification", headers=admin_hdrs
    )
    assert pending_queue.status_code == 200, pending_queue.text
    assert pending_queue.json()["total"] == 1
    assert pending_queue.json()["items"][0]["id"] == str(settlement.id)
    assert pending_queue.json()["items"][0]["receipt_verified"] is False

    # Rejecting receipt without a reason note is blocked (422)
    reject_no_note = await async_client.patch(
        f"/settlements/{settlement.id}/confirm-receipt",
        headers=admin_hdrs,
        json={"received": False},
    )
    assert reject_no_note.status_code == 422

    # 6. Admin rejects receipt first (e.g., bank credit pending) -> REJECTED
    reject_res = await async_client.patch(
        f"/settlements/{settlement.id}/confirm-receipt",
        headers=admin_hdrs,
        json={"received": False, "note": "Credit not yet reflected in bank statement"},
    )
    assert reject_res.status_code == 200
    assert reject_res.json()["new_status"] == "REJECTED"
    assert reject_res.json()["receipt_verified"] is False

    # 7. Cooperative re-reports return -> REVIEWING, then Admin confirms -> SETTLED
    re_report = await async_client.patch(
        f"/settlements/{settlement.id}/return",
        headers=coop_hdrs,
        json={"note": "Re-submitted with bank receipt"},
    )
    assert re_report.status_code == 200
    assert re_report.json()["new_status"] == "REVIEWING"
    assert re_report.json()["receipt_verified"] is False

    confirm_res = await async_client.patch(
        f"/settlements/{settlement.id}/confirm-receipt",
        headers=admin_hdrs,
        json={"received": True, "note": "Funds verified in settlement account"},
    )
    assert confirm_res.status_code == 200, confirm_res.text
    assert confirm_res.json()["new_status"] == "SETTLED"
    assert confirm_res.json()["receipt_verified"] is True
    assert confirm_res.json()["investors_paid"] is False
    assert confirm_res.json()["date_settled"] is not None

    # Pending-verification queue is now empty, while ready-for-investor-payout has this settlement
    pending_after = await async_client.get(
        "/settlements/pending-verification", headers=admin_hdrs
    )
    assert pending_after.status_code == 200
    assert pending_after.json()["total"] == 0

    ready_queue = await async_client.get(
        "/settlements/ready-for-investor-payout", headers=admin_hdrs
    )
    assert ready_queue.status_code == 200, ready_queue.text
    assert ready_queue.json()["total"] == 1
    assert ready_queue.json()["items"][0]["id"] == str(settlement.id)
    assert ready_queue.json()["items"][0]["investors_paid"] is False

    # 8. Admin sends verified Tranche 1 settlement funds (200,000 principal + 17.46% net interest = 234,920 NGN) back to investor wallet
    # Non-admins cannot trigger payout (403)
    assert (
        await async_client.post(
            f"/settlements/{settlement.id}/pay-investors", headers=coop_hdrs
        )
    ).status_code == 403

    pay_res = await async_client.post(
        f"/settlements/{settlement.id}/pay-investors",
        headers=admin_hdrs,
    )
    assert pay_res.status_code == 200, pay_res.text
    pay_body = pay_res.json()
    assert pay_body["investors_paid_count"] == 1
    assert float(pay_body["total_principal_paid"]) == 200000.0
    assert float(pay_body["total_interest_paid"]) == 34920.0
    assert float(pay_body["total_paid_to_investors"]) == 234920.0
    assert float(pay_body["payouts"][0]["new_available_balance"]) == 234920.0

    # Double-paying the same settlement is blocked (409)
    dup_pay = await async_client.post(
        f"/settlements/{settlement.id}/pay-investors",
        headers=admin_hdrs,
    )
    assert dup_pay.status_code == 409

    # Ready-for-investor-payout queue is now empty
    ready_after = await async_client.get(
        "/settlements/ready-for-investor-payout", headers=admin_hdrs
    )
    assert ready_after.status_code == 200
    assert ready_after.json()["total"] == 0

    # Investor wallet now holds 234,920 NGN as settled & withdrawable available_balance, locked_funds = 300,000
    inv_wallet = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert inv_wallet.status_code == 200, inv_wallet.text
    assert float(inv_wallet.json()["available_balance"]) == 234920.0
    assert float(inv_wallet.json()["locked_funds"]) == 300000.0
    assert float(inv_wallet.json()["settled_funds"]) == 234920.0

    # Investor sees the Return transaction in their wallet ledger
    inv_txs = await async_client.get("/wallet/transactions", headers=inv_hdrs)
    assert any(
        tx["type"] == "Return" and float(tx["amount"]) == 234920.0
        for tx in inv_txs.json()
    )

    # Investor can immediately withdraw their settled funds (principal + interest) via mock withdrawal
    withdraw_res = await async_client.post(
        "/wallet/withdraw",
        headers=inv_hdrs,
        json={
            "amount": 234920.0,
            "bank_code": "058",
            "account_number": "0123456789",
        },
    )
    assert withdraw_res.status_code == 200, withdraw_res.text
    assert float(withdraw_res.json()["new_balance"]) == 0.0

    # Verify settlement detail exposes receipt verification + investor payout metadata
    detail_res = await async_client.get(
        f"/settlements/{settlement.id}", headers=admin_hdrs
    )
    assert detail_res.status_code == 200, detail_res.text
    detail_body = detail_res.json()
    assert detail_body["status"] == "SETTLED"
    assert detail_body["date_settled"] is not None
    assert detail_body["receipt_verified"] is True
    assert detail_body["investors_paid"] is True
    assert detail_body["investors_paid_at"] is not None
    assert detail_body["returned_by_name"] is not None
    assert detail_body["receipt_verified_by_name"] is not None
    assert detail_body["investors_paid_by_name"] is not None
    assert len(detail_body["investors"]) == 1

    # Verify settlement cascades: disbursement -> COMPLETED, package -> COMPLETED, investment -> REPAID
    from app.models.cooperative_investment_model import Investment, InvestmentStatus

    disb_id = disbursement.id
    admin_id = admin.id
    db_session.expire_all()
    refreshed_disb = await db_session.get(Disbursement, disb_id)
    refreshed_pkg = await db_session.get(Package, pkg_id)
    refreshed_inv = (
        await db_session.execute(
            select(Investment).where(Investment.package_id == pkg_id)
        )
    ).scalar_one()
    # Verify Tranche 1 disbursement is COMPLETED while package & investment stay ACTIVE
    # (only 150k / 500k has been disbursed & settled so far)
    assert refreshed_disb.status == DisbursementStatus.COMPLETED
    assert refreshed_pkg.status == PackageStatus.ACTIVE
    assert refreshed_inv.status == InvestmentStatus.ACTIVE

    # Verify settlement metrics compute real period growth (100% from 0 prior)
    stl_metrics = await async_client.get("/settlements/metrics", headers=admin_hdrs)
    assert stl_metrics.status_code == 200, stl_metrics.text
    assert float(stl_metrics.json()["total_settled"]) > 0
    assert stl_metrics.json()["total_settled_growth_pct"] == 100.0
    assert stl_metrics.json()["this_month_growth_pct"] == 100.0

    all_notifs = (await db_session.execute(select(Notification))).scalars().all()
    notif_types = {n.notification_type for n in all_notifs}
    assert {
        "DISBURSEMENT_STATUS",
        "SETTLEMENT_RETURN_REPORTED",
        "SETTLEMENT_RECEIPT_REVIEWED",
        "SETTLEMENT_PAYOUT_CREDITED",
    }.issubset(notif_types)
    assert admin_id is not None


@pytest.mark.asyncio
async def test_expired_funding_date_closes_package_visible_but_blocks_investment(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session, email="admin.close@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.close@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.close@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(db_session, cooperative_id=coop.id)

    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=1000000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()

    admin_hdrs = await login_headers(async_client, "admin.close@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.close@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.close@collabfarm.com")

    today = datetime.now(timezone.utc).date()

    # 1. Create open package (future funding_closes_on) & approve -> ACTIVE
    open_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Open Maize Package",
            funding_closes_on=(today + timedelta(days=15)).isoformat(),
            start_date=(today + timedelta(days=20)).isoformat(),
            end_date=(today + timedelta(days=200)).isoformat(),
        ),
    )
    assert open_res.status_code == 201, open_res.text
    open_pkg_id = open_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{open_pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # 2. Create package whose funding date will pass after approval
    expired_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Expired Rice Package",
            funding_closes_on=(today + timedelta(days=5)).isoformat(),
            start_date=(today + timedelta(days=15)).isoformat(),
            end_date=(today + timedelta(days=195)).isoformat(),
        ),
    )
    assert expired_res.status_code == 201, expired_res.text
    expired_pkg_id = expired_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{expired_pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # Simulate funding_closes_on passing (yesterday) while status is still ACTIVE in DB
    expired_pkg = await db_session.get(Package, uuid.UUID(expired_pkg_id))
    assert expired_pkg.status == PackageStatus.ACTIVE
    expired_pkg.funding_closes_on = today - timedelta(days=1)
    await db_session.commit()

    # 3. Create package approved AFTER its funding_closes_on already passed -> immediately CLOSED
    late_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Late Approved Package",
            funding_closes_on=(today - timedelta(days=2)).isoformat(),
            start_date=(today + timedelta(days=10)).isoformat(),
            end_date=(today + timedelta(days=190)).isoformat(),
        ),
    )
    assert late_res.status_code == 201, late_res.text
    late_pkg_id = late_res.json()["id"]
    late_approve = await async_client.patch(
        f"/admin/packages/{late_pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    assert late_approve.status_code == 200, late_approve.text
    assert late_approve.json()["status"] == "CLOSED"
    assert late_approve.json()["current_status"] == "CLOSED"

    # 4. Investor lists packages -> sees BOTH open and closed packages
    list_res = await async_client.get("/packages/", headers=inv_hdrs)
    assert list_res.status_code == 200, list_res.text
    by_id = {item["id"]: item for item in list_res.json()}
    assert open_pkg_id in by_id
    assert expired_pkg_id in by_id
    assert late_pkg_id in by_id
    assert by_id[open_pkg_id]["status"] == "ACTIVE"
    assert by_id[open_pkg_id]["current_status"] == "APPROVED"
    assert by_id[expired_pkg_id]["status"] == "CLOSED"
    assert by_id[expired_pkg_id]["current_status"] == "CLOSED"
    assert by_id[late_pkg_id]["status"] == "CLOSED"

    # Status filter works for CLOSED vs ACTIVE
    closed_only = await async_client.get(
        "/packages/", params={"status_filter": "CLOSED"}, headers=inv_hdrs
    )
    assert {item["id"] for item in closed_only.json()} == {expired_pkg_id, late_pkg_id}

    open_only = await async_client.get(
        "/packages/", params={"status_filter": "ACTIVE"}, headers=inv_hdrs
    )
    assert {item["id"] for item in open_only.json()} == {open_pkg_id}

    # 5. Investor can inspect a CLOSED package's detail page
    detail_closed = await async_client.get(
        f"/packages/{expired_pkg_id}", headers=inv_hdrs
    )
    assert detail_closed.status_code == 200, detail_closed.text
    assert detail_closed.json()["status"] == "CLOSED"
    assert detail_closed.json()["current_status"] == "CLOSED"

    # 6. Investor CANNOT invest in CLOSED packages (400), wallet remains unchanged
    blocked_invest = await async_client.post(
        f"/investments/{expired_pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert blocked_invest.status_code == 400
    assert "closed" in blocked_invest.json()["detail"].lower()

    blocked_late = await async_client.post(
        f"/investments/{late_pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert blocked_late.status_code == 400
    assert "closed" in blocked_late.json()["detail"].lower()

    # 7. Investor CAN still invest in the OPEN package
    ok_invest = await async_client.post(
        f"/investments/{open_pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert ok_invest.status_code == 201, ok_invest.text

    wallet_after = await async_client.get("/wallet/overview", headers=inv_hdrs)
    assert float(wallet_after.json()["available_balance"]) == 500000.0
    assert float(wallet_after.json()["locked_funds"]) == 500000.0


@pytest.mark.asyncio
async def test_cooperative_tranche_disbursement_and_milestone_approval_lifecycle(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session, email="admin.ms@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.ms@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Kano Rice Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Kano Rice Coop Ltd",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.ms@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer_1 = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Bello Sani", nin="11111111111"
    )
    farmer_2 = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Amina Yusuf", nin="22222222222"
    )

    admin_hdrs = await login_headers(async_client, "admin.ms@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.ms@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.ms@collabfarm.com")

    # Create a 1,000,000 NGN CROP_FARMING package split 60/40 across 2 farmers
    # Funding plan for CROP_FARMING: T1=30% (300k), T2=30% (300k), T3=25% (250k), T4=15% (150k)
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_1.id,
            title="Kano Rice Tranche Package",
            fund_amount=1000000.0,
            minimum_funding_target=500000.0,
            maximum_investment=1000000.0,
            farmers=[
                {"farmer_id": str(farmer_1.id), "allocated_amount": 600000.0},
                {"farmer_id": str(farmer_2.id), "allocated_amount": 400000.0},
            ],
        ),
    )
    assert pkg_res.status_code == 201, pkg_res.text
    pkg_id = pkg_res.json()["id"]

    # Package must be approved before requesting disbursement
    pre_approve_req = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert pre_approve_req.status_code == 400

    # Approve package and let investor invest so notifications cover investors too
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=1000000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 1000000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )

    # Investors cannot request cooperative disbursements or submit milestones (403)
    inv_req = await async_client.post(
        "/disbursements/request",
        headers=inv_hdrs,
        json={"package_id": pkg_id},
    )
    assert inv_req.status_code == 403

    inv_ms = await async_client.post(
        "/disbursements/milestones",
        headers=inv_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Unauthorized",
            "description": "Investors should not submit milestones.",
        },
    )
    assert inv_ms.status_code == 403

    # Submitting a milestone BEFORE T1 is disbursed is blocked (T1 is automatic)
    early_ms = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Early milestone",
            "description": "Trying to submit before T1 is released.",
        },
    )
    assert early_ms.status_code == 400

    # 1. Cooperative requests Tranche 1 -> AUTOMATICALLY DISBURSED (400,000 NGN = 240k + 160k)
    t1_res = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id, "notes": "Kickoff land preparation"},
    )
    assert t1_res.status_code == 201, t1_res.text
    t1_body = t1_res.json()
    assert t1_body["auto_disbursed"] is True
    assert t1_body["tranche_number"] == 1
    assert t1_body["tranche_amount"] == 400000.0
    assert t1_body["disbursement_status"] == "DISBURSED"
    assert len(t1_body["disbursement_ids"]) == 2
    assert t1_body["tranches"][0]["passed"] is True
    assert t1_body["tranches"][1]["is_current"] is True

    # Verify T1 auto-created ONGOING settlements for both farmers
    t1_settlements = (
        await db_session.execute(
            select(Settlement).where(Settlement.package_id == uuid.UUID(pkg_id))
        )
    ).scalars().all()
    assert len(t1_settlements) == 2
    assert sum(float(s.amount_settled) for s in t1_settlements) == 400000.0

    # 2. Requesting Tranche 2 WITHOUT a milestone is blocked
    t2_no_ms = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t2_no_ms.status_code == 400
    assert "milestone" in t2_no_ms.json()["detail"].lower()

    # 3. Cooperative submits Milestone for Tranche 2 with evidence file
    ms2_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Land Prep & Input Delivery Complete",
            "description": "All 2 farms cleared, ploughed, and fertilizer receipts uploaded.",
        },
        files={
            "evidence": (
                "land_prep_receipt.pdf",
                b"%PDF-1.4 receipt evidence",
                "application/pdf",
            )
        },
    )
    assert ms2_res.status_code == 201, ms2_res.text
    ms2_id = ms2_res.json()["id"]
    assert ms2_res.json()["tranche_number"] == 2
    assert ms2_res.json()["tranche_amount"] == 350000.0
    assert ms2_res.json()["status"] == "PENDING"
    assert len(ms2_res.json()["evidence"]) == 1
    assert len(ms2_res.json()["required_conditions"]) > 0

    # Cooperative still cannot request T2 while milestone is PENDING
    t2_pending_ms = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t2_pending_ms.status_code == 400
    assert "pending admin review" in t2_pending_ms.json()["detail"].lower()

    # Admin views pending milestones
    admin_ms_list = await async_client.get(
        "/disbursements/milestones",
        params={"status": "PENDING"},
        headers=admin_hdrs,
    )
    assert admin_ms_list.status_code == 200
    assert admin_ms_list.json()["total"] == 1
    assert admin_ms_list.json()["items"][0]["id"] == ms2_id

    # Admin CANNOT disburse before approving milestone
    premature_disb = await async_client.post(
        f"/disbursements/milestones/{ms2_id}/disburse",
        headers=admin_hdrs,
    )
    assert premature_disb.status_code == 400

    # 4. Admin rejects T2 milestone -> cooperative can resubmit
    reject_ms2 = await async_client.patch(
        f"/disbursements/milestones/{ms2_id}/review",
        headers=admin_hdrs,
        json={"approved": False, "note": "Please attach inspection report too."},
    )
    assert reject_ms2.status_code == 200, reject_ms2.text
    assert reject_ms2.json()["status"] == "REJECTED"

    # Admin still cannot disburse a rejected milestone
    disb_rejected = await async_client.post(
        f"/disbursements/milestones/{ms2_id}/disburse",
        headers=admin_hdrs,
    )
    assert disb_rejected.status_code == 400

    # Cooperative resubmits T2 milestone
    ms2_retry = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Land Prep + Field Inspection Report",
            "description": "Uploaded full supplier receipts and signed land inspection report.",
        },
        files={
            "evidence": (
                "inspection.png",
                b"\x89PNG\r\n\x1a\n mock image",
                "image/png",
            )
        },
    )
    assert ms2_retry.status_code == 201, ms2_retry.text
    ms2_approved_id = ms2_retry.json()["id"]

    # 5. Admin approves T2 milestone
    approve_ms2 = await async_client.patch(
        f"/disbursements/milestones/{ms2_approved_id}/review",
        headers=admin_hdrs,
        json={"approved": True, "note": "Verified land prep & receipts."},
    )
    assert approve_ms2.status_code == 200, approve_ms2.text
    assert approve_ms2.json()["status"] == "APPROVED"

    # Cooperative requests T2 disbursement (enters REVIEWING awaiting admin release)
    t2_req = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id, "notes": "Ready for planting tranche"},
    )
    assert t2_req.status_code == 201, t2_req.text
    assert t2_req.json()["auto_disbursed"] is False
    assert t2_req.json()["disbursement_status"] == "REVIEWING"
    assert t2_req.json()["tranche_number"] == 2
    assert t2_req.json()["milestone_id"] == ms2_approved_id

    # Admin disburses T2 funds based on approved milestone
    disb_t2 = await async_client.post(
        f"/disbursements/milestones/{ms2_approved_id}/disburse",
        headers=admin_hdrs,
        json={"notes": "T2 Planting funds wired"},
    )
    assert disb_t2.status_code == 200, disb_t2.text
    assert disb_t2.json()["total_disbursed_for_tranche"] == 350000.0
    assert disb_t2.json()["milestone"]["disbursed_at"] is not None
    assert disb_t2.json()["tranches"][0]["passed"] is True
    assert disb_t2.json()["tranches"][1]["passed"] is True
    assert disb_t2.json()["tranches"][2]["is_current"] is True

    # Double-disbursing the same approved milestone is blocked (409)
    dup_disb_t2 = await async_client.post(
        f"/disbursements/milestones/{ms2_approved_id}/disburse",
        headers=admin_hdrs,
    )
    assert dup_disb_t2.status_code == 409

    # 6. Fast-track T3 (250k) using approve + disburse_now=True
    for expected_tranche, expected_amt in ((3, 250000.0),):
        ms_res = await async_client.post(
            "/disbursements/milestones",
            headers=coop_hdrs,
            data={
                "package_id": pkg_id,
                "title": f"Tranche {expected_tranche} Milestone Complete",
                "description": f"Field inspection and photos verified for tranche {expected_tranche}.",
            },
        )
        assert ms_res.status_code == 201, ms_res.text
        assert ms_res.json()["tranche_number"] == expected_tranche
        assert ms_res.json()["tranche_amount"] == expected_amt

        rev_res = await async_client.patch(
            f"/disbursements/milestones/{ms_res.json()['id']}/review",
            headers=admin_hdrs,
            json={
                "approved": True,
                "note": f"Approved & disbursed T{expected_tranche}",
                "disburse_now": True,
            },
        )
        assert rev_res.status_code == 200, rev_res.text
        assert rev_res.json()["status"] == "APPROVED"
        assert rev_res.json()["disbursed_at"] is not None

    # 7. All 3 tranches (100% = 1,000,000 NGN) disbursed -> further request blocked (400)
    done_req = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert done_req.status_code == 400
    assert "already been disbursed" in done_req.json()["detail"].lower()

    metrics_res = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert metrics_res.status_code == 200
    assert metrics_res.json()["total_disbursed"] == 1000000.0


@pytest.mark.asyncio
async def test_admin_milestone_approval_router_flow(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    await create_user_in_db(
        db_session,
        email="admin.msq@collabfarm.com",
        role=UserRole.ADMIN,
        first_name="Chidi",
        last_name="Admin",
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.msq@collabfarm.com",
        role=UserRole.COOPERATIVE,
        first_name="Zainab",
        last_name="Coop",
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Benue Soybeans Coop",
        account_number="0099887766",
        bank_name="GTBank",
        account_name="Benue Soybeans Cooperative",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.msq@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Suleiman Musa", nin="33333333333"
    )

    admin_hdrs = await login_headers(async_client, "admin.msq@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.msq@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.msq@collabfarm.com")

    # Setup approved package, fund via investor investment, and auto-disburse T1
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer.id, title="Benue Soybeans Package", fund_amount=500000.0),
    )
    pkg_id = pkg_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=500000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    inv_invest = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert inv_invest.status_code == 201, inv_invest.text

    t1_res = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t1_res.status_code == 201, t1_res.text

    # Cooperative submits Tranche 2 milestone -> next disbursement automatically requested!
    ms_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Planting Phase Evidence",
            "description": "Seeds delivered and planted across all plots.",
        },
        files={"evidence": ("planting.jpg", b"\xff\xd8\xff mock jpg", "image/jpeg")},
    )
    assert ms_res.status_code == 201, ms_res.text
    ms_id = ms_res.json()["id"]
    assert ms_res.json()["disbursement_requested"] is True
    assert len(ms_res.json()["disbursement_ids"]) == 1

    # Non-admins cannot access /admin/milestones endpoints (403)
    for hdrs in (coop_hdrs, inv_hdrs):
        assert (await async_client.get("/admin/milestones/pending", headers=hdrs)).status_code == 403
        assert (
            await async_client.patch(
                f"/admin/milestones/{ms_id}/review",
                headers=hdrs,
                json={"approved": True},
            )
        ).status_code == 403
        assert (
            await async_client.post(f"/admin/milestones/{ms_id}/disburse", headers=hdrs)
        ).status_code == 403

    # Admin inspects pending queue and detail
    pending_res = await async_client.get("/admin/milestones/pending", headers=admin_hdrs)
    assert pending_res.status_code == 200, pending_res.text
    assert pending_res.json()["total"] == 1
    assert pending_res.json()["total_pages"] == 1
    item = pending_res.json()["items"][0]
    assert item["id"] == ms_id
    assert item["is_approved"] is False
    assert item["is_disbursed"] is False
    assert item["submitted_by_name"] == "Zainab Coop"

    detail_res = await async_client.get(f"/admin/milestones/{ms_id}", headers=admin_hdrs)
    assert detail_res.status_code == 200
    assert detail_res.json()["tranche_number"] == 2
    assert len(detail_res.json()["evidence"]) == 1

    # Validation: rejecting without a note -> 422; rejecting with disburse_now=True -> 422
    assert (
        await async_client.patch(
            f"/admin/milestones/{ms_id}/review",
            headers=admin_hdrs,
            json={"approved": False},
        )
    ).status_code == 422
    assert (
        await async_client.patch(
            f"/admin/milestones/{ms_id}/review",
            headers=admin_hdrs,
            json={"approved": False, "note": "Missing receipt", "disburse_now": True},
        )
    ).status_code == 422

    # Admin rejects with note -> removed from pending queue, auto-requested disbursement rejected, disburse blocked (400)
    rej_res = await async_client.patch(
        f"/admin/milestones/{ms_id}/review",
        headers=admin_hdrs,
        json={"approved": False, "note": "Need GPS coordinates on photos"},
    )
    assert rej_res.status_code == 200
    assert rej_res.json()["status"] == "REJECTED"
    assert rej_res.json()["is_approved"] is False
    assert rej_res.json()["disbursement_requested"] is False
    assert rej_res.json()["reviewed_by_name"] == "Chidi Admin"
    assert (await async_client.get("/admin/milestones/pending", headers=admin_hdrs)).json()["total"] == 0
    assert (
        await async_client.post(f"/admin/milestones/{ms_id}/disburse", headers=admin_hdrs)
    ).status_code == 400

    # Cooperative updates the rejected milestone in-place -> resets to PENDING & auto-requests disbursement!
    ms_updated = await async_client.patch(
        f"/disbursements/milestones/{ms_id}",
        headers=coop_hdrs,
        data={
            "title": "Planting Phase Evidence (GPS Verified)",
            "description": "Updated photos with GPS tags and signed delivery note.",
        },
        files={"evidence": ("gps_photo.png", b"\x89PNG\r\n\x1a\n mock gps", "image/png")},
    )
    assert ms_updated.status_code == 200, ms_updated.text
    assert ms_updated.json()["id"] == ms_id
    assert ms_updated.json()["status"] == "PENDING"
    assert ms_updated.json()["disbursement_requested"] is True
    assert len(ms_updated.json()["evidence"]) == 2
    assert len(ms_updated.json()["disbursement_ids"]) == 1

    # Admin verifies/approves -> then disburses next tranche directly (no separate coop request needed)
    approve_res = await async_client.patch(
        f"/admin/milestones/{ms_id}/review",
        headers=admin_hdrs,
        json={"approved": True, "note": "GPS and receipts verified"},
    )
    assert approve_res.status_code == 200, approve_res.text
    assert approve_res.json()["status"] == "APPROVED"
    assert approve_res.json()["is_approved"] is True
    assert approve_res.json()["is_disbursed"] is False

    # Updating an already-approved milestone is blocked (409)
    assert (
        await async_client.patch(
            f"/disbursements/milestones/{ms_id}",
            headers=coop_hdrs,
            data={"title": "Late Edit Attempt"},
        )
    ).status_code == 409

    disburse_res = await async_client.post(
        f"/admin/milestones/{ms_id}/disburse",
        headers=admin_hdrs,
        json={"notes": "Released T2 via bank transfer"},
    )
    assert disburse_res.status_code == 200, disburse_res.text
    assert disburse_res.json()["milestone"]["is_disbursed"] is True
    assert disburse_res.json()["total_disbursed_for_tranche"] == 175000.0
    assert disburse_res.json()["tranches"][1]["passed"] is True
    assert disburse_res.json()["tranches"][2]["is_current"] is True


@pytest.mark.asyncio
async def test_admin_disbursement_wallet_and_paystack_payout_flow(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
    paystack_payouts: list,
):
    await create_user_in_db(
        db_session, email="admin.wlt@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.wlt@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Plateau Potato Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Plateau Potato Coop Ltd",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.wlt@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Danjuma Pam", nin="44444444444"
    )

    admin_hdrs = await login_headers(async_client, "admin.wlt@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.wlt@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.wlt@collabfarm.com")

    # 1. Non-admins cannot access admin disbursement wallet (403)
    assert (
        await async_client.get("/admin/disbursements/wallet/overview", headers=coop_hdrs)
    ).status_code == 403
    assert (
        await async_client.get("/admin/disbursements/wallet/overview", headers=inv_hdrs)
    ).status_code == 403

    # 2. Admin wallet starts empty (0 NGN) before any investor invests
    empty_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert empty_ov.status_code == 200, empty_ov.text
    assert empty_ov.json()["available_balance"] == 0.0
    assert empty_ov.json()["total_funded"] == 0.0
    assert empty_ov.json()["total_disbursed"] == 0.0

    # Create & approve 1,000,000 NGN package
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Plateau Potato Package",
            fund_amount=1000000.0,
            minimum_funding_target=500000.0,
            maximum_investment=1000000.0,
            farmers=[{"farmer_id": str(farmer.id), "allocated_amount": 1000000.0}],
        ),
    )
    pkg_id = pkg_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # Disbursing T1 before any investor invests is blocked (insufficient admin wallet balance)
    no_funds_t1 = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert no_funds_t1.status_code == 400
    assert "insufficient disbursement wallet balance" in no_funds_t1.json()["detail"].lower()

    # 3. Investor invests 1,000,000 NGN -> funds Admin Disbursement Wallet automatically
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=1000000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    inv_res = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 1000000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert inv_res.status_code == 201, inv_res.text

    funded_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert funded_ov.status_code == 200
    assert funded_ov.json()["total_funded"] == 1000000.0
    assert funded_ov.json()["available_balance"] == 1000000.0

    # 4. Cooperative gets Tranche 1 (40% = 400,000 NGN) via Paystack to onboarding account
    t1_res = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t1_res.status_code == 201, t1_res.text
    assert t1_res.json()["recipient_account_number"] == "0123456789"
    assert t1_res.json()["recipient_bank_name"] == "Access Bank"
    assert t1_res.json()["paystack_reference"].startswith("TRF_MOCK_")
    assert t1_res.json()["wallet_new_balance"] == 600000.0
    assert len(paystack_payouts) == 0  # Mock payout bypasses live Paystack transfer & resolve-account

    # 5. Cooperative submits T2 milestone -> Admin approves -> Payout preview auto-fills onboarding account & T2 amount
    ms2_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "T2 Planting Completed",
            "description": "Land prepared and potato tubers planted across all hectares.",
        },
    )
    assert ms2_res.status_code == 201
    ms2_id = ms2_res.json()["id"]

    # Payout preview before approval shows can_disburse=False
    preview_before = await async_client.get(
        f"/admin/disbursements/wallet/payout-preview/{ms2_id}", headers=admin_hdrs
    )
    assert preview_before.status_code == 200, preview_before.text
    assert preview_before.json()["can_disburse"] is False
    assert preview_before.json()["payout_details"]["account_number"] == "0123456789"
    assert preview_before.json()["payout_details"]["bank_name"] == "Access Bank"
    assert preview_before.json()["payout_details"]["bank_code"] == "044"
    assert preview_before.json()["payout_details"]["tranche_amount"] == 350000.0

    # Admin approves milestone -> payout_details automatically ready on milestone AND payout-preview
    approve_ms2 = await async_client.patch(
        f"/admin/milestones/{ms2_id}/review",
        headers=admin_hdrs,
        json={"approved": True, "note": "Verified planting receipts"},
    )
    assert approve_ms2.status_code == 200
    assert approve_ms2.json()["payout_details"]["account_number"] == "0123456789"
    assert approve_ms2.json()["payout_details"]["bank_code"] == "044"
    assert approve_ms2.json()["payout_details"]["tranche_amount"] == 350000.0
    assert approve_ms2.json()["payout_details"]["ready_for_payout"] is True

    preview_ready = await async_client.get(
        f"/admin/disbursements/wallet/payout-preview/{ms2_id}", headers=admin_hdrs
    )
    assert preview_ready.status_code == 200
    assert preview_ready.json()["can_disburse"] is True
    assert preview_ready.json()["has_sufficient_balance"] is True
    assert preview_ready.json()["wallet_available_balance"] == 600000.0

    # Overview counts the approved milestone waiting for payout
    pre_disb_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert pre_disb_ov.json()["approved_milestones_ready_count"] == 1
    assert pre_disb_ov.json()["approved_milestones_ready_amount"] == 350000.0

    # 6. Admin disburses from Admin Disbursement Wallet -> triggers Paystack withdrawal transfer
    disb_res = await async_client.post(
        f"/admin/disbursements/wallet/disburse/{ms2_id}",
        headers=admin_hdrs,
        json={"notes": "T2 planting payout"},
    )
    assert disb_res.status_code == 200, disb_res.text
    disb_body = disb_res.json()
    assert disb_body["total_disbursed_for_tranche"] == 350000.0
    assert disb_body["paystack_reference"].startswith("TRF_MOCK_")
    assert disb_body["transfer_status"] == "success"
    assert disb_body["recipient_account_number"] == "0123456789"
    assert disb_body["recipient_bank_name"] == "Access Bank"
    assert disb_body["wallet_new_balance"] == 250000.0
    assert len(paystack_payouts) == 0  # Mock payout bypasses live Paystack transfer & resolve-account

    # 7. Admin Wallet Overview & Transactions reflect inflows and Paystack outflows
    post_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert post_ov.json()["total_funded"] == 1000000.0
    assert post_ov.json()["total_disbursed"] == 750000.0
    assert post_ov.json()["available_balance"] == 250000.0
    assert post_ov.json()["approved_milestones_ready_count"] == 0

    txs_res = await async_client.get(
        "/admin/disbursements/wallet/transactions", headers=admin_hdrs
    )
    assert txs_res.status_code == 200, txs_res.text
    txs = txs_res.json()
    assert len(txs) == 3  # 1 investment credit + 2 disbursement debits
    assert any(t["type"] == "Investment" and t["direction"] == "credit" and t["amount"] == 1000000.0 for t in txs)
    disb_txs = [t for t in txs if t["type"] == "Disbursement"]
    assert len(disb_txs) == 2
    assert all(t["direction"] == "debit" and t["account_number"] == "0123456789" for t in disb_txs)


@pytest.mark.asyncio
async def test_admin_dashboard_endpoints_end_to_end(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.complaint_model import Complaint, ComplaintCategory, ComplaintStatus
    from app.models.farmer_model import FarmerVerificationStatus

    await create_user_in_db(
        db_session,
        email="admin.dash@collabfarm.com",
        role=UserRole.ADMIN,
        first_name="Admin",
        last_name="Root",
    )
    coop_approved = await create_user_in_db(
        db_session,
        email="coop.ok@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop_approved.id,
        cooperative_name="Kaduna Verified Coop",
        account_number="0123456789",
        bank_name="Access Bank",
    )
    await create_user_in_db(
        db_session,
        email="coop.pending@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.PENDING,
    )
    inv_approved = await create_user_in_db(
        db_session,
        email="inv.ok@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_user_in_db(
        db_session,
        email="inv.pending@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.PENDING,
    )

    farmer_approved = await create_farmer_in_db(
        db_session, cooperative_id=coop_approved.id, full_name="Ibrahim Approved", nin="55555555551"
    )
    farmer_pending = await create_farmer_in_db(
        db_session, cooperative_id=coop_approved.id, full_name="Aisha Pending", nin="55555555552"
    )
    farmer_pending.verification_status = FarmerVerificationStatus.PENDING
    await db_session.commit()

    admin_hdrs = await login_headers(async_client, "admin.dash@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.ok@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.ok@collabfarm.com")

    # Non-admins cannot access admin dashboard endpoints (403)
    assert (await async_client.get("/admin/dashboard/overview", headers=coop_hdrs)).status_code == 403
    assert (await async_client.get("/admin/audit-logs", headers=inv_hdrs)).status_code == 403
    assert (await async_client.get("/admin/reports", headers=inv_hdrs)).status_code == 403

    # Create 2 packages: 1 stays PENDING_ADMIN (in review), 1 gets APPROVED + funded + T1 disbursed
    pkg_pending = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(farmer_approved.id, title="Pending Cassava Package"),
    )
    assert pkg_pending.status_code == 201

    pkg_active = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_approved.id,
            title="Active Maize Package",
            fund_amount=1000000.0,
            minimum_funding_target=500000.0,
            maximum_investment=1000000.0,
            farmers=[{"farmer_id": str(farmer_approved.id), "allocated_amount": 1000000.0}],
        ),
    )
    assert pkg_active.status_code == 201
    active_pkg_id = pkg_active.json()["id"]

    # Approve active package (writes an AuditLog entry!)
    assert (
        await async_client.patch(
            f"/admin/packages/{active_pkg_id}/review",
            headers=admin_hdrs,
            json={"action": "APPROVE"},
        )
    ).status_code == 200

    # Investor invests 1,000,000 NGN & cooperative triggers T1 (300,000 NGN) + submits T2 milestone
    db_session.add(
        Wallet(
            user_id=inv_approved.id,
            available_balance=1000000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    assert (
        await async_client.post(
            f"/investments/{active_pkg_id}",
            headers=inv_hdrs,
            json={"amount": 1000000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
        )
    ).status_code == 201
    assert (
        await async_client.post(
            "/disbursements/request",
            headers=coop_hdrs,
            json={"package_id": active_pkg_id},
        )
    ).status_code == 201
    assert (
        await async_client.post(
            "/disbursements/milestones",
            headers=coop_hdrs,
            data={
                "package_id": active_pkg_id,
                "title": "Planting Done",
                "description": "Seeds planted across full acreage.",
            },
        )
    ).status_code == 201

    # Seed an escalated complaint (counts in both open_complaints & open_risk_cases)
    db_session.add(
        Complaint(
            submitted_by_id=inv_approved.id,
            package_id=uuid.UUID(active_pkg_id),
            subject="Delayed field report",
            category=ComplaintCategory.DELIVERY,
            description="Field photos overdue by 10 days.",
            acknowledgment_accepted=True,
            status=ComplaintStatus.ESCALATED,
        )
    )
    await db_session.commit()

    # 1. Platform Overview endpoint
    ov_res = await async_client.get("/admin/dashboard/overview", headers=admin_hdrs)
    assert ov_res.status_code == 200, ov_res.text
    ov = ov_res.json()

    assert ov["admin"]["email"] == "admin.dash@collabfarm.com"
    assert ov["metrics"]["registered_users"] == 5
    assert ov["metrics"]["verified_cooperatives"] == 1
    assert ov["metrics"]["total_cooperatives"] == 2
    assert ov["metrics"]["verified_investors"] == 1
    assert ov["metrics"]["total_investors"] == 2
    assert ov["metrics"]["verified_packages"] == 1
    assert ov["metrics"]["total_packages"] == 2

    # 2. Work Queue (all 8 cards)
    wq = ov["work_queue"]
    assert len(wq["cards"]) == 8
    assert wq["users_awaiting_verification"] == 2  # 1 pending investor + 1 pending farmer
    assert wq["cooperatives_awaiting_review"] == 1
    assert wq["applications_to_review"] == 1
    assert wq["milestones_awaiting_approval"] == 1
    assert wq["open_risk_cases"] == 1
    assert wq["open_complaints"] == 1

    # Standalone work-queue endpoint matches
    wq_res = await async_client.get("/admin/dashboard/work-queue", headers=admin_hdrs)
    assert wq_res.status_code == 200
    assert wq_res.json()["applications_to_review"] == 1

    # 3. Funding Pipeline (donut + Invested/Disbursed/Reconciled bars)
    fp = ov["funding_pipeline"]
    assert fp["total_packages"] == 2
    assert fp["in_review"] == 1
    assert fp["approved_or_open"] == 1
    assert fp["invested_amount"] == 1000000.0
    assert fp["disbursed_amount"] == 400000.0
    assert fp["disbursed_percentage"] == 40.0
    assert fp["invested_percentage"] == 100.0
    assert len(fp["bars"]) == 3

    fp_res = await async_client.get("/admin/dashboard/funding-pipeline", headers=admin_hdrs)
    assert fp_res.status_code == 200
    assert fp_res.json()["disbursed_percentage"] == 40.0

    # 4. Recent Activity & Audit Logs
    assert len(ov["recent_activity"]) >= 1
    assert any(item["category"] == "Package" for item in ov["recent_activity"])

    audit_res = await async_client.get(
        "/admin/audit-logs", params={"category": "Package"}, headers=admin_hdrs
    )
    assert audit_res.status_code == 200, audit_res.text
    assert audit_res.json()["total"] >= 1
    assert audit_res.json()["items"][0]["actor_email"] == "admin.dash@collabfarm.com"

    # 5. Users Awaiting Verification & Open Risk Cases queue endpoints
    pending_users_res = await async_client.get(
        "/admin/dashboard/users-awaiting-verification", headers=admin_hdrs
    )
    assert pending_users_res.status_code == 200
    assert pending_users_res.json()["total"] == 2
    assert {i["entity_type"] for i in pending_users_res.json()["items"]} == {"investor", "farmer"}

    risk_res = await async_client.get(
        "/admin/dashboard/risk-cases", headers=admin_hdrs
    )
    assert risk_res.status_code == 200
    assert risk_res.json()["total"] == 1
    assert risk_res.json()["items"][0]["case_type"] == "escalated_complaint"

    # 6. Reports (JSON & CSV export)
    report_json = await async_client.get("/admin/reports", headers=admin_hdrs)
    assert report_json.status_code == 200, report_json.text
    assert report_json.json()["financials"]["total_invested"] == 1000000.0
    assert report_json.json()["financials"]["total_disbursed"] == 400000.0

    report_csv = await async_client.get(
        "/admin/reports", params={"format": "csv"}, headers=admin_hdrs
    )
    assert report_csv.status_code == 200
    assert "text/csv" in report_csv.headers["content-type"]
    assert "total_invested,1000000.0" in report_csv.text

    # 7. Admin all-investors endpoint under Admin Investor Verification
    assert (await async_client.get("/admin/investors", headers=inv_hdrs)).status_code == 403
    all_investors = await async_client.get("/admin/investors", headers=admin_hdrs)
    assert all_investors.status_code == 200, all_investors.text
    assert all_investors.json()["total"] == 2
    assert {i["email"] for i in all_investors.json()["items"]} == {
        "inv.ok@collabfarm.com",
        "inv.pending@collabfarm.com",
    }
    approved_only = await async_client.get(
        "/admin/investors",
        params={"verification_status": "approved"},
        headers=admin_hdrs,
    )
    assert approved_only.status_code == 200
    assert approved_only.json()["total"] == 1
    assert approved_only.json()["items"][0]["email"] == "inv.ok@collabfarm.com"

    # 8. Admin all-cooperatives endpoint under Admin Cooperative Verification
    assert (await async_client.get("/admin/cooperatives", headers=coop_hdrs)).status_code == 403
    all_coops = await async_client.get("/admin/cooperatives", headers=admin_hdrs)
    assert all_coops.status_code == 200, all_coops.text
    assert all_coops.json()["total"] == 2
    assert {c["email"] for c in all_coops.json()["items"]} == {
        "coop.ok@collabfarm.com",
        "coop.pending@collabfarm.com",
    }
    search_coops = await async_client.get(
        "/admin/cooperatives",
        params={"search": "Kaduna Verified", "verification_status": "approved"},
        headers=admin_hdrs,
    )
    assert search_coops.status_code == 200
    assert search_coops.json()["total"] == 1
    assert search_coops.json()["items"][0]["email"] == "coop.ok@collabfarm.com"


@pytest.mark.asyncio
async def test_multi_farmer_tranche_disbursements_only_no_total_amount_rows(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.wallet_model import Wallet

    await create_user_in_db(
        db_session, email="admin.trch@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.trch@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Multi Farmer Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Multi Farmer Coop Account",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.trch@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer_a = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Farmer Alpha", nin="11111111112"
    )
    farmer_b = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Farmer Beta", nin="22222222223"
    )

    admin_hdrs = await login_headers(async_client, "admin.trch@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.trch@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.trch@collabfarm.com")

    # 1. Create 1,000,000 NGN Crop Farming package (30/30/20/20) with 600k for Alpha, 400k for Beta
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_a.id,
            title="Multi Farmer Maize Package",
            fund_amount=1000000.0,
            minimum_funding_target=500000.0,
            maximum_investment=1000000.0,
            farmers=[
                {"farmer_id": str(farmer_a.id), "allocated_amount": 600000.0},
                {"farmer_id": str(farmer_b.id), "allocated_amount": 400000.0},
            ],
        ),
    )
    assert pkg_res.status_code == 201, pkg_res.text
    pkg_id = pkg_res.json()["id"]

    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # Seed investor wallet & fund full package
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=1000000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    inv_res = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={"amount": 1000000.0, "accepted_terms": True, "accepted_risk_disclosure": True},
    )
    assert inv_res.status_code == 201, inv_res.text

    # Before any tranche is requested: ZERO disbursements & ZERO metrics (no 600k/400k/1M full-total rows)
    empty_list = await async_client.get("/disbursements", headers=coop_hdrs)
    assert empty_list.status_code == 200
    assert empty_list.json()["total"] == 0
    assert empty_list.json()["items"] == []

    empty_metrics = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert empty_metrics.status_code == 200
    assert empty_metrics.json()["total_disbursed"] == 0.0
    assert empty_metrics.json()["pending_disbursement_amount"] == 0.0
    assert empty_metrics.json()["pending_disbursement_count"] == 0
    assert empty_metrics.json()["total_disbursements_count"] == 0

    # 2. Request Tranche 1 (40% = 400,000 NGN): Alpha gets 240,000, Beta gets 160,000
    t1_res = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t1_res.status_code == 201, t1_res.text
    assert t1_res.json()["tranche_amount"] == 400000.0
    assert len(t1_res.json()["disbursement_ids"]) == 2

    t1_list = await async_client.get("/disbursements", headers=coop_hdrs)
    assert t1_list.status_code == 200
    assert t1_list.json()["total"] == 1
    pkg_row = t1_list.json()["items"][0]
    assert pkg_row["amount"] == 400000.0
    assert pkg_row["current_amount_disbursed"] == 400000.0
    assert pkg_row["transactions_count"] == 2
    by_farmer = {f["farmer_name"]: f for f in pkg_row["farmers"]}
    assert by_farmer["Farmer Alpha"]["disbursed_amount"] == 240000.0
    assert by_farmer["Farmer Beta"]["disbursed_amount"] == 160000.0

    # Detail view exposes individual tranche transactions for each farmer
    t1_detail = await async_client.get(
        f"/disbursements/{pkg_row['id']}", headers=coop_hdrs
    )
    assert t1_detail.status_code == 200, t1_detail.text
    assert t1_detail.json()["amount"] == 400000.0
    assert len(t1_detail.json()["transactions"]) == 2
    tx_by_farmer = {
        tx["farmer_name"]: tx for tx in t1_detail.json()["transactions"]
    }
    assert tx_by_farmer["Farmer Alpha"]["amount"] == 240000.0
    assert tx_by_farmer["Farmer Alpha"]["tranche_number"] == 1
    assert tx_by_farmer["Farmer Beta"]["amount"] == 160000.0
    assert tx_by_farmer["Farmer Beta"]["tranche_number"] == 1

    t1_metrics = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert t1_metrics.json()["total_disbursed"] == 400000.0
    assert t1_metrics.json()["pending_disbursement_amount"] == 0.0
    assert t1_metrics.json()["total_disbursements_count"] == 1

    # 3. Submit Tranche 2 milestone (35% = 350,000 NGN) -> auto-requests 210k (Alpha) + 140k (Beta) as REVIEWING
    ms2_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Planting Done",
            "description": "Planting completed for both farmers.",
        },
    )
    assert ms2_res.status_code == 201, ms2_res.text
    ms2_id = ms2_res.json()["id"]
    assert len(ms2_res.json()["disbursement_ids"]) == 2

    t2_pending_metrics = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert t2_pending_metrics.json()["total_disbursed"] == 400000.0
    assert t2_pending_metrics.json()["pending_disbursement_amount"] == 350000.0
    assert t2_pending_metrics.json()["pending_disbursement_count"] == 1
    assert t2_pending_metrics.json()["total_disbursements_count"] == 1

    # 4. Admin approves & disburses Tranche 2 -> total disbursed becomes 750k, pending becomes 0, list stays 1 grouped row
    await async_client.patch(
        f"/admin/milestones/{ms2_id}/review",
        headers=admin_hdrs,
        json={"approved": True, "disburse_now": True},
    )
    post_t2_metrics = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert post_t2_metrics.json()["total_disbursed"] == 750000.0
    assert post_t2_metrics.json()["pending_disbursement_amount"] == 0.0
    assert post_t2_metrics.json()["pending_disbursement_count"] == 0
    assert post_t2_metrics.json()["total_disbursements_count"] == 1

    post_t2_detail = await async_client.get(
        f"/disbursements/{pkg_row['id']}", headers=coop_hdrs
    )
    assert post_t2_detail.json()["amount"] == 750000.0
    assert len(post_t2_detail.json()["transactions"]) == 4

    # Farmer investments endpoint shows individual farmer tranche amounts (240k & 210k), NOT 1,000,000 package total
    alpha_invs = await async_client.get(
        f"/farmers/{farmer_a.id}/investments", headers=coop_hdrs
    )
    assert alpha_invs.status_code == 200, alpha_invs.text
    assert len(alpha_invs.json()) == 2
    assert {inv["loan_amount"] for inv in alpha_invs.json()} == {240000.0, 210000.0}

    # 5. Legacy non-tranche (tranche_number=None) DB row cannot be disbursed (400) & is excluded from listings/metrics
    legacy_row = Disbursement(
        package_id=uuid.UUID(pkg_id),
        cooperative_id=coop.id,
        farmer_id=farmer_a.id,
        recorded_by_id=coop.id,
        tranche_number=None,
        amount=600000.0,
        transaction_reference="DSB-LEGACY-FULL",
        status=DisbursementStatus.PENDING,
        notes="Legacy full-allocation row",
    )
    db_session.add(legacy_row)
    await db_session.commit()

    legacy_patch = await async_client.patch(
        f"/disbursements/{legacy_row.id}/status",
        headers=admin_hdrs,
        json={"status": "DISBURSED"},
    )
    assert legacy_patch.status_code == 400
    assert "tranche" in legacy_patch.json()["detail"].lower()

    after_legacy_list = await async_client.get("/disbursements", headers=coop_hdrs)
    assert after_legacy_list.json()["total"] == 1
    assert after_legacy_list.json()["items"][0]["amount"] == 750000.0
    after_legacy_metrics = await async_client.get("/disbursements/metrics", headers=coop_hdrs)
    assert after_legacy_metrics.json()["pending_disbursement_amount"] == 0.0
    assert after_legacy_metrics.json()["total_disbursements_count"] == 1


@pytest.mark.asyncio
async def test_investment_settlements_admin_cooperative_and_wallet_sync(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.wallet_model import Wallet

    await create_user_in_db(
        db_session, email="admin.invstl@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.invstl@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Benue Harvest Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Benue Harvest Coop Account",
    )
    inv1 = await create_user_in_db(
        db_session,
        email="inv1.stl@collabfarm.com",
        role=UserRole.INVESTOR,
        first_name="Ada",
        last_name="Okafor",
        verification_status=VerificationStatus.APPROVED,
    )
    inv2 = await create_user_in_db(
        db_session,
        email="inv2.stl@collabfarm.com",
        role=UserRole.INVESTOR,
        first_name="Chidi",
        last_name="Eze",
        verification_status=VerificationStatus.APPROVED,
    )
    farmer_a = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Musa Bello", nin="55555555551"
    )
    farmer_b = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Amina Sule", nin="55555555552"
    )

    admin_hdrs = await login_headers(async_client, "admin.invstl@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.invstl@collabfarm.com")
    inv1_hdrs = await login_headers(async_client, "inv1.stl@collabfarm.com")
    inv2_hdrs = await login_headers(async_client, "inv2.stl@collabfarm.com")

    # 1. Create 1,000,000 NGN package (20% expected ROI, 5% of profit to cooperative -> 19% net investor ROI)
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_a.id,
            title="Benue Yam Settlement Package",
            package_type="GROWTH",
            fund_amount=1000000.0,
            expected_roi=20.0,
            cooperative_share=5.0,
            minimum_funding_target=400000.0,
            maximum_investment=1000000.0,
            farmers=[
                {"farmer_id": str(farmer_a.id), "allocated_amount": 600000.0},
                {"farmer_id": str(farmer_b.id), "allocated_amount": 400000.0},
            ],
        ),
    )
    assert pkg_res.status_code == 201, pkg_res.text
    pkg_id = pkg_res.json()["id"]

    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )

    # Seed wallets & invest: Inv1 invests 1,000,000 NGN into Package 1
    db_session.add_all(
        [
            Wallet(
                user_id=inv1.id,
                available_balance=1000000.0,
                locked_funds=0.0,
                actively_distributed=0.0,
            ),
            Wallet(
                user_id=inv2.id,
                available_balance=500000.0,
                locked_funds=0.0,
                actively_distributed=0.0,
            ),
        ]
    )
    await db_session.commit()

    r1 = await async_client.post(
        f"/investments/{pkg_id}", headers=inv1_hdrs, json={"amount": 1000000.0, "accepted_terms": True, "accepted_risk_disclosure": True}
    )
    assert r1.status_code == 201, r1.text
    inv1_id = r1.json()["id"]

    # Also create & fund a second 500,000 NGN package by Inv2 to test multi-investment listing & selection
    pkg2_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_b.id,
            title="Benue Cassava Package",
            fund_amount=500000.0,
            expected_roi=20.0,
            cooperative_share=5.0,
            farmers=[{"farmer_id": str(farmer_b.id), "allocated_amount": 500000.0}],
        ),
    )
    assert pkg2_res.status_code == 201, pkg2_res.text
    pkg2_id = pkg2_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg2_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    r2 = await async_client.post(
        f"/investments/{pkg2_id}", headers=inv2_hdrs, json={"amount": 500000.0, "accepted_terms": True, "accepted_risk_disclosure": True}
    )
    assert r2.status_code == 201, r2.text
    inv2_id = r2.json()["id"]

    # 2. Request Tranche 1 on Package 1 (40% = 400,000 NGN -> Musa 240k, Amina 160k)
    #    Admin wallet drops from 1,500,000 -> 1,100,000
    t1_res = await async_client.post(
        "/disbursements/request",
        headers=coop_hdrs,
        json={"package_id": pkg_id},
    )
    assert t1_res.status_code == 201, t1_res.text
    assert t1_res.json()["wallet_new_balance"] == 1100000.0

    # 3. Cooperative views /settlements/investments -> sees both investors, packages, farmers_count, net amounts (coop share removed), reference
    coop_list = await async_client.get("/settlements/investments", headers=coop_hdrs)
    assert coop_list.status_code == 200, coop_list.text
    assert coop_list.json()["total"] == 2
    by_inv_coop = {item["investment_id"]: item for item in coop_list.json()["items"]}
    assert by_inv_coop[inv1_id]["farmers_count"] == 2
    assert float(by_inv_coop[inv1_id]["amount_invested"]) == 1000000.0
    assert by_inv_coop[inv1_id]["cooperative_share_percentage"] == 5.0
    assert float(by_inv_coop[inv1_id]["cooperative_share_amount"]) == 10000.0
    assert by_inv_coop[inv1_id]["investor_roi_percentage"] == 19.0
    assert float(by_inv_coop[inv1_id]["interest_amount"]) == 190000.0
    assert float(by_inv_coop[inv1_id]["amount_to_be_settled"]) == 1190000.0
    assert by_inv_coop[inv1_id]["can_report_return"] is True
    assert by_inv_coop[inv1_id]["cooperative_returned"] is False

    # Cooperative detail shows farmer breakdown with individual amounts to settle (net of coop share)
    coop_detail = await async_client.get(
        f"/settlements/investments/{inv1_id}", headers=coop_hdrs
    )
    assert coop_detail.status_code == 200, coop_detail.text
    farmers_by_name = {f["farmer_name"]: f for f in coop_detail.json()["farmers"]}
    assert float(farmers_by_name["Musa Bello"]["disbursed_amount"]) == 240000.0
    assert float(farmers_by_name["Musa Bello"]["cooperative_share_amount"]) == 2400.0
    assert float(farmers_by_name["Musa Bello"]["interest_amount"]) == 45600.0
    assert float(farmers_by_name["Musa Bello"]["amount_to_be_settled"]) == 285600.0
    assert float(farmers_by_name["Amina Sule"]["disbursed_amount"]) == 160000.0
    assert float(farmers_by_name["Amina Sule"]["cooperative_share_amount"]) == 1600.0
    assert float(farmers_by_name["Amina Sule"]["interest_amount"]) == 30400.0
    assert float(farmers_by_name["Amina Sule"]["amount_to_be_settled"]) == 190400.0

    # 4. Cooperative reports settled funds back (keeps 5% of the 80,000 profit = 4,000; returns 476,000 to admin)
    ret_res = await async_client.patch(
        f"/settlements/investments/{inv1_id}/return",
        headers=coop_hdrs,
        json={"note": "Returned principal + net investor interest via transfer"},
    )
    assert ret_res.status_code == 200, ret_res.text
    ret_body = ret_res.json()
    assert ret_body["settlements_reported_count"] == 2
    assert float(ret_body["principal_returned"]) == 400000.0
    assert float(ret_body["cooperative_share_retained"]) == 4000.0
    assert float(ret_body["investor_interest_returned"]) == 76000.0
    assert float(ret_body["total_returned_to_admin"]) == 476000.0

    # 5. Admin checks /settlements/investments -> sees cooperative returned, awaiting verification
    admin_list_pre = await async_client.get("/settlements/investments", headers=admin_hdrs)
    assert admin_list_pre.status_code == 200
    admin_inv1_pre = next(
        i for i in admin_list_pre.json()["items"] if i["investment_id"] == inv1_id
    )
    assert admin_inv1_pre["cooperative_returned"] is True
    assert admin_inv1_pre["cooperative_return_verified"] is False
    assert admin_inv1_pre["can_verify_receipt"] is True
    assert admin_inv1_pre["can_pay_investor"] is False
    assert admin_inv1_pre["expected_settlement_date"] is not None

    # 6. Admin verifies cooperative return -> Admin Wallet automatically increases by +476,000 (1,100k -> 1,576k)
    verify_res = await async_client.patch(
        f"/settlements/investments/{inv1_id}/confirm-receipt",
        headers=admin_hdrs,
        json={"received": True, "note": "Verified cooperative deposit"},
    )
    assert verify_res.status_code == 200, verify_res.text
    verify_body = verify_res.json()
    assert verify_body["receipt_verified"] is True
    assert float(verify_body["amount_credited_to_admin_wallet"]) == 476000.0
    assert verify_body["admin_wallet_new_balance"] == 1576000.0

    admin_wallet_after_verify = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert admin_wallet_after_verify.json()["total_settlements_received"] == 476000.0
    assert admin_wallet_after_verify.json()["available_balance"] == 1576000.0

    # Admin detail now shows verified_payable_amount = 476,000 for Inv1 and can_pay_investor = True
    admin_detail = await async_client.get(
        f"/settlements/investments/{inv1_id}", headers=admin_hdrs
    )
    assert admin_detail.status_code == 200, admin_detail.text
    assert admin_detail.json()["cooperative_return_verified"] is True
    assert float(admin_detail.json()["verified_payable_amount"]) == 476000.0
    assert admin_detail.json()["can_pay_investor"] is True
    assert admin_detail.json()["admin_wallet_available_balance"] == 1576000.0
    assert len(admin_detail.json()["farmers"]) == 2

    # 7. Admin selects Investor 1's investment and pays out to Investor 1's wallet -> moves 476,000 from Admin Wallet to Inv1 Wallet
    pay_inv1 = await async_client.post(
        f"/settlements/investments/{inv1_id}/pay-investor", headers=admin_hdrs
    )
    assert pay_inv1.status_code == 200, pay_inv1.text
    p1 = pay_inv1.json()
    assert float(p1["principal_paid"]) == 400000.0
    assert float(p1["interest_paid"]) == 76000.0
    assert float(p1["total_credited"]) == 476000.0
    assert float(p1["investor_new_available_balance"]) == 476000.0
    assert p1["admin_wallet_new_balance"] == 1100000.0

    # Inv1 wallet shows 476,000 settled & withdrawable funds; duplicate pay blocked (409); Inv2 unaffected
    inv1_wallet = await async_client.get("/wallet/overview", headers=inv1_hdrs)
    assert float(inv1_wallet.json()["available_balance"]) == 476000.0
    assert float(inv1_wallet.json()["settled_funds"]) == 476000.0
    assert (
        await async_client.post(
            f"/settlements/investments/{inv1_id}/pay-investor", headers=admin_hdrs
        )
    ).status_code == 409

    inv2_wallet = await async_client.get("/wallet/overview", headers=inv2_hdrs)
    assert float(inv2_wallet.json()["available_balance"]) == 0.0
    assert inv2_id != inv1_id

    # Admin wallet overview & transactions reflect all inflows and outflows cleanly
    final_admin_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert final_admin_ov.json()["total_settlements_received"] == 476000.0
    assert final_admin_ov.json()["total_paid_to_investors"] == 476000.0
    assert final_admin_ov.json()["available_balance"] == 1100000.0

    final_txs = await async_client.get(
        "/admin/disbursements/wallet/transactions", headers=admin_hdrs
    )
    assert final_txs.status_code == 200
    txs_data = final_txs.json()
    tx_types = {t["type"] for t in txs_data}
    assert {"Investment", "Disbursement", "Settlement Return", "Investor Payout"}.issubset(
        tx_types
    )
    # Single consolidated transaction for each step (NOT split across farmers/tranches!)
    assert len([t for t in txs_data if t["type"] == "Investor Payout"]) == 1
    assert len([t for t in txs_data if t["type"] == "Settlement Return"]) == 1
    assert len([t for t in txs_data if t["type"] == "Disbursement"]) == 1

    # Main /settlements list is grouped by package (1 row showing total 476,000, NOT 2 rows per farmer/tranche!)
    grouped_stls = await async_client.get("/settlements", headers=admin_hdrs)
    assert grouped_stls.status_code == 200
    assert grouped_stls.json()["total"] == 1
    stl_row = grouped_stls.json()["items"][0]
    assert float(stl_row["amount_to_be_settled"]) == 476000.0
    assert float(stl_row["amount_invested"]) == 1000000.0
    assert stl_row["transactions_count"] == 2
    assert stl_row["investors_paid"] is True

    # Viewing /settlements/{id} exposes the individual tranche transactions (285.6k + 190.4k)
    grouped_stl_detail = await async_client.get(
        f"/settlements/{stl_row['id']}", headers=admin_hdrs
    )
    assert grouped_stl_detail.status_code == 200, grouped_stl_detail.text
    assert float(grouped_stl_detail.json()["amount_to_be_settled"]) == 476000.0
    assert len(grouped_stl_detail.json()["transactions"]) == 2

    # Investor wallet also received ONE single Return transaction for 476,000 (not 2 separate tranche payouts!)
    inv1_txs = await async_client.get("/wallet/transactions", headers=inv1_hdrs)
    return_txs = [t for t in inv1_txs.json() if t["type"] == "Return"]
    assert len(return_txs) == 1
    assert float(return_txs[0]["amount"]) == 476000.0


@pytest.mark.asyncio
async def test_patch_disbursement_status_disburses_all_sibling_rows_and_heals_partial_milestone(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from datetime import datetime, timezone
    from app.models.disbursement_model import DisbursementMilestone
    from app.models.wallet_model import Wallet

    await create_user_in_db(
        db_session, email="admin.heal@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.heal@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Heal Test Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Heal Test Coop Account",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.heal@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer_a = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Farmer One", nin="66666666661"
    )
    farmer_b = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Farmer Two", nin="66666666662"
    )

    admin_hdrs = await login_headers(async_client, "admin.heal@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.heal@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.heal@collabfarm.com")

    # 1. Create 100,000 NGN package (2 farmers: 50k each), approve & fund
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer_a.id,
            title="New Farm Package",
            fund_amount=100000.0,
            minimum_funding_target=50000.0,
            maximum_investment=100000.0,
            minimum_investment=50000.0,
            farmers=[
                {"farmer_id": str(farmer_a.id), "allocated_amount": 50000.0},
                {"farmer_id": str(farmer_b.id), "allocated_amount": 50000.0},
            ],
        ),
    )
    assert pkg_res.status_code == 201, pkg_res.text
    pkg_id = pkg_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=100000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    await db_session.commit()
    assert (
        await async_client.post(
            f"/investments/{pkg_id}", headers=inv_hdrs, json={"amount": 100000.0, "accepted_terms": True, "accepted_risk_disclosure": True}
        )
    ).status_code == 201

    # 2. Request Tranche 1 (30k) -> disbursed cleanly; Submit Tranche 2 milestone (30k = 15k + 15k) & approve
    assert (
        await async_client.post(
            "/disbursements/request", headers=coop_hdrs, json={"package_id": pkg_id}
        )
    ).status_code == 201

    ms2_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Tranche 2 Evidence",
            "description": "Ready for tranche 2",
        },
    )
    assert ms2_res.status_code == 201
    ms2_id = ms2_res.json()["id"]
    assert (
        await async_client.patch(
            f"/admin/milestones/{ms2_id}/review",
            headers=admin_hdrs,
            json={"approved": True, "disburse_now": False},
        )
    ).status_code == 200

    # 3. Admin approves via PATCH /disbursements/{grouped_id}/status -> MUST disburse BOTH farmers (30k total) & persist DISBURSED!
    pre_list = await async_client.get("/disbursements", headers=admin_hdrs)
    assert pre_list.json()["items"][0]["status"] == "REVIEWING"
    grouped_id = pre_list.json()["items"][0]["id"]

    patch_res = await async_client.patch(
        f"/disbursements/{grouped_id}/status",
        headers=admin_hdrs,
        json={"status": "DISBURSED", "notes": "Approved via Disbursements table"},
    )
    assert patch_res.status_code == 200, patch_res.text
    assert patch_res.json()["new_status"] == "DISBURSED"
    assert "DisbursementStatus." not in patch_res.json()["message"]

    post_list = await async_client.get("/disbursements", headers=admin_hdrs)
    assert post_list.json()["items"][0]["status"] == "DISBURSED"
    assert post_list.json()["items"][0]["current_amount_disbursed"] == 75000.0
    assert post_list.json()["items"][0]["pending_amount"] == 0.0

    post_detail = await async_client.get(
        f"/disbursements/{grouped_id}", headers=admin_hdrs
    )
    assert post_detail.json()["status"] == "DISBURSED"
    assert all(tx["status"] == "DISBURSED" for tx in post_detail.json()["transactions"])

    wallet_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert wallet_ov.json()["available_balance"] == 25000.0
    assert wallet_ov.json()["pending_disbursements"] == 0.0

    # 4. Simulate the exact stuck state on Tranche 3: milestone.disbursed_at prematurely set while 1 farmer row is still REVIEWING!
    ms3_res = await async_client.post(
        "/disbursements/milestones",
        headers=coop_hdrs,
        data={
            "package_id": pkg_id,
            "title": "Tranche 3 Evidence",
            "description": "Ready for tranche 3",
        },
    )
    assert ms3_res.status_code == 201
    ms3_id = ms3_res.json()["id"]
    assert (
        await async_client.patch(
            f"/admin/milestones/{ms3_id}/review",
            headers=admin_hdrs,
            json={"approved": True, "disburse_now": False},
        )
    ).status_code == 200

    # Manually mark only 1 of the 2 T3 rows DISBURSED and prematurely stamp milestone.disbursed_at
    t3_rows = (
        await db_session.execute(
            select(Disbursement).where(Disbursement.milestone_id == uuid.UUID(ms3_id))
        )
    ).scalars().all()
    assert len(t3_rows) == 2
    t3_rows[0].status = DisbursementStatus.DISBURSED
    ms3_obj = await db_session.get(DisbursementMilestone, uuid.UUID(ms3_id))
    ms3_obj.disbursed_at = datetime.now(timezone.utc)
    await db_session.commit()

    # Self-healing check: payout-preview & wallet overview STILL detect remaining 12,500 NGN (half of 25% T3) as undisbursed & ready!
    preview_res = await async_client.get(
        f"/admin/disbursements/wallet/payout-preview/{ms3_id}", headers=admin_hdrs
    )
    assert preview_res.status_code == 200, preview_res.text
    assert preview_res.json()["is_disbursed"] is False
    assert preview_res.json()["can_disburse"] is True
    assert preview_res.json()["payout_details"]["tranche_amount"] == 12500.0

    stuck_ov = await async_client.get(
        "/admin/disbursements/wallet/overview", headers=admin_hdrs
    )
    assert stuck_ov.json()["approved_milestones_ready_count"] == 1
    assert stuck_ov.json()["approved_milestones_ready_amount"] == 12500.0

    # Admin can disburse the remaining 12,500 NGN via POST /admin/disbursements/wallet/disburse/{ms3_id}!
    heal_disb = await async_client.post(
        f"/admin/disbursements/wallet/disburse/{ms3_id}",
        headers=admin_hdrs,
        json={"notes": "Complete remaining T3 payout"},
    )
    assert heal_disb.status_code == 200, heal_disb.text
    assert heal_disb.json()["total_disbursed_for_tranche"] == 12500.0
    assert heal_disb.json()["wallet_new_balance"] == 0.0

    final_list = await async_client.get("/disbursements", headers=admin_hdrs)
    assert final_list.json()["items"][0]["status"] == "DISBURSED"
    assert final_list.json()["items"][0]["pending_amount"] == 0.0


@pytest.mark.asyncio
async def test_investment_agreement_enforcement_and_history_flow(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.wallet_model import Wallet

    await create_user_in_db(
        db_session, email="admin.agr@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.agr@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Kano Agro Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Kano Agro Coop Account",
    )
    inv_a = await create_user_in_db(
        db_session,
        email="inva.agr@collabfarm.com",
        role=UserRole.INVESTOR,
        first_name="Sadiq",
        last_name="Musa",
        verification_status=VerificationStatus.APPROVED,
    )
    inv_b = await create_user_in_db(
        db_session,
        email="invb.agr@collabfarm.com",
        role=UserRole.INVESTOR,
        first_name="Ngozi",
        last_name="Obi",
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Yusuf Garba", nin="77777777771"
    )

    admin_hdrs = await login_headers(async_client, "admin.agr@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.agr@collabfarm.com")
    inva_hdrs = await login_headers(async_client, "inva.agr@collabfarm.com")
    invb_hdrs = await login_headers(async_client, "invb.agr@collabfarm.com")

    # Create & approve 2 packages
    pkg1_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Kano Rice Cycle 1",
            fund_amount=200000.0,
            minimum_funding_target=100000.0,
            maximum_investment=200000.0,
            minimum_investment=100000.0,
            farmers=[{"farmer_id": str(farmer.id), "allocated_amount": 200000.0}],
        ),
    )
    pkg2_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Kano Maize Cycle 2",
            fund_amount=300000.0,
            minimum_funding_target=150000.0,
            maximum_investment=300000.0,
            minimum_investment=150000.0,
            farmers=[{"farmer_id": str(farmer.id), "allocated_amount": 300000.0}],
        ),
    )
    pkg1_id = pkg1_res.json()["id"]
    pkg2_id = pkg2_res.json()["id"]
    for pid in (pkg1_id, pkg2_id):
        await async_client.patch(
            f"/admin/packages/{pid}/review",
            headers=admin_hdrs,
            json={"action": "APPROVE"},
        )

    db_session.add_all(
        [
            Wallet(
                user_id=inv_a.id,
                available_balance=1000000.0,
                locked_funds=0.0,
                actively_distributed=0.0,
            ),
            Wallet(
                user_id=inv_b.id,
                available_balance=1000000.0,
                locked_funds=0.0,
                actively_distributed=0.0,
            ),
        ]
    )
    await db_session.commit()

    # 1. Investing WITHOUT accepting agreement is BLOCKED (400) and wallet balance stays untouched
    no_agr = await async_client.post(
        f"/investments/{pkg1_id}",
        headers=inva_hdrs,
        json={"amount": 200000.0},
    )
    assert no_agr.status_code == 400
    assert "accept the investment terms and risk disclosures" in no_agr.json()["detail"].lower()

    # Partial acceptance (terms only, risk disclosure false) is ALSO BLOCKED (400)
    partial_agr = await async_client.post(
        f"/investments/{pkg1_id}",
        headers=inva_hdrs,
        json={
            "amount": 200000.0,
            "accepted_terms": True,
            "accepted_risk_disclosure": False,
        },
    )
    assert partial_agr.status_code == 400

    # Pre-accepting with either flag False on POST /agreements is BLOCKED (400)
    bad_pre_agr = await async_client.post(
        "/agreements",
        headers=inva_hdrs,
        json={
            "package_id": pkg1_id,
            "amount": 200000.0,
            "accepted_terms": True,
            "accepted_risk_disclosure": False,
        },
    )
    assert bad_pre_agr.status_code == 400

    # Wallet balance still 1,000,000 NGN
    w_check = await async_client.get("/wallet/overview", headers=inva_hdrs)
    assert float(w_check.json()["available_balance"]) == 1000000.0

    # 2. Pattern A (Two-step flow): POST /agreements -> GET /agreements/status/{pkg1_id} -> POST /investments/{pkg1_id} with agreement_id
    pre_status = await async_client.get(
        f"/agreements/status/{pkg1_id}", headers=inva_hdrs
    )
    assert pre_status.status_code == 200
    assert pre_status.json()["has_active_agreement"] is False

    accept_res = await async_client.post(
        "/agreements",
        headers=inva_hdrs,
        json={
            "package_id": pkg1_id,
            "amount": 200000.0,
            "accepted_terms": True,
            "accepted_risk_disclosure": True,
            "agreement_version": "2.0",
            "acknowledged_risks": ["crop_failure", "weather_risk", "market_volatility"],
            "agreement_summary": "Accepted standard agricultural investment risks",
        },
    )
    assert accept_res.status_code == 201, accept_res.text
    agr1 = accept_res.json()
    agr1_id = agr1["id"]
    assert agr1["reference"].startswith("AGR-")
    assert agr1["is_invested"] is False
    assert agr1["agreement_version"] == "2.0"
    assert len(agr1["acknowledged_risks"]) == 3

    post_status = await async_client.get(
        f"/agreements/status/{pkg1_id}", headers=inva_hdrs
    )
    assert post_status.json()["has_active_agreement"] is True
    assert post_status.json()["agreement_id"] == agr1_id

    # Investor B cannot use Investor A's agreement_id (403)
    stolen_agr = await async_client.post(
        f"/investments/{pkg1_id}",
        headers=invb_hdrs,
        json={"amount": 200000.0, "agreement_id": agr1_id},
    )
    assert stolen_agr.status_code == 403

    # Investor A cannot use pkg1's agreement_id for pkg2 (400)
    wrong_pkg = await async_client.post(
        f"/investments/{pkg2_id}",
        headers=inva_hdrs,
        json={"amount": 300000.0, "agreement_id": agr1_id},
    )
    assert wrong_pkg.status_code == 400

    # Investor A confirms investment in pkg1 using agr1_id -> succeeds & links agreement!
    inv1_res = await async_client.post(
        f"/investments/{pkg1_id}",
        headers=inva_hdrs,
        json={"amount": 200000.0, "agreement_id": agr1_id},
    )
    assert inv1_res.status_code == 201, inv1_res.text
    inv1_body = inv1_res.json()
    inv1_id = inv1_body["id"]
    assert inv1_body["agreement_id"] == agr1_id
    assert inv1_body["agreement_reference"] == agr1["reference"]

    # Reusing agr1_id is rejected (409)
    reuse_agr = await async_client.post(
        f"/investments/{pkg1_id}",
        headers=inva_hdrs,
        json={"amount": 200000.0, "agreement_id": agr1_id},
    )
    assert reuse_agr.status_code == 409

    # 3. Pattern B (Inline confirmation flow): Investor A invests in pkg2 with accepted_terms + accepted_risk_disclosure
    inv2_res = await async_client.post(
        f"/investments/{pkg2_id}",
        headers=inva_hdrs,
        json={
            "amount": 300000.0,
            "accepted_terms": True,
            "accepted_risk_disclosure": True,
            "agreement_version": "2.1",
            "acknowledged_risks": ["no_guaranteed_returns"],
        },
    )
    assert inv2_res.status_code == 201, inv2_res.text
    inv2_id = inv2_res.json()["id"]
    agr2_id = inv2_res.json()["agreement_id"]
    assert agr2_id is not None
    assert inv2_res.json()["agreement_reference"].startswith("AGR-")

    # 4. Agreements history page (GET /agreements) shows BOTH agreements for Investor A & links to individual investments
    hist_a = await async_client.get("/agreements", headers=inva_hdrs)
    assert hist_a.status_code == 200, hist_a.text
    assert hist_a.json()["total"] == 2
    items_by_pkg = {item["package_title"]: item for item in hist_a.json()["items"]}
    assert items_by_pkg["Kano Rice Cycle 1"]["investment_id"] == inv1_id
    assert items_by_pkg["Kano Rice Cycle 1"]["is_invested"] is True
    assert items_by_pkg["Kano Rice Cycle 1"]["amount"] == 200000.0
    assert items_by_pkg["Kano Maize Cycle 2"]["investment_id"] == inv2_id
    assert items_by_pkg["Kano Maize Cycle 2"]["agreement_version"] == "2.1"

    # Investor B sees 0 agreements & cannot view Investor A's agreement detail (403)
    hist_b = await async_client.get("/agreements", headers=invb_hdrs)
    assert hist_b.status_code == 200
    assert hist_b.json()["total"] == 0
    assert (
        await async_client.get(f"/agreements/{agr1_id}", headers=invb_hdrs)
    ).status_code == 403

    # 5. Viewing individual agreement detail & by-investment & individual investment detail all cross-link cleanly
    agr_detail = await async_client.get(f"/agreements/{agr1_id}", headers=inva_hdrs)
    assert agr_detail.status_code == 200, agr_detail.text
    assert agr_detail.json()["investment"]["investment_id"] == inv1_id
    assert agr_detail.json()["investment"]["amount"] == 200000.0
    assert agr_detail.json()["package"]["title"] == "Kano Rice Cycle 1"

    by_inv_agr = await async_client.get(
        f"/agreements/by-investment/{inv2_id}", headers=inva_hdrs
    )
    assert by_inv_agr.status_code == 200
    assert by_inv_agr.json()["id"] == agr2_id

    inv_detail = await async_client.get(f"/investments/{inv1_id}", headers=inva_hdrs)
    assert inv_detail.status_code == 200
    assert inv_detail.json()["agreement_id"] == agr1_id
    assert inv_detail.json()["agreement_reference"] == agr1["reference"]

    # Admin can audit all agreements across investors
    admin_hist = await async_client.get("/agreements", headers=admin_hdrs)
    assert admin_hist.status_code == 200
    assert admin_hist.json()["total"] == 2


@pytest.mark.asyncio
async def test_admin_audit_log_generation_listing_and_detail_flow(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.complaint_model import Complaint, ComplaintCategory, ComplaintStatus
    from app.models.wallet_model import Wallet

    await create_user_in_db(
        db_session, email="admin.aud@collabfarm.com", role=UserRole.ADMIN
    )
    coop = await create_user_in_db(
        db_session,
        email="coop.aud@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop.id,
        cooperative_name="Audit Test Coop",
        account_number="0123456789",
        bank_name="Access Bank",
        account_name="Audit Test Coop Account",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.aud@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )
    farmer = await create_farmer_in_db(
        db_session, cooperative_id=coop.id, full_name="Halima Musa", nin="88888888881"
    )

    admin_hdrs = await login_headers(async_client, "admin.aud@collabfarm.com")
    coop_hdrs = await login_headers(async_client, "coop.aud@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.aud@collabfarm.com")

    # Seed activity across the platform: package, approval, investment + agreement, Tranche 1 disbursement, complaint
    pkg_res = await async_client.post(
        "/packages/",
        headers=coop_hdrs,
        json=build_package_payload(
            farmer.id,
            title="Audit Trail Soy Package",
            fund_amount=200000.0,
            minimum_funding_target=100000.0,
            maximum_investment=200000.0,
            minimum_investment=100000.0,
            farmers=[{"farmer_id": str(farmer.id), "allocated_amount": 200000.0}],
        ),
    )
    assert pkg_res.status_code == 201, pkg_res.text
    pkg_id = pkg_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    db_session.add(
        Wallet(
            user_id=investor.id,
            available_balance=200000.0,
            locked_funds=0.0,
            actively_distributed=0.0,
        )
    )
    db_session.add(
        Complaint(
            reference="CMP-AUD-001",
            submitted_by_id=investor.id,
            package_id=uuid.UUID(pkg_id),
            category=ComplaintCategory.OTHER,
            subject="Audit sample complaint",
            description="Testing audit log generation from complaints.",
            status=ComplaintStatus.OPEN,
            acknowledgment_accepted=True,
        )
    )
    await db_session.commit()

    inv_res = await async_client.post(
        f"/investments/{pkg_id}",
        headers=inv_hdrs,
        json={
            "amount": 200000.0,
            "accepted_terms": True,
            "accepted_risk_disclosure": True,
        },
    )
    assert inv_res.status_code == 201, inv_res.text
    assert (
        await async_client.post(
            "/disbursements/request", headers=coop_hdrs, json={"package_id": pkg_id}
        )
    ).status_code == 201

    # 1. Non-admins cannot generate or inspect audit logs (403)
    assert (
        await async_client.post("/admin/audit-logs/generate", headers=coop_hdrs)
    ).status_code == 403
    assert (
        await async_client.post("/admin/audit-logs/generate", headers=inv_hdrs)
    ).status_code == 403

    # 2. Admin triggers audit log generation across ALL system activity
    gen1 = await async_client.post("/admin/audit-logs/generate", headers=admin_hdrs)
    assert gen1.status_code == 200, gen1.text
    g1_body = gen1.json()
    assert g1_body["status"] == "success"
    assert g1_body["generated_count"] >= 6
    assert g1_body["total_audit_logs"] >= g1_body["generated_count"]
    assert "User" in g1_body["breakdown_by_category"]
    assert "Complaint" in g1_body["breakdown_by_category"]

    # 3. Calling /generate a second time is strictly idempotent (0 new duplicates created!)
    gen2 = await async_client.post("/admin/audit-logs/generate", headers=admin_hdrs)
    assert gen2.status_code == 200
    assert gen2.json()["generated_count"] == 0
    assert gen2.json()["total_audit_logs"] == g1_body["total_audit_logs"]

    # 4. Admin can fetch summary & list all logs (with filters + CSV export)
    summary = await async_client.get("/admin/audit-logs/summary", headers=admin_hdrs)
    assert summary.status_code == 200, summary.text
    assert summary.json()["total_logs"] == g1_body["total_audit_logs"]
    cats = {c["category"] for c in summary.json()["categories"]}
    assert {"User", "Farmer", "Package", "Investment", "Agreement", "Disbursement", "Complaint"}.issubset(cats)

    all_logs = await async_client.get(
        "/admin/audit-logs", params={"page_size": 50}, headers=admin_hdrs
    )
    assert all_logs.status_code == 200
    assert all_logs.json()["total"] == g1_body["total_audit_logs"]

    pkg_logs = await async_client.get(
        "/admin/audit-logs",
        params={"category": "Package", "entity_id": pkg_id},
        headers=admin_hdrs,
    )
    assert pkg_logs.status_code == 200
    assert pkg_logs.json()["total"] >= 1

    csv_logs = await async_client.get(
        "/admin/audit-logs", params={"format": "csv"}, headers=admin_hdrs
    )
    assert csv_logs.status_code == 200
    assert "text/csv" in csv_logs.headers["content-type"]
    assert "actor_email" in csv_logs.text

    # 5. Admin can view individual audit log details (with actor_role, metadata_json, and hydrated related_entity!)
    sample_pkg_log_id = pkg_logs.json()["items"][0]["id"]
    detail = await async_client.get(
        f"/admin/audit-logs/{sample_pkg_log_id}", headers=admin_hdrs
    )
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["id"] == sample_pkg_log_id
    assert detail_body["actor_role"] in {"ADMIN", "COOPERATIVE", "INVESTOR"}
    assert detail_body["related_entity"] is not None
    assert detail_body["related_entity"]["type"] == "package"
    assert detail_body["related_entity"]["title"] == "Audit Trail Soy Package"

    # Unknown log ID returns 404
    missing = await async_client.get(
        f"/admin/audit-logs/{uuid.uuid4()}", headers=admin_hdrs
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_credit_assessment_accessible_to_investors_admins_and_cooperatives(
    async_client: httpx.AsyncClient,
    db_session: AsyncSession,
):
    from app.models.farmer_model import Farm, FarmStatus
    from app.models.package_model import Package, PackageStatus
    from app.schemas.farmer_schema import FarmingCategory

    await create_user_in_db(
        db_session, email="admin.credit@collabfarm.com", role=UserRole.ADMIN
    )
    coop1 = await create_user_in_db(
        db_session,
        email="coop1.credit@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.APPROVED,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop1.id,
        cooperative_name="Kaduna Prime Cooperative",
        account_number="0123456789",
        bank_name="Access Bank",
    )
    coop2 = await create_user_in_db(
        db_session,
        email="coop2.credit@collabfarm.com",
        role=UserRole.COOPERATIVE,
        verification_status=VerificationStatus.PENDING,
    )
    await create_cooperative_profile_in_db(
        db_session,
        user_id=coop2.id,
        cooperative_name="Pending Valley Cooperative",
    )
    investor = await create_user_in_db(
        db_session,
        email="inv.credit@collabfarm.com",
        role=UserRole.INVESTOR,
        verification_status=VerificationStatus.APPROVED,
    )

    farmer1 = await create_farmer_in_db(
        db_session, cooperative_id=coop1.id, full_name="Musa Credit", nin="77001122334"
    )
    db_session.add(
        Farm(
            farmer_id=farmer1.id,
            name="Zaria Maize Plot",
            location="Zaria, Kaduna",
            size_in_hectares=5.0,
            farming_category=FarmingCategory.CROP_FARMING,
            status=FarmStatus.ACTIVE,
        )
    )
    await db_session.commit()

    admin_hdrs = await login_headers(async_client, "admin.credit@collabfarm.com")
    coop1_hdrs = await login_headers(async_client, "coop1.credit@collabfarm.com")
    coop2_hdrs = await login_headers(async_client, "coop2.credit@collabfarm.com")
    inv_hdrs = await login_headers(async_client, "inv.credit@collabfarm.com")

    # Create 2 packages for coop1: 1 approved + completed (provides repayment & performance history), 1 pending
    pkg1_res = await async_client.post(
        "/packages/",
        headers=coop1_hdrs,
        json=build_package_payload(
            str(farmer1.id),
            title="Completed Maize Pool",
            fund_amount=500000.0,
            expected_roi=18.0,
            expected_return_min=18.0,
            expected_return_max=22.0,
        ),
    )
    assert pkg1_res.status_code == 201, pkg1_res.text
    pkg1_id = pkg1_res.json()["id"]
    await async_client.patch(
        f"/admin/packages/{pkg1_id}/review",
        headers=admin_hdrs,
        json={"action": "APPROVE"},
    )
    pkg1_obj = await db_session.get(Package, uuid.UUID(pkg1_id))
    pkg1_obj.status = PackageStatus.COMPLETED
    await db_session.commit()

    pkg2_res = await async_client.post(
        "/packages/",
        headers=coop1_hdrs,
        json=build_package_payload(
            str(farmer1.id),
            title="Pending Ginger Pool",
        ),
    )
    assert pkg2_res.status_code == 201, pkg2_res.text
    pkg2_id = pkg2_res.json()["id"]

    # 1. Investor CAN view cooperative assessment, package assessment (approved), and list approved cooperatives
    inv_coop = await async_client.get(
        f"/credit-assessments/cooperatives/{coop1.id}", headers=inv_hdrs
    )
    assert inv_coop.status_code == 200, inv_coop.text
    body = inv_coop.json()
    assert body["cooperative_id"] == str(coop1.id)
    assert body["cooperative_name"] == "Kaduna Prime Cooperative"
    assert body["assessment_status"] == "COMPLETE"
    assert body["score"] is not None and body["score"] > 0
    assert body["rating"] in {"STRONG", "MODERATE", "WEAK"}
    assert len(body["completeness_checks"]) == 5
    assert all(c["passed"] is True for c in body["completeness_checks"])

    inv_pkg = await async_client.get(
        f"/credit-assessments/packages/{pkg1_id}", headers=inv_hdrs
    )
    assert inv_pkg.status_code == 200, inv_pkg.text
    assert inv_pkg.json()["package_id"] == pkg1_id
    assert inv_pkg.json()["assessment_status"] == "COMPLETE"

    # Singular path aliases also work for frontend compatibility
    assert (
        await async_client.get(
            f"/credit-assessments/cooperative/{coop1.id}", headers=inv_hdrs
        )
    ).status_code == 200
    assert (
        await async_client.get(
            f"/credit-assessments/package/{pkg1_id}", headers=inv_hdrs
        )
    ).status_code == 200

    # Investor gets 404 for unapproved/pending package
    inv_pending_pkg = await async_client.get(
        f"/credit-assessments/packages/{pkg2_id}", headers=inv_hdrs
    )
    assert inv_pending_pkg.status_code == 404

    # Investor listing sees approved cooperative(s)
    inv_list = await async_client.get("/credit-assessments/cooperatives", headers=inv_hdrs)
    assert inv_list.status_code == 200
    assert inv_list.json()["total"] == 1
    assert inv_list.json()["items"][0]["cooperative_id"] == str(coop1.id)

    # 2. Admin can view all cooperatives & even pending packages
    admin_list = await async_client.get(
        "/credit-assessments/cooperatives", headers=admin_hdrs
    )
    assert admin_list.status_code == 200
    assert admin_list.json()["total"] == 2
    assert (
        await async_client.get(
            f"/credit-assessments/packages/{pkg2_id}", headers=admin_hdrs
        )
    ).status_code == 200

    # 3. Cooperative can view its own assessment (/me & by ID) but NOT another cooperative's (403)
    me_res = await async_client.get("/credit-assessments/me", headers=coop1_hdrs)
    assert me_res.status_code == 200
    assert me_res.json()["cooperative_id"] == str(coop1.id)

    forbidden_other = await async_client.get(
        f"/credit-assessments/cooperatives/{coop1.id}", headers=coop2_hdrs
    )
    assert forbidden_other.status_code == 403

    # Non-cooperative calling /me gets 403
    assert (
        await async_client.get("/credit-assessments/me", headers=inv_hdrs)
    ).status_code == 403











