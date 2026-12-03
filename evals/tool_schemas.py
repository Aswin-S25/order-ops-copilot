"""Ask OpenAI whether the tool schemas are valid: `uv run python -m evals.tool_schemas`.

One small Responses API request carrying all seven tools, with your OPENAI_API_KEY and
OPENAI_MODEL (a fraction of a cent). The tests check the documented strict-mode rules;
this is the provider's own verdict on the real schemas.
"""

import asyncio

import structlog

from agent.llm_gateway import check_tools, create_openai_client
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from tools.catalog import REGISTRY

logger = structlog.get_logger("evals.tool_schemas")


async def main(settings: Settings) -> None:
    configure_logging(level=settings.log_level, json_logs=settings.env != "dev")
    tools = [spec.openai_tool() for spec in REGISTRY.specs.values()]
    client = create_openai_client(settings)
    try:
        result = await check_tools(client, settings.openai_model, tools)
    finally:
        await client.close()
    if not result.accepted:
        logger.error("tool_schemas_refused", code=result.code, param=result.param)
        raise SystemExit(1)
    logger.info("tool_schemas_accepted", tools=[tool["name"] for tool in tools])


if __name__ == "__main__":
    asyncio.run(main(get_settings()))
