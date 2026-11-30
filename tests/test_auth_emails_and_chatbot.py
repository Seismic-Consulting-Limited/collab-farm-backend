import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import BackgroundTasks, HTTPException

from app import app as app_module
from app.schemas.user_schema import RefreshTokenSchema, VerifyOTPSchema
from app.services import chatbot_service
from app.services.auth_service import AuthService
from app.utils import emails
from app.utils.security import create_refresh_token


class TestAuthEmailsAndChatbot(unittest.IsolatedAsyncioTestCase):
    async def test_verify_email_otp_flows(self):
        user_manager = MagicMock()
        user_manager.user_db = AsyncMock()
        service = AuthService(user_manager=user_manager)

        # 1. Valid OTP
        valid_user = SimpleNamespace(
            email="investor@collabfarm.com",
            is_verified=False,
            email_otp="123456",
            email_otp_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        user_manager.get_by_email = AsyncMock(return_value=valid_user)
        res = await service.verify_email_otp(
            VerifyOTPSchema(email="investor@collabfarm.com", otp="123456")
        )
        self.assertEqual(res["status"], "success")
        user_manager.user_db.update.assert_awaited_once()

        # 2. Invalid OTP
        with self.assertRaises(HTTPException) as ctx:
            await service.verify_email_otp(
                VerifyOTPSchema(email="investor@collabfarm.com", otp="000000")
            )
        self.assertEqual(ctx.exception.status_code, 400)

        # 3. Expired OTP
        expired_user = SimpleNamespace(
            email="investor@collabfarm.com",
            is_verified=False,
            email_otp="123456",
            email_otp_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        user_manager.get_by_email = AsyncMock(return_value=expired_user)
        with self.assertRaises(HTTPException) as ctx:
            await service.verify_email_otp(
                VerifyOTPSchema(email="investor@collabfarm.com", otp="123456")
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("expired", ctx.exception.detail.lower())

    async def test_refresh_token_flow(self):
        uid = uuid.uuid4()
        active_user = SimpleNamespace(id=uid, is_active=True)

        user_manager = MagicMock()
        user_manager.get = AsyncMock(return_value=active_user)
        strategy = MagicMock()
        strategy.write_token = AsyncMock(return_value="new-access-jwt")

        service = AuthService(user_manager=user_manager, strategy=strategy)

        # Invalid refresh token
        with self.assertRaises(HTTPException) as ctx:
            await service.refresh(RefreshTokenSchema(refresh_token="bad-token"))
        self.assertEqual(ctx.exception.status_code, 401)

        # Valid refresh token
        valid_refresh = create_refresh_token(str(uid))
        tokens = await service.refresh(RefreshTokenSchema(refresh_token=valid_refresh))
        self.assertEqual(tokens["access_token"], "new-access-jwt")
        self.assertEqual(tokens["token_type"], "bearer")
        self.assertTrue(tokens["refresh_token"])

    async def test_all_email_templates_share_branding_and_login_redirect(self):
        captured = []

        async def _fake_brevo(
            email_to, subject, html_content, recipient_name=None, reply_to=None
        ):
            captured.append(
                {
                    "to": email_to,
                    "subject": subject,
                    "html": html_content,
                    "reply_to": reply_to,
                }
            )

        with patch.object(emails, "_send_brevo_email", side_effect=_fake_brevo):
            await emails.send_welcome_email("user@collabfarm.test", "Ada <script>")
            await emails.send_support_request_email(
                topic="Wallet",
                subject="Payout inquiry",
                message="Need help with <b>transfer</b>",
                reply_to="user@collabfarm.test",
                requester_name="Ada",
                requester_role="INVESTOR",
            )
            bg = BackgroundTasks()
            emails.send_verification_email_background("user@collabfarm.test", "654321", bg)
            emails.send_reset_email_background("user@collabfarm.test", "reset-tok-123", bg)
            for task in bg.tasks:
                await task.func(*task.args, **task.kwargs)

        self.assertEqual(len(captured), 4)
        for item in captured:
            self.assertIn("<!DOCTYPE html>", item["html"])
            self.assertIn("#2E7D32", item["html"])
            self.assertNotIn("<script>", item["html"])
            self.assertNotIn("localhost:5173", item["html"])

        welcome_html = captured[0]["html"]
        self.assertIn("https://collab-farm-zeta.vercel.app/login", welcome_html)
        reset_html = captured[3]["html"]
        self.assertIn(
            "https://collab-farm-zeta.vercel.app/reset-password?token=reset-tok-123",
            reset_html,
        )

    async def test_chatbot_route_allows_anonymous_and_handles_errors(self):
        real_async_client = httpx.AsyncClient
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"answer": "Welcome to CollabFarm!"}

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.post.return_value = mock_response

        with (
            patch.object(chatbot_service, "SERVICE_KEY", "test-service-key"),
            patch.object(chatbot_service.httpx, "AsyncClient", return_value=mock_client),
        ):
            transport = httpx.ASGITransport(app=app_module.app)
            async with real_async_client(transport=transport, base_url="http://test") as client:
                ok_res = await client.post(
                    "/chat",
                    json={"session_id": "sess-1", "message": "How do packages work?"},
                )

            self.assertEqual(ok_res.status_code, 200)
            self.assertEqual(ok_res.json(), {"answer": "Welcome to CollabFarm!"})
            _, kwargs = mock_client.post.call_args
            self.assertEqual(kwargs["headers"]["X-Service-Key"], "test-service-key")

            # Network error -> 503
            mock_client.post.side_effect = httpx.ConnectError("Connection refused")
            async with real_async_client(transport=transport, base_url="http://test") as client:
                err_res = await client.post(
                    "/chat",
                    json={"session_id": "sess-1", "message": "Hello"},
                )
            self.assertEqual(err_res.status_code, 503)

            # Cold-start ConnectTimeout -> 504
            mock_client.post.side_effect = httpx.ConnectTimeout("Timed out")
            async with real_async_client(transport=transport, base_url="http://test") as client:
                timeout_res = await client.post(
                    "/chat",
                    json={"session_id": "sess-1", "message": "Hello"},
                )
            self.assertEqual(timeout_res.status_code, 504)
