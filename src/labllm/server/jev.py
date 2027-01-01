"""Closed-question providers on the `/jev` route, dispatched by the request form's provider."""

import json
import math
import os
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeGuard

from labllm.errors import ProviderExhausted, ProviderUnavailable, Rejected, Stopped
from labllm.server.app import Attempt, Provider, check_jev_form, retry_after_s
from labllm.server.prices import Prices

if TYPE_CHECKING:
    import httpx
    import httpx2
    from typesafe_sdk import TypeSafeClient

_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
_OPENAI_URL = "https://api.openai.com/v1/decisions"

#: Substrings in an HTTP error body that mean a prepaid balance or spend cap is used up.
_EXHAUSTED_MARKERS = (
    "credit_balance_exhausted",
    "insufficient_quota",
    "insufficient balance",
    "credit balance is too low",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
)
_REFUSAL_STATUSES = (400, 401, 403, 404, 422)

#: The SDK's errors for a request Jev calls malformed or unauthorized.
_REFUSALS = (
    "TypeSafeBadRequestError",
    "TypeSafeAuthenticationError",
    "TypeSafePermissionDeniedError",
    "TypeSafeNotFoundError",
    "TypeSafeUnprocessableEntityError",
)


class TypeSafeJev:
    """Sends a Jev form through TypeSafe's SDK, once, and returns Jev's answers as it sent them.

    Parameters
    ----------
    prices
        Prices each response from its usage.
    api_key
        Jev's key. By default the SDK reads ``TYPESAFE_API_KEY`` at the first call, so a
        gateway with no key still serves chat.
    transport
        An ``httpx2`` transport under the SDK, so a test can play Jev's HTTP API.
    """

    def __init__(
        self,
        prices: Prices,
        *,
        api_key: str | None = None,
        transport: "httpx2.BaseTransport | None" = None,
    ) -> None:
        self._prices = prices
        self._api_key = api_key
        self._transport = transport
        self._client: TypeSafeClient | None = None
        self._lock = threading.Lock()

    def __call__(self, form: dict[str, Any]) -> Attempt:
        """Send `form` once and return what came back.

        The output is the ``answers`` object of Jev's response body, read from its bytes by the
        standard library, so no answer is dropped, filled in or rounded on the way.

        Raises
        ------
        ProviderExhausted
            Jev answered 402: its prepaid balance is used up.
        Rejected
            Jev refused the request as malformed or unauthorized, the gateway has no key, or the
            form asks for something Jev does not take.
        ProviderUnavailable
            Jev failed in any other way, overload and rate limits included, or its response
            lacks its answers or usage. Empty answers are returned, not raised.
        """
        _check(form)
        import typesafe_sdk as ts

        try:
            response = self._sdk().system_one(
                form["description"], form["questions"], model=form["model"]
            )
        except tuple(getattr(ts, name) for name in _REFUSALS) as e:
            raise Rejected(f"Jev refused the request: {e}") from e
        except ts.TypeSafeAPIError as e:
            if e.status == 402:
                raise ProviderExhausted(f"Jev says its balance is used up: {e}") from e
            wait = retry_after_s(e.headers)
            raise ProviderUnavailable(
                f"Jev failed: {e}", status=e.status, retry_after_s=wait
            ) from e
        except ts.TypeSafeAPIConnectionError as e:
            raise ProviderUnavailable(f"Jev failed: {e}") from e
        except ts.TypeSafeError as e:
            raise Rejected(f"TypeSafe's client refused the request: {e}") from e
        body = json.loads(response.raw_http_response.content)
        try:
            answers, usage = body["answers"], body["usage"]
            cost = self._prices.tokens_cost(form, usage["input_tokens"], usage["output_tokens"])
        except (KeyError, TypeError) as e:
            raise ProviderUnavailable(f"Jev's response lacks its answers or usage: {e!r}") from e
        return Attempt(
            output=answers,
            usage=usage,
            cost_usd=cost,
            response=body,
            input_tokens=usage["input_tokens"],
        )

    def _sdk(self) -> "TypeSafeClient":
        with self._lock:
            if self._client is None:
                import typesafe_sdk as ts

                self._client = ts.TypeSafeClient(
                    api_key=self._api_key,
                    retry=ts.RetryPolicy(max_retries=0),
                    transport=self._transport,
                )
            return self._client


