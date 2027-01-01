"""The gateway server through its HTTP route, beyond what the shared call-layer suite covers."""

import base64
import copy
import dataclasses
import functools
import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import httpx2
import openai
import psycopg
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from litellm.types.utils import ChatCompletionMessageToolCall, Function

from gateway_harness import read_record, running, stand_in
from harness import CHAT, HOUR, MONDAY, PEAK, PRICES, blank_pdf
from labllm import (
    CeilingReached,
    ChatReply,
    Gateway,
    GatewayUnreachable,
    JevReply,
    Model,
    ProviderExhausted,
    ProviderUnavailable,
    Rejected,
    files,
    wire,
)
from labllm.client import HttpTransport
from labllm.peak import MARGIN_S
from labllm.retry import BUDGET_S
from labllm.server import Attempt, Prices, Provider, Record, Server
from labllm.server.__main__ import main
from labllm.server.chat import LiteLLMChat, request
from labllm.server.jev import GeminiJev, Jev, OpenAIJev, TypeSafeJev
from labllm.server.limits import RateLimit
from labllm.server.prices import litellm
from labllm.server.settings import load
from labllm.testing import FakeClock, FakeGateway, Price

DEEPSEEK = "deepseek-v4-flash"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


@contextmanager
def gateway(
    conninfo: str,
    providers: Mapping[str, Provider],
    prices: Mapping[str, Price] = PRICES,
    clock: FakeClock | None = None,
    **settings: Any,
) -> Iterator[Gateway]:
    """A client of a fresh gateway on a fake clock; `settings` go to `Server`."""
    clock = clock or FakeClock()
    with Record(conninfo) as record:
        server = Server(record, Prices(prices), providers, clock=clock, **settings)
        with running(server) as url:
            yield Gateway(repo="tests", person="ann", transport=HttpTransport(url), clock=clock)


def send(
    conninfo: str, provider: Provider, model: Model, *, schema: dict[str, Any] | None = None
) -> ChatReply:
    """Send one chat call through a fresh gateway whose chat provider is `provider`."""
    with gateway(conninfo, {"chat": provider}) as gw, gw.meter("one", ceiling_usd=1.0) as m:
        return m.chat(model, user="answer in json", schema=schema)


class Completion:
    """Plays `litellm.completion`: keeps what it was sent and answers with LiteLLM's own mock.

    Sent tools, it answers by calling the function `calls` names in turn, with its text as the
    arguments.
    """

    def __init__(
        self,
        text: str | list[str] = '{"n": 1}',
        error: Exception | None = None,
        calls: list[str] | None = None,
    ) -> None:
        self.texts = [text] if isinstance(text, str) else text
        self.error = error
        self.calls = calls or ["answer"]
        self.sent: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.sent.append(kwargs)
        if self.error is not None:
            raise self.error
        text = self.texts[min(len(self.sent), len(self.texts)) - 1]
        # LiteLLM takes an empty mock for no mock at all, so an empty reply is emptied after.
        response = litellm().completion(
            model=kwargs["model"], messages=kwargs["messages"], mock_response=text or "-"
        )
        response.choices[0].message.content = text
        if kwargs.get("tools"):
            name = self.calls[min(len(self.sent), len(self.calls)) - 1]
            response.choices[0].message.content = None
            response.choices[0].message.tool_calls = [
                ChatCompletionMessageToolCall(
                    function=Function(name=name, arguments=text), id=f"call_{len(self.sent)}"
                )
            ]
        return response


def test_every_attempt_is_kept_whole_with_its_labels(conninfo: str) -> None:
    provider = stand_in(lambda form: "abc", PRICES)
    with gateway(conninfo, {"chat": provider}) as gw, gw.meter("pass", ceiling_usd=1.0) as m:
        m.chat(CHAT, system="be brief", user="hello", tag="GSE1")
    with psycopg.connect(conninfo) as conn:
        row = conn.execute(
            "SELECT form, reply, usage, cost_usd, person, repo, meter, label, tag FROM exchanges"
        ).fetchone()
    assert row is not None
    form, reply, usage, cost, *labels = row
    assert form["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
    ]
    assert (reply, usage, cost) == (
        {"text": "abc"},
        {"input_tokens": 13, "output_tokens": 3},
        pytest.approx(0.03),
    )
    assert labels == ["ann", "tests", m.id, "pass", "GSE1"]


def test_a_retired_entry_stays_in_the_record_and_the_next_call_pays(conninfo: str) -> None:
    provider = stand_in(lambda form: "abc", PRICES)
    with gateway(conninfo, {"chat": provider}) as gw, gw.meter("retire", ceiling_usd=1.0) as m:
        m.chat(CHAT, user="hello")
        key = read_record(conninfo)[0].key
        # How an admin retires an entry by hand.
        with psycopg.connect(conninfo) as conn:
            conn.execute(
                "UPDATE exchanges SET retired_at = now() WHERE key = %s AND retired_at IS NULL",
                (key,),
            )
        again = m.chat(CHAT, user="hello")
        third = m.chat(CHAT, user="hello")
    assert (again.cached, third.cached) == (False, True)
    assert [(e.key, e.cached) for e in read_record(conninfo)] == [
        (key, False),
        (key, False),
        (key, True),
    ]


def test_a_restart_keeps_each_meters_spend(conninfo: str) -> None:
    provider = stand_in(lambda form: "abc", PRICES)
    with (
        Record(conninfo) as record,
        running(Server(record, Prices(PRICES), {"chat": provider})) as url,
    ):
        gw = Gateway(repo="tests", transport=HttpTransport(url), clock=FakeClock())
        m = gw.meter("long pass", ceiling_usd=0.12)
        m.chat(CHAT, user="one")  # spends 0.03
    port = int(url.rsplit(":", 1)[1])
    with (
        Record(conninfo) as record,
        running(Server(record, Prices(PRICES), {"chat": provider}), port),
        pytest.raises(CeilingReached),
    ):
        m.chat(CHAT, user="two")  # 0.03 spent before the restart, plus 0.10 held


def test_an_attempt_in_flight_through_a_crash_still_holds_its_reservation(conninfo: str) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(form: dict[str, Any]) -> str:
        started.set()
        assert release.wait(timeout=10)
        return "abc"

    def call(user: str) -> bytes:
        form = wire.chat_form(CHAT, user=user, system=None, schema=None)
        meter = {"meter": "m1", "label": "crash", "ceiling_usd": 0.15, "off_peak_only": False}
        return wire.Call(form=form, person="ann", repo="tests", tag=None, **meter).encode()

    clock = FakeClock()
    with Record(conninfo) as record, ThreadPoolExecutor(1) as pool:
        crashing = Server(record, Prices(PRICES), {"chat": stand_in(slow, PRICES)}, clock=clock)
        in_flight = pool.submit(crashing.answer, "/chat", call("one"))
        try:
            assert started.wait(timeout=10)
            # A gateway started over the same record while that attempt is in flight, as after
            # a crash, counts it at its reservation: 0.10 held, and 0.10 more would cross.
            answers = {"chat": stand_in(lambda f: "abc", PRICES)}
            restarted = Server(record, Prices(PRICES), answers, clock=clock)
            with pytest.raises(CeilingReached):
                wire.decode_response(*restarted.answer("/chat", call("two")))
        finally:
            release.set()
        wire.decode_response(*in_flight.result(timeout=10))
    assert [(e.form is not None, e.cost_usd) for e in read_record(conninfo)] == [
        (True, pytest.approx(0.03))
    ]


class BrokenRecord(Record):
    """A record whose database fails on every read of the cache."""

    def entry(self, key: str) -> Any:
        raise psycopg.OperationalError("the database went away")


def test_a_failure_inside_the_gateway_is_gateway_unreachable(conninfo: str) -> None:
    provider = stand_in(lambda form: "abc", PRICES)
    with (
        BrokenRecord(conninfo) as record,
        running(Server(record, Prices(PRICES), {"chat": provider})) as url,
    ):
        m = Gateway(repo="tests", transport=HttpTransport(url), clock=FakeClock()).meter(
            "broken", ceiling_usd=1.0
        )
        with pytest.raises(GatewayUnreachable, match="the database went away"):
            m.chat(CHAT, user="hello")


def test_the_reservation_counts_the_schema_and_system_prompt_as_input(conninfo: str) -> None:
    calls: list[str] = []
    prices = {"by-input": Price(input_usd_per_token=0.001, output_usd_per_token=0.0)}
    provider = stand_in(lambda form: calls.append("sent") or "abc", prices)
    model = Model("openai", "by-input")
    # "hi" alone is 2 bytes; the schema and the system prompt are far more than 50.
    with (
        gateway(conninfo, {"chat": provider}, prices) as gw,
        gw.meter("input", ceiling_usd=0.05) as m,
        pytest.raises(CeilingReached),
    ):
        m.chat(model, system="be brief " * 3, user="hi", schema=SCHEMA)
    assert calls == []


def test_a_model_the_settings_do_not_price_is_priced_from_the_pinned_table(conninfo: str) -> None:
    calls: list[str] = []
    provider = stand_in(lambda form: calls.append("sent") or "abc", {"gpt-5.5": Price(0, 0)})
    # Its output allowance, at the pinned table's price, falls between the two ceilings.
    model = Model("openai", "gpt-5.5", max_output_tokens=1000)
    with gateway(conninfo, {"chat": provider}, prices={}) as gw:
        with gw.meter("too small", ceiling_usd=0.02) as m, pytest.raises(CeilingReached):
            m.chat(model, user="hello")
        with gw.meter("enough", ceiling_usd=0.05) as m:
            m.chat(model, user="hello")
    assert calls == ["sent"]


def test_deepseeks_peak_hours_come_from_the_pinned_table(conninfo: str) -> None:
    clock = FakeClock(MONDAY + 2 * HOUR)  # in DeepSeek's peak hours
    sent_at: list[float] = []
    provider = stand_in(lambda form: sent_at.append(clock.now()) or "abc", {DEEPSEEK: Price(0, 0)})
    server = Server(record := Record(conninfo), Prices(), {"chat": provider}, clock=clock)
    with record, running(server) as url:
        gw = Gateway(repo="tests", transport=HttpTransport(url), clock=clock)
        with gw.meter("night", ceiling_usd=1.0, off_peak_only=True) as m:
            m.chat(Model("deepseek", DEEPSEEK, max_output_tokens=10), user="hello")
    assert sent_at == [MONDAY + 4 * HOUR]


def test_the_peak_margin_is_a_setting(tmp_path: Path) -> None:
    path = tmp_path / "settings.toml"
    path.write_text("peak_margin_minutes = 10\n")
    assert (load(path).peak_margin_s, load(None).peak_margin_s) == (600.0, MARGIN_S)


