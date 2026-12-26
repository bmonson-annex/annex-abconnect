"""Base endpoint class with instance-level HttpClient injection."""

from __future__ import annotations

import logging
import re
from typing import Any, Optional, Tuple, Type

from ab.api.route import Route
from ab.http import HttpClient

logger = logging.getLogger(__name__)

_LIST_RE = re.compile(r"^List\[(\w+)]$")


class EndpointCodec:
    """Shared route validation and response parsing for both transports."""

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_model(self, name: str) -> Type:
        """Lazily resolve a model name string to its class."""
        from ab.api import models

        is_list, inner = self._parse_type_string(name)
        cls = getattr(models, inner)
        return cls

    @staticmethod
    def _parse_type_string(type_str: str) -> Tuple[bool, str]:
        m = _LIST_RE.match(type_str)
        if m:
            return True, m.group(1)
        return False, type_str

    @staticmethod
    def _unwrap_list_from_dict(
        response: dict, model_name: str, path: str, *, log_warning: bool = True
    ) -> list:
        """Extract a list from a dict wrapper when the API wraps arrays.

        Some API endpoints return ``{"modifiedDate": "...", "items": [...]}``
        instead of a bare ``[...]``.  This helper finds the list-valued key
        and returns its value so callers get the expected ``list``.
        """
        list_keys = [k for k, v in response.items() if isinstance(v, list)]

        if len(list_keys) == 0:
            logger.error(
                "List[%s] response is a dict with no list-valued keys. "
                "Route: %s",
                model_name,
                path,
            )
            return []

        preferred_list_key = {
            "RateQuote": "rates",
        }.get(model_name)

        if preferred_list_key in list_keys:
            key = preferred_list_key
        elif len(list_keys) == 1:
            key = list_keys[0]
        else:
            # Multiple list keys — prefer the one matching the model name
            lower_model = model_name.lower()
            key = next(
                (k for k in list_keys if lower_model in k.lower()),
                list_keys[0],
            )

        if log_warning:
            logger.warning(
                "List[%s] response wrapped in dict; unwrapped from key '%s'. "
                "Route: %s",
                model_name,
                key,
                path,
            )
        return response[key]

    def _prepare_request(self, route: Route, kwargs: dict[str, Any]) -> None:
        route.ensure_supported()

        # Validate outbound body
        if "json" in kwargs and route.request_model:
            model_cls = self._resolve_model(route.request_model)
            body = kwargs["json"]
            is_list, _ = self._parse_type_string(route.request_model)
            if is_list and not isinstance(body, list):
                raise TypeError(f"{route.request_model} requires a JSON array, not a single object")
            if hasattr(model_cls, "check"):
                kwargs["json"] = model_cls.check(body)

        # Validate outbound query params
        if "params" in kwargs and route.params_model:
            model_cls = self._resolve_model(route.params_model)
            params = kwargs["params"]
            if hasattr(model_cls, "check"):
                kwargs["params"] = model_cls.check(params)

        if route.auth_optional:
            kwargs.setdefault("auth_optional", True)
        if route.response_model == "str":
            # A bare text/plain success message is the answer, not an error.
            kwargs.setdefault("text_ok", True)

    def _cast_response(self, route: Route, response: Any, *, log_list_wrapper_warning: bool = True) -> Any:
        # Cast response to model(s)
        if route.response_model is None:
            return response

        # An empty 2xx body (e.g. DELETE / replace-all save returning 200 with no
        # content) surfaces as None — there is nothing to cast.
        if response is None:
            return None

        if route.response_model == "bytes":
            return response

        is_list, model_name = self._parse_type_string(route.response_model)

        # Primitive types
        if model_name in ("str", "int", "bool"):
            return response

        model_cls = self._resolve_model(model_name)

        if is_list:
            if isinstance(response, list):
                items = response
            elif isinstance(response, dict):
                items = self._unwrap_list_from_dict(
                    response,
                    model_name,
                    route.path,
                    log_warning=log_list_wrapper_warning,
                )
            else:
                logger.error(
                    "List[%s] expected list or dict, got %s. Route: %s",
                    model_name,
                    type(response).__name__,
                    route.path,
                )
                return response
            return [model_cls.model_validate(item) for item in items]
        else:
            return model_cls.model_validate(response)

    def _cast_page(self, item_model: str, response: Any) -> Any:
        from ab.api.models.shared import PaginatedList

        if response is None:
            return None

        model_cls = self._resolve_model(item_model)
        items = [model_cls.model_validate(item) for item in response.get("items", [])]

        return PaginatedList(
            items=items,
            page_number=response.get("pageNumber", 0),
            total_pages=response.get("totalPages", 0),
            total_items=response.get("totalItems", 0),
            has_previous_page=response.get("hasPreviousPage", False),
            has_next_page=response.get("hasNextPage", False),
        )


class BaseEndpoint(EndpointCodec):
    """Base class for all endpoint groups.

    Each endpoint receives its own :class:`~ab.http.HttpClient` instance
    (per D3 — instance-level injection, not class-level).
    """

    def __init__(self, client: HttpClient) -> None:
        self._client = client

    def _request(
        self,
        route: Route,
        *,
        client: Optional[HttpClient] = None,
        log_list_wrapper_warning: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Dispatch a :class:`Route` through the HTTP client.

        Args:
            route: The route to dispatch.
            client: Override the default client for this request.  Used by
                endpoints that span multiple API surfaces (e.g. Jobs).
            **kwargs: Forwarded to :meth:`HttpClient.request`.

        Handles:
        - request model validation (if route.request_model is set and
          ``json`` is in kwargs)
        - response model casting (single or ``List[Model]``)
        """
        target = client or self._client
        self._prepare_request(route, kwargs)
        if getattr(target, "telemetry_enabled", False) is True:
            kwargs["route_template"] = route.template
        response = target.request(route.method, route.path, **kwargs)

        return self._cast_response(route, response, log_list_wrapper_warning=log_list_wrapper_warning)

    def _paginated_request(self, route: Route, item_model: str, **kwargs: Any) -> Any:
        """Dispatch a route expecting a PaginatedList response."""
        self._prepare_request(route, kwargs)
        if getattr(self._client, "telemetry_enabled", False) is True:
            kwargs["route_template"] = route.template
        response = self._client.request(route.method, route.path, **kwargs)
        return self._cast_page(item_model, response)
