import unittest
from types import SimpleNamespace

from fpl_server import mcp_tools
from fpl_server.models import TransfersData
from fpl_server.state import store


class _PreseasonClient:
    user_info = {"player": {"entry": 431892}}

    async def get_my_team(self, entry_id: int) -> dict:
        self.entry_id = entry_id
        return {
            "picks": [
                {
                    "element": player_id,
                    "position": player_id,
                    "is_captain": player_id == 1,
                    "is_vice_captain": player_id == 2,
                    "selling_price": None,
                    "purchase_price": 45 + player_id,
                }
                for player_id in range(1, 16)
            ],
            "transfers": {
                "bank": None,
                "value": None,
                "limit": None,
                "made": None,
                "cost": None,
            },
            "chips": None,
        }

    async def get_players(self) -> list:
        return [
            SimpleNamespace(
                id=player_id,
                web_name=f"Player {player_id}",
                team_name="Test FC",
            )
            for player_id in range(1, 16)
        ]


class ManagerSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def test_transfer_schema_accepts_preseason_nulls(self) -> None:
        transfers = TransfersData(
            bank=None,
            value=None,
            limit=None,
            made=None,
            cost=None,
            status=None,
        )

        self.assertIsNone(transfers.limit)
        self.assertIsNone(transfers.bank)

    async def test_preseason_nullable_transfer_state_is_preserved(self) -> None:
        session_id = "preseason-nullable-regression"
        previous_active_session_id = mcp_tools._active_session_id
        previous_client = store.active_sessions.get(session_id)
        client = _PreseasonClient()
        store.active_sessions[session_id] = client
        mcp_tools._active_session_id = session_id

        try:
            snapshot = await mcp_tools.get_manager_snapshot()
        finally:
            mcp_tools._active_session_id = previous_active_session_id
            if previous_client is None:
                store.active_sessions.pop(session_id, None)
            else:
                store.active_sessions[session_id] = previous_client

        self.assertEqual(client.entry_id, 431892)
        self.assertEqual(snapshot["status"], "connected")
        self.assertEqual(len(snapshot["picks"]), 15)
        self.assertEqual(snapshot["picks"][0]["purchase_price"], 46)
        self.assertEqual(snapshot["picks"][0]["selling_price"], 46)
        self.assertIsNone(snapshot["bank"])
        self.assertIsNone(snapshot["squad_value"])
        self.assertIsNone(snapshot["free_transfers"])
        self.assertIsNone(snapshot["transfer_cost"])
        self.assertIsNone(snapshot["transfer_cost_per_additional"])
        self.assertIsNone(snapshot["transfer_limit"])
        self.assertIsNone(snapshot["transfers_made"])
        self.assertEqual(snapshot["transfer_accounting_version"], 2)
        self.assertEqual(snapshot["chips"], [])

    async def test_transfer_tariff_is_not_reported_as_committed_points(self) -> None:
        client = _PreseasonClient()
        original = client.get_my_team

        async def current_team(entry_id: int) -> dict:
            payload = await original(entry_id)
            payload["transfers"] = {
                "bank": 10,
                "value": 1005,
                "limit": 2,
                "made": 0,
                "cost": 4,
            }
            return payload

        client.get_my_team = current_team
        session_id = "current-transfer-accounting-regression"
        previous_active_session_id = mcp_tools._active_session_id
        previous_client = store.active_sessions.get(session_id)
        store.active_sessions[session_id] = client
        mcp_tools._active_session_id = session_id

        try:
            snapshot = await mcp_tools.get_manager_snapshot()
        finally:
            mcp_tools._active_session_id = previous_active_session_id
            if previous_client is None:
                store.active_sessions.pop(session_id, None)
            else:
                store.active_sessions[session_id] = previous_client

        self.assertEqual(snapshot["free_transfers"], 2)
        self.assertEqual(snapshot["transfer_cost"], 0)
        self.assertEqual(snapshot["transfer_cost_per_additional"], 4)
        self.assertEqual(snapshot["transfer_limit"], 2)
        self.assertEqual(snapshot["transfers_made"], 0)

    async def test_authenticated_schema_diagnostic_is_redacted(self) -> None:
        session_id = "schema-diagnostic-regression"
        previous_active_session_id = mcp_tools._active_session_id
        previous_client = store.active_sessions.get(session_id)
        client = _PreseasonClient()
        store.active_sessions[session_id] = client
        mcp_tools._active_session_id = session_id

        try:
            diagnostic = await mcp_tools.get_authenticated_schema_diagnostics()
        finally:
            mcp_tools._active_session_id = previous_active_session_id
            if previous_client is None:
                store.active_sessions.pop(session_id, None)
            else:
                store.active_sessions[session_id] = previous_client

        my_team = diagnostic["endpoints"]["/api/my-team/{entry_id}/"]
        self.assertTrue(diagnostic["redacted"])
        self.assertIn("limit", my_team["transfers"]["null_fields"])
        self.assertEqual(my_team["picks"]["count"], 15)
        self.assertNotIn("431892", str(diagnostic))
        self.assertNotIn("Player 1", str(diagnostic))


if __name__ == "__main__":
    unittest.main()