def test_the_gateway_takes_no_address_to_listen_on_but_loopback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["--host", "0.0.0.0"])
    assert "unrecognized arguments: --host" in capsys.readouterr().err


def test_rate_limits_and_the_retry_budget_are_settings(tmp_path: Path) -> None:
    path = tmp_path / "settings.toml"
    path.write_text(
        "retry_budget_minutes = 3\n"
        "[limits.typesafe]\n"
        "requests_per_second = 80\n"
        "input_tokens_per_second = 100_000\n"
        "[limits.deepseek]\n"
        "calls_at_once = 32\n"
        '[limits.openai."gpt-5.5"]\n'
        "requests_per_second = 166.7\n"
    )
    settings = load(path)
    assert settings.retry_budget_s == 180.0
    assert settings.limits == {
        "typesafe": RateLimit(requests_per_second=80, input_tokens_per_second=100_000),
        "deepseek": RateLimit(calls_at_once=32),
        "openai/gpt-5.5": RateLimit(requests_per_second=166.7),
    }
    assert (load(None).limits, load(None).retry_budget_s) == ({}, BUDGET_S)


def test_the_deployed_settings_price_gemini_helium() -> None:
    settings = load(Path(__file__).resolve().parents[1] / "deploy/gateway/settings.toml")
    form = {"provider": "gemini", "model": "gemini-helium"}
    assert Prices(settings.prices).price(form) == Price(1.50e-6, 7.50e-6)


def test_the_deployed_settings_price_gemini_decision_2() -> None:
    settings = load(Path(__file__).resolve().parents[1] / "deploy/gateway/settings.toml")
    form = {"route": "jev", "provider": "gemini", "model": "gemini-decision-2"}
    price = Prices(settings.prices).price(form)
    # 0.10 / 1e6 differs from the 1e-7 literal in the last IEEE 754 bit.
    assert (price.input_usd_per_token, price.output_usd_per_token, price.off_peak) == (
        pytest.approx(1e-7),
        0.0,
        None,
    )


def test_the_deployed_settings_price_gpt_6_luna_on_jev_without_changing_chat() -> None:
    settings = load(Path(__file__).resolve().parents[1] / "deploy/gateway/settings.toml")
    prices = Prices(settings.prices)
    jev_price = prices.price({"route": "jev", "provider": "openai", "model": "gpt-6-luna"})
    chat_price = prices.price({"route": "chat", "provider": "openai", "model": "gpt-6-luna"})
    assert (jev_price.input_usd_per_token, jev_price.output_usd_per_token, jev_price.off_peak) == (
        pytest.approx(1e-7),
        0.0,
        None,
    )
    assert (chat_price.input_usd_per_token, chat_price.output_usd_per_token) == (
        pytest.approx(1e-7),
        pytest.approx(5e-7),
    )


def test_deepseek_gets_thinking_off_its_effort_and_a_strict_function_call() -> None:
    completion = Completion()
    model = Model("deepseek", "deepseek-v4-flash", thinking=False, effort="max", temperature=0)
    form = wire.chat_form(model, user="answer in json", system=None, schema=SCHEMA)
    r = LiteLLMChat(Prices(), completion=completion)(form)
    (sent,) = completion.sent
    assert r.output == '{"n": 1}'
    assert sent["model"] == "deepseek/deepseek-v4-flash"
    assert sent["thinking"] == {"type": "disabled"}
    assert sent["extra_body"] == {"reasoning_effort": "max"}
    assert sent["tool_choice"] == {"type": "function", "function": {"name": "answer"}}
    assert "response_format" not in sent
    assert (sent["temperature"], sent["max_tokens"]) == (0.0, 4096)


@pytest.mark.parametrize(
    ("model", "schema", "tool", "refusal"),
    [
        (Model("typesafe", "a-model"), None, None, "Jev calls take the jev route"),
        (Model("openai", "a-model"), None, "lookup", "to DeepSeek only, not openai"),
        (Model("deepseek", "a-model"), SCHEMA, "answer", "may not be named answer"),
        (Model("deepseek", "a-model", thinking=True), SCHEMA, None, "need thinking off"),
        (Model("deepseek", "a-model", thinking=True), None, "lookup", "need thinking off"),
        (Model("openai", "a-model", thinking=False), None, None, "thinking is a DeepSeek"),
        (Model("deepseek", "a-model", thinking=False), SCHEMA, None, None),
        (Model("deepseek", "a-model", thinking=True), None, None, None),
    ],
)
def test_the_fake_refuses_each_chat_the_gateway_cannot_map_as_the_gateway_does(
    model: Model, schema: dict[str, Any] | None, tool: str | None, refusal: str | None
) -> None:
    tools = [{"name": tool, "description": "", "parameters": SCHEMA}] if tool else None
    form = wire.chat_form(model, user="hello", system=None, schema=schema, tools=tools)
    real = _refusal(lambda: request(form))
    played: list[dict[str, Any]] = []
    fake = FakeGateway(lambda f: played.append(f) or '{"n": 1}', prices={"a-model": Price(0, 1e-4)})
    call = wire.Call(form, "m", "m", 1.0, False, "ann", "tests", None).encode()
    # Twice, so a refusal the fake had cached would show as an answer.
    faked = [_refusal(lambda: wire.decode_response(*fake.send("/chat", call))) for _ in range(2)]
    assert [str(e) if e else None for e in faked] == [str(real) if real else None] * 2
    if refusal is None:
        assert real is None
    else:
        assert refusal in str(real)
        assert (played, [e.cost_usd for e in faked if e]) == ([], [0.0, 0.0])
        assert sum(x.cost_usd for x in fake.record) == 0.0


def _refusal(send: Callable[[], Any]) -> Rejected | None:
    """Return the `Rejected` that `send` raises, or None if it returns."""
    try:
        send()
    except Rejected as e:
        return e
    return None


def test_deepseek_gets_a_strict_function_call_and_image_input() -> None:
    content = [
        {"type": "text", "text": "Read this quotation."},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]
    form = chat_form("deepseek", user=content)
    sent = request(form)
    assert sent["messages"] == form["messages"]
    assert sent["thinking"] == {"type": "disabled"}
    assert sent["_skip_mcp_handler"] is True
    assert sent["tools"] == [
        {
            "type": "function",
            "function": {"name": "answer", "parameters": SCHEMA, "strict": True},
        }
    ]
    assert sent["tool_choice"] == {"type": "function", "function": {"name": "answer"}}


def test_deepseek_gets_an_agents_tools_strict_and_returns_the_tools_it_asks_for() -> None:
    lookup = {"name": "lookup", "description": "Find a company.", "parameters": SCHEMA}
    model = Model("deepseek", DEEPSEEK)
    form = wire.chat_form(model, user="Who is Acme?", system=None, schema=SCHEMA, tools=[lookup])
    completion = Completion(['{"n": 7}', '{"n": 1}'], calls=["lookup", "answer"])
    chat = LiteLLMChat(Prices(), completion=completion)
    asked = chat(form)
    assert asked.tool_calls is not None
    turn = wire.tool_turn("", asked.tool_calls, ["Acme Ltd"])
    answered = chat({**form, "messages": form["messages"] + turn})
    first, second = completion.sent
    assert first["tools"] == [
        {"type": "function", "function": {**lookup, "strict": True}},
        {"type": "function", "function": {"name": "answer", "parameters": SCHEMA, "strict": True}},
    ]
    assert (first["tool_choice"], first["thinking"]) == ("required", {"type": "disabled"})
    assert (asked.output, asked.tool_calls) == (
        "",
        [{"id": "call_1", "name": "lookup", "arguments": '{"n": 7}'}],
    )
    assert second["messages"][1:] == [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"n": 7}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "Acme Ltd"},
    ]
    # A reply to a form with tools always carries them, so a client can tell an older gateway.
    assert (answered.output, answered.tool_calls) == ('{"n": 1}', [])


def test_openai_gets_one_attempt_and_native_schema_output(conninfo: str) -> None:
    completion = Completion()
    model = Model("openai", "gpt-5.5", effort="low")
    send(conninfo, LiteLLMChat(Prices(), completion=completion), model, schema=SCHEMA)
    (sent,) = completion.sent
    assert sent["max_retries"] == 0
    assert sent["reasoning_effort"] == "low"
    assert sent["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "answer", "schema": SCHEMA, "strict": True},
    }


def chat_form(
    provider: str,
    *,
    user: str | list[dict[str, Any]] = "hello",
    system: str | None = None,
    schema: dict[str, Any] | None = SCHEMA,
) -> dict[str, Any]:
    """The request form of a chat call to a model of `provider`."""
    return wire.chat_form(Model(provider, "a-model"), user=user, system=system, schema=schema)


def test_deepseek_without_a_schema_keeps_its_messages_and_sends_no_response_format() -> None:
    form = chat_form("deepseek", system="Be brief.", schema=None)
    sent = request(form)
    assert sent["messages"] == form["messages"]
    assert "response_format" not in sent


def test_one_form_always_gives_one_request_and_keeps_its_cache_key() -> None:
    form = chat_form("deepseek")
    before = copy.deepcopy(form)
    assert request(form) == request(form)
    assert form == before
    # Its key as of c3e4893: nothing the gateway adds for a provider may change it.
    assert wire.cache_key(form) == (
        "c9cfd6f65fe0c4c44d2fda40b82a2acb342fa66fceca1f8cdd728a274a4114f8"
    )


def test_a_replicate_changes_the_cache_key_but_never_reaches_the_provider() -> None:
    form = chat_form("deepseek")
    second = wire.chat_form(
        Model("deepseek", "a-model"), user="hello", system=None, schema=SCHEMA, replicate=2
    )
    assert wire.cache_key(second) != wire.cache_key(form)
    assert request(second) == request(form)


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_a_provider_that_takes_a_schema_is_sent_the_forms_own_messages(provider: str) -> None:
    form = chat_form(provider)
    sent = request(form)
    assert sent["messages"] == form["messages"]
    assert sent["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "answer", "schema": SCHEMA, "strict": True},
    }


