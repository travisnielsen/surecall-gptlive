import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from azure.communication.callautomation import PhoneNumberIdentifier

from surecall_gateway.acs import AcsCallControl


class AcsCallControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_submit_transfer_passes_destination_and_operation_context(self):
        connection = MagicMock()
        connection.transfer_call_to_participant = AsyncMock()
        client = MagicMock()
        client.get_call_connection.return_value = connection
        target = PhoneNumberIdentifier("+12045550100")
        with patch("surecall_gateway.acs.CallAutomationClient", return_value=client):
            control = AcsCallControl("https://acs.example", MagicMock())
            await control.submit_transfer("connection-1", target, "operation-1")
        client.get_call_connection.assert_called_once_with("connection-1")
        connection.transfer_call_to_participant.assert_awaited_once_with(
            target, operation_context="operation-1"
        )

    async def test_submit_transfer_rejects_invalid_context_and_propagates_provider_error(self):
        connection = MagicMock()
        connection.transfer_call_to_participant = AsyncMock(side_effect=RuntimeError("failed"))
        client = MagicMock()
        client.get_call_connection.return_value = connection
        target = PhoneNumberIdentifier("+12045550100")
        with patch("surecall_gateway.acs.CallAutomationClient", return_value=client):
            control = AcsCallControl("https://acs.example", MagicMock())
            with self.assertRaises(ValueError):
                await control.submit_transfer("connection-1", target, " ")
            client.get_call_connection.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "failed"):
                await control.submit_transfer("connection-1", target, "operation-1")
