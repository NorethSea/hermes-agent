"""Standalone native compaction uses the normal compression fence and preserves fallback history."""

import copy
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI

from agent import native_compaction
from agent.native_manual_compaction import wrap_compress_with_native_manual
from agent.transports.codex import ResponsesApiTransport
from tests.agent.test_native_manual_compaction import _make_agent, _sample_messages


@pytest.mark.parametrize("attribute", ["http_response", "response"])
def test_foreign_thread_only_shuts_down_attempt_socket(attribute):
    import socket

    from agent.auxiliary_client import _CodexStreamGuard

    events = []
    owner = threading.get_ident()
    sock = SimpleNamespace(shutdown=lambda how: events.append(("shutdown", threading.get_ident(), how)))
    response = httpx.Response(200, extensions={"network_stream": SimpleNamespace(_sock=sock)})
    stream = SimpleNamespace(close=lambda: events.append(("close", threading.get_ident())))
    setattr(stream, attribute, response)
    guard = _CodexStreamGuard(None, 45.0)
    guard.adopt_stream(stream)
    watcher = threading.Thread(target=guard.close_attempt_stream, args=("cancel",))
    watcher.start()
    watcher.join(timeout=2)
    assert not watcher.is_alive()
    assert events == [("shutdown", watcher.ident, socket.SHUT_RDWR)]
    guard.release_stream(stream)
    assert events[1:] == [("close", owner)]


@pytest.fixture
def unary_hook(monkeypatch):
    from hermes_cli import plugins

    monkeypatch.setattr(plugins, "has_hook", lambda name: name == "resolve_native_compaction")
    monkeypatch.setattr(plugins, "invoke_hook", lambda name, **kw: ["unary"] if (
        name == "resolve_native_compaction" and kw["base_url"] == "http://127.0.0.1:3425/v1"
        and kw["model"] == "group/coding"
    ) else [])


def _client(reply, requests):
    def handle(request):
        requests.append(request)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        return httpx.Response(status, json=body)

    return OpenAI(api_key="test", base_url="http://127.0.0.1:3425/v1", http_client=httpx.Client(transport=httpx.MockTransport(handle)))


def _reply(blob="sealed-native"):
    return {"id": "cmp_test", "object": "response.compaction", "created_at": 1,
            "output": [{"type": "compaction", "id": "cmp_item", "encrypted_content": blob}],
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}}


@pytest.mark.parametrize("force", [False, True])
def test_unary_compaction_replays_without_inline_management(unary_hook, force):
    requests = []
    client = _client((200, _reply()), requests)
    agent = _make_agent(model="group/coding", provider="custom", base_url=str(client.base_url).rstrip("/"))
    agent.client = client
    agent.runtime_capabilities = native_compaction.resolve_native_compaction_capabilities(
        model=agent.model, base_url=agent.base_url, provider=agent.provider)
    original = _sample_messages()
    snapshot = copy.deepcopy(original)
    fallback = []
    try:
        dispatch = wrap_compress_with_native_manual(agent, lambda *a, **k: fallback.append(True),
                                                    system_message="System prompt", force=force, focus_topic=None)
        result = dispatch(original)
        assert result is not None and not fallback and original == snapshot
        assert [m["content"] for m in result] == [m["content"] for m in original]
        checkpoint = result[-1]["codex_reasoning_items"][0]
        assert checkpoint["encrypted_content"] == "sealed-native"
        assert len(requests) == 1 and requests[0].url.path == "/v1/responses/compact"
        sent = json.loads(requests[0].content)
        assert sent["input"] and sent["model"] == agent.model
        assert not any(i.get("type") == "compaction_trigger" for i in sent["input"])
        payload = ResponsesApiTransport().build_kwargs(
            model=agent.model, provider=agent.provider, base_url=agent.base_url,
            messages=[*result, {"role": "user", "content": "Continue"}],
            context_management=native_compaction.native_compaction_context_management(agent, is_codex_backend=False))
        assert "context_management" not in payload
        assert any(i.get("type") == "compaction" for i in payload["input"])
        assert not client.is_closed()
        # A different destination gets the complete plaintext transcript, without a foreign blob.
        switched = ResponsesApiTransport().build_kwargs(
            model="other-model", provider="custom", base_url="http://127.0.0.1:3425/v1", messages=result)
        assert "DELTA-42" in str(switched["input"]) and "SECOND-ASK-99" in str(switched["input"])
        assert not any(i.get("type") == "compaction" for i in switched["input"])
    finally:
        client.close()


