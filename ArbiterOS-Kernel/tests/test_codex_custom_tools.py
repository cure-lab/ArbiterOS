"""Codex custom tools must survive governance, SSE replay and result ingestion."""
import asyncio
import json

import pytest
from litellm.types.utils import Message
from arbiteros_kernel.protocol_adapter import (
    ResponsesStreamTracker, finalize_responses_stream, update_responses_tracker_from_chunk,
    to_canonical_assistant_message, canonical_tool_call_to_responses_item,
    apply_canonical_message_to_response,
)
from arbiteros_kernel.content_scan import DEFAULT_REPLACEMENT, load_content_scan_config, redact_request
from arbiteros_kernel.policy.content_scan_policy import ContentScanPolicy


def custom_item(text="hello", namespace=None):
    item = {"type": "custom_tool_call", "id": "ctc_test", "call_id": "call_test", "name": "apply_patch",
            "input": f"*** Begin Patch\n*** Add File: verified.txt\n+{text}\n*** End Patch", "status": "completed"}
    if namespace:
        item["namespace"] = namespace
    return item


def test_custom_patch_roundtrip_through_litellm_and_policy():
    item = custom_item("13800138000", "functions")
    raw = {"output": [item]}
    canonical = to_canonical_assistant_message(raw).message
    # This is the actual Pydantic boundary used inside the streaming callback.
    canonical = Message(**canonical).model_dump()
    result = ContentScanPolicy().check([], canonical, [], "test-custom")
    assert result.modified and result.error_type
    restored = canonical_tool_call_to_responses_item(result.response["tool_calls"][0])
    assert restored["type"] == "custom_tool_call"
    assert restored["call_id"] == item["call_id"] and restored["namespace"] == "functions"
    assert restored["input"] == item["input"].replace("13800138000", DEFAULT_REPLACEMENT)
    rewritten = apply_canonical_message_to_response(raw, result.response, is_chat_completion=False)
    assert rewritten["output"] == [restored]
    blocked = apply_canonical_message_to_response(raw, {"content": "blocked", "tool_calls": []}, is_chat_completion=False)
    assert all(i["type"] != "custom_tool_call" for i in blocked["output"])


@pytest.mark.parametrize("completed", [True, False])
def test_custom_only_stream_does_not_become_empty_reply(completed):
    item = custom_item()
    tracker = ResponsesStreamTracker()
    events = [
        {"type": "response.output_item.added", "item": {**item, "input": ""}},
        {"type": "response.custom_tool_call_input.delta", "item_id": item["id"], "delta": item["input"][:10]},
        {"type": "response.custom_tool_call_input.delta", "item_id": item["id"], "delta": item["input"][10:]},
        {"type": "response.custom_tool_call_input.done", "item_id": item["id"], "input": item["input"]},
        {"type": "response.output_item.done", "item": item},
    ]
    if completed:
        events.append({"type": "response.completed", "response": {"output": [item], "status": "completed"}})
    for event in events:
        update_responses_tracker_from_chunk(tracker, chunk_dump=event, event_type=event["type"])
    result = finalize_responses_stream(tracker=tracker, request_model="test", stream_error=None)
    calls = result.synthesized_response["tool_calls"]
    assert len(calls) == 1
    assert canonical_tool_call_to_responses_item(calls[0])["input"] == item["input"]


def test_precall_scans_custom_history_input():
    data = {"input": [custom_item("13800138000")]}
    rewritten, changed, _ = redact_request(data, load_content_scan_config({"patterns": [{"id": "phone", "type": "regex", "pattern": r"(?<!\d)1[3-9]\d{9}(?!\d)"}]}), trace_id="test-custom-input")
    assert changed
    assert "13800138000" not in rewritten["input"][0]["input"]


def governed_events(monkeypatch, events, request, *, block=False):
    """Actual Gateway stream adapter + content policy, without remote services/UI."""
    from arbiteros_kernel import litellm_callback as cb
    handler = cb.MyCustomHandler()
    async def policy_hook(*, data, user_api_key_dict, response):
        if block == "error":
            raise RuntimeError("simulated policy failure")
        msg = to_canonical_assistant_message(response).message
        result = ContentScanPolicy().check([], msg, [], "test-custom-sse")
        final = {"role": "assistant", "content": "blocked", "tool_calls": []} if block else result.response
        return cb._msg_dict_to_model_response(final)
    with monkeypatch.context() as m:
        m.setattr(handler, "async_post_call_success_hook", policy_hook)
        m.setattr(cb, "_save_json", lambda *a, **kw: None)
        async def chunks():
            for event in events:
                yield event
        async def run():
            return [json.loads(e) async for e in handler.async_post_call_streaming_iterator_hook(
                user_api_key_dict=None, response=chunks(), request_data=request)]
        return asyncio.run(run())


def test_gateway_sse_applies_policy_before_custom_tool_is_replayed(monkeypatch):
    item = custom_item("13800138000")
    events = [{"type": "response.completed", "response": {"id": "r", "status": "completed", "output": [item]}}]
    request = {"input": "test", "model": "gpt-5.5;codex"}
    for block in (False, True):
        replay = governed_events(monkeypatch, events, request, block=block)
        assert "13800138000" not in json.dumps(replay)
        calls = [i for i in replay[-1]["response"]["output"] if i["type"] == "custom_tool_call"]
        assert bool(calls) is not block
        if not block:
            assert not any(i["type"] == "message" for i in replay[-1]["response"]["output"])
            assert DEFAULT_REPLACEMENT in calls[0]["input"]
            assert any(e["type"] == "response.custom_tool_call_input.done" for e in replay)


def test_custom_history_results_are_correlated_for_trace():
    from arbiteros_kernel import litellm_callback as cb
    item = custom_item()
    history = [item, {"type": "custom_tool_call_output", "call_id": "call_test", "output": "Success"}]
    assert cb._collect_prior_tool_call_ids_from_responses_input(history) == [("call_test", "apply_patch")]
    assert cb._extract_tool_results_from_responses_input(history)[0]["content"] == "Success"
    detail = cb._extract_tool_call_details_from_responses_input(history)["call_test"]
    assert detail["tool_name"] == "apply_patch"
    assert detail["tool_arguments"]["input"] == item["input"]


def test_policy_failure_does_not_release_original_custom_call(monkeypatch):
    events = [{"type": "response.completed", "response": {"id": "r", "output": [custom_item()]}}]
    with pytest.raises(RuntimeError, match="simulated policy failure"):
        governed_events(monkeypatch, events, {"input": "test", "model": "test"}, block="error")
    raw = {"output": [custom_item()]}
    msg = to_canonical_assistant_message(raw).message
    msg["tool_calls"][0]["function"]["arguments"] = '{"wrong_field":"bad"}'
    with pytest.raises(ValueError, match="string input"):
        apply_canonical_message_to_response(raw, msg, is_chat_completion=False)
