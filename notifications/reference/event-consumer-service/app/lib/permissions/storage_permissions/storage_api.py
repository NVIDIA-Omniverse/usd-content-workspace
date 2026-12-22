# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The storage-API folder listing and the classification of its responses.

``fetch_from_storage_api`` lists one folder through the storage API, retrying
any failure but an authentication error. A listing, a 403, a 404 and the
unsupported-address 400 each return a ``DirectoryContents`` whose
``ListingOutcome`` records that answer, a 404 classified by its body; every
other error status raises. The storage-permissions cache
(``storage_permissions_cache``) calls it on a cache miss that Redis hydration
does not fill, and ``storage_permissions`` calls it directly for its uncached
listings.
"""

import json
import logging
import urllib.parse

from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from notification_common.auth.auth_context import auth_token_var
from notification_common.errors.errors import ServerError, AuthenticationError
from notification_common.header_forwarding import omniverse_call_headers
from notification_common.http_client.http_client import http_client
from notification_common.observability import safe_exceptions

from app.config import settings
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

# Lines moved out of storage_permissions_cache keep its logger name, the name
# operators filter the storage-permissions cache's lines on.
logger = logging.getLogger(
    "app.lib.permissions.storage_permissions.storage_permissions_cache"
)

# storage-service returns HTTP 400 with this exact detail (its
# Error::UnsupportedAddress, in backend/router/error.rs) when a resource
# address's host matches no configured storage backend — i.e. the address
# routes nowhere and no recheck will change that. We treat it as an
# unauthorized directory (ListingOutcome.UNSUPPORTED_ADDRESS) rather than a
# fatal error. This is a deliberately narrow match on the message text: it is
# the only discriminator storage exposes today (its 400 body carries
# type="about:blank" / title="Bad Request" with no machine-readable error
# code). Every other 400 still raises, so genuine malformed-request bugs
# surface.
_UNSUPPORTED_ADDRESS_DETAIL = "resource address is not supported"

# storage-core answers a listing of a prefix that holds no blobs with a 404
# whose detail contains this text ("No elements found for folder address" on
# Azure, "No elements found" on S3), and the storage API's list cache replays
# that message when it serves a cached 404. Both producers run only after the
# storage service's List permission check on the folder has passed, and a
# denied caller gets a 403, never a 404. So this 404 is an authorized, empty
# listing (ListingOutcome.EMPTY_LISTING): the folder may be genuinely empty,
# or its listing may lag a write that just happened. Every other 404 (an
# empty body, a gateway, an unmatched route, a missing container) stays
# unauthorized as ListingOutcome.UNRECOGNIZED_NOT_FOUND, so a reworded
# message fails closed with a WARNING rather than failing open.
_EMPTY_LISTING_DETAIL = "no elements found"


def _should_retry_storage(exc: BaseException) -> bool:
    # Don't retry on auth errors — token won't get better with more attempts.
    return isinstance(exc, Exception) and not isinstance(exc, AuthenticationError)


def _response_detail(body_text: str | None) -> str:
    """Return a storage-API error body's detail, lower-cased; never raise.

    The detail is the JSON body's ``detail`` field, or the raw body text when
    the body is not JSON. A missing or non-string ``detail`` yields "".
    """
    # Any exception, not only a parse error: deeply nested data raises
    # RecursionError, and this must never raise.
    try:
        detail = json.loads(body_text).get("detail", "")
    except Exception:
        detail = body_text or ""
    if not isinstance(detail, str):
        return ""
    return detail.strip().lower()


def _is_unsupported_address_response(body_text: str) -> bool:
    """Return True if a storage-API 400 body is the UnsupportedAddress error.

    The match is on the message text because that is the only stable
    discriminator storage's 400 exposes today; see _UNSUPPORTED_ADDRESS_DETAIL.
    """
    return _UNSUPPORTED_ADDRESS_DETAIL in _response_detail(body_text)


def _is_empty_listing_response(body_text: str) -> bool:
    """Return True if a storage-API 404 body is the empty-listing answer.

    The match is on the message text; see _EMPTY_LISTING_DETAIL.
    """
    return _EMPTY_LISTING_DETAIL in _response_detail(body_text)


async def _read_body(response) -> str:
    """Return a storage-API response's body text, or "" when it cannot be read.

    Never raises: a body-read failure's text is aiohttp's, which can quote the
    request URL and with it the folder path, so it must not become the error
    this module raises.
    """
    try:
        return await response.text()
    except Exception:
        return ""


def _problem_title(body_text: str) -> str | None:
    """Return a storage-API error body's problem-JSON ``title``, or None.

    Only the ``title`` is ever carried into an error this module raises, never
    the ``detail`` or the raw body. RFC 9457 makes the title a summary that
    does not change from occurrence to occurrence, while the detail and an
    arbitrary body are uncontrolled text that can echo the requested address.
    None when the body is not JSON or has no non-empty string ``title``.
    """
    # Any exception, not only a parse error: deeply nested data raises
    # RecursionError, and this must never raise.
    try:
        title = json.loads(body_text).get("title")
    except Exception:
        return None
    if not isinstance(title, str) or not title.strip():
        return None
    return title.strip()


def _status_text(status: int, body_text: str) -> str:
    """Return ``status`` followed by the body's problem title, if it has one."""
    title = _problem_title(body_text)
    return f"{status}" if title is None else f"{status} ({title})"