def test_a_reply_carries_the_providers_usage_and_litellms_cost(conninfo: str) -> None:
    model = Model("openai", "gpt-5.5")
    r = send(conninfo, LiteLLMChat(Prices(), completion=Completion()), model)
    # LiteLLM's mock reports 10 input and 20 output tokens, at gpt-5.5's prices in the table.
    assert r.usage == {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
    assert r.cost_usd == pytest.approx(10 * 5e-6 + 20 * 30e-6)


@pytest.mark.parametrize("error", ["BadRequestError", "AuthenticationError"])
def test_a_request_the_provider_refuses_as_malformed_or_unauthorized_is_rejected(
    conninfo: str, error: str
) -> None:
    refusal = getattr(litellm(), error)(message="no", model="gpt-5.5", llm_provider="openai")
    chat = LiteLLMChat(Prices(), completion=Completion(error=refusal))
    with pytest.raises(Rejected):
        send(conninfo, chat, Model("openai", "gpt-5.5"))
    assert [e.error for e in read_record(conninfo)] == ["rejected"]


def test_an_empty_reply_is_paid_and_tried_again(conninfo: str) -> None:
    completion = Completion(text=["", '{"n": 1}'])
    with (
        gateway(conninfo, {"chat": LiteLLMChat(Prices(), completion=completion)}) as gw,
        gw.meter("empty", ceiling_usd=1.0) as m,
    ):
        r = m.chat(Model("openai", "gpt-5.5"), user="hello")
    # LiteLLM's mock reports 10 input and 20 output tokens for each, empty or not.
    each = 10 * 5e-6 + 20 * 30e-6
    assert (r.text, r.attempts) == ('{"n": 1}', 2)
    assert (r.cost_usd, r.first_cost_usd, m.spent_usd) == pytest.approx((2 * each, each, 2 * each))
    assert [(e.error, e.cost_usd) for e in read_record(conninfo)] == [
        ("provider_unavailable", pytest.approx(each)),
        (None, pytest.approx(each)),
    ]


def test_a_failed_calls_paid_attempts_reach_the_caller(conninfo: str) -> None:
    attempts = iter([Attempt(output="", usage={}, cost_usd=0.25)])

    def empty_then_exhausted(form: dict[str, Any]) -> Attempt:
        try:
            return next(attempts)
        except StopIteration:
            raise ProviderExhausted("no balance") from None

    with (
        gateway(conninfo, {"chat": empty_then_exhausted}) as gw,
        gw.meter("paid", ceiling_usd=1.0) as m,
        pytest.raises(ProviderExhausted) as failed,
    ):
        m.chat(CHAT, user="hello")
    assert (failed.value.cost_usd, failed.value.attempts) == (0.25, 2)
    assert (m.spent_usd, m.requests) == (0.25, 2)


def sent_at(clock: FakeClock, times: list[tuple[str, float]], text: str = "abc") -> Provider:
    """A chat provider answering `text` that keeps each attempt's user message and time."""

    def fn(form: dict[str, Any]) -> str:
        times.append((form["messages"][-1]["content"], clock.now()))
        return text

    return stand_in(fn, PRICES)


def test_calls_over_a_providers_request_rate_wait_their_turn(conninfo: str) -> None:
    clock, times = FakeClock(), []
    limits = {"openai": RateLimit(requests_per_second=2)}
    with (
        gateway(conninfo, {"chat": sent_at(clock, times)}, clock=clock, limits=limits) as gw,
        gw.meter("rate", ceiling_usd=1.0) as m,
    ):
        replies = [m.chat(CHAT, user=f"doc {i}") for i in range(4)]
    assert [t for _, t in times] == [0.0, 0.0, 0.5, 1.0]
    assert all(r.attempts == 1 for r in replies)
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute("SELECT attempt, waited_s FROM exchanges ORDER BY id").fetchall()
    assert rows == [(1, 0.0), (1, 0.0), (1, 0.5), (1, 0.5)]


def test_input_tokens_are_estimated_before_sending_and_corrected_from_usage(
    conninfo: str,
) -> None:
    clock, times = FakeClock(), []

    def counted(form: dict[str, Any]) -> Attempt:
        times.append(("", clock.now()))
        return Attempt(output="abc", usage={}, cost_usd=0.0, input_tokens=10)

    # A model's own limit; 400 bytes of input estimate as 100 tokens, which the provider
    # counts as 10. The message, as JSON with its role, is 30 bytes more than its text.
    limits = {"openai/test-chat": RateLimit(input_tokens_per_second=100)}
    with (
        gateway(conninfo, {"chat": counted}, clock=clock, limits=limits) as gw,
        gw.meter("tokens", ceiling_usd=1.0) as m,
    ):
        m.chat(CHAT, user="x" * 370)
        m.chat(CHAT, user="y" * 370)
    # 90 tokens came back with the correction; the second call waits for 10 more.
    assert [t for _, t in times] == pytest.approx([0.0, 0.1])


def test_calls_over_the_limit_on_calls_at_once_wait_first_come_first_served(
    conninfo: str,
) -> None:
    clock, order = FakeClock(), []
    started, release = threading.Event(), threading.Event()

    def slow(form: dict[str, Any]) -> str:
        order.append(form["messages"][-1]["content"])
        if order[-1] == "first":
            started.set()
            assert release.wait(timeout=10)
        return "abc"

    limits = {"openai": RateLimit(calls_at_once=1)}
    with (
        gateway(conninfo, {"chat": stand_in(slow, PRICES)}, clock=clock, limits=limits) as gw,
        gw.meter("at once", ceiling_usd=1.0) as m,
        ThreadPoolExecutor(6) as pool,
    ):
        calls = [pool.submit(m.chat, CHAT, user="first")]
        assert started.wait(timeout=10)
        for i in range(5):
            calls.append(pool.submit(m.chat, CHAT, user=f"next {i}"))
            clock.until_waiting(i + 1)
        assert order == ["first"]
        release.set()
        assert all(c.result(timeout=10).text == "abc" for c in calls)
    assert order == ["first", "next 0", "next 1", "next 2", "next 3", "next 4"]


def test_a_waiting_call_holds_none_of_its_meters_ceiling(conninfo: str) -> None:
    clock, started, release = FakeClock(), threading.Event(), threading.Event()

    def slow(form: dict[str, Any]) -> str:
        if form["messages"][-1]["content"] == "slow":
            started.set()
            assert release.wait(timeout=10)
        return "abc"

    limits = {"openai": RateLimit(calls_at_once=1)}
    providers = {"chat": stand_in(slow, PRICES)}
    with (
        gateway(
            conninfo, providers, {**PRICES, PEAK.name: PRICES[CHAT.name]}, clock, limits=limits
        ) as gw,
        ThreadPoolExecutor(2) as pool,
    ):
        busy = pool.submit(gw.meter("other", ceiling_usd=1.0).chat, CHAT, user="slow")
        assert started.wait(timeout=10)
        m = gw.meter("tight", ceiling_usd=0.15)  # room for one call's 0.10 hold, not two
        waiting = pool.submit(m.chat, CHAT, user="waits")
        clock.until_waiting(1)
        assert m.chat(PEAK, user="another provider").text == "abc"
        release.set()
        assert (busy.result(timeout=10).text, waiting.result(timeout=10).text) == ("abc", "abc")


def test_overload_pauses_that_provider_for_every_caller(conninfo: str) -> None:
    clock, times = FakeClock(), []

    def busy(form: dict[str, Any]) -> str:
        times.append((form["messages"][-1]["content"], clock.now()))
        if times[-1][0] == "first":
            raise ProviderUnavailable("overloaded", status=529, retry_after_s=600)
        return "abc"

    prices = {**PRICES, PEAK.name: PRICES[CHAT.name]}
    providers = {"chat": stand_in(busy, prices)}
    with (
        gateway(conninfo, providers, prices, clock, retry_budget_s=60) as gw,
        gw.meter("pause", ceiling_usd=1.0) as m,
    ):
        with pytest.raises(ProviderUnavailable, match="overloaded"):
            m.chat(CHAT, user="first")  # asked to wait past its budget: unavailable at once
        m.chat(PEAK, user="another provider")
        m.chat(CHAT, user="second")
    assert times == [("first", 0.0), ("another provider", 0.0), ("second", 600.0)]


class ProviderApi:
    """Plays a chat provider's HTTP API under LiteLLM, answering every request with one error.

    Keeps each request's time on `clock`.
    """

    def __init__(
        self,
        clock: FakeClock,
        provider: str,
        status: int,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        self.clock, self.provider = clock, provider
        self.status, self.body, self.headers = status, body, headers or {}
        self.sent_at: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent_at.append(self.clock.now())
        return httpx.Response(self.status, json=self.body, headers=self.headers)

    def chat(self) -> LiteLLMChat:
        """The real chat provider, with LiteLLM's HTTP client on this."""
        http = httpx.Client(transport=httpx.MockTransport(self))
        if self.provider == "openai":
            client: Any = openai.OpenAI(api_key="test-key", http_client=http, max_retries=0)
        else:
            client = HTTPHandler(client=http)
        return LiteLLMChat(
            Prices(), completion=functools.partial(litellm().completion, client=client)
        )


CHAT_MODELS = {
    "openai": Model("openai", "gpt-5.5"),
    "deepseek": Model("deepseek", DEEPSEEK),
    "anthropic": Model("anthropic", "claude-opus-4-1"),
}


@pytest.fixture
def provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "test-key")


def call_through(conninfo: str, api: ProviderApi, **settings: Any) -> ChatReply:
    with (
        gateway(conninfo, {"chat": api.chat()}, {}, api.clock, **settings) as gw,
        gw.meter("one", ceiling_usd=1.0) as m,
    ):
        return m.chat(CHAT_MODELS[api.provider], user="hello")


@pytest.mark.parametrize(
    ("provider", "status", "body"),
    [
        (
            "openai",
            429,
            {
                "error": {
                    "message": "You exceeded your current quota, please check your plan and "
                    "billing details.",
                    "type": "insufficient_quota",
                    "param": None,
                    "code": "insufficient_quota",
                }
            },
        ),
        (
            "openai",
            429,
            {
                "error": {
                    "message": "Used up.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "credit_balance_exhausted",
                }
            },
        ),
        (
            "openai",
            429,
            {
                "error": {
                    "message": "Used up.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "organization_spend_limit_exceeded",
                }
            },
        ),
        (
            "openai",
            429,
            {
                "error": {
                    "message": "Used up.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "project_spend_limit_exceeded",
                }
            },
        ),
        (
            "openai",
            429,
            {
                "error": {
                    "message": "Used up.",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "organization_usage_limit_exceeded",
                }
            },
        ),
        ("deepseek", 402, {"error": {"message": "Insufficient Balance", "type": "unknown_error"}}),
        (
            "anthropic",
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API.",
                },
            },
        ),
        ("anthropic", 402, {"type": "error", "error": {"type": "billing_error", "message": "no"}}),
    ],
    ids=[
        "openai-quota-429",
        "openai-credit-balance-429",
        "openai-org-spend-limit-429",
        "openai-project-spend-limit-429",
        "openai-org-usage-limit-429",
        "deepseek-balance-402",
        "anthropic-credit-400",
        "anthropic-402",
    ],
)
@pytest.mark.usefixtures("provider_keys")
def test_a_used_up_balance_or_cap_is_exhausted_and_never_retried(
    conninfo: str, provider: str, status: int, body: dict[str, Any]
) -> None:
    api = ProviderApi(FakeClock(), provider, status, body, {"retry-after": "1"})
    with pytest.raises(ProviderExhausted):
        call_through(conninfo, api)
    assert len(api.sent_at) == 1
    assert [e.error for e in read_record(conninfo)] == ["provider_exhausted"]