class _HttpDecisions:
    """Lazy `httpx.Client` and JSON POST sender for a direct `/jev` decisions endpoint."""

    _provider: str
    _label: str
    _env_var: str
    _url: str

    def __init__(
        self,
        prices: Prices,
        *,
        api_key: str | None = None,
        transport: "httpx.BaseTransport | None" = None,
    ) -> None:
        self._prices = prices
        self._api_key = api_key
        self._transport = transport
        self._client: httpx.Client | None = None
        self._resolved_key = ""
        self._lock = threading.Lock()

    def _headers(self, key: str) -> dict[str, str]:
        raise NotImplementedError

    def _post(self, payload: dict[str, Any]) -> "tuple[httpx.Response, dict[str, Any]]":
        client, key = self._http()
        content = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        headers = {**self._headers(key), "content-type": "application/json"}
        import httpx

        try:
            response = client.post(self._url, content=content, headers=headers)
        except httpx.HTTPError as e:
            raise ProviderUnavailable(f"{self._provider} failed: {e}") from e
        return response, decode_decision_body(self._provider, response)

    def _http(self) -> "tuple[httpx.Client, str]":
        with self._lock:
            if self._client is None:
                key = self._api_key if self._api_key is not None else os.environ.get(self._env_var)
                if not key:
                    raise Rejected(
                        f"the gateway has no {self._label} API key: {self._env_var} is unset"
                    )
                import httpx

                self._client = httpx.Client(
                    timeout=httpx.Timeout(600.0, connect=5.0),
                    transport=self._transport,
                )
                self._resolved_key = key
            return self._client, self._resolved_key


class GeminiJev(_HttpDecisions):
    """Sends a `/jev` form directly to Gemini's `/v1beta/decisions` endpoint, once.

    Parameters
    ----------
    prices
        Prices each response from its usage.
    api_key
        Gemini's key. By default it reads ``GEMINI_API_KEY`` at the first Gemini `/jev` call,
        so a gateway without it still starts and serves other routes and providers.
    transport
        An ``httpx`` transport, so a test can play Gemini's HTTP API.
    """

    _provider = "gemini"
    _label = "Gemini"
    _env_var = "GEMINI_API_KEY"
    _url = _GEMINI_URL

    def _headers(self, key: str) -> dict[str, str]:
        return {"x-goog-api-key": key}

    def __call__(self, form: dict[str, Any]) -> Attempt:
        """Send `form` once to Gemini's decisions endpoint and return what came back.

        Raises
        ------
        ProviderExhausted
            Gemini answered 402 or reported an exhausted balance or spend cap.
        Rejected
            Gemini refused or blocked the request, the gateway has no ``GEMINI_API_KEY``, or the
            form asks for a setting or question Gemini does not take.
        ProviderUnavailable
            Gemini failed in any other way, overload and rate limits included, or its response
            lacks valid answers or usage. Empty answers are returned, not raised.
        """
        if form["provider"] != "gemini":
            raise Rejected(f"GeminiJev takes gemini models, not {form['provider']} ones")
        check_jev_form(form)
        check_decision_questions(form["questions"], min_options=1)
        response, body = self._post(
            {
                "model": form["model"],
                "input": [{"type": "text", "text": form["description"]}],
                "questions": form["questions"],
            }
        )
        feedback = body.get("prompt_feedback")
        block_reason = feedback.get("block_reason") if isinstance(feedback, dict) else None
        if block_reason is not None:
            tokens = _tokens(body.get("usage"), "total_input_tokens", "total_output_tokens")
            err = Rejected(f"gemini blocked the prompt: {block_reason}")
            if tokens is not None:
                err.cost_usd = self._prices.tokens_cost(form, *tokens)
            raise err
        answers, usage = body.get("answers"), body.get("usage")
        tokens = _tokens(usage, "total_input_tokens", "total_output_tokens")
        if not _valid_jev_answers(answers) or not isinstance(usage, dict) or tokens is None:
            err = ProviderUnavailable(
                "gemini's response lacks valid answers or usage",
                status=200,
                retry_after_s=retry_after_s(response.headers),
            )
            if tokens is not None:
                err.cost_usd = self._prices.tokens_cost(form, *tokens)
            raise err
        input_tokens, output_tokens = tokens
        cost = self._prices.tokens_cost(form, input_tokens, output_tokens)
        return Attempt(
            output=answers,
            usage=usage,
            cost_usd=cost,
            response=body,
            input_tokens=input_tokens,
        )


