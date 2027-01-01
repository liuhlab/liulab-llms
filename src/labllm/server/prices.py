"""What each call may cost before it is sent, and what it cost after."""

import logging
from collections.abc import Mapping
from types import ModuleType
from typing import Any

from labllm import wire
from labllm.errors import Rejected
from labllm.model import Price
from labllm.peak import OffPeak

log = logging.getLogger(__name__)


def litellm() -> ModuleType:
    """Import LiteLLM, which prices from the table in the pinned release.

    `labllm.server` sets ``LITELLM_LOCAL_MODEL_COST_MAP`` before this module loads.
    """
    import litellm

    return litellm


class Prices:
    """Prices from the gateway's settings first, then from LiteLLM's pinned table.

    Parameters
    ----------
    settings
        A price for each exact model name, or ``"<route>:<model>"`` for one route alone.
        A route's entry wins over the model's bare entry, and both win over the table.
    """

    def __init__(self, settings: Mapping[str, Price] | None = None) -> None:
        self._by_route: dict[tuple[str, str], Price] = {}
        self._by_model: dict[str, Price] = {}
        for key, price in (settings or {}).items():
            route, sep, model = key.partition(":")
            if sep and route in wire.PATHS:
                self._by_route[(route, model)] = price
            else:
                self._by_model[key] = price

    def _setting(self, form: dict[str, Any]) -> Price | None:
        name = form["model"]
        route = form.get("route")
        if isinstance(route, str) and (route, name) in self._by_route:
            return self._by_route[(route, name)]
        return self._by_model.get(name)

    def price(self, form: dict[str, Any]) -> Price:
        """Return the price of the form's model at its dearest hour, and its off-peak hours.

        A table model's off-peak hours are its entry's `off_peak_pricing`.

        Raises
        ------
        Rejected
            Neither the settings nor the table price the model.
        """
        setting = self._setting(form)
        if setting is not None:
            return setting
        name = form["model"]
        try:
            info = litellm().get_model_info(model=name, custom_llm_provider=form["provider"])
            return Price(
                float(info["input_cost_per_token"]),
                float(info["output_cost_per_token"]),
                OffPeak.read(info.get("off_peak_pricing")),
            )
        except Exception as e:
            raise Rejected(
                f"no price for model {name!r}: the pinned table lacks it and the gateway's "
                "settings give it none"
            ) from e

    def cost(self, form: dict[str, Any], response: Any) -> float:
        """Return what a LiteLLM response cost.

        LiteLLM's cost function prices a table model, cache hits and off-peak hours included;
        a settings price is applied to the response's token counts.
        """
        name = form["model"]
        usage = response.usage
        if self._setting(form) is None:
            try:
                return float(
                    litellm().completion_cost(
                        completion_response=response, model=f"{form['provider']}/{name}"
                    )
                )
            except Exception:
                log.exception("LiteLLM could not price a %s response; using its list price", name)
        return self.tokens_cost(form, usage.prompt_tokens, usage.completion_tokens)

    def tokens_cost(self, form: dict[str, Any], input_tokens: int, output_tokens: int) -> float:
        """Return what the form's model charges for these token counts, at its dearest hour."""
        price = self.price(form)
        return input_tokens * price.input_usd_per_token + output_tokens * price.output_usd_per_token
