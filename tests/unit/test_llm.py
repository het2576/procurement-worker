"""T4.1: LLM adapter layer — retries, fake client, SDK error mapping, secrecy. No network."""

from __future__ import annotations

import logging
import random
import socket
from types import SimpleNamespace
from typing import Any

import pytest

from procurement_worker.config import load_settings
from procurement_worker.errors import (
    ConfigError,
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
)
from procurement_worker.llm import (
    AnthropicLLMClient,
    FakeLLMClient,
    LLMResponse,
    OpenAICompatibleLLMClient,
    Permanent,
    Respond,
    Timeout,
    Transient,
    call_with_retries,
    make_llm_client,
)
from tests.support import test_settings as settings_for

SECRET = "sk-test-DO-NOT-LEAK-0123456789"


def run(script: list[Any], max_retries: int = 2) -> tuple[Any, list[Any], list[float], Any]:
    fake = FakeLLMClient(script)
    attempts: list[Any] = []
    sleeps: list[float] = []

    def call() -> LLMResponse:
        return fake.complete(system="s", user="u", timeout_s=5, max_output_tokens=10)

    try:
        result: Any = call_with_retries(
            call,
            max_retries=max_retries,
            sleep=sleeps.append,
            rng=random.Random(7),
            on_attempt=lambda n, e, d: attempts.append((n, type(e).__name__ if e else None, d)),
        )
    except Exception as exc:
        result = exc
    return result, attempts, sleeps, fake


# ---- call_with_retries -------------------------------------------------------------------


def test_transient_then_success() -> None:
    result, attempts, sleeps, fake = run([Transient(), Transient(), Respond('{"ok": 1}')])
    assert isinstance(result, LLMResponse) and result.text == '{"ok": 1}'
    assert [a[0] for a in attempts] == [1, 2, 3]
    assert [a[1] for a in attempts] == ["LLMTransientError", "LLMTransientError", None]
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= 0.5 and 0 <= sleeps[1] <= 1.0
    assert len(fake.calls) == 3


def test_transient_exhausted() -> None:
    result, attempts, sleeps, _ = run([Transient()], max_retries=2)
    assert isinstance(result, LLMTransientError)
    assert len(attempts) == 3 and len(sleeps) == 2


@pytest.mark.parametrize(
    ("step", "error"), [(Timeout(), LLMTimeoutError), (Permanent(), LLMPermanentError)]
)
def test_timeouts_and_permanent_errors_are_not_retried(step: Any, error: type) -> None:
    result, attempts, sleeps, fake = run([step, Respond("{}")])
    assert isinstance(result, error)
    assert len(attempts) == 1 and sleeps == [] and len(fake.calls) == 1


def test_backoff_is_capped() -> None:
    _, _, sleeps, _ = run([Transient()], max_retries=6)
    caps = [min(4.0, 0.5 * 2**n) for n in range(6)]
    assert all(0 <= s <= c for s, c in zip(sleeps, caps, strict=True))


# ---- FakeLLMClient ---------------------------------------------------------------------


def test_fake_records_calls_and_repeats_the_last_step() -> None:
    fake = FakeLLMClient([Respond("a"), Respond("b")])
    texts = [
        fake.complete(system="S", user=f"U{i}", timeout_s=3, max_output_tokens=9).text
        for i in range(3)
    ]
    assert texts == ["a", "b", "b"]
    assert [c.user for c in fake.calls] == ["U0", "U1", "U2"]
    assert fake.calls[0].timeout_s == 3 and fake.calls[0].max_output_tokens == 9


def test_fake_needs_a_script() -> None:
    with pytest.raises(ValueError):
        FakeLLMClient([])


# ---- SDK adapters: exception mapping (no HTTP) ---------------------------------------------


