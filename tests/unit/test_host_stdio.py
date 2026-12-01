import io
import json

from sourceglint.host_stdio import StdioHostModel, StdioHostSource
from sourceglint.intelligence.model import ModelStatus


SCHEMA = {
    "type": "object",
    "required": ["clusters"],
    "properties": {"clusters": {"type": "array"}},
}


def test_host_bridge_round_trip_and_schema_gate():
    incoming = io.StringIO(json.dumps({
        "type": "model_response", "task": "clustering", "payload": {"clusters": []},
    }) + "\n")
    outgoing = io.StringIO()
    response = StdioHostModel(incoming, outgoing).complete_structured(
        task="clustering", payload={"evidence_items": []}, response_schema=SCHEMA,
    )
    assert response.status is ModelStatus.SUCCESS
    assert response.payload == {"clusters": []}
    request = json.loads(outgoing.getvalue())
    assert request["type"] == "model_request"
    assert request["task"] == "clustering"
    assert request["response_schema"] == SCHEMA


def test_host_bridge_rejects_wrong_task_or_invalid_payload():
    for answer in (
        {"type": "model_response", "task": "other", "payload": {"clusters": []}},
        {"type": "model_response", "task": "clustering", "payload": {}},
    ):
        response = StdioHostModel(
            io.StringIO(json.dumps(answer) + "\n"), io.StringIO()
        ).complete_structured(task="clustering", payload={}, response_schema=SCHEMA)
        assert response.status is ModelStatus.INVALID_OUTPUT


def test_host_bridge_closed_input_is_unavailable():
    response = StdioHostModel(io.StringIO(), io.StringIO()).complete_structured(
        task="clustering", payload={}, response_schema=SCHEMA,
    )
    assert response.status is ModelStatus.UNAVAILABLE


def test_host_source_round_trip():
    incoming = io.StringIO(json.dumps({
        "type": "source_response", "source": "official_web",
        "results": [{"source_type": "page", "source_native_id": "pricing",
                     "url": "https://example.com/pricing", "title": "Pricing",
                     "text": "The official pricing page lists a Team plan."}],
    }) + "\n")
    outgoing = io.StringIO()
    results = StdioHostSource("official_web", incoming, outgoing).retrieve(
        {"topic": "Example pricing"}, {"query": "Example pricing", "query_language": "en"}
    )
    assert len(results) == 1
    assert results[0].source == "official_web"
    assert results[0].raw_metadata["official"] is True
    request = json.loads(outgoing.getvalue())
    assert request["type"] == "source_request"
    assert request["allowed_source_types"] == [
        "post", "comment", "review", "page", "release",
    ]


def test_host_source_rejects_unknown_source_type():
    import pytest
    from sourceglint.pipeline.adapters import AdapterInvalidResponse

    incoming = io.StringIO(json.dumps({
        "type": "source_response", "source": "host_web_search",
        "results": [{"source_type": "paper", "source_native_id": "p1",
                     "url": "https://example.com/paper", "title": "Paper",
                     "text": "Abstract", "published_at": "2026-09-01T00:00:00Z"}],
    }) + "\n")
    with pytest.raises(AdapterInvalidResponse):
        StdioHostSource("host_web_search", incoming, io.StringIO()).retrieve(
            {"topic": "paper"}, {"query": "paper", "query_language": "en"}
        )


def test_host_web_search_request_contains_bounded_platform_targets():
    incoming = io.StringIO(json.dumps({
        "type": "source_response", "source": "host_web_search", "results": [],
    }) + "\n")
    outgoing = io.StringIO()
    StdioHostSource("host_web_search", incoming, outgoing).retrieve(
        {"topic": "AI video", "mode": "trend", "market": "global"},
        {"query": "AI video emerging", "query_language": "en"},
    )
    request = json.loads(outgoing.getvalue())
    assert 1 <= len(request["targets"]) <= 10
    assert all("domains" in target for target in request["targets"])
    assert all("availability" in target for target in request["targets"])


def test_host_source_observations_are_per_query_and_retained_on_error():
    import pytest
    from sourceglint.pipeline.adapters import AdapterUnavailable

    responses = [
        {"results": [], "searched_targets": [{"name": "hacker_news", "status": "success"}]},
        {"error": "public source unavailable", "limitations": ["request limited"],
         "searched_targets": [{"name": "qiita", "status": "unavailable"}]},
    ]
    incoming = io.StringIO("".join(json.dumps({
        "type": "source_response", "source": "host_web_search", **value,
    }) + "\n" for value in responses))
    adapter = StdioHostSource("host_web_search", incoming, io.StringIO())
    adapter.retrieve({}, {"query": "first"})
    assert adapter.searched_targets[0]["name"] == "hacker_news"
    with pytest.raises(AdapterUnavailable):
        adapter.retrieve({}, {"query": "second"})
    assert adapter.searched_targets == [{"name": "qiita", "status": "unavailable"}]
    assert adapter.limitations == ["request limited"]


def test_live_source_frame_contract_disallows_model_payload_wrapper():
    import jsonschema

    outgoing = io.StringIO()
    incoming = io.StringIO(json.dumps({
        "type": "source_response", "source": "host_web_search", "results": [],
    }) + "\n")
    StdioHostSource("host_web_search", incoming, outgoing).retrieve({}, {"query": "public product update"})
    frame = json.loads(outgoing.getvalue())
    schema = frame["response_schema"]
    correct = {"type": "source_response", "source": "host_web_search",
               "results": [{"source_type": "release", "source_native_id": "v2", "title": "v2",
                            "url": "https://example.org/releases/v2", "text": "Version 2 released.",
                            "published_at": "2026-11-02T00:00:00Z"}], "searched_targets": []}
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    assert validator.is_valid(correct)
    nested = dict(correct)
    nested["payload"] = {"results": nested.pop("results")}
    assert not validator.is_valid(nested)
    del correct["results"][0]["source_native_id"]
    assert not validator.is_valid(correct)


def test_public_reddit_date_recovery_checks_original_body_identity_and_scope():
    from types import SimpleNamespace
    from sourceglint.connectors._deep import date_reddit_threads

    body = "I lost hours rerunning the same clip when the model changed the props."
    row = {
        "id": "abc123", "permalink": "/r/aivideo/comments/abc123/example/",
        "created_utc": 1794820800, "title": "Video editing experience",
        "author": "public_author", "selftext": body,
    }
    seen = []

    class Client:
        def request(self, url, **kwargs):
            seen.append(url)
            return SimpleNamespace(json=lambda: {"data": [row]})

    url = "https://www.reddit.com/r/aivideo/comments/abc123/example/"
    records = date_reddit_threads(Client(), [
        {"url": url, "text": body},
        {"url": "https://example.org/r/aivideo/comments/nope", "text": body},
    ], {}, {})
    assert [x.source_native_id for x in records] == ["t3_abc123"]
    assert records[0].text == body and records[0].published_at
    assert seen == ["https://arctic-shift.photon-reddit.com/api/posts/ids?ids=abc123"]
    assert not date_reddit_threads(Client(), [
        {"url": url, "text": "I loved an entirely different product in my editing flow."},
    ], {}, {})
