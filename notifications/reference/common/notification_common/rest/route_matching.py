# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Resolve the route that a REST request matches.

This module is the single place the library's REST layer resolves the matched
route. The tracing middleware uses ``matched_route_template`` for the span name
and the ``http.route`` attribute of the span and of the REST duration metrics.
The access-log middleware uses ``matched_route`` for the record's ``endpoint``,
its ``operation`` and the declared path parameters of ``request.params``. Any
other layer that needs the matched route should extend this module rather than
match routes a second time.

The template is resolved from the application's routes when the request
arrives, before the application runs, rather than read from ``scope["route"]``
afterwards. From FastAPI 0.137 on, ``scope["route"]`` holds the route as it
was declared on its router, without the prefix that ``include_router`` adds,
and it is set only once routing runs, so a request that an outer middleware
rejects (a 401 from authentication, for example) would carry no template.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from starlette.routing import Match
from starlette.types import Scope

try:
    # FastAPI 0.137.2 and later: yields every route with its effective (fully
    # prefixed) path, expanding routers that were added with include_router.
    from fastapi.routing import iter_route_contexts
except ImportError:  # An older FastAPI, which the declared floor still allows.
    iter_route_contexts = None


@dataclass(frozen=True)
class MatchedRoute:
    """
    The route that fully matches a request.

    :ivar template: The route's path template, including any
        ``include_router`` prefix, for example ``/api/v1/events/{eid}``
    :ivar route: The matched route object. With FastAPI 0.137.2 or later it is
        the ``RouteContext`` that ``iter_route_contexts`` yields, which exposes
        the route's attributes (``name``, ``operation_id``, ``dependant``);
        otherwise it is the route itself
    :ivar path_params: The path parameter values the match extracted, already
        converted by the route's path convertors
    """

    template: str
    route: Any
    path_params: dict[str, Any]


def matched_route(scope: Scope) -> MatchedRoute | None:
    """
    Return the route that fully matches the request, or None.

    The routes of ``scope["app"]`` are walked in order, and the first route that
    matches both the path and the method (``Match.FULL``) is returned, with its
    template (including any ``include_router`` prefix) and the path parameter
    values its match extracted. A request that matches a route's path but not
    its method (a 405, ``Match.PARTIAL``) or that matches no route (a 404)
    returns ``None``.

    With FastAPI 0.137.2 or later, the routes come from
    ``fastapi.routing.iter_route_contexts``. With an older FastAPI, a route
    that exposes ``effective_route_contexts()`` is expanded through it, and any
    other route is matched as it is; before FastAPI 0.137, ``include_router``
    copies each route into the application with its prefixed path, so the
    route's own path is already the full template.

    :param scope: The ASGI scope of an HTTP request
    :return: The matched route, or None when no route fully matches
    """
    routes = getattr(scope.get("app"), "routes", None)
    if not routes:
        return None

    for route in _effective_routes(routes):
        match, child_scope = route.matches(scope)
        if match == Match.FULL:
            return MatchedRoute(
                template=route.path,
                route=route,
                path_params=dict(child_scope.get("path_params", {})),
            )
    return None


def matched_route_template(scope: Scope) -> str | None:
    """
    Return the template of the route that fully matches the request.

    This is the ``template`` of ``matched_route(scope)``: the path of the first
    route that matches both the path and the method, including any
    ``include_router`` prefix, for example ``/api/v1/events/{eid}``. A request
    that matches a route's path but not its method (a 405) or that matches no
    route (a 404) returns ``None``, so no raw path ever stands in for a
    template.

    :param scope: The ASGI scope of an HTTP request
    :return: The matched route template, or None when no route fully matches
    """
    matched = matched_route(scope)
    return None if matched is None else matched.template


def _effective_routes(routes: Iterable[Any]) -> Iterable[Any]:
    """Yield each route with its effective path, in routing order."""
    if iter_route_contexts is not None:
        yield from iter_route_contexts(routes)
        return

    for route in routes:
        expand = getattr(route, "effective_route_contexts", None)
        if expand is None:
            yield route
        else:
            yield from expand()