@pytest.mark.parametrize(
    ("provider", "status", "body"),
    [
        ("deepseek", 401, {"error": {"message": "Authentication Fails", "type": "auth"}}),
        ("anthropic", 401, {"type": "error", "error": {"type": "authentication_error"}}),
        ("anthropic", 400, {"type": "error", "error": {"type": "invalid_request_error"}}),
    ],
    ids=["deepseek-401", "anthropic-401", "anthropic-400"],
)
@pytest.mark.usefixtures("provider_keys")
def test_a_malformed_or_unauthorized_request_is_rejected_and_never_retried(
    conninfo: str, provider: str, status: int, body: dict[str, Any]
) -> None:
    api = ProviderApi(FakeClock(), provider, status, body)
    with pytest.raises(Rejected):
        call_through(conninfo, api)
    assert len(api.sent_at) == 1


@pytest.mark.parametrize(
    ("provider", "status", "body", "headers", "wait"),
    [
        (
            "openai",
            429,
            {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
            {"retry-after-ms": "1500"},
            1.5,
        ),
        (
            "anthropic",
            529,
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
            {"retry-after": "3"},
            3.0,
        ),
        ("deepseek", 503, {"error": {"message": "Server overloaded"}}, {}, 1.0),
    ],
    ids=["openai-rate-429", "anthropic-overloaded-529", "deepseek-busy-503"],
)
@pytest.mark.usefixtures("provider_keys")
def test_overload_is_tried_again_after_the_wait_the_provider_asks_for(
    conninfo: str,
    provider: str,
    status: int,
    body: dict[str, Any],
    headers: dict[str, str],
    wait: float,
) -> None:
    api = ProviderApi(FakeClock(), provider, status, body, headers)
    with pytest.raises(ProviderUnavailable):
        call_through(conninfo, api, retry_budget_s=10)
    assert len(api.sent_at) > 1
    assert api.sent_at[1] - api.sent_at[0] == wait


@pytest.mark.usefixtures("provider_keys")
def test_claudes_raw_usage_and_response_are_recorded_and_returned(conninfo: str) -> None:
    # LiteLLM folds the cache reads into its own input count; the record keeps Claude's.
    usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 90,
        "output_tokens": 3,
    }
    body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-1",
        "content": [{"type": "text", "text": "abc"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": usage,
    }
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    completion = functools.partial(litellm().completion, client=HTTPHandler(client=http))
    with (
        gateway(conninfo, {"chat": LiteLLMChat(Prices(), completion=completion)}, {}) as gw,
        gw.meter("claude", ceiling_usd=1.0) as m,
    ):
        r = m.chat(CHAT_MODELS["anthropic"], user="hello")
    assert (r.text, r.usage) == ("abc", usage)
    with psycopg.connect(conninfo) as conn:
        row = conn.execute("SELECT usage, response FROM exchanges").fetchone()
    assert row == (usage, body)


@pytest.mark.usefixtures("provider_keys")
def test_a_pdf_is_uploaded_once_for_deepseek_to_parse_and_sent_by_its_file_id(
    conninfo: str,
) -> None:
    pdf = blank_pdf(2)
    uploads: list[bytes] = []
    chats: list[dict[str, Any]] = []

    def api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/files":
            uploads.append(request.read())
            return httpx.Response(
                200, json={"id": "file-api-1", "object": "file", "bytes": len(pdf)}
            )
        chats.append(json.loads(request.read()))
        if len(chats) == 1:
            return httpx.Response(400, json={"error": {"message": "the context is too long"}})
        return httpx.Response(200, json=DEEPSEEK_REPLY)

    http = httpx.Client(transport=httpx.MockTransport(api))
    deepseek = openai.OpenAI(
        api_key="test-key", base_url="https://api.deepseek.com", http_client=http
    )
    chat = LiteLLMChat(
        Prices(),
        completion=functools.partial(litellm().completion, client=HTTPHandler(client=http)),
        files_api=deepseek,
    )
    model = Model("deepseek", DEEPSEEK, max_output_tokens=16)
    block = files.file_part("prices.pdf", pdf)
    asks = [
        [{"type": "text", "text": f"List the {what}."}, block] for what in ("prices", "vendors")
    ]
    with gateway(conninfo, {"chat": chat}, {}) as gw:
        with gw.meter("refused", ceiling_usd=5.0) as m, pytest.raises(Rejected) as refused:
            m.chat(model, user=asks[0])
        with gw.meter("answered", ceiling_usd=5.0) as m:
            reply = m.chat(model, user=asks[1])
    (upload,) = uploads
    # DeepSeek reads the form's fields in order and refuses a document whose purpose comes late.
    assert upload.index(b'name="purpose"') < upload.index(b'name="file"')
    assert b"\r\n\r\ntext_recognition\r\n" in upload
    assert pdf in upload
    assert [c["messages"][0]["content"] for c in chats] == [
        [{"type": "text", "text": "List the prices."}, {"type": "file", "file_id": "file-api-1"}],
        [{"type": "text", "text": "List the vendors."}, {"type": "file", "file_id": "file-api-1"}],
    ]
    assert reply.text == "OK"
    # The call that uploaded pays to parse the PDF's two pages, though DeepSeek refused its chat.
    assert refused.value.cost_usd == pytest.approx(2 * 0.225 / 1000)
    assert reply.cost_usd < 0.001
    # The record keeps the file's digest, not its bytes; the cache key still covers the bytes.
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute("SELECT key, form::text FROM exchanges ORDER BY id").fetchall()
    forms = [wire.chat_form(model, user=ask, system=None, schema=None) for ask in asks]
    assert [key for key, _ in rows] == [wire.cache_key(form) for form in forms]
    for _, form in rows:
        assert hashlib.sha256(pdf).hexdigest() in form
        assert base64.b64encode(pdf).decode() not in form


#: A DeepSeek chat reply as its API sends one.
DEEPSEEK_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": DEEPSEEK,
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "OK"}}
    ],
    "usage": {"prompt_tokens": 50, "completion_tokens": 1, "total_tokens": 51},
}


#: Jev's questions, by name, as its API takes them.
QUESTIONS = {
    "assay": {
        "type": "choice",
        "instructions": "Which assay is it?",
        "criteria": {"single-cell": None, "bulk": None},
    },
    "depth": {"type": "score", "instructions": "How deep?", "criteria": ["low", "mid", "high"]},
    "human": {"type": "noul", "instructions": "Is it human?"},
}
#: Jev's reply, byte for byte: "human" unanswered, "depth" lacking level 1, a probability with
#: more digits than a float holds, and an answer type newer than the SDK.
JEV_BODY = (
    b'{"model": "jev-1.14.0", "answers": {'
    b'"assay": {"type": "choice", "choice": "bulk", "confidence": 0.62,'
    b' "probabilities": {"single-cell": 0.12345678901234567891, "bulk": 0.8765432109876543}},'
    b' "depth": {"type": "score", "score": 1.5, "confidence": 0.5,'
    b' "legend": {"0": "low", "1": "mid", "2": "high"}, "probabilities": {"0": 0.25, "2": 0.75}},'
    b' "later": {"type": "rank", "order": ["b", "a"]}},'
    b' "usage": {"input_tokens": 120, "output_tokens": 12}}'
)
JEV_MODEL = Model("typesafe", "jev-1.14.0")


class JevApi:
    """Plays Jev's HTTP API under TypeSafe's SDK: keeps each request, answers each the same.

    With `times`, only the first `times` requests get that answer, and the rest `JEV_BODY`.
    """

    def __init__(
        self,
        status: int = 200,
        body: bytes = JEV_BODY,
        error: Exception | None = None,
        *,
        times: int | None = None,
        retry_after: str = "0",
    ) -> None:
        self.status, self.body, self.error = status, body, error
        self.times, self.retry_after = times, retry_after
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        # Retry-After 0: were the SDK's own retries on, they would come at once and be counted.
        headers = {"content-type": "application/json", "retry-after": self.retry_after}
        if self.times is not None and len(self.requests) > self.times:
            return httpx2.Response(200, content=JEV_BODY, headers=headers)
        if self.error is not None:
            raise self.error
        return httpx2.Response(self.status, content=self.body, headers=headers)

    def jev(self) -> TypeSafeJev:
        """The real Jev provider, with this playing Jev."""
        return TypeSafeJev(Prices(), api_key="test-key", transport=httpx2.MockTransport(self))


def ask(conninfo: str, provider: Provider, model: Model = JEV_MODEL) -> JevReply:
    """Send one Jev call through a fresh gateway whose Jev provider is `provider`."""
    with (
        gateway(conninfo, {"jev": provider}, prices={}) as gw,
        gw.meter("one", ceiling_usd=1.0) as m,
    ):
        return m.jev(model, description="GSE1: bulk RNA-seq", questions=QUESTIONS)


