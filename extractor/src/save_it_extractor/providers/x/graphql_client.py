"""Public X web metadata requests, with no user account or persistent session."""

import json

import httpx

from save_it_extractor.config import settings
from save_it_extractor.providers.egress import (
    EgressPolicyError,
    EgressResponseTooLarge,
    PinnedAsyncHTTPTransport,
    read_limited,
    resolve_allowed_url,
)
from save_it_extractor.providers.errors import ProviderError
from save_it_extractor.providers.x.graphql import normalize_graphql

WEB_BEARER = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8"
    "xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
API_ORIGIN = "https://api.x.com"
GRAPHQL_PATH = "/graphql/iWMJEy_rWIJ0kgAUcIY2Og/TweetDetail"
GUEST_PATH = "/1.1/guest/activate.json"


def variables(post_id: str) -> dict:
    flags = {
        "appviewerisloggedin": False,
        "tweetcomponentssupplementaryframeenabled": False,
        "tweetcomponentspostctapostctafetchenabled": True,
        "tweetcomponentsgrokanalyzepost": True,
        "translationgroktranslatedpostenabled": True,
        "translationnoteautotranslationenabled": True,
        "tweetcomponentsmediavideochaptersfetchenabled": False,
        "tweetliveeventpostcontextliveeventpostcontextenabled": True,
        "tweetsportspostcontextenabled": True,
    }
    values = {
        "cursor": None,
        "focalTweetId": post_id,
        "rankingMode": None,
        "referrer": None,
        "ruxContext": None,
        "withFocalTweet": True,
        "withRuxInjections": None,
        "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
        "__relay_internal__pv__brandpartnerlabelenabledrelayprovider": False,
        "__relay_internal__pv__brandpartnerreviewenabledrelayprovider": False,
        "__relay_internal__pv__composerv2enabledrelayprovider": False,
        "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": True,
    }
    values.update(
        {
            "__relay_internal__pv__xclientsfeatures" + key + "relayprovider": value
            for key, value in flags.items()
        }
    )
    return values


async def _json(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> dict:
    async with client.stream(method, url, **kwargs) as response:
        if response.status_code != 200 or response.is_redirect:
            raise ProviderError(
                "upstream_unavailable",
                "X metadata is unavailable.",
                503,
                {"upstream_status": response.status_code},
            )
        try:
            body = await read_limited(response, settings.x_max_metadata_bytes)
            result = json.loads(body)
        except (EgressResponseTooLarge, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ProviderError(
                "provider_response_changed", "X returned invalid metadata.", 502
            ) from error
        if not isinstance(result, dict) or result.get("errors"):
            raise ProviderError("provider_response_changed", "X returned invalid metadata.", 502)
        return result


async def fetch_graphql(post_id: str, transport: httpx.AsyncBaseTransport | None) -> dict:
    if not post_id.isascii() or not post_id.isdigit() or len(post_id) > 30:
        raise ProviderError("provider_response_changed", "Invalid post ID.", 502)
    try:
        remote = await resolve_allowed_url(API_ORIGIN + GUEST_PATH, frozenset({"api.x.com"}))
    except EgressPolicyError as error:
        raise ProviderError("upstream_unavailable", "X metadata is unavailable.", 503) from error
    pinned = PinnedAsyncHTTPTransport() if transport is None else None
    if pinned is not None:
        pinned.pin(remote)
    try:
        async with httpx.AsyncClient(
            transport=transport or pinned,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(3.0, connect=2.0),
            headers={
                "Authorization": WEB_BEARER,
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json",
            },
        ) as client:
            guest = await _json(
                client,
                "POST",
                API_ORIGIN + GUEST_PATH,
                content=b"",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            guest_token = guest.get("guest_token")
            if (
                not isinstance(guest_token, str)
                or not guest_token.isascii()
                or not guest_token.isdigit()
                or len(guest_token) > 30
            ):
                raise ProviderError("provider_response_changed", "X guest token unavailable.", 502)
            result = await _json(
                client,
                "GET",
                API_ORIGIN + GRAPHQL_PATH,
                params={"variables": json.dumps(variables(post_id), separators=(",", ":"))},
                headers={"x-guest-token": guest_token},
            )
        return normalize_graphql(result, post_id)
    except httpx.RequestError as error:
        raise ProviderError("upstream_unavailable", "X metadata is unavailable.", 503) from error
