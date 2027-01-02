import unittest
from unittest.mock import AsyncMock, patch

from gateway import farewell
from gateway.farewell import FarewellEvidence


@patch.object(farewell, "_SETTLED_SECONDS", 0.01)
class FarewellEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_judge_decides_on_any_wording_and_a_goodbye_is_used_once(self):
        judge = AsyncMock(return_value=True)
        evidence = FarewellEvidence(judge)
        self.assertFalse(await evidence.take())
        evidence.heard("caller", "Nee, dat was het.")
        self.assertFalse(await evidence.take())
        judge.assert_not_awaited()
        evidence.heard("assistant", "Tot ")
        evidence.heard("assistant", "ziens!")
        self.assertTrue(await evidence.take())
        judge.assert_awaited_once_with(
            (("caller", "Nee, dat was het."), ("assistant", "Tot ziens!"))
        )
        self.assertFalse(await evidence.take())
        judge.assert_awaited_once()

    async def test_speech_the_judge_rejects_is_kept_for_the_next_check(self):
        judge = AsyncMock(side_effect=[False, True])
        evidence = FarewellEvidence(judge)
        evidence.heard("assistant", "Have a nice ")
        self.assertFalse(await evidence.take())
        evidence.heard("assistant", "day.")
        self.assertTrue(await evidence.take())
        judge.assert_awaited_with((("assistant", "Have a nice day."),))


if __name__ == "__main__":
    unittest.main()