def test_jevs_answers_pass_through_untouched_to_the_record_and_back(conninfo: str) -> None:
    api = JevApi()
    sent = json.loads(JEV_BODY)
    with (
        gateway(conninfo, {"jev": api.jev()}, prices={}) as gw,
        gw.meter("pass", ceiling_usd=1.0) as m,
    ):
        first = m.jev(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
        again = m.jev(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
    for r in (first, again):
        assert json.dumps(r.answers) == json.dumps(sent["answers"])  # key order included
        assert "human" not in r.answers
        assert r.answers["depth"]["probabilities"] == {"0": 0.25, "2": 0.75}
        assert r.answers["assay"]["probabilities"]["single-cell"] == 0.12345678901234567891
        assert r.answers["later"] == {"type": "rank", "order": ["b", "a"]}
    assert (first.cached, again.cached) == (False, True)
    assert first.usage == {"input_tokens": 120, "output_tokens": 12}
    assert first.cost_usd == pytest.approx(120 * 0.042e-6)  # the pinned table's Jev input price
    (request,) = api.requests
    assert json.loads(request.content) == {
        "state": "GSE1: bulk RNA-seq",
        "model": "jev-1.14.0",
        "questions": QUESTIONS,
    }
    with psycopg.connect(conninfo) as conn:
        row = conn.execute("SELECT reply, response FROM exchanges WHERE NOT cached").fetchone()
    assert row is not None
    assert json.dumps(row[0]) == json.dumps({"answers": sent["answers"]})
    assert row[1] == sent


@pytest.mark.parametrize(
    "api",
    [
        JevApi(529, b'{"error": "overloaded"}', times=1),
        JevApi(429, b'{"error": "rate limited"}', times=1),
        JevApi(503, b"", times=1),
        JevApi(error=httpx2.ConnectError("refused"), times=1),
        JevApi(
            body=b'{"model": "jev-1.14.0", "answers": {},'
            b' "usage": {"input_tokens": 9, "output_tokens": 0}}',
            times=1,
        ),
    ],
    ids=["overloaded", "rate-limited", "unavailable", "unreachable", "no-answers"],
)
def test_a_jev_failure_is_tried_again_by_the_gateway_alone(conninfo: str, api: JevApi) -> None:
    r = ask(conninfo, api.jev())
    assert (r.attempts, len(api.requests)) == (2, 2)  # the SDK tried nothing again itself
    assert [e.error for e in read_record(conninfo)] == ["provider_unavailable", None]


def test_jevs_used_up_balance_is_exhausted_and_never_retried(conninfo: str) -> None:
    api = JevApi(402, b'{"detail": "insufficient balance"}')
    with pytest.raises(ProviderExhausted):
        ask(conninfo, api.jev())
    assert len(api.requests) == 1


def test_jev_is_tried_again_after_the_wait_it_asks_for(conninfo: str) -> None:
    api = JevApi(429, b'{"error": "rate limited"}', times=1, retry_after="2")
    assert ask(conninfo, api.jev()).attempts == 2
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute("SELECT attempt, waited_s FROM exchanges ORDER BY id").fetchall()
    assert rows == [(1, 0.0), (2, 2.0)]


@pytest.mark.parametrize("status", [400, 401, 422])
def test_a_jev_request_refused_as_malformed_or_unauthorized_is_rejected_unretried(
    conninfo: str, status: int
) -> None:
    api = JevApi(status, b'{"detail": "no"}')
    with pytest.raises(Rejected):
        ask(conninfo, api.jev())
    assert len(api.requests) == 1
    assert [e.error for e in read_record(conninfo)] == ["rejected"]


@pytest.mark.parametrize(
    "model",
    [dataclasses.replace(JEV_MODEL, temperature=0.0), Model("openai", "jev-1.14.0")],
    ids=["a-setting-jev-does-not-take", "not-a-typesafe-model"],
)
def test_a_jev_call_jev_cannot_take_is_rejected_unsent(conninfo: str, model: Model) -> None:
    api = JevApi()
    with pytest.raises(Rejected):
        ask(conninfo, api.jev(), model)
    assert api.requests == []


def test_a_gateway_with_no_jev_key_rejects_jev_calls(
    conninfo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(Rejected, match="API key"):
        ask(conninfo, TypeSafeJev(Prices()))


def test_the_jev_route_dispatches_by_provider_and_rejects_unserved_ones_unsent(
    conninfo: str,
) -> None:
    api = JevApi()
    sent = json.loads(JEV_BODY)
    jev = Jev(Prices(), providers={"typesafe": api.jev()})
    with (
        gateway(conninfo, {"jev": jev}, prices={}) as gw,
        gw.meter("dispatch", ceiling_usd=1.0) as m,
    ):
        first = m.jev(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
        again = m.jev(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
        with pytest.raises(Rejected) as refused:
            m.jev(
                Model("deepseek", DEEPSEEK), description="GSE1: bulk RNA-seq", questions=QUESTIONS
            )
    assert json.dumps(first.answers) == json.dumps(sent["answers"])
    assert (first.cached, again.cached) == (False, True)
    assert len(api.requests) == 1
    assert refused.value.cost_usd == 0.0
    assert m.spent_usd == pytest.approx(120 * 0.042e-6)
    expected_key = "5954b171a7e07e8f5e3ec7b3809f31d72b715f9f98c7bfbfcf9cfc134452a45d"
    paid, hit, rejected = read_record(conninfo)
    assert (paid.key, paid.form, paid.reply, paid.error) == (
        expected_key,
        wire.jev_form(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS),
        {"answers": sent["answers"]},
        None,
    )
    assert (hit.key, hit.cached, hit.cost_usd) == (expected_key, True, 0.0)
    assert (rejected.error, rejected.cost_usd, rejected.reply) == ("rejected", 0.0, None)


@pytest.mark.usefixtures("provider_keys")
def test_a_route_prefixed_price_governs_that_route_without_changing_another_route(
    conninfo: str,
) -> None:
    settings_prices = {
        "jev:gpt-6-luna": Price(0.10e-6, 0.0),
        "shared-model": Price(1.0e-6, 4.0e-6),
        "jev:shared-model": Price(0.20e-6, 0.0),
        "jev:jev-only": Price(0.10e-6, 0.0),
    }
    prices = Prices(settings_prices)
    chat_requests: list[httpx.Request] = []

    def chat_api(request: httpx.Request) -> httpx.Response:
        chat_requests.append(request)
        body = {
            **DEEPSEEK_REPLY,
            "model": json.loads(request.read())["model"],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
        }
        return httpx.Response(200, json=body)

    http = httpx.Client(transport=httpx.MockTransport(chat_api))
    client = openai.OpenAI(api_key="test-key", http_client=http, max_retries=0)
    chat = LiteLLMChat(prices, completion=functools.partial(litellm().completion, client=client))
    jev_api = JevApi()
    typesafe = TypeSafeJev(prices, api_key="test-key", transport=httpx2.MockTransport(jev_api))
    jev = Jev(prices, providers={"typesafe": typesafe})

    with gateway(conninfo, {"chat": chat, "jev": jev}, settings_prices) as gw:
        with gw.meter("tight", ceiling_usd=0.002) as tight:
            with pytest.raises(CeilingReached):
                tight.chat(Model("openai", "gpt-6-luna", max_output_tokens=10_000), user="hello")
            with pytest.raises(CeilingReached):
                tight.chat(Model("openai", "shared-model", max_output_tokens=1_000), user="hello")
            assert chat_requests == []
            luna_jev = tight.jev(
                Model("typesafe", "gpt-6-luna", max_output_tokens=10_000),
                description="GSE1: bulk RNA-seq",
                questions=QUESTIONS,
            )
            shared_jev = tight.jev(
                Model("typesafe", "shared-model", max_output_tokens=1_000),
                description="GSE1: bulk RNA-seq",
                questions=QUESTIONS,
            )
        with gw.meter("chat", ceiling_usd=0.05) as chat_meter:
            luna_chat = chat_meter.chat(
                Model("openai", "gpt-6-luna", max_output_tokens=10_000), user="hello"
            )
            shared_chat = chat_meter.chat(
                Model("openai", "shared-model", max_output_tokens=1_000), user="hello"
            )
            with pytest.raises(Rejected):
                chat_meter.chat(Model("openai", "jev-only"), user="hello")
            with pytest.raises(Rejected):
                chat_meter.chat(Model("openai", "jev:jev-only"), user="hello")
            with pytest.raises(Rejected):
                chat_meter.chat(Model("openai", "jev:gpt-6-luna"), user="hello")

    assert luna_jev.cost_usd == pytest.approx(12e-6)
    assert shared_jev.cost_usd == pytest.approx(24e-6)
    assert tight.spent_usd == pytest.approx(36e-6)
    assert luna_chat.cost_usd == pytest.approx(30e-6)
    assert shared_chat.cost_usd == pytest.approx(260e-6)
    assert len(jev_api.requests) == 2
    assert len(chat_requests) == 2


GEMINI_DECISION = Model("gemini", "gemini-decision-2")
GEMINI_PRICES = {"gemini-decision-2": Price(1e-7, 0.0)}
GEMINI_QUESTIONS = {
    **QUESTIONS,
    "paired": {
        "type": "noul",
        "instructions": "Is it paired-end?",
        "criteria": {"yes": "two mates per fragment"},
    },
}
GEMINI_DECISION_BODY = (
    b'{"model_version": "gemini-decision-2-001", "answers": {'
    b'"assay": {"type": "choice", "choice": "bulk", "confidence": 0.62,'
    b' "probabilities": {"single-cell": 0.12345678901234567891, "bulk": 0.8765432109876543}},'
    b' "depth": {"type": "score", "score": 1.5, "confidence": 0.5,'
    b' "legend": {"0": "low", "1": "mid", "2": "high"}, "probabilities": {"0": 0.25, "2": 0.75}},'
    b' "paired": {"type": "noul", "noul": 0.9}},'
    b' "usage": {"total_input_tokens": 10}}'
)


class DecisionApi:
    """Plays a direct `/jev` decisions HTTP API: keeps each request and its send time."""

    default_body: bytes = b""

    def __init__(
        self,
        status: int = 200,
        body: bytes | None = None,
        error: Exception | None = None,
        *,
        times: int | None = None,
        headers: Mapping[str, str] | None = None,
        clock: FakeClock | None = None,
    ) -> None:
        self.status = status
        self.body = self.default_body if body is None else body
        self.error = error
        self.times = times
        self.headers = {"content-type": "application/json", **(headers or {"retry-after": "0"})}
        self.clock = clock or FakeClock()
        self.requests: list[httpx.Request] = []
        self.sent_at: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.sent_at.append(self.clock.now())
        if self.times is not None and len(self.requests) > self.times:
            return httpx.Response(200, content=self.default_body, headers=self.headers)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, content=self.body, headers=self.headers)


class GeminiApi(DecisionApi):
    """Plays Gemini's `/v1beta/decisions` HTTP API."""

    default_body = GEMINI_DECISION_BODY

    def jev(self, prices: Prices | None = None) -> Jev:
        """The `/jev` dispatcher with `GeminiJev` wired to this transport."""
        table = prices or Prices(GEMINI_PRICES)
        gemini = GeminiJev(table, api_key="test-gemini-key", transport=httpx.MockTransport(self))
        return Jev(table, providers={"gemini": gemini})


def test_gemini_decisions_pass_through_untouched_bill_input_tokens_and_feed_the_rate_gate(
    conninfo: str,
) -> None:
    clock = FakeClock()
    api = GeminiApi(clock=clock)
    sent = json.loads(GEMINI_DECISION_BODY)
    first_desc = "GSE1: bulk RNA-seq " + "x" * 27
    second_desc = "GSE2: bulk RNA-seq " + "y" * 27
    limits = {"gemini": RateLimit(input_tokens_per_second=100)}
    with (
        gateway(
            conninfo, {"jev": api.jev()}, prices=GEMINI_PRICES, clock=clock, limits=limits
        ) as gw,
        gw.meter("gemini-pass", ceiling_usd=1.0) as m,
    ):
        first = m.jev(GEMINI_DECISION, description=first_desc, questions=GEMINI_QUESTIONS)
        again = m.jev(GEMINI_DECISION, description=first_desc, questions=GEMINI_QUESTIONS)
        second = m.jev(GEMINI_DECISION, description=second_desc, questions=GEMINI_QUESTIONS)
    for r in (first, again, second):
        assert json.dumps(r.answers) == json.dumps(sent["answers"])
        assert "human" not in r.answers
        assert r.answers["depth"]["probabilities"] == {"0": 0.25, "2": 0.75}
        assert r.answers["assay"]["probabilities"]["single-cell"] == 0.12345678901234567891
        assert r.answers["paired"] == {"type": "noul", "noul": 0.9}
    assert (first.cached, again.cached, second.cached) == (False, True, False)
    assert first.usage == {"total_input_tokens": 10}
    assert (first.cost_usd, again.cost_usd, again.first_cost_usd) == (
        pytest.approx(1e-6),
        0.0,
        pytest.approx(1e-6),
    )
    assert (m.spent_usd, m.requests, m.cache_hits) == (pytest.approx(2e-6), 2, 1)
    assert api.sent_at == pytest.approx([0.0, 0.1])
    first_req, _ = api.requests
    assert (first_req.method, str(first_req.url)) == (
        "POST",
        "https://generativelanguage.googleapis.com/v1beta/decisions",
    )
    assert first_req.headers["x-goog-api-key"] == "test-gemini-key"
    assert first_req.headers["content-type"] == "application/json"
    outbound = json.loads(first_req.content)
    assert list(outbound) == ["model", "input", "questions"]
    assert outbound == {
        "model": "gemini-decision-2",
        "input": [{"type": "text", "text": first_desc}],
        "questions": GEMINI_QUESTIONS,
    }
    assert list(outbound["questions"]) == list(GEMINI_QUESTIONS)
    with psycopg.connect(conninfo) as conn:
        row = conn.execute(
            "SELECT reply, usage, response FROM exchanges WHERE NOT cached ORDER BY id LIMIT 1"
        ).fetchone()
    assert row is not None
    assert json.dumps(row[0]) == json.dumps({"answers": sent["answers"]})
    assert (row[1], row[2]) == ({"total_input_tokens": 10}, sent)


@pytest.mark.parametrize(
    ("usage", "expected_cost"),
    [
        ({"total_input_tokens": 40, "total_output_tokens": 0}, 4e-6),
        (None, 0.0),
    ],
    ids=["billed-tokens", "no-usage"],
)
def test_a_blocked_gemini_decision_is_rejected_unretried_with_its_billed_tokens(
    conninfo: str, usage: dict[str, int] | None, expected_cost: float
) -> None:
    payload: dict[str, Any] = {"prompt_feedback": {"block_reason": "SAFETY"}}
    if usage is not None:
        payload["usage"] = usage
    api = GeminiApi(body=json.dumps(payload).encode(), times=1)
    with (
        gateway(conninfo, {"jev": api.jev()}, prices=GEMINI_PRICES) as gw,
        gw.meter("blocked", ceiling_usd=1.0) as m,
        pytest.raises(Rejected, match="SAFETY") as refused,
    ):
        m.jev(GEMINI_DECISION, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
    assert len(api.requests) == 1
    assert (refused.value.cost_usd, refused.value.attempts) == (pytest.approx(expected_cost), 1)
    assert (m.spent_usd, m.requests) == (pytest.approx(expected_cost), 1)
    assert [(e.error, e.cost_usd) for e in read_record(conninfo)] == [
        ("rejected", pytest.approx(expected_cost))
    ]


@pytest.mark.parametrize(
    ("api", "expected_wait", "expected_cost", "expected_error"),
    [
        (
            GeminiApi(
                429,
                b'{"error": {"code": 429, "message": "Resource has been exhausted",'
                b' "status": "RESOURCE_EXHAUSTED"}}',
                times=1,
                headers={"Retry-After": "2"},
            ),
            2.0,
            1e-6,
            None,
        ),
        (
            GeminiApi(
                503, b'{"error": "unavailable"}', times=1, headers={"retry-after-ms": "1500"}
            ),
            1.5,
            1e-6,
            None,
        ),
        (GeminiApi(error=httpx.ConnectError("refused"), times=1), 1.0, 1e-6, None),
        (GeminiApi(200, b"not json", times=1), 0.0, 1e-6, None),
        (GeminiApi(200, b'{"usage": {"total_input_tokens": 9}}', times=1), 0.0, 1.9e-6, None),
        (
            GeminiApi(
                200,
                b'{"answers": {"q": null}, "usage": {"total_input_tokens": 9}}',
                times=1,
            ),
            0.0,
            1.9e-6,
            None,
        ),
        (
            GeminiApi(
                200,
                b'{"answers": {"q": {"type": "noul"}}, "usage": {"total_input_tokens": 9}}',
                times=1,
            ),
            0.0,
            1.9e-6,
            None,
        ),
        (
            GeminiApi(
                200,
                b'{"answers": {"human": {"type": "noul", "noul": 0.5}},'
                b' "usage": {"total_input_tokens": true}}',
                times=1,
            ),
            0.0,
            1e-6,
            None,
        ),
        (
            GeminiApi(200, b'{"answers": {}, "usage": {"total_input_tokens": 9}}', times=1),
            1.0,
            1.9e-6,
            None,
        ),
        (
            GeminiApi(402, b'{"error": {"message": "Payment required"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            GeminiApi(429, b'{"error": {"message": "credit_balance_exhausted"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (GeminiApi(400, b'{"error": {"message": "bad request"}}', times=1), 0.0, 0.0, Rejected),
        (GeminiApi(401, b'{"error": {"message": "bad key"}}', times=1), 0.0, 0.0, Rejected),
        (GeminiApi(403, b'{"error": {"message": "forbidden"}}', times=1), 0.0, 0.0, Rejected),
        (GeminiApi(404, b'{"error": {"message": "not found"}}', times=1), 0.0, 0.0, Rejected),
        (GeminiApi(422, b'{"error": {"message": "unprocessable"}}', times=1), 0.0, 0.0, Rejected),
    ],
    ids=[
        "429-resource-exhausted",
        "503-unavailable",
        "connect-error",
        "invalid-json-200",
        "missing-answers",
        "null-answer-entry",
        "malformed-noul-answer",
        "bool-input-tokens",
        "empty-answers",
        "402-exhausted",
        "exhausted-balance-marker",
        "400-bad-request",
        "401-unauthorized",
        "403-forbidden",
        "404-not-found",
        "422-unprocessable",
    ],
)
def test_gemini_decision_failures_retry_only_when_transient(
    conninfo: str,
    api: GeminiApi,
    expected_wait: float,
    expected_cost: float,
    expected_error: type[ProviderExhausted | Rejected] | None,
) -> None:
    api.requests.clear()
    api.sent_at.clear()
    with (
        gateway(conninfo, {"jev": api.jev()}, prices=GEMINI_PRICES, clock=api.clock) as gw,
        gw.meter("errors", ceiling_usd=1.0) as m,
    ):
        if expected_error is None:
            reply = m.jev(GEMINI_DECISION, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
            assert (reply.attempts, len(api.requests)) == (2, 2)
            assert (reply.cost_usd, reply.first_cost_usd, m.spent_usd) == (
                pytest.approx(expected_cost),
                pytest.approx(1e-6),
                pytest.approx(expected_cost),
            )
            assert [(e.error, e.cost_usd) for e in read_record(conninfo)] == [
                ("provider_unavailable", pytest.approx(expected_cost - 1e-6)),
                (None, pytest.approx(1e-6)),
            ]
            with psycopg.connect(conninfo) as conn:
                rows = conn.execute(
                    "SELECT attempt, waited_s FROM exchanges ORDER BY id"
                ).fetchall()
            assert rows == [(1, 0.0), (2, pytest.approx(expected_wait))]
        else:
            with pytest.raises(expected_error):
                m.jev(GEMINI_DECISION, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
            assert len(api.requests) == 1
            assert [e.error for e in read_record(conninfo)] == [expected_error.reason]


def test_a_gemini_decision_call_with_invalid_form_or_questions_is_rejected_unsent(
    conninfo: str,
) -> None:
    cases: list[tuple[Model, Any, Mapping[str, Any]]] = [
        (dataclasses.replace(GEMINI_DECISION, thinking=False), "GSE1", QUESTIONS),
        (dataclasses.replace(GEMINI_DECISION, effort="low"), "GSE1", QUESTIONS),
        (dataclasses.replace(GEMINI_DECISION, temperature=0.0), "GSE1", QUESTIONS),
        (GEMINI_DECISION, 123, QUESTIONS),
        (GEMINI_DECISION, "GSE1", {"roi": {"type": "box", "instructions": "Where?"}}),
        (
            GEMINI_DECISION,
            "GSE1",
            {"order": {"type": "rank", "instructions": "Order them.", "criteria": ["a", "b"]}},
        ),
        (GEMINI_DECISION, "GSE1", {"q": "Is it human?"}),
        (GEMINI_DECISION, "GSE1", {"q": {"type": "noul"}}),
        (
            GEMINI_DECISION,
            "GSE1",
            {"q": {"type": "noul", "instructions": "Is it?", "criteria": ["yes"]}},
        ),
        (
            GEMINI_DECISION,
            "GSE1",
            {"q": {"type": "choice", "instructions": "Pick.", "criteria": {}}},
        ),
        (
            GEMINI_DECISION,
            "GSE1",
            {"q": {"type": "choice", "instructions": "Pick.", "criteria": ["a"]}},
        ),
        (
            GEMINI_DECISION,
            "GSE1",
            {"q": {"type": "score", "instructions": "Rate.", "criteria": []}},
        ),
        (
            GEMINI_DECISION,
            "GSE1",
            {"q": {"type": "score", "instructions": "Rate.", "criteria": {"low": None}}},
        ),
    ]
    raw_base = {"route": "jev", "provider": "gemini", "model": "gemini-decision-2"}
    raw_forms: list[dict[str, Any]] = [
        {**raw_base, "settings": {"max_output_tokens": 100}, "questions": QUESTIONS},
        {**raw_base, "settings": {"max_output_tokens": 100}, "description": "GSE1"},
        {
            **raw_base,
            "settings": {"max_output_tokens": 100, "temperature": 0.0},
            "description": "GSE1",
            "questions": QUESTIONS,
        },
        {
            **raw_base,
            "settings": {"max_output_tokens": 100},
            "description": "GSE1",
            "questions": {"roi": {"type": "box", "instructions": "Where?"}},
        },
    ]
    api = GeminiApi()
    clock = FakeClock()
    with Record(conninfo) as record:
        server = Server(record, Prices(GEMINI_PRICES), {"jev": api.jev()}, clock=clock)
        with running(server) as url:
            transport = HttpTransport(url)
            gw = Gateway(repo="tests", person="ann", transport=transport, clock=clock)
            with gw.meter("upfront", ceiling_usd=1.0) as m:
                for model, description, questions in cases:
                    with pytest.raises(Rejected) as refused:
                        m.jev(model, description=description, questions=questions)
                    assert refused.value.cost_usd == 0.0
                for raw_form in raw_forms:
                    body = wire.Call(
                        raw_form, m.id, "upfront", 1.0, False, "ann", "tests", None
                    ).encode()
                    with pytest.raises(Rejected) as raw_refused:
                        wire.decode_response(*transport.send("/jev", body))
                    assert raw_refused.value.cost_usd == 0.0
    assert api.requests == []
    assert m.spent_usd == 0.0
    records = read_record(conninfo)
    assert [e.error for e in records] == ["rejected"] * 10
    assert all(e.cost_usd == 0.0 for e in records)


def test_a_gateway_with_no_gemini_key_serves_other_calls_and_rejects_gemini_decisions(
    conninfo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    prices_map = {**PRICES, **GEMINI_PRICES}
    table = Prices(prices_map)
    ts_api = JevApi()
    typesafe = TypeSafeJev(table, api_key="test-key", transport=httpx2.MockTransport(ts_api))
    providers = {
        "chat": stand_in(lambda form: "ok", prices_map),
        "jev": Jev(table, providers={"typesafe": typesafe}),
    }
    with (
        gateway(conninfo, providers, prices=prices_map, retry_budget_s=0.0) as gw,
        gw.meter("unkeyed", ceiling_usd=1.0) as m,
    ):
        assert m.chat(CHAT, user="hello").text == "ok"
        assert "assay" in m.jev(JEV_MODEL, description="GSE1", questions=QUESTIONS).answers
        with pytest.raises(Rejected, match="GEMINI_API_KEY") as missing:
            m.jev(GEMINI_DECISION, description="GSE1", questions=QUESTIONS)
        monkeypatch.setenv("GEMINI_API_KEY", "")
        with pytest.raises(Rejected, match="GEMINI_API_KEY") as blank:
            m.jev(GEMINI_DECISION, description="GSE2", questions=QUESTIONS)
    assert (missing.value.cost_usd, blank.value.cost_usd) == (0.0, 0.0)
    assert len(ts_api.requests) == 1
    assert [e.error for e in read_record(conninfo)] == [None, None, "rejected", "rejected"]


OPENAI_DECISION = Model("openai", "gpt-6-luna")
OPENAI_PRICES = {"jev:gpt-6-luna": Price(1e-7, 0.0)}
OPENAI_QUESTIONS = {
    "assay": {
        "type": "choice",
        "instructions": "Which assay is it?",
        "criteria": {"single-cell": None, "bulk": "pooled cells"},
    },
    "depth": {"type": "score", "instructions": "How deep?", "criteria": ["low", "mid", "high"]},
    "human": {"type": "noul", "instructions": "Is it human?"},
    "paired": {"type": "noul", "instructions": "Is it paired-end?"},
}
OPENAI_DECISION_BODY = (
    b'{"id": "dec_1", "object": "decision", "model": "gpt-6-luna-2026-11", "answers": ['
    b'{"type": "choice", "name": "assay", "choice": "bulk", "confidence": 0.62,'
    b' "probabilities": [{"value": "single-cell", "probability": 0.12345678901234567891},'
    b' {"value": "bulk", "probability": 0.8765432109876543}]},'
    b' {"type": "score", "name": "depth", "score": 1.5, "confidence": 0.5,'
    b' "probabilities": [{"value": 0, "label": "low", "probability": 0.25},'
    b' {"value": 2, "label": "high", "probability": 0.75}]},'
    b' {"type": "refusal", "name": "human", "reason": "organism is not stated"},'
    b' {"type": "predicate", "name": "paired", "probability": 0.9}],'
    b' "usage": {"input_tokens": 10, "output_tokens": 0, "cached_tokens": 4}}'
)


class OpenAIApi(DecisionApi):
    """Plays OpenAI's `/v1/decisions` HTTP API."""

    default_body = OPENAI_DECISION_BODY

    def jev(self, prices: Prices | None = None) -> Jev:
        """The `/jev` dispatcher with `OpenAIJev` wired to this transport."""
        table = prices or Prices(OPENAI_PRICES)
        openai_jev = OpenAIJev(
            table, api_key="test-openai-key", transport=httpx.MockTransport(self)
        )
        return Jev(table, providers={"openai": openai_jev})


def test_openai_decisions_translate_questions_and_answers_and_dispatch_beside_other_providers(
    conninfo: str,
) -> None:
    clock = FakeClock()
    api = OpenAIApi(clock=clock)
    ts_api = JevApi()
    gemini_api = GeminiApi(clock=clock)
    prices_map = {**GEMINI_PRICES, **OPENAI_PRICES}
    table = Prices(prices_map)
    jev = Jev(
        table,
        providers={
            "typesafe": TypeSafeJev(
                table, api_key="test-ts-key", transport=httpx2.MockTransport(ts_api)
            ),
            "gemini": GeminiJev(
                table, api_key="test-gemini-key", transport=httpx.MockTransport(gemini_api)
            ),
            "openai": OpenAIJev(
                table, api_key="test-openai-key", transport=httpx.MockTransport(api)
            ),
        },
    )
    sent = json.loads(OPENAI_DECISION_BODY)
    expected_answers = {
        "assay": {
            "type": "choice",
            "choice": "bulk",
            "confidence": 0.62,
            "probabilities": {
                "single-cell": 0.12345678901234567891,
                "bulk": 0.8765432109876543,
            },
        },
        "depth": {
            "type": "score",
            "score": 1.5,
            "confidence": 0.5,
            "legend": {"0": "low", "2": "high"},
            "probabilities": {"0": 0.25, "2": 0.75},
        },
        "paired": {"type": "noul", "noul": 0.9},
    }
    first_desc = "GSE1: bulk RNA-seq " + "x" * 58
    second_desc = "GSE2: bulk RNA-seq " + "y" * 58
    limits = {"openai": RateLimit(input_tokens_per_second=100)}
    with gateway(conninfo, {"jev": jev}, prices=prices_map, clock=clock, limits=limits) as gw:
        with gw.meter("tight-openai", ceiling_usd=40e-6) as tight, pytest.raises(CeilingReached):
            tight.jev(OPENAI_DECISION, description="GSE1", questions=OPENAI_QUESTIONS)
        assert api.requests == []
        with gw.meter("multi-jev", ceiling_usd=1.0) as m:
            first = m.jev(OPENAI_DECISION, description=first_desc, questions=OPENAI_QUESTIONS)
            again = m.jev(OPENAI_DECISION, description=first_desc, questions=OPENAI_QUESTIONS)
            second = m.jev(OPENAI_DECISION, description=second_desc, questions=OPENAI_QUESTIONS)
            ts_reply = m.jev(JEV_MODEL, description="GSE1: bulk RNA-seq", questions=QUESTIONS)
            gem_reply = m.jev(
                GEMINI_DECISION, description="GSE1: bulk RNA-seq", questions=GEMINI_QUESTIONS
            )
    for r in (first, again, second):
        assert json.dumps(r.answers) == json.dumps(expected_answers)
        assert "human" not in r.answers
        assert r.answers["assay"]["probabilities"]["single-cell"] == 0.12345678901234567891
    assert (first.cached, again.cached, second.cached) == (False, True, False)
    assert first.usage == {"input_tokens": 10, "output_tokens": 0, "cached_tokens": 4}
    assert (first.cost_usd, again.cost_usd, again.first_cost_usd) == (
        pytest.approx(1e-6),
        0.0,
        pytest.approx(1e-6),
    )
    assert "later" in ts_reply.answers
    assert gem_reply.answers["paired"] == {"type": "noul", "noul": 0.9}
    assert (len(api.requests), len(ts_api.requests), len(gemini_api.requests)) == (2, 1, 1)
    assert api.sent_at == pytest.approx([0.0, 0.1])
    first_req, _ = api.requests
    assert (first_req.method, str(first_req.url)) == (
        "POST",
        "https://api.openai.com/v1/decisions",
    )
    assert first_req.headers["authorization"] == "Bearer test-openai-key"
    assert first_req.headers["content-type"] == "application/json"
    outbound = json.loads(first_req.content)
    assert list(outbound) == ["model", "input", "questions"]
    assert outbound == {
        "model": "gpt-6-luna",
        "input": first_desc,
        "questions": [
            {
                "type": "choice",
                "name": "assay",
                "instructions": "Which assay is it?",
                "choices": [
                    {"value": "single-cell", "description": "single-cell"},
                    {"value": "bulk", "description": "pooled cells"},
                ],
            },
            {
                "type": "score",
                "name": "depth",
                "instructions": "How deep?",
                "levels": [
                    {"label": "low", "description": "low"},
                    {"label": "mid", "description": "mid"},
                    {"label": "high", "description": "high"},
                ],
            },
            {"type": "predicate", "name": "human", "instructions": "Is it human?"},
            {"type": "predicate", "name": "paired", "instructions": "Is it paired-end?"},
        ],
    }
    with psycopg.connect(conninfo) as conn:
        row = conn.execute(
            "SELECT reply, usage, response FROM exchanges WHERE NOT cached ORDER BY id LIMIT 1"
        ).fetchone()
    assert row is not None
    assert json.dumps(row[0]) == json.dumps({"answers": expected_answers})
    assert (row[1], row[2]) == (
        {"input_tokens": 10, "output_tokens": 0, "cached_tokens": 4},
        sent,
    )


@pytest.mark.parametrize(
    ("api", "expected_wait", "expected_cost", "expected_error"),
    [
        (
            OpenAIApi(
                429,
                b'{"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}}',
                times=1,
                headers={"Retry-After": "2"},
            ),
            2.0,
            1e-6,
            None,
        ),
        (
            OpenAIApi(
                503, b'{"error": "unavailable"}', times=1, headers={"retry-after-ms": "1500"}
            ),
            1.5,
            1e-6,
            None,
        ),
        (OpenAIApi(error=httpx.ConnectError("refused"), times=1), 1.0, 1e-6, None),
        (OpenAIApi(200, b"not json", times=1), 0.0, 1e-6, None),
        (
            OpenAIApi(200, b'{"answers": {}, "usage": {"input_tokens": 9}}', times=1),
            0.0,
            1.9e-6,
            None,
        ),
        (
            OpenAIApi(
                200,
                b'{"answers": [{"type": "unknown", "name": "human"}],'
                b' "usage": {"input_tokens": 9}}',
                times=1,
            ),
            0.0,
            1.9e-6,
            None,
        ),
        (
            OpenAIApi(
                200,
                b'{"answers": [{"type": "choice", "name": "assay", "choice": "bulk",'
                b' "confidence": 0.6, "probabilities": {"bulk": 1.0}}],'
                b' "usage": {"input_tokens": 9}}',
                times=1,
            ),
            0.0,
            1.9e-6,
            None,
        ),
        (
            OpenAIApi(
                200,
                b'{"answers": [{"type": "predicate", "name": "human", "probability": 0.5}],'
                b' "usage": {"input_tokens": true}}',
                times=1,
            ),
            0.0,
            1e-6,
            None,
        ),
        (
            OpenAIApi(
                200,
                b'{"answers": [{"type": "refusal", "name": "human", "reason": "unclear"}],'
                b' "usage": {"input_tokens": 10}}',
                times=1,
            ),
            1.0,
            2e-6,
            None,
        ),
        (
            OpenAIApi(402, b'{"error": {"message": "Payment required"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            OpenAIApi(
                429,
                b'{"error": {"message": "You exceeded your current quota",'
                b' "type": "insufficient_quota", "code": "insufficient_quota"}}',
                times=1,
            ),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            OpenAIApi(429, b'{"error": {"code": "credit_balance_exhausted"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            OpenAIApi(429, b'{"error": {"code": "organization_spend_limit_exceeded"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            OpenAIApi(429, b'{"error": {"code": "project_spend_limit_exceeded"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (
            OpenAIApi(429, b'{"error": {"code": "organization_usage_limit_exceeded"}}', times=1),
            0.0,
            0.0,
            ProviderExhausted,
        ),
        (OpenAIApi(400, b'{"error": {"message": "bad request"}}', times=1), 0.0, 0.0, Rejected),
        (OpenAIApi(401, b'{"error": {"message": "bad key"}}', times=1), 0.0, 0.0, Rejected),
        (OpenAIApi(403, b'{"error": {"message": "forbidden"}}', times=1), 0.0, 0.0, Rejected),
        (OpenAIApi(404, b'{"error": {"message": "not found"}}', times=1), 0.0, 0.0, Rejected),
        (OpenAIApi(422, b'{"error": {"message": "unprocessable"}}', times=1), 0.0, 0.0, Rejected),
    ],
    ids=[
        "429-rate-limited",
        "503-unavailable",
        "connect-error",
        "invalid-json-200",
        "non-list-answers",
        "unknown-answer-type",
        "malformed-choice-probabilities",
        "bool-input-tokens",
        "all-refused-empty-output",
        "402-exhausted",
        "429-insufficient-quota",
        "429-credit-balance-exhausted",
        "429-org-spend-limit",
        "429-project-spend-limit",
        "429-org-usage-limit",
        "400-bad-request",
        "401-unauthorized",
        "403-forbidden",
        "404-not-found",
        "422-unprocessable",
    ],
)
def test_openai_decision_failures_retry_only_when_transient(
    conninfo: str,
    api: OpenAIApi,
    expected_wait: float,
    expected_cost: float,
    expected_error: type[ProviderExhausted | Rejected] | None,
) -> None:
    api.requests.clear()
    api.sent_at.clear()
    with (
        gateway(conninfo, {"jev": api.jev()}, prices=OPENAI_PRICES, clock=api.clock) as gw,
        gw.meter("errors", ceiling_usd=1.0) as m,
    ):
        if expected_error is None:
            reply = m.jev(
                OPENAI_DECISION, description="GSE1: bulk RNA-seq", questions=OPENAI_QUESTIONS
            )
            assert (reply.attempts, len(api.requests)) == (2, 2)
            assert (reply.cost_usd, reply.first_cost_usd, m.spent_usd) == (
                pytest.approx(expected_cost),
                pytest.approx(1e-6),
                pytest.approx(expected_cost),
            )
            assert [(e.error, e.cost_usd) for e in read_record(conninfo)] == [
                ("provider_unavailable", pytest.approx(expected_cost - 1e-6)),
                (None, pytest.approx(1e-6)),
            ]
            with psycopg.connect(conninfo) as conn:
                rows = conn.execute(
                    "SELECT attempt, waited_s FROM exchanges ORDER BY id"
                ).fetchall()
            assert rows == [(1, 0.0), (2, pytest.approx(expected_wait))]
        else:
            with pytest.raises(expected_error):
                m.jev(OPENAI_DECISION, description="GSE1: bulk RNA-seq", questions=OPENAI_QUESTIONS)
            assert len(api.requests) == 1
            assert [e.error for e in read_record(conninfo)] == [expected_error.reason]


def test_an_openai_decision_call_with_invalid_form_questions_or_missing_key_is_rejected_unsent(
    conninfo: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases: list[tuple[Model, Any, Mapping[str, Any]]] = [
        (
            OPENAI_DECISION,
            "GSE1",
            {"q": {"type": "choice", "instructions": "Pick.", "criteria": {}}},
        ),
        (
            OPENAI_DECISION,
            "GSE1",
            {"q": {"type": "choice", "instructions": "Pick.", "criteria": {"only": "one"}}},
        ),
        (
            OPENAI_DECISION,
            "GSE1",
            {"q": {"type": "score", "instructions": "Rate.", "criteria": []}},
        ),
        (
            OPENAI_DECISION,
            "GSE1",
            {"q": {"type": "score", "instructions": "Rate.", "criteria": ["low"]}},
        ),
        (
            OPENAI_DECISION,
            "GSE1",
            {
                "q": {
                    "type": "noul",
                    "instructions": "Is it paired-end?",
                    "criteria": {"yes": "two mates"},
                }
            },
        ),
        (OPENAI_DECISION, "GSE1", {"roi": {"type": "box", "instructions": "Where?"}}),
        (
            OPENAI_DECISION,
            "GSE1",
            {"order": {"type": "rank", "instructions": "Order them.", "criteria": ["a", "b"]}},
        ),
        (dataclasses.replace(OPENAI_DECISION, thinking=False), "GSE1", OPENAI_QUESTIONS),
        (dataclasses.replace(OPENAI_DECISION, effort="low"), "GSE1", OPENAI_QUESTIONS),
        (dataclasses.replace(OPENAI_DECISION, temperature=0.0), "GSE1", OPENAI_QUESTIONS),
        (OPENAI_DECISION, 123, OPENAI_QUESTIONS),
    ]
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    prices_map = {**PRICES, **GEMINI_PRICES, **OPENAI_PRICES}
    table = Prices(prices_map)
    openai_api = OpenAIApi()
    ts_api = JevApi()
    gemini_api = GeminiApi()
    providers = {
        "chat": stand_in(lambda form: "ok", prices_map),
        "jev": Jev(
            table,
            providers={
                "typesafe": TypeSafeJev(
                    table, api_key="test-ts-key", transport=httpx2.MockTransport(ts_api)
                ),
                "gemini": GeminiJev(
                    table, api_key="test-gemini-key", transport=httpx.MockTransport(gemini_api)
                ),
                "openai": OpenAIJev(table, transport=httpx.MockTransport(openai_api)),
            },
        ),
    }
    with (
        gateway(conninfo, providers, prices=prices_map, retry_budget_s=0.0) as gw,
        gw.meter("upfront", ceiling_usd=1.0) as m,
    ):
        with pytest.raises(Rejected, match="OPENAI_API_KEY") as missing:
            m.jev(OPENAI_DECISION, description="GSE1", questions=OPENAI_QUESTIONS)
        assert missing.value.cost_usd == 0.0
        assert m.chat(CHAT, user="hello").text == "ok"
        assert "assay" in m.jev(JEV_MODEL, description="GSE1", questions=QUESTIONS).answers
        assert (
            m.jev(GEMINI_DECISION, description="GSE1", questions=GEMINI_QUESTIONS).answers[
                "paired"
            ]["noul"]
            == 0.9
        )
        monkeypatch.setenv("OPENAI_API_KEY", "")
        with pytest.raises(Rejected, match="OPENAI_API_KEY") as blank:
            m.jev(OPENAI_DECISION, description="GSE2", questions=OPENAI_QUESTIONS)
        assert blank.value.cost_usd == 0.0
        monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
        for model, description, questions in cases:
            with pytest.raises(Rejected) as refused:
                m.jev(model, description=description, questions=questions)
            assert refused.value.cost_usd == 0.0
    assert openai_api.requests == []
    assert (len(ts_api.requests), len(gemini_api.requests)) == (1, 1)
    records = read_record(conninfo)
    assert [e.error for e in records] == [
        "rejected",
        None,
        None,
        None,
        "rejected",
        *(["rejected"] * 7),
    ]
    assert [e.cost_usd for e in records if e.error == "rejected"] == [0.0] * 9


# The next test without its price lookup, whose LiteLLM import is too slow for the default run.
def test_importing_the_server_loads_no_litellm_and_keeps_the_price_table_local() -> None:
    code = (
        "import os, sys\n"
        "from labllm.server import Prices\n"
        "print('litellm' in sys.modules, os.environ['LITELLM_LOCAL_MODEL_COST_MAP'])\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "LITELLM_LOCAL_MODEL_COST_MAP"}
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    )
    assert out.stdout.split() == ["False", "True"]


@pytest.mark.slow
def test_the_server_imports_litellm_only_to_use_it_and_never_downloads_prices() -> None:
    code = (
        "import os, sys\n"
        "from labllm.server import Prices\n"
        "before = 'litellm' in sys.modules\n"
        "Prices().price({'model': 'gpt-5.5', 'provider': 'openai'})\n"
        "print(before, os.environ['LITELLM_LOCAL_MODEL_COST_MAP'])\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "LITELLM_LOCAL_MODEL_COST_MAP"}
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    )
    assert out.stdout.split() == ["False", "True"]
