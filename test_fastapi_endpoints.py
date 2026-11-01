import asyncio
import os
import sys
import unittest
from unittest.mock import patch, MagicMock
import httpx

# Ensure workspace is on sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import app, hardware_data, ROLE_ADMIN, ROLE_OPERATOR, ROLE_USER
from services.auth_service import create_token, get_password_hash

# Pre-calculate password hashes once for all tests to speed up the test suite
SHARED_HASH = get_password_hash("password123")


class TestFastAPIApp(unittest.IsolatedAsyncioTestCase):

    @classmethod
    def setUpClass(cls):
        cls.transport = httpx.ASGITransport(app=app)
        
        cls.admin_user = {
            "id": 1,
            "name": "Admin User",
            "email": "admin@example.com",
            "role": ROLE_ADMIN,
            "is_active": True,
            "email_verified": True,
            "password_hash": SHARED_HASH,
        }
        cls.operator_user = {
            "id": 2,
            "name": "Operator User",
            "email": "operator@example.com",
            "role": ROLE_OPERATOR,
            "is_active": True,
            "email_verified": True,
            "password_hash": SHARED_HASH,
        }
        cls.normal_user = {
            "id": 3,
            "name": "Normal User",
            "email": "user@example.com",
            "role": ROLE_USER,
            "is_active": True,
            "email_verified": True,
            "password_hash": SHARED_HASH,
        }
        
        cls.admin_token = create_token(cls.admin_user["id"], cls.admin_user["email"], cls.admin_user["role"])
        cls.operator_token = create_token(cls.operator_user["id"], cls.operator_user["email"], cls.operator_user["role"])
        cls.user_token = create_token(cls.normal_user["id"], cls.normal_user["email"], cls.normal_user["role"])

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    # -----------------------------------------------------
    # 1. Page and Static Routes
    # -----------------------------------------------------
    async def test_home_page(self):
        res = await self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Login", res.text)

    async def test_signup_page(self):
        res = await self.client.get("/signup")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Signup", res.text)

    async def test_chat_page(self):
        res = await self.client.get("/chat-page")
        self.assertEqual(res.status_code, 200)
        self.assertIn("ECE-BOT", res.text)

    async def test_static_assets(self):
        res_css = await self.client.get("/style.css")
        self.assertEqual(res_css.status_code, 200)

        res_auth_js = await self.client.get("/auth.js")
        self.assertEqual(res_auth_js.status_code, 200)

        res_app_js = await self.client.get("/app.js")
        self.assertEqual(res_app_js.status_code, 200)

        res_config_js = await self.client.get("/ui-config.js")
        self.assertEqual(res_config_js.status_code, 200)

    async def test_machine_redirect(self):
        first_hw = list(hardware_data.keys())[0]
        res = await self.client.get(f"/machine/{first_hw}", follow_redirects=False)
        self.assertEqual(res.status_code, 302)
        self.assertIn(f"?bot={first_hw}", res.headers.get("location"))

        res_unknown = await self.client.get("/machine/nonexistent_robot")
        self.assertEqual(res_unknown.status_code, 404)
        self.assertEqual(res_unknown.json(), {"error": "Unknown hardware selected."})

    # -----------------------------------------------------
    # 2. Auth Routes
    # -----------------------------------------------------
    async def test_request_signup_otp_validation(self):
        res_empty = await self.client.post("/auth/request-signup-otp", json={})
        self.assertEqual(res_empty.status_code, 400)
        self.assertEqual(res_empty.json(), {"error": "Email is required."})

        res_invalid = await self.client.post("/auth/request-signup-otp", json={"email": "bad-email"})
        self.assertEqual(res_invalid.status_code, 400)
        self.assertEqual(res_invalid.json(), {"error": "Please enter a valid email address."})

    @patch("app.find_user_by_email")
    @patch("app.send_single_otp")
    @patch("app.was_otp_requested_recently")
    async def test_request_signup_otp_success(self, mock_cooldown, mock_send, mock_find):
        mock_find.return_value = None
        mock_cooldown.return_value = False
        mock_send.return_value = (True, "OTP sent successfully")

        res = await self.client.post("/auth/request-signup-otp", json={"email": "newuser@example.com"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"message": "OTP sent to your email."})

    async def test_signup_validation(self):
        res_empty = await self.client.post("/auth/signup", json={})
        self.assertEqual(res_empty.status_code, 400)
        self.assertEqual(res_empty.json(), {"error": "Name, email, password, and OTP are required."})

    @patch("app.find_user_by_email")
    @patch("app.verify_otp_for_purpose")
    @patch("app.create_user")
    @patch("app.find_user_by_id")
    @patch("app.mark_otp_used")
    async def test_signup_success(self, mock_mark, mock_find_id, mock_create, mock_verify, mock_find_email):
        mock_find_email.return_value = None
        mock_verify.return_value = (True, "OTP verified.", {"id": 10})
        mock_create.return_value = 10
        mock_find_id.return_value = {
            "id": 10,
            "name": "New User",
            "email": "newuser@example.com",
            "role": ROLE_USER,
            "is_active": True,
            "email_verified": True,
        }

        res = await self.client.post("/auth/signup", json={
            "name": "New User",
            "email": "newuser@example.com",
            "password": "Password123!",
            "otp": "123456",
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("Signup successful", data.get("message"))
        self.assertEqual(data["user"]["email"], "newuser@example.com")

    async def test_verify_signup_otp_validation(self):
        res_empty = await self.client.post("/auth/verify-signup-otp", json={})
        self.assertEqual(res_empty.status_code, 400)
        self.assertEqual(res_empty.json(), {"error": "Email and OTP are required."})

    @patch("app.find_user_by_email")
    @patch("app.verify_otp_for_purpose")
    async def test_verify_signup_otp_success(self, mock_verify, mock_find):
        mock_find.return_value = None
        mock_verify.return_value = (True, "OTP verified.", {"id": 1})

        res = await self.client.post("/auth/verify-signup-otp", json={"email": "test@example.com", "otp": "123456"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"message": "OTP verified. You can now create your password."})

    async def test_login_validation(self):
        res = await self.client.post("/auth/login", json={})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json(), {"error": "Email and password are required."})

    @patch("app.find_user_by_email")
    async def test_login_invalid_password(self, mock_find):
        mock_find.return_value = self.normal_user
        res = await self.client.post("/auth/login", json={"email": "user@example.com", "password": "wrongpassword"})
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json(), {"error": "Invalid email or password."})

    @patch("app.find_user_by_email")
    async def test_login_success(self, mock_find):
        mock_find.return_value = self.normal_user
        res = await self.client.post("/auth/login", json={"email": "user@example.com", "password": "password123"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("token", data)
        self.assertEqual(data["user"]["email"], "user@example.com")

    async def test_auth_session_unauthorized(self):
        res = await self.client.get("/auth/session")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json(), {"error": "Authorization token is required."})

    @patch("app.find_user_by_id")
    async def test_auth_session_success(self, mock_find):
        mock_find.return_value = self.normal_user
        res = await self.client.get("/auth/session", headers={"Authorization": f"Bearer {self.user_token}"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["user"]["email"], "user@example.com")

    async def test_forgot_password_routes(self):
        # Request OTP
        res_empty = await self.client.post("/auth/forgot-password/request-otp", json={})
        self.assertEqual(res_empty.status_code, 400)

        # Verify OTP
        res_v_empty = await self.client.post("/auth/forgot-password/verify-otp", json={})
        self.assertEqual(res_v_empty.status_code, 400)

        # Reset
        res_r_empty = await self.client.post("/auth/forgot-password/reset", json={})
        self.assertEqual(res_r_empty.status_code, 400)

    # -----------------------------------------------------
    # 3. Admin Routes
    # -----------------------------------------------------
    async def test_admin_routes_forbidden_for_normal_user(self):
        with patch("app.find_user_by_id", return_value=self.normal_user):
            res_get = await self.client.get("/admin/operators", headers={"Authorization": f"Bearer {self.user_token}"})
            self.assertEqual(res_get.status_code, 403)
            self.assertEqual(res_get.json(), {"error": "Admin access is required."})

            res_post = await self.client.post("/admin/operators", headers={"Authorization": f"Bearer {self.user_token}"}, json={"email": "op@example.com"})
            self.assertEqual(res_post.status_code, 403)

            res_patch = await self.client.patch("/admin/operators/2/status", headers={"Authorization": f"Bearer {self.user_token}"}, json={"is_active": True})
            self.assertEqual(res_patch.status_code, 403)

            res_del = await self.client.delete("/admin/operators/2", headers={"Authorization": f"Bearer {self.user_token}"})
            self.assertEqual(res_del.status_code, 403)

    @patch("app.list_users_by_role")
    @patch("app.find_user_by_id")
    async def test_admin_list_operators(self, mock_find, mock_list):
        mock_find.return_value = self.admin_user
        mock_list.return_value = [self.operator_user]

        res = await self.client.get("/admin/operators", headers={"Authorization": f"Bearer {self.admin_token}"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["current_admin"]["email"], "admin@example.com")
        self.assertEqual(len(data["operators"]), 1)

    @patch("app.find_user_by_email")
    @patch("app.create_user")
    @patch("app.find_user_by_id")
    @patch("app.send_operator_invite_email")
    async def test_admin_create_operator_new(self, mock_send, mock_find_id, mock_create, mock_find_email):
        mock_find_email.return_value = None
        mock_create.return_value = 99
        mock_find_id.side_effect = lambda uid: self.admin_user if uid == 1 else {
            "id": 99,
            "name": "Operator",
            "email": "new_op@example.com",
            "role": ROLE_OPERATOR,
            "is_active": True,
            "email_verified": False,
        }
        mock_send.return_value = (True, "Email sent")

        res = await self.client.post(
            "/admin/operators",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json={"email": "new_op@example.com"}
        )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["operator"]["email"], "new_op@example.com")

    @patch("app.find_user_by_id")
    @patch("app.update_user_status")
    async def test_admin_update_operator_status(self, mock_update, mock_find):
        mock_find.side_effect = lambda uid: self.admin_user if uid == 1 else self.operator_user
        res = await self.client.patch(
            "/admin/operators/2/status",
            headers={"Authorization": f"Bearer {self.admin_token}"},
            json={"is_active": True}
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("Operator status updated", res.json()["message"])

    @patch("app.find_user_by_id")
    @patch("app.delete_user_by_id")
    async def test_admin_delete_operator(self, mock_del, mock_find):
        deactivated_op = dict(self.operator_user, is_active=False)
        mock_find.side_effect = lambda uid: self.admin_user if uid == 1 else deactivated_op

        res = await self.client.delete(
            "/admin/operators/2",
            headers={"Authorization": f"Bearer {self.admin_token}"}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"message": "Operator deleted successfully."})

    # -----------------------------------------------------
    # 4. Hardware & Session Routes
    # -----------------------------------------------------
    @patch("app.find_user_by_id")
    async def test_hardware_list(self, mock_find):
        mock_find.return_value = self.normal_user
        res = await self.client.get("/hardware-list", headers={"Authorization": f"Bearer {self.user_token}"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("hardware", data)
        self.assertIn("selected_bot", data)

    @patch("app.find_user_by_id")
    async def test_select_bot(self, mock_find):
        mock_find.return_value = self.normal_user
        first_hw = list(hardware_data.keys())[0]

        res = await self.client.post(
            "/select-bot",
            headers={"Authorization": f"Bearer {self.user_token}"},
            json={"hardware_id": first_hw}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["selected_bot"], first_hw)

        res_bad = await self.client.post(
            "/select-bot",
            headers={"Authorization": f"Bearer {self.user_token}"},
            json={"hardware_id": "nonexistent"}
        )
        self.assertEqual(res_bad.status_code, 404)

    # -----------------------------------------------------
    # 5. Machine Stats, Control & Live Stream
    # -----------------------------------------------------
    async def test_machine_stats_forbidden_for_user(self):
        with patch("app.find_user_by_id", return_value=self.normal_user):
            first_hw = list(hardware_data.keys())[0]
            res = await self.client.get(f"/api/machine-stats/{first_hw}", headers={"Authorization": f"Bearer {self.user_token}"})
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json(), {"error": "Operator or admin access is required."})

    @patch("app.find_user_by_id")
    @patch("app.get_latest_machine_telemetry")
    @patch("app.get_latest_motor_status")
    async def test_machine_stats_allowed_for_operator(self, mock_motor, mock_telemetry, mock_find):
        mock_find.return_value = self.operator_user
        first_hw = list(hardware_data.keys())[0]
        mock_telemetry.return_value = {"temperature": 25.0, "humidity": 60.0}
        mock_motor.return_value = {"state": 1}

        res = await self.client.get(f"/api/machine-stats/{first_hw}", headers={"Authorization": f"Bearer {self.operator_token}"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["machine_id"], first_hw)
        self.assertEqual(data["stats"]["motor"], 1)

    @patch("app.find_user_by_id")
    @patch("app.get_latest_machine_telemetry")
    @patch("app.get_latest_motor_status")
    @patch("app.get_machine_dashboard")
    async def test_machine_stats_dashboard(self, mock_dash, mock_motor, mock_telemetry, mock_find):
        mock_find.return_value = self.operator_user
        first_hw = list(hardware_data.keys())[0]
        mock_telemetry.return_value = {"temperature": 25.0}
        mock_motor.return_value = {"state": 0}
        mock_dash.return_value = {"summaries": {}, "trend": []}

        res = await self.client.get(f"/api/machine-stats/{first_hw}/dashboard", headers={"Authorization": f"Bearer {self.operator_token}"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("summaries", data)
        self.assertIn("trend", data)

    @patch("app.find_user_by_id")
    @patch("app.list_machine_telemetry")
    async def test_machine_stats_history(self, mock_hist, mock_find):
        mock_find.return_value = self.operator_user
        first_hw = list(hardware_data.keys())[0]
        mock_hist.return_value = [{"id": 1, "temperature": 24.5}]

        res = await self.client.get(f"/api/machine-stats/{first_hw}/history?limit=10", headers={"Authorization": f"Bearer {self.operator_token}"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["count"], 1)

        # Invalid limit query param
        res_bad = await self.client.get(f"/api/machine-stats/{first_hw}/history?limit=abc", headers={"Authorization": f"Bearer {self.operator_token}"})
        self.assertEqual(res_bad.status_code, 400)
        self.assertEqual(res_bad.json(), {"error": "limit must be a number."})

    @patch("app.find_user_by_id")
    @patch("services.mqtt_service.publish_control_message")
    @patch("app.create_motor_status")
    async def test_machine_control(self, mock_db_motor, mock_mqtt, mock_find):
        mock_find.return_value = self.operator_user
        first_hw = list(hardware_data.keys())[0]

        res = await self.client.post(
            f"/api/machine-control/{first_hw}",
            headers={"Authorization": f"Bearer {self.operator_token}"},
            json={"motor": 1}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"success": True, "motor": 1})

    @patch("app.find_user_by_id")
    @patch("app.get_machine_live_stream_url")
    async def test_machine_live_stream_get(self, mock_url, mock_find):
        mock_find.return_value = self.operator_user
        first_hw = list(hardware_data.keys())[0]
        mock_url.return_value = "https://live.example.com/stream"

        res = await self.client.get(f"/api/machine-live/{first_hw}", headers={"Authorization": f"Bearer {self.operator_token}"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["stream_url"], "https://live.example.com/stream")

    @patch.dict(os.environ, {"MACHINE_LIVE_UPDATE_TOKEN": "my-secret-test-token"})
    @patch("app.upsert_machine_live_stream")
    async def test_update_machine_live_url(self, mock_upsert):
        first_hw = list(hardware_data.keys())[0]
        mock_upsert.return_value = {"stream_url": "https://new-stream.example.com"}

        res = await self.client.post(
            f"/api/machine-live/{first_hw}/url",
            headers={"X-Live-Update-Token": "my-secret-test-token"},
            json={"stream_url": "https://new-stream.example.com"}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["stream"]["stream_url"], "https://new-stream.example.com")

        # Bad token
        res_bad_token = await self.client.post(
            f"/api/machine-live/{first_hw}/url",
            headers={"X-Live-Update-Token": "wrong-token"},
            json={"stream_url": "https://new-stream.example.com"}
        )
        self.assertEqual(res_bad_token.status_code, 401)

    # -----------------------------------------------------
    # 6. Chat Routes
    # -----------------------------------------------------
    @patch("app.find_user_by_id")
    @patch("app.get_user_chat_sessions")
    async def test_chat_sessions(self, mock_sessions, mock_find):
        mock_find.return_value = self.normal_user
        mock_sessions.return_value = [{"id": 1, "title": "Test Chat"}]

        res = await self.client.get("/chat/sessions", headers={"Authorization": f"Bearer {self.user_token}"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()["sessions"]), 1)

    @patch("app.find_user_by_id")
    @patch("app.get_user_chat_session")
    @patch("app.get_user_chat_messages")
    async def test_chat_session_messages(self, mock_msgs, mock_session, mock_find):
        mock_find.return_value = self.normal_user
        mock_session.return_value = {"id": 1, "title": "Session 1"}
        mock_msgs.return_value = [{"id": 10, "message": "hello"}]

        res = await self.client.get("/chat/session/1", headers={"Authorization": f"Bearer {self.user_token}"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["session"]["title"], "Session 1")

    @patch("app.find_user_by_id")
    async def test_chat_empty_message(self, mock_find):
        mock_find.return_value = self.normal_user
        res = await self.client.post(
            "/chat",
            headers={"Authorization": f"Bearer {self.user_token}"},
            json={"message": ""}
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json(), {"error": "Message is required."})

    @patch("app.find_user_by_id")
    @patch("app.create_new_chat_session")
    @patch("app.build_chat_reply")
    async def test_chat_success(self, mock_reply, mock_create_session, mock_find):
        mock_find.return_value = self.normal_user
        mock_create_session.return_value = 55
        mock_reply.return_value = {
            "reply": "I am a PLC assistant.",
            "source": "ml",
            "session_id": 55,
        }

        res = await self.client.post(
            "/chat",
            headers={"Authorization": f"Bearer {self.user_token}"},
            json={"message": "What is PLC?"}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["reply"], "I am a PLC assistant.")
        self.assertEqual(data["session_id"], 55)


if __name__ == "__main__":
    unittest.main()