class OpenAIJev(_HttpDecisions):
    """Sends a `/jev` form directly to OpenAI's `/v1/decisions` endpoint, once.

    Parameters
    ----------
    prices
        Prices each response from its usage.
    api_key
        OpenAI's key. By default it reads ``OPENAI_API_KEY`` at the first OpenAI `/jev` call,
        so a gateway without it still starts and serves other routes and providers.
    transport
        An ``httpx`` transport, so a test can play OpenAI's HTTP API.
    """

    _provider = "openai"
    _label = "OpenAI"
    _env_var = "OPENAI_API_KEY"
    _url = _OPENAI_URL

    def _headers(self, key: str) -> dict[str, str]:
        return {"authorization": f"Bearer {key}"}

    def as_sent(self, form: dict[str, Any]) -> dict[str, Any]:
        """Return `form` with the translated questions OpenAI is sent, for its reservation."""
        if form.get("provider") != "openai":
            return form
        try:
            check_jev_form(form)
            check_decision_questions(form["questions"], min_options=2, allow_noul_criteria=False)
        except Rejected:
            return form
        return {**form, "questions": _openai_questions(form["questions"])}

    def __call__(self, form: dict[str, Any]) -> Attempt:
        """Send `form` once to OpenAI's decisions endpoint and return Jev-shaped answers.

        Raises
        ------
        ProviderExhausted
            OpenAI answered 402 or reported an exhausted balance or spend cap.
        Rejected
            OpenAI refused the request, the gateway has no ``OPENAI_API_KEY``, or the form asks
            for a setting or question OpenAI does not take.
        ProviderUnavailable
            OpenAI failed in any other way, overload and rate limits included, or its response
            lacks valid answers or usage. Empty answers are returned, not raised.
        """
        if form["provider"] != "openai":
            raise Rejected(f"OpenAIJev takes openai models, not {form['provider']} ones")
        check_jev_form(form)
        check_decision_questions(form["questions"], min_options=2, allow_noul_criteria=False)
        response, body = self._post(
            {
                "model": form["model"],
                "input": form["description"],
                "questions": _openai_questions(form["questions"]),
            }
        )
        mapped = _openai_answers(body.get("answers"))
        usage = body.get("usage")
        tokens = _tokens(usage, "input_tokens", "output_tokens")
        if mapped is None or not isinstance(usage, dict) or tokens is None:
            err = ProviderUnavailable(
                "openai's response lacks valid answers or usage",
                status=200,
                retry_after_s=retry_after_s(response.headers),
            )
            if tokens is not None:
                err.cost_usd = self._prices.tokens_cost(form, *tokens)
            raise err
        input_tokens, output_tokens = tokens
        cost = self._prices.tokens_cost(form, input_tokens, output_tokens)
        return Attempt(
            output=mapped,
            usage=usage,
            cost_usd=cost,
            response=body,
            input_tokens=input_tokens,
        )


class Jev:
    """Dispatches each `/jev` call to the provider its request form names.

    Parameters
    ----------
    prices
        Prices each response from its usage.
    providers
        Replaces or adds `/jev` providers by name, so a test can play a provider's HTTP API.
    """

    def __init__(
        self,
        prices: Prices,
        *,
        providers: Mapping[str, Provider] | None = None,
    ) -> None:
        self._providers: dict[str, Provider] = {
            "typesafe": TypeSafeJev(prices),
            "gemini": GeminiJev(prices),
            "openai": OpenAIJev(prices),
            **(providers or {}),
        }

    def as_sent(self, form: dict[str, Any]) -> dict[str, Any]:
        """Return `form` as its `/jev` provider sends it, for its reservation."""
        provider = self._providers.get(form["provider"])
        fn = getattr(provider, "as_sent", None)
        return fn(form) if fn is not None else form

    def __call__(self, form: dict[str, Any]) -> Attempt:
        """Send `form` once to the `/jev` provider for ``form["provider"]``.

        Raises
        ------
        Rejected
            ``form["provider"]`` is not served on `/jev`, or the form fails `/jev`'s checks.
        """
        provider = self._providers.get(form["provider"])
        if provider is None:
            raise Rejected(f"the jev route does not serve {form['provider']} models")
        check_jev_form(form)
        return provider(form)