async def _classify_not_found(response, resource_address: str) -> DirectoryContents:
    """
    Classify a storage-API 404 listing by its body. Never raises: an
    exception here would fail the event's authorization check, which nacks
    the message and tears the stream down.
    """
    try:
        body_text = await response.text()
    except Exception as exc:
        # An unreadable body cannot be shown to be the empty-listing answer,
        # so it is handled as an unrecognized 404 (unauthorized), not raised.
        logger.debug("storage listing 404 body unreadable (%s)", type(exc).__name__)
        body_text = ""

    if _is_empty_listing_response(body_text):
        return DirectoryContents(
            file_paths=[],
            folder_paths=[],
            dir_path=resource_address,
            outcome=ListingOutcome.EMPTY_LISTING,
        )

    return DirectoryContents(
        dir_path=resource_address, outcome=ListingOutcome.UNRECOGNIZED_NOT_FOUND
    )


@retry(
    stop=stop_after_attempt(4),
    wait=wait_random_exponential(multiplier=1, max=60),
    retry=retry_if_exception(_should_retry_storage),
    before_sleep=safe_exceptions.log_before_retry(logger, logging.WARNING),
    reraise=True,
)
async def fetch_from_storage_api(
    resource_address, limit_to_one_result=False
) -> DirectoryContents:
    """
    List the folder at ``resource_address`` through the storage API.

    The errors this raises carry the exception class or the HTTP status (plus
    the problem-JSON ``title``) only, never the request URL, an upstream
    exception's text, a problem ``detail`` or a raw body: the URL holds the
    folder path, and upstream text can echo it. Those errors reach the retry
    WARNING above, the exception logs of the gRPC interceptor and the REST
    middleware, and a span's recorded exception. They are raised ``from
    None`` for the same reason, so no traceback chains the upstream
    exception back in.
    """
    url_path = urllib.parse.quote(resource_address, safe="")
    base_url = f"{settings.storage_endpoint()}v1beta/filefolder/list/{url_path}"
    # The Storage API is an Omniverse service, so the call carries the
    # forwarded headers of the request being served and, with tracing on, the
    # current span's W3C trace context. The call's own Authorization is passed
    # in rather than merged afterwards, so it always wins, whatever the case
    # of a forwarded header. Every caller runs in the serving task or in a
    # task created from it, so the forwarded headers are inherited and no
    # snapshot is re-applied here.
    headers = omniverse_call_headers(
        {"Authorization": f"Bearer {auth_token_var.get()}"}
    )

    all_file_paths: list[str] = []
    all_folder_paths: list[str] = []
    continuation_handle: str | None = None

    while True:
        url = _build_storage_api_url(base_url, limit_to_one_result, continuation_handle)

        try:
            response = await http_client.session.get(url, headers=headers)
        except Exception as e:
            error_class = type(e).__name__
            raise ServerError(f"Storage API listing failed: {error_class}") from None

        status = _status_code(response)

        if status == 401:
            raise AuthenticationError(
                "Authentication failed for storage API. "
                "Ensure JWT is valid and not expired.",
                f"HTTP {_status_text(status, await _read_body(response))}",
            )

        if status == 403:
            return DirectoryContents(
                dir_path=resource_address, outcome=ListingOutcome.FORBIDDEN
            )

        if status == 404:
            return await _classify_not_found(response, resource_address)

        if status >= 300:
            body_text = await _read_body(response)
            # An unsupported-address 400 means the address routes to no
            # configured backend — treat it as an unauthorized directory
            # rather than a fatal error. See _UNSUPPORTED_ADDRESS_DETAIL.
            if status == 400 and _is_unsupported_address_response(body_text):
                return DirectoryContents(
                    dir_path=resource_address,
                    outcome=ListingOutcome.UNSUPPORTED_ADDRESS,
                )
            raise ServerError(
                "Failed to get data from storage API: "
                f"{_status_text(status, body_text)}"
            )

        try:
            data = await response.json()

            all_file_paths.extend(data["sub_resource_addresses"])
            all_folder_paths.extend(data["subfolder_addresses"])

            # Check if we need to fetch more pages
            continuation_handle = data.get("next_continuation_handle")
        except Exception as e:
            # aiohttp's ContentTypeError (a 200 that is not JSON) quotes the
            # request URL in its text, so only the class is kept.
            error_class = type(e).__name__
            raise ServerError(f"Storage API listing failed: {error_class}") from None

        if limit_to_one_result or not continuation_handle:
            break

    # Counts only: the listing's entries are folder and file paths.
    logger.debug(
        "Storage API listing returned %d files and %d folders",
        len(all_file_paths),
        len(all_folder_paths),
    )

    return DirectoryContents(
        file_paths=all_file_paths,
        folder_paths=all_folder_paths,
        dir_path=resource_address,
        outcome=ListingOutcome.LISTED,
    )


def _build_storage_api_url(
    base_url: str, limit_to_one_result: bool, continuation_handle: str | None
) -> str:
    """
    Builds the storage API URL with the appropriate query parameters.
    """
    params = []
    if limit_to_one_result:
        params.append("max_page_size=1")
    if continuation_handle:
        encoded_handle = urllib.parse.quote(continuation_handle, safe="")
        params.append(f"continuation_handle={encoded_handle}")

    if params:
        return f"{base_url}?{'&'.join(params)}"
    return base_url


def _status_code(response):
    """
    Extracted to facilitate mocking during tests
    """
    return response.status