def _sdk_errors(sdk: Any) -> list[tuple[Exception, type]]:
    import httpx2

    req = httpx2.Request("POST", "https://llm.example.invalid/v1")

    def status(cls: Any, code: int) -> Exception:
        return cls(f"boom {SECRET}", response=httpx2.Response(code, request=req), body=None)

    return [
        (sdk.APITimeoutError(request=req), LLMTimeoutError),
        (sdk.APIConnectionError(request=req), LLMTransientError),
        (status(sdk.RateLimitError, 429), LLMTransientError),
        (status(sdk.InternalServerError, 500), LLMTransientError),
        (status(sdk.APIStatusError, 503), LLMTransientError),
        (status(sdk.AuthenticationError, 401), LLMPermanentError),
        (status(sdk.BadRequestError, 400), LLMPermanentError),
        (status(sdk.NotFoundError, 404), LLMPermanentError),
    ]


def _anthropic() -> AnthropicLLMClient:
    return AnthropicLLMClient(api_key=SECRET, model="test-model", timeout_s=7)


def _openai() -> OpenAICompatibleLLMClient:
    return OpenAICompatibleLLMClient(
        base_url="https://llm.example.invalid/v1", model="test-model", timeout_s=7, api_key=SECRET
    )


def _patch_create(client: Any, fn: Any) -> None:
    resource = (
        client._client.messages
        if isinstance(client, AnthropicLLMClient)
        else client._client.chat.completions
    )
    resource.create = fn


@pytest.mark.parametrize("factory", [_anthropic, _openai], ids=["anthropic", "openai"])
def test_sdk_exception_mapping(factory: Any) -> None:
    client = factory()
    for exc, expected in _sdk_errors(client._sdk):

        def raise_it(*_a: Any, _exc: Exception = exc, **_k: Any) -> Any:
            raise _exc

        _patch_create(client, raise_it)
        with pytest.raises(expected) as info:
            client.complete(system="s", user="u", timeout_s=1, max_output_tokens=5)
        assert SECRET not in str(info.value), type(exc).__name__
        assert type(exc).__name__ in str(info.value)


def test_timeout_is_mapped_before_connection_error() -> None:
    client = _anthropic()
    assert issubclass(client._sdk.APITimeoutError, client._sdk.APIConnectionError)


def test_sdk_clients_never_retry_and_use_the_timeout() -> None:
    for client in (_anthropic(), _openai()):
        assert client._client.max_retries == 0
        assert client._client.timeout == 7


def test_anthropic_request_and_response() -> None:
    client = _anthropic()
    seen: dict[str, Any] = {}

    def create(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='{"summary": "x"}')],
            model="test-model-001",
            usage=SimpleNamespace(input_tokens=11, output_tokens=5),
            id="msg_1",
        )

    _patch_create(client, create)
    resp = client.complete(system="SYS", user="USER", timeout_s=3, max_output_tokens=99)
    assert resp.text == '{"summary": "x"}' and resp.model == "test-model-001"
    assert (resp.input_tokens, resp.output_tokens, resp.request_id) == (11, 5, "msg_1")
    assert seen["system"] == "SYS" and seen["max_tokens"] == 99 and seen["timeout"] == 3
    assert seen["messages"] == [{"role": "user", "content": "USER"}]


def test_openai_requests_json_at_temperature_zero() -> None:
    client = _openai()
    seen: dict[str, Any] = {}

    def create(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"a": 1}'))],
            model="test-model",
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4),
            id="chatcmpl-1",
        )

    _patch_create(client, create)
    resp = client.complete(system="SYS", user="USER", timeout_s=3, max_output_tokens=50)
    assert resp.text == '{"a": 1}' and resp.output_tokens == 4
    assert seen["response_format"] == {"type": "json_object"}
    assert seen["temperature"] == 0 and seen["max_tokens"] == 50
    assert seen["messages"][0] == {"role": "system", "content": "SYS"}
    assert "reasoning_effort" not in seen  # unset: the server's default thinking level


def _ok_completion(seen: dict[str, Any]) -> Any:
    def create(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
            model="test-model",
            usage=None,
            id="chatcmpl-2",
        )

    return create


