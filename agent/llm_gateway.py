"""The only module that talks to OpenAI (architecture.md §4): everything else asks it.

Step 3.6 brings embeddings; the Responses API arrives with the agent loop (Phase 4).
The API key is unwrapped here and nowhere else, and provider error text never leaves.
"""

from collections.abc import Sequence
from typing import Protocol

import openai
from openai import AsyncOpenAI

from app.config import Settings
from db.models import EMBEDDING_DIMENSIONS

EMBEDDING_BATCH = 64
TIMEOUT_SECONDS = 20.0
MAX_RETRIES = 2


class LLMError(Exception):
    """No usable answer: UNAVAILABLE, RATE_LIMITED, REJECTED or BAD_RESPONSE."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in the same order."""


def create_openai_client(settings: Settings) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=settings.openai_api_key.get_secret_value(),
        timeout=TIMEOUT_SECONDS,
        max_retries=MAX_RETRIES,
    )


class OpenAIEmbedder:
    def __init__(
        self, client: AsyncOpenAI, model: str, dimensions: int = EMBEDDING_DIMENSIONS
    ) -> None:
        self.client = client
        self.model = model
        self.dimensions = dimensions

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBEDDING_BATCH):
            batch = list(texts[start : start + EMBEDDING_BATCH])
            try:
                response = await self.client.embeddings.create(
                    model=self.model, input=batch, dimensions=self.dimensions
                )
            except openai.RateLimitError:
                raise LLMError("RATE_LIMITED") from None
            except (openai.APIConnectionError, openai.InternalServerError):
                raise LLMError("UNAVAILABLE") from None  # includes timeouts
            except openai.APIError:
                raise LLMError("REJECTED") from None

            # The API says which input each vector belongs to; never trust the list order.
            data = sorted(response.data, key=lambda item: item.index)
            if [item.index for item in data] != list(range(len(batch))) or any(
                len(item.embedding) != self.dimensions for item in data
            ):
                raise LLMError("BAD_RESPONSE")
            vectors.extend(item.embedding for item in data)
        return vectors
