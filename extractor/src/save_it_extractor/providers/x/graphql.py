"""Normalize the logged-out X web response to the existing X media contract."""

from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from save_it_extractor.providers.errors import ProviderError


def normalize_graphql(payload: dict[str, Any], expected_id: str) -> dict[str, Any]:
    # Only examine tweet_results nodes, and never accept media from another post.
    pending: list[Any] = [payload.get("data")]
    match = None
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            result = value.get("tweet_results")
            if isinstance(result, dict):
                tweet = result.get("result")
                if isinstance(tweet, dict) and tweet.get("rest_id") == expected_id:
                    match = tweet
                    break
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    if match is None:
        raise ProviderError("provider_response_changed", "X returned no matching post.", 502)
    if not isinstance(match.get("media_entities2"), list):
        raise ProviderError("provider_response_changed", "X media metadata is unavailable.", 502)

    details = match.get("details") if isinstance(match.get("details"), dict) else {}
    core = match.get("core") if isinstance(match.get("core"), dict) else {}
    users = core.get("user_results") if isinstance(core.get("user_results"), dict) else {}
    user = users.get("result") if isinstance(users.get("result"), dict) else {}
    user_core = user.get("core") if isinstance(user.get("core"), dict) else {}
    created = details.get("created_at_ms")
    published = None
    if isinstance(created, int) and not isinstance(created, bool) and 0 < created < 253402300800000:
        with suppress(ValueError, OverflowError, OSError):
            published = datetime.fromtimestamp(created / 1000, UTC).isoformat()

    return {
        "id_str": expected_id,
        "text": details.get("full_text"),
        "created_at": published,
        "user": user_core,
        "mediaDetails": match.get("media_entities2"),
    }
