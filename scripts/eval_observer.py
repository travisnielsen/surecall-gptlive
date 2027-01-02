"""Run the local call observer prompt against saved synthetic cases.

The prompt and schema come from voice/, not from the deployed agent, so a change can be
checked before it is published. Needs a signed-in Azure CLI and calls the observer's model.

    PYTHONPATH=src uv run python scripts/eval_observer.py --repeat 3 [--publish RUN_NAME]

--publish also records the graded results as a run of a Foundry evaluation.
"""

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import PromptAgentDefinition
from azure.identity.aio import AzureCliCredential

from backend.api.local import load_local_environment
from gateway.call_context import CustomerAddress, OpenOrder
from gateway.call_observer import CallObserver, ObservationInput, WorkflowContext
from gateway.transcript import ConversationEntry

ROOT = Path(__file__).resolve().parents[1]
ADDRESS = CustomerAddress("100", "Oak Street", "Springfield")
EVALUATION = "call-observer"


class LocalAgent:
    """Replaces the published agent reference with the local prompt and schema."""

    def __init__(self, client: Any, model: str, instructions: str, schema: dict) -> None:
        self.responses = self
        self._client = client
        self._agent = {
            "model": model, "instructions": instructions, "reasoning": {"effort": "low"},
            "text": {"format": {
                "type": "json_schema", "name": "call_observation",
                "strict": True, "schema": schema,
            }},
        }

    async def create(self, **request: Any) -> Any:
        if request.pop("extra_body", None) is not None:
            request.pop("extra_headers", None)
            request.update(self._agent)
        return await self._client.responses.create(**request)


def observation_input(case: dict) -> ObservationInput:
    entries = tuple(
        ConversationEntry(
            role, f"t{index}", (f"c{index}",), text, 1, 1, 1,
            index * 2000, index * 2000 + 1000,
        )
        for index, (role, text) in enumerate(case["turns"])
    )
    reply = entries[-1]
    orders = case.get("orders")
    expected = case.get("expected_response")
    return ObservationInput(
        "eval-call", reply.turn_id, reply.event_ids, 1, 1, 1, reply.text,
        expected_answer=expected, checkpoint=expected, conversation=entries,
        reference_address=ADDRESS,
        reference_orders=None if orders is None else tuple(
            OpenOrder(order_id, text, "OPEN", datetime.fromisoformat(created))
            for order_id, text, created in orders
        ),
        current_issue_description=case.get("current_issue"),
        workflow_context=WorkflowContext(
            "intake", True, case.get("safety_cleared", False), False, False,
        ),
    )


def checked_values(observation: Any, expected: dict) -> dict:
    """The observed values for the expected keys; a met "contains" check echoes its words."""
    data = observation.model_dump()
    assessment = data.get("question_assessment") or {}
    values = {}
    for key, wanted in expected.items():
        if key == "question_kind":
            actual = assessment.get("kind")
        elif key == "safety_coverage":
            actual = sorted(assessment.get(key, []))
        elif key in {"street_number", "street_name", "city"}:
            # The gateway stores a mismatched value as uncertain.
            actual = next((
                [fact["state"], fact["value"], fact["match"]]
                for fact in data[key] if fact["state"] != "negated"
            ), None)
        elif key == "negated_street_number":
            actual = next((
                fact["value"] for fact in data["street_number"] if fact["state"] == "negated"
            ), None)
        elif key.endswith("~"):
            text = json.dumps(data[key[:-1]]).lower()
            actual = wanted if all(word.lower() in text for word in wanted) else text
        else:
            actual = data.get(key)
        values[key] = actual
    return values


async def run_case(observer: CallObserver, kind: str, case: dict) -> dict:
    try:
        if kind == "duplicates":
            orders = tuple(OpenOrder(item, text, "OPEN") for item, text in case["orders"])
            return {
                item.order_id: item.decision
                for item in await observer.verify_duplicates(case["issue"], orders)
            }
        result = await observer.interpret(observation_input(case))
        if result.observation is None:
            return {"error": "observation was rejected"}
        return checked_values(result.observation, case["expect"])
    except Exception as error:  # A failed case must not end the run.
        return {"error": f"{type(error).__name__}: {error}"}


