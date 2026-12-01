import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fpl_server.saved_login import (
    CredentialsFileError,
    SavedLoginCoordinator,
    load_saved_credentials,
)
from fpl_server.state import SessionStore


class CredentialFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "private.json"

    def write(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.path.chmod(0o600)

    def test_missing_and_empty_template_do_not_attempt_auth(self):
        self.assertIsNone(load_saved_credentials(self.path))
        self.write({"email": "", "password": ""})
        self.assertIsNone(load_saved_credentials(self.path))

    def test_valid_secret_preserves_password_spaces_and_is_not_in_repr(self):
        self.write({"email": " user@example.test ", "password": ' secret$\\" pass '})
        value = load_saved_credentials(self.path)
        self.assertEqual(value.email, "user@example.test")
        self.assertEqual(value.password, ' secret$\\" pass ')
        self.assertNotIn("secret", repr(value))
        self.assertNotIn("example.test", repr(value))

    def test_world_readable_file_is_refused(self):
        self.write({"email": "user@example.test", "password": "hidden"})
        self.path.chmod(0o644)
        with self.assertRaisesRegex(CredentialsFileError, "owner-only"):
            load_saved_credentials(self.path)

    def test_symlink_is_refused(self):
        self.write({"email": "user@example.test", "password": "hidden"})
        link = self.path.with_name("link.json")
        link.symlink_to(self.path)
        with self.assertRaises(CredentialsFileError):
            load_saved_credentials(link)

    def test_malformed_fields_and_json_never_echo_values(self):
        for value in (
            {"email": "secret-address", "password": "secret-password"},
            {"email": "a@b", "password": 42},
            {"email": "a@b", "password": "secret-password", "extra": "secret-extra"},
            ["secret-password"],
        ):
            self.write(value)
            with self.assertRaises(CredentialsFileError) as error:
                load_saved_credentials(self.path)
            self.assertNotIn("secret", str(error.exception))
        self.path.write_text('{"secret-malformed', encoding="utf-8")
        with self.assertRaises(CredentialsFileError) as error:
            load_saved_credentials(self.path)
        self.assertNotIn("secret", str(error.exception))


class SavedLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "private.json"
        self.path.write_text(json.dumps({"email": "user@example.test", "password": "private"}))
        self.path.chmod(0o600)
        self.store = SessionStore()
        self.coordinator = SavedLoginCoordinator(self.store, self.path)

    async def test_single_flight_and_usable_account_are_required(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def browser():
            entered.set()
            await release.wait()
            return "Bearer test-only"

        with (
            patch("fpl_server.saved_login.FPLAutomation") as auth,
            patch("fpl_server.saved_login.FPLClient") as factory,
        ):
            auth.return_value.login_and_get_token = browser
            client = factory.return_value
            client.get_me = AsyncMock(return_value={"player": {"entry": 123}})
            client.close = AsyncMock()
            first = self.coordinator.start()
            await entered.wait()
            self.assertEqual(first, self.coordinator.start())
            self.assertEqual(len(self.store.pending_logins), 1)
            release.set()
            await self.coordinator.task
            self.assertEqual(self.store.pending_logins[first].status, "success")
            self.assertIsNotNone(self.coordinator.completed_session_id())
            client.set_api_token.assert_called_once_with("Bearer test-only")
            client.close.assert_awaited()
            auth.assert_called_once_with("user@example.test", "private")

    async def test_failure_is_redacted_and_does_not_retry_until_file_changes(self):
        with patch("fpl_server.saved_login.FPLAutomation") as auth:
            attempt = AsyncMock(side_effect=RuntimeError("password=private token=secret"))
            auth.return_value.login_and_get_token = attempt
            first = self.coordinator.start()
            await self.coordinator.task
            self.assertEqual(self.store.pending_logins[first].status, "failed")
            self.assertNotIn("private", self.store.pending_logins[first].error)
            self.assertNotIn("token=secret", self.store.pending_logins[first].error)
            self.assertEqual(first, self.coordinator.start())
            self.assertEqual(attempt.await_count, 1)
            self.path.write_text(json.dumps({"email": "user@example.test", "password": "changed"}))
            second = self.coordinator.start()
            self.assertNotEqual(first, second)
            await self.coordinator.task
            self.assertEqual(attempt.await_count, 2)

    async def test_token_without_manager_entry_is_not_connected(self):
        with (
            patch("fpl_server.saved_login.FPLAutomation") as auth,
            patch("fpl_server.saved_login.FPLClient") as factory,
        ):
            auth.return_value.login_and_get_token = AsyncMock(return_value="Bearer test-only")
            factory.return_value.get_me = AsyncMock(return_value={"player": {"entry": None}})
            factory.return_value.close = AsyncMock()
            request_id = self.coordinator.start()
            await self.coordinator.task
            self.assertEqual(self.store.pending_logins[request_id].status, "failed")
            self.assertIsNone(self.coordinator.completed_session_id())
            self.assertEqual(self.store.active_sessions, {})

    async def test_embedded_page_does_not_reset_successful_request(self):
        from fpl_server import web
        from starlette.requests import Request

        self.store.create_login_request("saved-request")
        self.store.pending_logins["saved-request"].status = "success"
        request = Request({"type": "http", "query_string": b"embed=1"})
        with patch.object(web, "store", self.store):
            await web.login_page("saved-request", request)
        self.assertEqual(self.store.pending_logins["saved-request"].status, "success")


if __name__ == "__main__":
    unittest.main()


class ExpiredSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_refused_token_drops_the_session_and_signs_in_again(self):
        import httpx

        from fpl_server import mcp_tools

        refused = httpx.HTTPStatusError(
            "401", request=httpx.Request("GET", "https://example.test"),
            response=httpx.Response(401),
        )
        client = AsyncMock()
        client.user_info = {"player": {"entry": 7}}
        client.get_my_team.side_effect = refused
        with (
            patch.object(mcp_tools, "_get_client", return_value=client),
            patch.object(mcp_tools.store, "get_user_entry_id", return_value=7),
            patch.object(mcp_tools, "_saved_login") as saved,
            patch.object(mcp_tools, "_session_checked_at", 0.0),
            patch.object(mcp_tools, "_active_session_id", "old"),
        ):
            status = await mcp_tools.get_auth_status()
            snapshot = await mcp_tools.get_manager_snapshot()
            self.assertEqual(status["status"], "not_authenticated")
            self.assertEqual(snapshot, {"status": "not_authenticated", "reason": "session_expired"})
            self.assertIsNone(mcp_tools._active_session_id)
            self.assertEqual(saved.forget_session.call_count, 2)
            self.assertEqual(saved.start.call_count, 2)