def check_decision_questions(
    questions: Mapping[str, Any],
    *,
    min_options: int = 1,
    allow_noul_criteria: bool = True,
) -> None:
    """Refuse a `questions` mapping whose entries break `/jev` decision rules.

    Parameters
    ----------
    questions
        Question objects by name, each of type ``"noul"``, ``"choice"``, or ``"score"`` with
        string ``"instructions"``.
    min_options
        Minimum number of ``"criteria"`` entries required on ``"choice"`` and ``"score"``
        questions.
    allow_noul_criteria
        Whether a ``"noul"`` question may carry a non-empty ``"criteria"`` mapping.

    Raises
    ------
    Rejected
        An entry violates these question, instructions, or criteria rules.
    """
    for name, question in questions.items():
        if not isinstance(name, str) or not isinstance(question, dict):
            raise Rejected(f"question {name!r} must be an object")
        if not isinstance(question.get("instructions"), str):
            raise Rejected(f"question {name!r} needs string instructions")
        kind = question.get("type")
        criteria = question.get("criteria")
        if kind == "noul":
            if criteria is not None and not isinstance(criteria, dict):
                raise Rejected(f"noul question {name!r} criteria must be a mapping")
            if not allow_noul_criteria and criteria:
                raise Rejected(f"noul question {name!r} takes no criteria on this provider")
        elif kind == "choice":
            if not isinstance(criteria, dict) or len(criteria) < min_options:
                raise Rejected(
                    f"choice question {name!r} needs a criteria mapping with >= {min_options} item(s)"
                )
        elif kind == "score":
            if not isinstance(criteria, list) or len(criteria) < min_options:
                raise Rejected(
                    f"score question {name!r} needs a criteria list with >= {min_options} level(s)"
                )
        else:
            raise Rejected(f"the jev decisions route does not take {kind!r} questions")


def http_failure(provider: str, response: "httpx.Response") -> Stopped | Rejected:
    """Classify a non-200 HTTP response from a direct `/jev` provider."""
    status = response.status_code
    text = response.text
    detail = text[:500] or f"HTTP {status}"
    said = text.lower()
    if status == 402 or any(marker in said for marker in _EXHAUSTED_MARKERS):
        return ProviderExhausted(
            f"{provider} says its balance or cap is used up ({status}): {detail}"
        )
    if status in _REFUSAL_STATUSES:
        return Rejected(f"{provider} refused the request ({status}): {detail}")
    return ProviderUnavailable(
        f"{provider} failed ({status}): {detail}",
        status=status,
        retry_after_s=retry_after_s(response.headers),
    )


def decode_decision_body(provider: str, response: "httpx.Response") -> dict[str, Any]:
    """Parse a 200 response body into a JSON object, raising the mapped error otherwise."""
    if response.status_code != 200:
        raise http_failure(provider, response)
    try:
        body = json.loads(response.content)
    except ValueError as e:
        raise ProviderUnavailable(
            f"{provider} sent invalid JSON: {e}",
            status=200,
            retry_after_s=retry_after_s(response.headers),
        ) from e
    if not isinstance(body, dict):
        raise ProviderUnavailable(
            f"{provider}'s response is not a JSON object",
            status=200,
            retry_after_s=retry_after_s(response.headers),
        )
    return body