def test_openai_sends_reasoning_effort_when_configured() -> None:
    client = OpenAICompatibleLLMClient(
        base_url="https://llm.example.invalid/v1",
        model="test-model",
        timeout_s=7,
        api_key=SECRET,
        reasoning_effort="low",
    )
    seen: dict[str, Any] = {}
    _patch_create(client, _ok_completion(seen))
    client.complete(system="SYS", user="USER", timeout_s=3, max_output_tokens=50)
    assert seen["reasoning_effort"] == "low"
    assert seen["max_tokens"] == 50 and seen["response_format"] == {"type": "json_object"}
    assert SECRET not in repr(client)


# ---- secrecy ----------------------------------------------------------------------------


def test_api_key_never_leaks(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clients = [_anthropic(), _openai()]
    for client in clients:
        assert SECRET not in repr(client) and SECRET not in str(client)
        for exc, _ in _sdk_errors(client._sdk):

            def raise_it(*_a: Any, _exc: Exception = exc, **_k: Any) -> Any:
                raise _exc

            _patch_create(client, raise_it)
            with pytest.raises(Exception) as info:
                call_with_retries(
                    lambda c=client: c.complete(
                        system="s", user="u", timeout_s=1, max_output_tokens=5
                    ),
                    max_retries=1,
                    sleep=lambda _d: None,
                    rng=random.Random(1),
                )
            assert SECRET not in str(info.value) and SECRET not in repr(info.value)
    assert SECRET not in caplog.text
    settings = settings_for(llm_provider="anthropic", llm_model="m", llm_api_key=SECRET)
    assert SECRET not in repr(settings) and SECRET not in str(settings.model_dump())


# ---- factory ----------------------------------------------------------------------------


def test_make_llm_client_defaults_to_fake() -> None:
    assert make_llm_client(settings_for()).provider == "fake"


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"llm_provider": "anthropic", "llm_model": "m"}, "PW_LLM_API_KEY"),
        ({"llm_provider": "anthropic", "llm_api_key": SECRET}, "PW_LLM_MODEL"),
        ({"llm_provider": "openai_compatible", "llm_model": "m"}, "PW_LLM_BASE_URL"),
        ({"llm_provider": "openai_compatible", "llm_base_url": "http://x/v1"}, "PW_LLM_MODEL"),
    ],
)
def test_make_llm_client_config_errors(overrides: dict[str, Any], needle: str) -> None:
    with pytest.raises(ConfigError, match=needle) as info:
        make_llm_client(settings_for(**overrides))
    assert SECRET not in str(info.value)


def test_make_llm_client_builds_real_adapters_without_network() -> None:
    a = make_llm_client(settings_for(llm_provider="anthropic", llm_model="m", llm_api_key=SECRET))
    o = make_llm_client(
        settings_for(
            llm_provider="openai_compatible", llm_model="m", llm_base_url="http://local/v1"
        )
    )
    assert (a.provider, o.provider) == ("anthropic", "openai_compatible")


def test_make_llm_client_passes_reasoning_effort() -> None:
    base = {"llm_provider": "openai_compatible", "llm_model": "m", "llm_base_url": "http://x/v1"}
    with_effort = make_llm_client(settings_for(**base, llm_reasoning_effort="low"))
    without = make_llm_client(settings_for(**base))
    assert isinstance(with_effort, OpenAICompatibleLLMClient)
    assert isinstance(without, OpenAICompatibleLLMClient)
    assert (with_effort.reasoning_effort, without.reasoning_effort) == ("low", None)


def test_reasoning_effort_is_refused_for_anthropic() -> None:
    settings = settings_for(
        llm_provider="anthropic", llm_model="m", llm_api_key=SECRET, llm_reasoning_effort="low"
    )
    with pytest.raises(ConfigError, match="PW_LLM_REASONING_EFFORT") as info:
        make_llm_client(settings)
    assert SECRET not in str(info.value)


def test_unknown_reasoning_effort_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PW_LLM_REASONING_EFFORT", "lowest")
    with pytest.raises(ConfigError, match="reasoning_effort"):
        load_settings(env_file=None)


def test_network_is_blocked_in_tests() -> None:
    with pytest.raises(RuntimeError, match="network access"):
        socket.create_connection(("192.0.2.1", 80), timeout=0.1)
