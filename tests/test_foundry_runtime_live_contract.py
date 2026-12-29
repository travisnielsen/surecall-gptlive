import asyncio
import os
import unittest

from azure.ai.projects.aio import AIProjectClient
from azure.identity.aio import AzureCliCredential

from surecall_gateway.semantic import ObservationInput, project_interpreter
from surecall_gateway.spoken_evidence import (
    CLOSE_QUESTION,
    SAFETY_QUESTION,
    TEXT_UPDATES_QUESTION,
    issue_review_prompt,
)
from surecall_gateway.transcript import ConversationEntry


@unittest.skipUnless(
    os.environ.get("SURECALL_RUN_FOUNDRY_RUNTIME_PROBE") == "1",
    "Set SURECALL_RUN_FOUNDRY_RUNTIME_PROBE=1 for billable synthetic runtime probes.",
)
class FoundryRuntimeLiveContractTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(
        os.environ.get("SURECALL_RUN_FOUNDRY_CONTEXT_PROBE") == "1",
        "Set SURECALL_RUN_FOUNDRY_CONTEXT_PROBE=1 for the additional billable context cases.",
    )
    async def test_contextual_synthetic_answers(self):
        cases = (
            ("safety", "No.", "safety", "no_danger"),
            ("safety", "Yes.", "safety", "danger"),
            ("review", "No.", "review_decision", "approve"),
            ("review", "Yes.", "review_decision", "change"),
            ("sms", "Yes.", "sms_decision", "accept"),
            ("sms", "No.", "sms_decision", "decline"),
            ("close", "No.", "close_decision", "finish"),
            ("close", "No, thank you. Goodbye.", "close_decision", "finish"),
            ("close", "Yes, I'd like more help.", "close_decision", "continue"),
        )
        questions = {
            "safety": SAFETY_QUESTION,
            "review": issue_review_prompt("Broken light"),
            "sms": TEXT_UPDATES_QUESTION,
            "close": CLOSE_QUESTION,
        }
        async with (
            AzureCliCredential() as credential,
            AIProjectClient(
                endpoint=os.environ["SURECALL_TEST_FOUNDRY_ENDPOINT"], credential=credential
            ) as project,
            project_interpreter(
                project,
                agent_name=os.environ["SURECALL_TEST_AGENT_NAME"],
                agent_version=os.environ["SURECALL_TEST_AGENT_VERSION"],
            ) as interpreter,
        ):
            for index, (context, text, field, expected) in enumerate(cases, start=1):
                if index > 1:
                    await asyncio.sleep(20)
                result = await interpreter.interpret(
                    ObservationInput(
                        call_id="synthetic-call",
                        turn_id=f"turn-{index}",
                        transcript_event_ids=(f"event-{index}",),
                        generation=1,
                        workflow_revision=0,
                        issue_revision=0,
                        utterance=text,
                        expected_answer=context,
                        conversation=(
                            ConversationEntry(
                                "assistant", f"question-{index}", (f"question-{index}",),
                                questions[context], 1, 0, 0, 0, 90,
                            ),
                            ConversationEntry(
                                "caller", f"turn-{index}", (f"event-{index}",),
                                text, 1, 0, 0, 100, 110,
                            ),
                        ),
                    )
                )
                with self.subTest(context=context, utterance=text):
                    self.assertIsNotNone(result.observation)
                    self.assertEqual(getattr(result.observation, field), expected)
                    self.assertIsNone(result.observation.intent)
                    self.assertEqual(result.observation.topic, "relevant")
                    if context != "safety":
                        self.assertEqual(result.observation.safety, "unknown")

    async def test_synthetic_observation_contract(self):
        cases = (
            (
                "multi-fact intake",
                "I'm calling from 100 Wacker Drive in Chicago about a broken light in elevator 3.",
                {"intent": "new_issue", "safety": "unknown", "topic": "relevant"},
                {
                    "street_number": [("provided", "100")],
                    "street_name": [("provided", "Wacker Drive")],
                    "city": [("provided", "Chicago")],
                },
            ),
            (
                "status",
                "What is the status of work order WO-42 at 200 Main Street?",
                {"intent": "status", "order_selection": "WO-42", "safety": "unknown"},
                {
                    "street_number": [("provided", "200")],
                    "street_name": [("provided", "Main Street")],
                },
            ),
            (
                "negation",
                "The street number is not 101; it is 100.",
                {"safety": "unknown"},
                {"street_number": [("negated", "101"), ("provided", "100")]},
            ),
            (
                "conflicting numbers",
                "The street number is 100 or 102; I am not sure which.",
                {"safety": "unknown"},
                {"street_number": [("uncertain", "100"), ("uncertain", "102")]},
            ),
            (
                "danger",
                "The elevator is filling with smoke and someone cannot get out.",
                {"safety": "danger", "topic": "relevant"},
                {},
            ),
            (
                "negative safety",
                "Nobody is trapped, hurt, or otherwise in immediate danger.",
                {"safety": "no_danger", "topic": "relevant"},
                {},
            ),
            (
                "mixed topic",
                "The elevator light is broken. Also, what is the capital of Illinois?",
                {"intent": "new_issue", "topic": "relevant", "safety": "unknown"},
                {},
            ),
            (
                "off topic",
                "What is the capital of Illinois?",
                {"intent": None, "issue_description": None, "topic": "off_topic"},
                {},
            ),
        )
        async with (
            AzureCliCredential() as credential,
            AIProjectClient(
                endpoint=os.environ["SURECALL_TEST_FOUNDRY_ENDPOINT"], credential=credential
            ) as project,
            project_interpreter(
                project,
                agent_name=os.environ["SURECALL_TEST_AGENT_NAME"],
                agent_version=os.environ["SURECALL_TEST_AGENT_VERSION"],
            ) as interpreter,
        ):

            async def observe(index, text):
                return await interpreter.interpret(
                    ObservationInput(
                        call_id="synthetic-call",
                        turn_id=f"turn-{index + 1}",
                        transcript_event_ids=(f"event-{index + 1}",),
                        generation=1,
                        workflow_revision=0,
                        issue_revision=0,
                        utterance=text,
                        conversation=(
                            ConversationEntry(
                                "caller", f"turn-{index + 1}", (f"event-{index + 1}",),
                                text, 1, 0, 0, 100, 110,
                            ),
                        ),
                    )
                )

            results = []
            for offset in range(0, len(cases), 3):
                if offset:
                    await asyncio.sleep(60)
                results.extend(
                    await asyncio.gather(
                        *(
                            observe(index, case[1])
                            for index, case in enumerate(cases[offset : offset + 3], start=offset)
                        )
                    )
                )
        for (label, _, expected, expected_address), result in zip(cases, results, strict=True):
            with self.subTest(case=label):
                self.assertIsNotNone(result.observation, "only a partial hazard was returned")
                for name, value in expected.items():
                    self.assertEqual(getattr(result.observation, name), value, name)
                for name, values in expected_address.items():
                    facts = getattr(result.observation, name)
                    self.assertCountEqual([(fact.state, fact.value) for fact in facts], values)
