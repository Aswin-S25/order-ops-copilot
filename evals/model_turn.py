"""One real model turn with the seven tools: `uv run python -m evals.model_turn`.

Asks about ORD-1001 the way a buyer would, and logs what came back: the kinds of items,
the tools the model chose, tokens and cost. Nothing is executed and nothing is stored.
Uses OPENAI_API_KEY, OPENAI_MODEL and OPENAI_REASONING_EFFORT; well under a cent.
"""

import asyncio

import structlog

from agent.llm_gateway import LLMError, ModelRequest, OpenAIModel, create_openai_client
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from tools.catalog import REGISTRY

INSTRUCTIONS = (
    "You help buyers of an Indian online marketplace with their orders. "
    "Look things up with the tools; never guess an order's status."
)
QUESTION = "Where is my order ORD-1001?"

logger = structlog.get_logger("evals.model_turn")


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    client = create_openai_client(settings)
    model = OpenAIModel(client, settings.openai_model, settings.openai_reasoning_effort)
    request = ModelRequest(
        instructions=INSTRUCTIONS,
        input_items=[{"role": "user", "content": QUESTION}],
        tools=[spec.openai_tool() for spec in REGISTRY.specs.values()],
    )
    try:
        turn = await model.respond(request)
    except LLMError as error:
        logger.error("model_turn_failed", code=error.code)
        raise SystemExit(1) from None
    finally:
        await client.close()
    # The shape of the answer only: never the encrypted reasoning.
    logger.info(
        "model_turn",
        model=turn.model,
        items=[item.get("type") for item in turn.output_items],
        calls=[call.name for call in turn.function_calls],
        text_characters=len(turn.text),
        input_tokens=turn.usage.input_tokens,
        output_tokens=turn.usage.output_tokens,
        reasoning_tokens=turn.usage.reasoning_tokens,
        cost_usd_micros=turn.cost_usd_micros,
        incomplete=turn.incomplete_reason,
    )


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