def row(kind: str, case: dict, actual: dict) -> dict[str, str]:
    said = case["turns"] if kind == "observer" else [case["issue"], case["orders"]]
    return {
        "name": case["name"], "kind": kind, "input": json.dumps(said),
        "expected": json.dumps(case["expect"], sort_keys=True),
        "actual": json.dumps(actual, sort_keys=True),
    }


async def publish(client: Any, run_name: str, model: str, rows: list[dict[str, str]]) -> str:
    """Record the results as a run of one Foundry evaluation, graded there."""
    evaluation = None
    async for item in client.evals.list():
        if item.name == EVALUATION:
            evaluation = item
            break
    if evaluation is None:
        evaluation = await client.evals.create(
            name=EVALUATION,
            data_source_config={
                "type": "custom",
                "item_schema": {
                    "type": "object",
                    "properties": {key: {"type": "string"} for key in rows[0]},
                    "required": list(rows[0]),
                },
            },
            testing_criteria=[{
                "type": "string_check", "name": "matches_expected",
                "input": "{{item.actual}}", "operation": "eq", "reference": "{{item.expected}}",
            }],
        )
    run = await client.evals.runs.create(
        evaluation.id,
        name=run_name,
        metadata={"model": model},
        data_source={
            "type": "jsonl",
            "source": {"type": "file_content", "content": [{"item": item} for item in rows]},
        },
    )
    while run.status not in {"completed", "failed", "canceled"}:
        await asyncio.sleep(5)
        run = await client.evals.runs.retrieve(run.id, eval_id=evaluation.id)
    counts = run.result_counts
    summary = f"Foundry run {run_name!r} {run.status}: {counts.passed}/{counts.total} passed"
    return f"{summary}\n{url}" if (url := getattr(run, "report_url", None)) else summary


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=ROOT / "src/gateway/.env")
    parser.add_argument("--model", help="Model deployment; default: the published agent's")
    parser.add_argument("--repeat", type=int, default=1, help="Runs per case")
    parser.add_argument("--publish", metavar="RUN_NAME", help="Also record a Foundry eval run")
    parser.add_argument(
        "--prompt-dir", type=Path, default=ROOT / "voice",
        help="Folder holding call-observer.yaml and its schema",
    )
    options = parser.parse_args()
    load_local_environment(options.env_file)
    from os import environ

    cases = json.loads((ROOT / "voice/evals/observer_cases.json").read_text())
    config = yaml.safe_load((options.prompt_dir / "call-observer.yaml").read_text())
    schema = json.loads((options.prompt_dir / "call-observer-schema.json").read_text())
    async with (
        AzureCliCredential() as credential,
        AIProjectClient(environ["FOUNDRY_PROJECT_ENDPOINT"], credential) as project,
    ):
        model = options.model
        if model is None:
            agent = await project.agents.get(environ["FOUNDRY_CALL_OBSERVER_AGENT_NAME"])
            definition = agent.versions.latest.definition
            assert isinstance(definition, PromptAgentDefinition)
            model = definition.model
        # Retries keep the model's rate limit from showing up as a failed case.
        async with project.get_openai_client(max_retries=8) as client:
            observer = CallObserver(
                LocalAgent(client, model, config["instructions"], schema),  # type: ignore[arg-type]
                agent_name="call-observer", agent_version="1", model=model, timeout=60,
            )
            selected = [
                (kind, case) for kind in ("observer", "duplicates") for case in cases[kind]
            ] * options.repeat
            # Request timeouts include queueing, so start no more than the observer runs at once.
            slots = asyncio.Semaphore(2)

            async def limited(item: tuple[str, dict]) -> dict:
                async with slots:
                    return await run_case(observer, *item)

            results = await asyncio.gather(*map(limited, selected))
            rows = [
                row(kind, case, actual)
                for (kind, case), actual in zip(selected, results, strict=True)
            ]
            failed = [item for item in rows if item["actual"] != item["expected"]]
            for item in failed:
                print(f"FAIL {item['kind']}: {item['name']}: {item['actual']}")
            print(f"{len(rows) - len(failed)}/{len(rows)} passed (model {model})")
            if options.publish:
                print(await publish(client, options.publish, model, rows))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
