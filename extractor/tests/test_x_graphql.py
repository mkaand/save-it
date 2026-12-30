import asyncio
import json
import socket
from unittest.mock import patch

import httpx
import pytest

from save_it_extractor.providers.errors import ProviderError
from save_it_extractor.providers.x.graphql import normalize_graphql
from save_it_extractor.providers.x.network import XMetadataClient
from save_it_extractor.providers.x.parser import parse_x_payload


def tweet(post_id: str) -> dict:
    return {
        "rest_id": post_id,
        "details": {"full_text": "Example", "created_at_ms": 1797614025000},
        "core": {"user_results": {"result": {"core": {"screen_name": "example"}}}},
        "media_entities2": [
            {
                "type": "video",
                "media_url_https": "https://pbs.twimg.com/poster.jpg",
                "video_info": {
                    "duration_millis": 1000,
                    "variants": [
                        {
                            "url": "https://video.twimg.com/1080x1920/video.mp4",
                            "content_type": "video/mp4",
                            "bitrate": 1000,
                        },
                        {
                            "url": "https://evil.example/video.mp4",
                            "content_type": "video/mp4",
                            "bitrate": 9999,
                        },
                    ],
                },
            }
        ],
    }


def test_graphql_only_selects_the_requested_post_and_safe_media() -> None:
    payload = {
        "data": {
            "entries": [
                {"tweet_results": {"result": tweet("123")}},
                {"tweet_results": {"result": tweet("999")}},
            ]
        }
    }
    normalized = normalize_graphql(payload, "123")
    meta, assets, kind = parse_x_payload(normalized, "123")
    assert meta["post_id"] == "123"
    assert meta["author_handle"] == "example"
    assert kind == "video"
    assert len(assets[0]["variants"]) == 1
    assert assets[0]["url"].startswith("https://video.twimg.com/")


def test_graphql_rejects_missing_post() -> None:
    payload = {"data": {"tweet_results": {"result": tweet("999")}}}
    with pytest.raises(ProviderError) as error:
        normalize_graphql(payload, "123")
    assert error.value.code == "provider_response_changed"


def public_dns(*_args, **_kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.244.42.1", 443))]


def test_graphql_primary_obtains_guest_and_checks_post_id(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", public_dns)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.url.host == "api.x.com"
        assert request.headers.get("cookie") is None
        if request.method == "POST":
            return httpx.Response(200, json={"guest_token": "123456789"})
        assert request.headers["x-guest-token"] == "123456789"
        assert json.loads(request.url.params["variables"])["focalTweetId"] == "123"
        return httpx.Response(200, json={"data": {"tweet_results": {"result": tweet("123")}}})

    raw = asyncio.run(XMetadataClient(httpx.MockTransport(handler)).fetch("123"))
    assert raw["_save_it_source"] == "direct"
    _, assets, kind = parse_x_payload(raw, "123")
    assert kind == "video" and len(assets[0]["variants"]) == 1
    assert len(calls) == 2


def test_graphql_failure_falls_back_without_sending_auth(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", public_dns)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.x.com":
            return httpx.Response(403)
        assert request.url.host == "api.fxtwitter.com"
        assert "authorization" not in request.headers
        assert "x-guest-token" not in request.headers
        return httpx.Response(200, json={"code": 200, "tweet": {"id": "123"}})

    result = asyncio.run(XMetadataClient(httpx.MockTransport(handler)).fetch("123"))
    assert result["tweet"]["id"] == "123"
    assert result["_save_it_source"] == "alternate"
    assert result["_save_it_primary_failure"]["upstream_status"] == 403


def test_graphql_timeout_uses_fallback(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", public_dns)

    async def timeout(*_args, **_kwargs):
        raise TimeoutError

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.fxtwitter.com"
        return httpx.Response(200, json={"code": 200, "tweet": {"id": "123"}})

    with patch("save_it_extractor.providers.x.network.fetch_graphql", side_effect=timeout):
        result = asyncio.run(XMetadataClient(httpx.MockTransport(handler)).fetch("123"))
    assert result["tweet"]["id"] == "123"


def test_both_x_sources_fail_with_diagnostic(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", public_dns)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403 if request.url.host == "api.x.com" else 429)

    with pytest.raises(ProviderError) as error:
        asyncio.run(XMetadataClient(httpx.MockTransport(handler)).fetch("123"))
    assert error.value.details["source"] == "alternate"
    assert error.value.details["upstream_status"] == 429
    assert error.value.details["primary_failure"]["upstream_status"] == 403
