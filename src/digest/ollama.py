"""Client for the local Ollama HTTP API.

Model names always come from config; nothing here hardcodes one.
"""

from __future__ import annotations

import json
import logging
import re
import time
from types import TracebackType
from typing import Any, Self

import httpx

from .config import OllamaSettings
from .http import RETRY_STATUS, backoff_delay

log = logging.getLogger(__name__)

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


class OllamaError(Exception):
    """An Ollama call failed after exhausting its retries."""


class OllamaUnavailable(OllamaError):
    """Ollama is unreachable, or a configured model is not pulled."""


def normalize_model_name(name: str) -> str:
    """``mistral`` and ``mistral:latest`` name the same model."""
    return name if ":" in name else f"{name}:latest"


def extract_json_object(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model response.

    Models wrap JSON in prose or code fences often enough that this is worth
    doing rather than failing the article.
    """
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    match = _JSON_OBJECT_RE.search(text)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    raise OllamaError(f"model did not return a JSON object: {text[:200]!r}")


class OllamaClient:
    """Blocking Ollama client with bounded retries."""

    def __init__(self, settings: OllamaSettings, *, client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._client = client or httpx.Client(
            base_url=settings.host, timeout=settings.timeout_seconds
        )
        # Older Ollama builds reject the `think` field; detected on first use.
        self._supports_think_flag = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # ----------------------------------------------------------------- #
    # transport
    # ----------------------------------------------------------------- #

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        attempts = self._settings.max_retries + 1
        last_error = "no attempt made"

        for attempt in range(1, attempts + 1):
            try:
                response = self._client.post(path, json=payload)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                log.debug("POST %s failed (attempt %d/%d): %s", path, attempt, attempts, last_error)
            else:
                if response.status_code in RETRY_STATUS:
                    last_error = f"HTTP {response.status_code}"
                    log.debug("POST %s returned %d", path, response.status_code)
                elif response.is_error:
                    raise OllamaError(
                        f"POST {path} failed: HTTP {response.status_code} {response.text[:200]}"
                    )
                else:
                    return response.json()

            if attempt < attempts:
                time.sleep(backoff_delay(attempt))

        raise OllamaError(f"POST {path} failed after {attempts} attempts: {last_error}")

    # ----------------------------------------------------------------- #
    # readiness
    # ----------------------------------------------------------------- #

    def list_models(self) -> list[str]:
        try:
            response = self._client.get("/api/tags")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise OllamaUnavailable(
                f"Ollama is not reachable at {self._settings.host} ({exc}). "
                "Start it with `ollama serve` or launch the Ollama app."
            ) from exc
        return [model["name"] for model in response.json().get("models", [])]

    def check_ready(self, required_models: list[str]) -> None:
        """Verify Ollama is up and every required model is pulled.

        Raises :class:`OllamaUnavailable` naming the exact ``ollama pull`` to run.
        """
        available = {normalize_model_name(name) for name in self.list_models()}
        missing = [m for m in required_models if normalize_model_name(m) not in available]
        if missing:
            pulls = "\n".join(f"  ollama pull {model}" for model in missing)
            raise OllamaUnavailable(
                f"Configured model(s) not pulled: {', '.join(missing)}\nRun:\n{pulls}"
            )
        log.info("Ollama ready at %s; models present: %s", self._settings.host, required_models)

    # ----------------------------------------------------------------- #
    # inference
    # ----------------------------------------------------------------- #

    def generate(
        self,
        model: str,
        prompt: str,
        *,
        temperature: float = 0.0,
        json_format: bool = False,
        schema: dict[str, Any] | None = None,
        num_predict: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if schema is not None:
            # Structured output: Ollama constrains decoding to this JSON schema.
            payload["format"] = schema
        elif json_format:
            payload["format"] = "json"
        if num_predict is not None:
            payload["options"]["num_predict"] = num_predict
        if self._supports_think_flag:
            # Reasoning models otherwise put the answer in `thinking` and leave
            # `response` empty, which looks exactly like a model that failed.
            payload["think"] = False

        try:
            data = self._post("/api/generate", payload)
        except OllamaError as exc:
            if not self._supports_think_flag or "think" not in str(exc).lower():
                raise
            log.info("Ollama rejected the `think` field; retrying without it")
            self._supports_think_flag = False
            payload.pop("think", None)
            data = self._post("/api/generate", payload)

        text = str(data.get("response") or "").strip()
        if not text:
            # Thinking could not be disabled; the answer is in `thinking`.
            text = str(data.get("thinking") or "").strip()
        return text

    def generate_json(
        self, model: str, prompt: str, *, temperature: float = 0.0
    ) -> dict[str, Any]:
        """Generate with ``format=json`` and parse the result."""
        return extract_json_object(self.generate(model, prompt, temperature=temperature,
                                                 json_format=True))

    def generate_structured(
        self,
        model: str,
        prompt: str,
        schema: dict[str, Any],
        *,
        temperature: float = 0.0,
        num_predict: int | None = None,
    ) -> dict[str, Any]:
        """Generate JSON constrained to ``schema`` and parse the result."""
        return extract_json_object(
            self.generate(model, prompt, temperature=temperature, schema=schema,
                          num_predict=num_predict)
        )

    def embed(self, model: str, text: str) -> list[float]:
        """Embed one string. Falls back to the legacy endpoint on older servers."""
        try:
            data = self._post("/api/embed", {"model": model, "input": text})
            vectors = data.get("embeddings")
            if vectors:
                return [float(x) for x in vectors[0]]
            if data.get("embedding"):
                return [float(x) for x in data["embedding"]]
        except OllamaError as exc:
            log.debug("/api/embed unavailable (%s); trying /api/embeddings", exc)

        data = self._post("/api/embeddings", {"model": model, "prompt": text})
        embedding = data.get("embedding")
        if not embedding:
            raise OllamaError(f"model {model!r} returned no embedding")
        return [float(x) for x in embedding]