def _is_count(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _tokens(usage: Any, input_key: str, output_key: str) -> tuple[int, int] | None:
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get(input_key)
    raw_out = usage.get(output_key)
    output_tokens = 0 if raw_out is None else raw_out
    if not _is_count(input_tokens) or not _is_count(output_tokens):
        return None
    return input_tokens, output_tokens


def _valid_jev_answers(answers: Any) -> TypeGuard[dict[str, Any]]:
    if not isinstance(answers, dict):
        return False
    for name, ans in answers.items():
        if not isinstance(name, str) or not isinstance(ans, dict):
            return False
        kind = ans.get("type")
        if kind == "noul":
            if not _is_number(ans.get("noul")):
                return False
        elif kind == "choice":
            probs = ans.get("probabilities")
            if (
                not isinstance(ans.get("choice"), str)
                or not _is_number(ans.get("confidence"))
                or not isinstance(probs, dict)
                or not probs
                or not all(isinstance(k, str) and _is_number(v) for k, v in probs.items())
            ):
                return False
        elif kind == "score":
            legend = ans.get("legend")
            probs = ans.get("probabilities")
            if (
                not _is_number(ans.get("score"))
                or not _is_number(ans.get("confidence"))
                or not isinstance(legend, dict)
                or not legend
                or not all(isinstance(k, str) and v is not None for k, v in legend.items())
                or not isinstance(probs, dict)
                or not probs
                or not all(isinstance(k, str) and _is_number(v) for k, v in probs.items())
            ):
                return False
        else:
            return False
    return True


def _openai_questions(questions: Mapping[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name, q in questions.items():
        kind = q["type"]
        instructions = q["instructions"]
        if kind == "noul":
            items.append({"type": "predicate", "name": name, "instructions": instructions})
        elif kind == "choice":
            choices = [
                {"value": str(k), "description": str(k) if v is None else str(v)}
                for k, v in q["criteria"].items()
            ]
            items.append(
                {"type": "choice", "name": name, "instructions": instructions, "choices": choices}
            )
        else:
            levels = [{"label": str(lvl), "description": str(lvl)} for lvl in q["criteria"]]
            items.append(
                {"type": "score", "name": name, "instructions": instructions, "levels": levels}
            )
    return items


def _openai_answers(answers: Any) -> dict[str, Any] | None:
    if not isinstance(answers, list):
        return None
    mapped: dict[str, Any] = {}
    for item in answers:
        if not isinstance(item, dict):
            return None
        kind = item.get("type")
        name = item.get("name")
        if kind == "refusal":
            if name is not None and not isinstance(name, str):
                return None
            continue
        if not isinstance(name, str):
            return None
        if kind == "predicate":
            prob = item.get("probability")
            if not _is_number(prob):
                return None
            mapped[name] = {"type": "noul", "noul": prob}
        elif kind == "choice":
            choice = item.get("choice")
            confidence = item.get("confidence")
            raw_probs = item.get("probabilities")
            if (
                not isinstance(choice, str)
                or not _is_number(confidence)
                or not isinstance(raw_probs, list)
                or not raw_probs
            ):
                return None
            probs: dict[str, int | float] = {}
            for entry in raw_probs:
                if not isinstance(entry, dict):
                    return None
                val, prob = entry.get("value"), entry.get("probability")
                if not isinstance(val, str) or not _is_number(prob):
                    return None
                probs[val] = prob
            mapped[name] = {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
                "probabilities": probs,
            }
        elif kind == "score":
            score = item.get("score")
            confidence = item.get("confidence")
            raw_probs = item.get("probabilities")
            if (
                not _is_number(score)
                or not _is_number(confidence)
                or not isinstance(raw_probs, list)
                or not raw_probs
            ):
                return None
            legend: dict[str, str] = {}
            probs = {}
            for entry in raw_probs:
                if not isinstance(entry, dict):
                    return None
                val = entry.get("value")
                label = entry.get("label")
                prob = entry.get("probability")
                if (
                    isinstance(val, bool)
                    or not isinstance(val, int | str)
                    or not isinstance(label, str)
                    or not _is_number(prob)
                ):
                    return None
                key = str(val)
                legend[key] = label
                probs[key] = prob
            mapped[name] = {
                "type": "score",
                "score": score,
                "confidence": confidence,
                "legend": legend,
                "probabilities": probs,
            }
        else:
            return None
    return mapped


def _check(form: dict[str, Any]) -> None:
    if form["provider"] != "typesafe":
        raise Rejected(f"the jev route takes TypeSafe models, not {form['provider']} ones")
    check_jev_form(form)
