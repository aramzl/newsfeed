import json

import httpx
import pytest

from digest.config import OllamaSettings
from digest.ollama import (
    OllamaClient,
    OllamaError,
    OllamaUnavailable,
    extract_json_object,
    normalize_model_name,
)

from .conftest import ollama_transport


def settings(**overrides) -> OllamaSettings:
    base = {
        "host": "http://localhost:11434",
        "scoring_model": "test-scorer",
        "summary_model": "test-summarizer",
        "embedding_model": "test-embedder",
        "timeout_seconds": 5,
        "max_retries": 0,
    }
    base.update(overrides)
    return OllamaSettings(**base)


def client(transport: httpx.MockTransport, **overrides) -> OllamaClient:
    config = settings(**overrides)
    return OllamaClient(
        config, client=httpx.Client(transport=transport, base_url=config.host)
    )


class TestNormalizeModelName:
    def test_adds_latest_tag(self):
        assert normalize_model_name("mistral") == "mistral:latest"

    def test_leaves_explicit_tag(self):
        assert normalize_model_name("mistral:7b") == "mistral:7b"


class TestExtractJsonObject:
    def test_plain_json(self):
        assert extract_json_object('{"score": 0.5}') == {"score": 0.5}

    def test_json_in_a_code_fence(self):
        assert extract_json_object('```json\n{"score": 1}\n```') == {"score": 1}

    def test_json_surrounded_by_prose(self):
        assert extract_json_object('Sure! {"score": 0.2} Hope that helps.') == {"score": 0.2}

    def test_non_object_json_is_rejected(self):
        with pytest.raises(OllamaError):
            extract_json_object("[1, 2, 3]")

    def test_garbage_is_rejected(self):
        with pytest.raises(OllamaError, match="did not return a JSON object"):
            extract_json_object("I think it is quite relevant")


class TestCheckReady:
    def test_passes_when_models_are_present(self):
        with client(ollama_transport()) as ollama:
            ollama.check_ready(["test-scorer", "test-summarizer", "test-embedder"])

    def test_tolerates_a_missing_latest_tag_in_config(self):
        with client(ollama_transport(models=["qwen2.5:14b"])) as ollama:
            ollama.check_ready(["qwen2.5:14b"])

    def test_names_the_pull_command_for_missing_models(self):
        with (
            client(ollama_transport(models=["test-scorer:latest"])) as ollama,
            pytest.raises(OllamaUnavailable, match="ollama pull test-embedder"),
        ):
            ollama.check_ready(["test-scorer", "test-embedder"])

    def test_unreachable_server_explains_how_to_start_it(self):
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        with (
            client(httpx.MockTransport(refuse)) as ollama,
            pytest.raises(OllamaUnavailable, match="ollama serve"),
        ):
            ollama.check_ready(["test-scorer"])


class TestGenerate:
    def test_returns_the_response_text(self):
        with client(ollama_transport(summary="Two sentences here. And another.")) as ollama:
            assert ollama.generate("test-summarizer", "prompt") == "Two sentences here. And another."

    def test_json_mode_parses_the_object(self):
        with client(ollama_transport(score=0.42, reason="because")) as ollama:
            payload = ollama.generate_json("test-scorer", "prompt")
        assert payload == {"score": 0.42, "reason": "because"}

    def test_sends_the_configured_model_and_no_streaming(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"response": "ok"})

        with client(httpx.MockTransport(handler)) as ollama:
            ollama.generate("my-model:latest", "prompt", temperature=0.3)

        assert seen["model"] == "my-model:latest"
        assert seen["stream"] is False
        assert seen["options"]["temperature"] == 0.3

    def test_server_error_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "bad request"})

        with (
            client(httpx.MockTransport(handler)) as ollama,
            pytest.raises(OllamaError, match="HTTP 400"),
        ):
            ollama.generate("m", "p")

    def test_retries_a_transient_failure(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(503, json={"error": "loading model"})
            return httpx.Response(200, json={"response": "recovered"})

        with client(httpx.MockTransport(handler), max_retries=1) as ollama:
            assert ollama.generate("m", "p") == "recovered"
        assert attempts["n"] == 2

    def test_gives_up_after_the_retry_budget(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "still loading"})

        with (
            client(httpx.MockTransport(handler), max_retries=1) as ollama,
            pytest.raises(OllamaError, match="after 2 attempts"),
        ):
            ollama.generate("m", "p")


class TestEmbed:
    def test_returns_the_vector(self):
        with client(ollama_transport(embedding=[0.5, 0.25])) as ollama:
            assert ollama.embed("test-embedder", "text") == [0.5, 0.25]

    def test_falls_back_to_the_legacy_endpoint(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/embed":
                return httpx.Response(404, json={"error": "unknown endpoint"})
            return httpx.Response(200, json={"embedding": [1.0, 2.0]})

        with client(httpx.MockTransport(handler)) as ollama:
            assert ollama.embed("test-embedder", "text") == [1.0, 2.0]

    def test_empty_embedding_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"embeddings": []})

        with (
            client(httpx.MockTransport(handler)) as ollama,
            pytest.raises(OllamaError, match="no embedding"),
        ):
            ollama.embed("test-embedder", "text")


class TestReasoningModels:
    def test_thinking_is_disabled_by_default(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"response": "ok"})

        with client(httpx.MockTransport(handler)) as ollama:
            ollama.generate("m", "p")
        assert seen["think"] is False

    def test_falls_back_to_the_thinking_field(self):
        """A reasoning model that ignores `think: false` still answers usefully."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"response": "", "thinking": '{"score": 0.7, "reason": "fine"}'}
            )

        with client(httpx.MockTransport(handler)) as ollama:
            assert ollama.generate_json("m", "p") == {"score": 0.7, "reason": "fine"}

    def test_retries_without_the_think_field_when_rejected(self):
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            calls.append(payload)
            if "think" in payload:
                return httpx.Response(400, json={"error": "unknown field think"})
            return httpx.Response(200, json={"response": "recovered"})

        with client(httpx.MockTransport(handler)) as ollama:
            assert ollama.generate("m", "p") == "recovered"
            # The flag stays off for subsequent calls.
            ollama.generate("m", "p2")

        assert "think" in calls[0]
        assert "think" not in calls[1]
        assert "think" not in calls[2]

    def test_other_errors_are_not_retried(self):
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(400, json={"error": "model not found"})

        with client(httpx.MockTransport(handler)) as ollama, pytest.raises(OllamaError):
            ollama.generate("m", "p")
        assert calls["n"] == 1
