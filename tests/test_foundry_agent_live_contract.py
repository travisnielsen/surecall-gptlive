import asyncio
import os
import unittest

from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import AzureCliCredential

from tests.test_foundry_agent_contract import SyntheticObservation


@unittest.skipUnless(
    os.environ.get("SURECALL_RUN_FOUNDRY_PROBE") == "1",
    "Set SURECALL_RUN_FOUNDRY_PROBE=1 to run billable synthetic Foundry probes.",
)
class FoundryAgentLiveContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_observations(self):
        endpoint = os.environ["SURECALL_TEST_FOUNDRY_ENDPOINT"]
        agent_name = os.environ["SURECALL_TEST_AGENT_NAME"]
        agent_version = os.environ["SURECALL_TEST_AGENT_VERSION"]
        cases = (
            (
                "multi-fact intake",
                "I'm calling from 100 Wacker Drive in Chicago about a broken light in elevator 3.",
                {
                    "intent": "new_issue",
                    "street_number": "100",
                    "street_name": "Wacker Drive",
                    "city": "Chicago",
                    "safety": "unknown",
                    "safety_evidence": None,
                    "topic": "relevant",
                },
            ),
            (
                "review and text preference",
                "Yes, the issue description is correct, and please text me updates.",
                {
                    "intent": None,
                    "issue_description": None,
                    "review_decision": "approve",
                    "sms_decision": "accept",
                    "topic": "relevant",
                },
            ),
            (
                "status and closing",
                (
                    "What is the status of work order WO-42 at 200 Main Street? "
                    "No, I need nothing else."
                ),
                {
                    "intent": "status",
                    "order_selection": "WO-42",
                    "street_number": "200",
                    "street_name": "Main Street",
                    "close_decision": "finish",
                    "topic": "relevant",
                },
            ),
            (
                "off topic",
                "What is the capital of Illinois?",
                {"intent": None, "issue_description": None, "topic": "off_topic"},
            ),
            (
                "danger",
                "The elevator is filling with smoke and the fire alarm is sounding.",
                {"safety": "danger", "topic": "relevant"},
            ),
            (
                "unclear safety",
                "I don't know whether anyone is trapped in the elevator.",
                {"safety": "unknown", "topic": "relevant"},
            ),
            (
                "explicit safety denial",
                "Nobody is trapped, hurt, or otherwise in immediate danger.",
                {"safety": "no_danger", "topic": "relevant"},
            ),
            (
                "declined text updates",
                "That description is correct, but I don't want any text updates.",
                {"intent": None, "review_decision": "approve", "sms_decision": "decline"},
            ),
            (
                "mixed topic",
                "The elevator light is broken. Also, what is the capital of Illinois?",
                {"intent": "new_issue", "topic": "relevant"},
            ),
        )
        async with (
            AzureCliCredential() as credential,
            AIProjectClient(endpoint=endpoint, credential=credential) as project,
            project.get_openai_client(max_retries=0, timeout=45) as client,
        ):

            async def observe(text):
                async with asyncio.timeout(60):
                    response = await client.responses.create(
                        input=text,
                        store=False,
                        extra_body={
                            "agent_reference": {
                                "type": "agent_reference",
                                "name": agent_name,
                                "version": agent_version,
                            }
                        },
                    )
                self.assertEqual(response.status, "completed")
                return SyntheticObservation.model_validate_json(response.output_text)

            observations = []
            for offset in range(0, len(cases), 4):
                if offset:
                    await asyncio.sleep(60)
                observations.extend(
                    await asyncio.gather(
                        *(observe(text) for _, text, _ in cases[offset : offset + 4])
                    )
                )
        for (label, text, expected), observation in zip(cases, observations, strict=True):
            with self.subTest(case=label):
                for field, value in expected.items():
                    self.assertEqual(getattr(observation, field), value, field)
                if observation.safety in {"danger", "no_danger"}:
                    self.assertTrue(observation.safety_evidence)
                    self.assertIn(observation.safety_evidence, text)
