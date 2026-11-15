from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

# on_event(event_name, details): lets the caller log what the model is doing without this module knowing about logging.
ProgressCallback = Callable[[str, dict[str, Any]], None]

_FIELD = re.compile(r'"([A-Za-z_]+)"\s*:')
_NS = 1_000_000_000


class OllamaError(RuntimeError):
    """Raised when the local Ollama server is unreachable or returns an unusable answer."""


class _StreamState:
    def __init__(self) -> None:
        self.started = time.perf_counter()
        self.first_token_at: float | None = None
        self.chunks = 0
        self.text = ""
        self.final: dict[str, Any] = {}
        self.done_reason: str | None = None

    def current_field(self) -> str | None:
        """Name of the JSON field the model wrote most recently, e.g. 'missing_skills'."""
        fields = _FIELD.findall(self.text)
        return fields[-1] if fields else None


def _seconds(value: object) -> float | None:
    return round(value / _NS, 2) if isinstance(value, (int, float)) else None


def _metrics(state: _StreamState) -> dict[str, Any]:
    """Ollama's own timing and token counters from the final streamed chunk."""
    final = state.final
    eval_s = _seconds(final.get("eval_duration"))
    eval_count = final.get("eval_count")
    return {
        "done_reason": state.done_reason,
        "total_s": _seconds(final.get("total_duration")),
        "model_load_s": _seconds(final.get("load_duration")),
        "prompt_tokens": final.get("prompt_eval_count"),
        "prompt_eval_s": _seconds(final.get("prompt_eval_duration")),
        "completion_tokens": eval_count,
        "generation_s": eval_s,
        "tokens_per_s": round(eval_count / eval_s, 1) if eval_s and isinstance(eval_count, int) else None,
        "answer_chars": len(state.text),
    }


def _apply_chunk(line: str, state: _StreamState, emit: ProgressCallback) -> None:
    try:
        chunk = json.loads(line)
    except ValueError as exc:
        raise OllamaError("Ollama returned a non-JSON response") from exc
    if not isinstance(chunk, dict):
        raise OllamaError("Ollama returned a non-JSON response")
    if chunk.get("error"):
        raise OllamaError(f"Ollama error: {chunk['error']}")
    piece = (chunk.get("message") or {}).get("content") or ""
    if piece:
        if state.first_token_at is None:
            state.first_token_at = time.perf_counter()
            emit("first_token", {"seconds_to_first_token": round(state.first_token_at - state.started, 1)})
        state.chunks += 1
        state.text += piece
    if chunk.get("done_reason"):
        state.done_reason = chunk["done_reason"]
    if chunk.get("done"):
        state.final = chunk


async def _heartbeat(state: _StreamState, emit: ProgressCallback, interval: float) -> None:
    """Periodic progress line while the model is busy (Ollama sends nothing during load/prompt evaluation)."""
    while True:
        await asyncio.sleep(interval)
        now = time.perf_counter()
        if state.first_token_at is None:
            emit("waiting", {"phase": "loading_model_or_evaluating_prompt", "elapsed_s": round(now - state.started)})
            continue
        generating_s = now - state.first_token_at
        emit("generating", {
            "elapsed_s": round(now - state.started), "chunks": state.chunks, "chars": len(state.text),
            "tokens_per_s": round(state.chunks / generating_s, 1) if generating_s > 0 else None,
            "current_field": state.current_field(), "findings_so_far": state.text.count('"requirement"'),
        })


@dataclass(frozen=True, slots=True)
class OllamaClient:
    client_factory: Callable[[], httpx.AsyncClient]
    base_url: str
    model: str
    num_ctx: int = 16384
    keep_alive: str = "10m"

    async def loaded_models(self) -> list[dict[str, Any]]:
        """Models currently resident in memory (GET /api/ps); empty list if the call fails."""
        try:
            async with self.client_factory() as client:
                response = await client.get(f"{self.base_url}/api/ps")
                response.raise_for_status()
            models = response.json().get("models", [])
        except (httpx.HTTPError, ValueError, AttributeError):
            return []
        return models if isinstance(models, list) else []

    async def chat_json(
        self, messages: list[dict[str, str]], schema: dict[str, Any], temperature: float = 0.1,
        on_event: ProgressCallback | None = None, heartbeat_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Stream a chat request constrained to a JSON schema; report progress through on_event; return parsed JSON.

        Events: model_status, request_sent, waiting (model loading / prompt evaluation), first_token,
        generating (periodic), completed (Ollama's own timing and token counters).
        """
        emit: ProgressCallback = on_event or (lambda event, data: None)
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "think": False,  # Reasoning tokens are slow and would compete with the structured answer.
            "format": schema,
            "keep_alive": self.keep_alive,
            "options": {"temperature": temperature, "num_ctx": self.num_ctx},
        }
        if on_event:
            loaded = next((m for m in await self.loaded_models() if m.get("name") == self.model), None)
            emit("model_status", {
                "model_loaded": loaded is not None,
                "size_vram_gb": round(loaded["size_vram"] / 1024**3, 1) if loaded and loaded.get("size_vram") else None,
                "expires_at": loaded.get("expires_at") if loaded else None,
            })
        emit("request_sent", {
            "url": f"{self.base_url}/api/chat", "model": self.model, "keep_alive": self.keep_alive,
            "prompt_chars": sum(len(message["content"]) for message in messages),
            "num_ctx": self.num_ctx, "temperature": temperature, "think": payload["think"],
            "schema_fields": list((schema.get("properties") or {}).keys()),
            "messages": [
                {"role": message["role"], "chars": len(message["content"]),
                 # The system message embeds the whole candidate profile: log only its head. User message is logged in full.
                 "content": message["content"] if message["role"] != "system" else message["content"][:300] + "..."}
                for message in messages
            ],
        })
        state = _StreamState()
        heartbeat = asyncio.create_task(_heartbeat(state, emit, heartbeat_seconds))
        try:
            await self._consume(payload, state, emit)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        emit("completed", {**_metrics(state), "answer_preview": state.text[:500]})
        if state.done_reason == "length":
            raise OllamaError("Ollama answer was truncated; increase OLLAMA_NUM_CTX")
        try:
            parsed = json.loads(state.text)
        except ValueError as exc:
            raise OllamaError("Ollama answer was not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise OllamaError("Ollama answer was not a JSON object")
        return parsed

    async def _consume(self, payload: dict[str, Any], state: _StreamState, emit: ProgressCallback) -> None:
        try:
            async with self.client_factory() as client:
                async with client.stream("POST", f"{self.base_url}/api/chat", json=payload) as response:
                    emit("response_started", {"status_code": response.status_code})
                    if response.status_code >= 400:
                        raise OllamaError(f"Ollama returned HTTP {response.status_code} (is model '{self.model}' pulled?)")
                    async for line in response.aiter_lines():
                        if line.strip():
                            _apply_chunk(line, state, emit)
        except httpx.HTTPError as exc:
            raise OllamaError(f"Ollama request failed: {exc.__class__.__name__}") from exc