@pytest.mark.parametrize("reply", [
    (429, {"error": {"message": "limit reached", "type": "usage_limit_reached"}}),
    (500, {"error": {"message": "unavailable", "type": "server_error"}}),
    (200, {**_reply(), "output": []}),
    (200, _reply("")),
    httpx.ReadTimeout("no response"),
])
def test_unary_failure_uses_local_summary_once_without_mutating_history(unary_hook, reply):
    requests = []
    client = _client(reply, requests)
    agent = _make_agent(model="group/coding", provider="custom", base_url=str(client.base_url).rstrip("/"))
    agent.client = client
    original = _sample_messages()
    snapshot = copy.deepcopy(original)
    calls = []

    def local(messages, **kwargs):
        assert messages == snapshot
        calls.append(kwargs)
        return [{"role": "user", "content": "Local summary"}]

    try:
        dispatch = wrap_compress_with_native_manual(agent, local, system_message="System", force=False, focus_topic=None)
        assert dispatch(original, current_tokens=100000) == [{"role": "user", "content": "Local summary"}]
        assert len(calls) == 1 and len(requests) == 1 and original == snapshot
        assert not client.is_closed()
    finally:
        client.close()


@pytest.mark.parametrize("mode", [False, "auto", True])
def test_plugin_mode_keeps_explicit_opt_out_and_route_scope(unary_hook, mode):
    agent = _make_agent(model="group/coding", provider="custom", base_url="http://127.0.0.1:3425/v1", native_mode=mode)
    assert bool(native_compaction.native_compaction_context_management(agent, is_codex_backend=False)) == (mode is not False)
    agent.model = "group/other"
    assert native_compaction.native_compaction_context_management(agent, is_codex_backend=False) is None
    agent.model = "group/coding"
    agent.base_url = "https://relay.example/v1"
    assert native_compaction.native_compaction_context_management(agent, is_codex_backend=False) is None


def test_unary_cancel_and_stale_result_do_not_fall_back_or_mutate(unary_hook):
    from agent.auxiliary_client import AuxiliaryExplicitCancellation, aux_interrupt_protection
    from agent.native_manual_compaction import try_native_manual_compaction

    requests = []
    client = _client((200, _reply()), requests)
    agent = _make_agent(model="group/coding", provider="custom", base_url=str(client.base_url).rstrip("/"))
    agent.client = client
    messages = _sample_messages()
    before = copy.deepcopy(messages)
    cancel = threading.Event()
    cancel.set()
    try:
        with aux_interrupt_protection(cancel_check=cancel.is_set):
            with pytest.raises(AuxiliaryExplicitCancellation):
                try_native_manual_compaction(agent, messages, system_message="System", force=False, focus_topic=None)
        assert not requests and messages == before

        def stale(_):
            raise AuxiliaryExplicitCancellation()

        with pytest.raises(AuxiliaryExplicitCancellation):
            try_native_manual_compaction(agent, messages, system_message="System", force=False, focus_topic=None, check_stale=stale)
        assert len(requests) == 1 and messages == before
    finally:
        client.close()


def test_unary_checkpoint_commits_and_reloads_from_session_store(unary_hook, tmp_path):
    from agent.conversation_compression import compress_context
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import conversation
    from tests.fixtures.storage_seed import seed_messages, seed_session

    requests = []
    client = _client((200, _reply()), requests)
    agent = _make_agent(model="group/coding", provider="custom", base_url=str(client.base_url).rstrip("/"))
    agent.client = client
    agent.compression_in_place = True
    try:
        with open_persistence(profile_scope(home=tmp_path)) as store:
            agent.session_id = "unary-persisted"
            agent._session_db = agent.persistence = store
            seed_session(store, agent.session_id, "cli", model=agent.model)
            seed_messages(store, agent.session_id, *_sample_messages())
            after, _ = compress_context(agent, _sample_messages(), "System prompt", force=True, focus_topic=None)
            assert after[-1]["codex_reasoning_items"][0]["encrypted_content"] == "sealed-native"
        with open_persistence(profile_scope(home=tmp_path)) as store:
            persisted = conversation(store, agent.session_id)
            assert [m["content"] for m in persisted] == [m["content"] for m in _sample_messages()]
            assert persisted[-1]["codex_reasoning_items"][0]["encrypted_content"] == "sealed-native"
    finally:
        client.close()
