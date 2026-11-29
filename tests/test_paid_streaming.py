import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
import json
import queue
from types import SimpleNamespace

import numpy as np
import pytest

from engines.cost_guard import GateDecision
from engines.paid_streaming import PaidStreamingInterpreter
from engines.settings import EngineSettings, ProviderSettings, credential_signature
from engines.stream_transport import SocketStream
from engines.streaming_protocols import SonioxProtocol
from engines.usage import UsageLedger


@pytest.fixture(autouse=True)
def online_fake_transports(monkeypatch):
    monkeypatch.setenv("OFFLINE_ONLY", "0")


@pytest.mark.parametrize("source,target", [("es", "en"), ("en", "ar"), ("fr", "de")])
def test_soniox_is_pair_agnostic_and_does_not_open_until_gated_speech(tmp_path, source, target):
    preference = ProviderSettings(enabled=True, monthly_cap=Decimal(5), account_kind="paid")
    preference = replace(preference, tested_signature=credential_signature("soniox", "fake-key", preference))
    messages, events, headers = [], [], []
    @asynccontextmanager
    async def connector(protocol, auth):
        headers.append(auth)
        replies = asyncio.Queue()
        class Socket:
            async def send(self, value):
                messages.append(value)
                if isinstance(value, bytes):
                    await replies.put(json.dumps({"tokens": [
                        {"text": "Hola.", "is_final": True, "language": source, "end_ms": 800},
                        {"text": "<end>", "is_final": True},
                        {"text": "Hello.", "is_final": True, "translation_status": "translation", "language": target}]}))
                elif value == "":
                    await replies.put(json.dumps({"tokens": [], "finished": True}))
            async def recv(self):
                return await replies.get()
        yield Socket()
    def worker(*args, **kwargs):
        return SocketStream(*args, **kwargs, connector=connector)
    engine = PaidStreamingInterpreter(SimpleNamespace(get=lambda name: "fake-key"), preference,
        settings=EngineSettings(monthly_cap=Decimal(5)), ledger=UsageLedger(tmp_path / "usage.json"),
        inspect_audio=lambda *a: GateDecision(.9, source), worker_factory=worker)
    engine.start((source, target), target, False, lambda k, v: events.append((k, v)))
    assert not headers and not messages
    assert engine.protocol.start()["language_hints"] == [source, target]
    assert engine.push_audio(np.full(16000, .2, np.float32))
    engine.stop()
    engine.worker.thread.join(5)
    assert not engine.worker.thread.is_alive()
    assert headers == [{"Authorization": "Bearer fake-key"}]
    config = json.loads(messages[0])
    assert config["model"] == "stt-rt-v6" and config["translation"]["target_language"] == target
    assert any(k == "input_transcription" and v["text"] == "Hola." for k, v in events)
    assert any(k == "output_transcription" and v["text"] == "Hello." for k, v in events)
    assert not any(k == "fallback" for k, v in events)


def test_source_partial_revision_replaces_text():
    engine = PaidStreamingInterpreter(None, ProviderSettings())
    events = []
    engine.emit = lambda k, v: events.append((k, v))
    protocol = SonioxProtocol(other="es", languages=("es", "en"))
    for text in ("wrong", "Hola"):
        engine._update(protocol.parse({"tokens": [{"text": text, "is_final": False, "language": "es"}]}), 1)
    sources = [v for k, v in events if k == "input_transcription"]
    assert sources[-1]["text"] == "Hola" and sources[-1]["replace"]


def test_recovered_stream_discards_old_callbacks_and_partial_buffers(tmp_path):
    from unittest.mock import Mock
    workers = []
    def worker(protocol, credentials, update, error, **kw):
        item = SimpleNamespace(name="soniox", update=update, error=error, close_stream=Mock(), finalize=Mock())
        workers.append(item)
        return item
    pref = ProviderSettings(enabled=True, monthly_cap=Decimal(5), account_kind="paid")
    pref = replace(pref, tested_signature=credential_signature("soniox", "fake-key", pref))
    engine = PaidStreamingInterpreter(SimpleNamespace(get=lambda _: "fake-key"), pref,
        settings=EngineSettings(monthly_cap=Decimal(5)), ledger=UsageLedger(tmp_path/"usage.json"), worker_factory=worker)
    events = []
    engine.start(("es", "en"), "en", False, lambda k,v: events.append((k,v)))
    first_emit, first_stop, first_queue = engine.emit, engine._mt_stop, engine._mt_queue
    protocol = engine.protocol
    workers[0].update(protocol.parse({"tokens":[{"text":"Old ","is_final":True,"language":"es"}]}), 1)
    assert engine.buffers
    engine.stop()
    engine.start(("es", "en"), "en", False, lambda k,v: events.append((k,v)))
    events.clear()
    workers[0].error("Late error")
    first_emit("output_transcription", {"text":"Late target"})
    workers[0].update(protocol.parse({"tokens":[{"text":"Late ","is_final":True,"language":"es"}]}), 1)
    assert not events and not engine.buffers
    assert first_stop.is_set() and first_stop is not engine._mt_stop and first_queue is not engine._mt_queue
    workers[1].update(protocol.parse({"tokens":[{"text":"Nuevo.","is_final":True,"language":"es"}]}), 1)
    assert next(v["text"] for k,v in events if k == "input_transcription") == "Nuevo."
    engine.stop()


def test_transport_auth_failure_is_sanitized_and_explained():
    from engines.stream_transport import SocketStream
    from engines.provider import AuthenticationError
    from types import SimpleNamespace
    errors = []
    stream = SocketStream(SimpleNamespace(name="soniox"), None, None, errors.append)
    async def rejected(*args):
        raise AuthenticationError()
    stream.run_session = rejected
    stream._run(None, {}, 1)
    assert errors == ["The provider key was rejected. Continuing on this PC."]
    stream.closing.add(1)
    stream._run(None, {}, 1)
    assert errors[-1] == "The provider key was rejected. Continuing on this PC."
    assert len(errors) == 2


def test_transport_network_failure_requests_reconnection_without_echoing_private_error():
    errors = []
    stream = SocketStream(SimpleNamespace(name="soniox"), None, None, errors.append)
    async def interrupted(*args):
        raise OSError("private key and meeting text")
    stream.run_session = interrupted
    stream._run(None, {}, 1)
    assert errors == [{"message": "The cloud connection was interrupted.", "retryable": True}]
    stream.closing.add(1)
    stream._run(None, {}, 1)
    assert len(errors) == 1  # Intentional idle/Stop closure is not an outage.


def test_healthy_stream_survives_more_than_two_minutes_of_wall_clock():
    updates, connections = [], []
    @asynccontextmanager
    async def connector(protocol, headers):
        loop = asyncio.get_running_loop()
        real_time, offset = loop.time, [0]
        loop.time = lambda: real_time() + offset[0]
        finishing = asyncio.Event()
        class Socket:
            async def send(self, value):
                if value == "":
                    finishing.set()
                if isinstance(value, str) and value:
                    offset[0] = 121
                    # Allow expired timer callbacks to run, just as they would
                    # during a meeting with sparse gated speech.
                    for _ in range(3):
                        await asyncio.sleep(0)
            async def recv(self):
                await finishing.wait()
                return json.dumps({"tokens": [], "finished": True})
        try:
            yield Socket()
        finally:
            loop.time = real_time
    stream = SocketStream(SonioxProtocol(), None, lambda u, g: updates.append(u), None,
                          connector=connector, on_connected=lambda: connections.append(True))
    work = queue.Queue()
    work.put(("close", None))
    asyncio.run(stream.run_session(work, {}, 1))
    assert connections == [True] and updates[-1].done


def test_stream_that_never_returns_its_first_response_times_out():
    @asynccontextmanager
    async def connector(protocol, headers):
        loop = asyncio.get_running_loop()
        real_time, offset = loop.time, [0]
        loop.time = lambda: real_time() + offset[0]
        class Socket:
            async def send(self, value):
                pass
            async def recv(self):
                offset[0] = 11
                await asyncio.Event().wait()
        try:
            yield Socket()
        finally:
            loop.time = real_time
    stream = SocketStream(SonioxProtocol(), None, None, None, connector=connector)
    with pytest.raises(TimeoutError):
        asyncio.run(stream.run_session(queue.Queue(), {}, 1))


@pytest.mark.parametrize("action", ["local", "stop"])
def test_reconnecting_buffer_cannot_bypass_a_budget_reduced_during_outage(tmp_path, action):
    import threading
    from unittest.mock import Mock
    from engines.conversation_pipeline import ConversationPipeline
    from engines.live_pipeline import LiveConversationPipeline
    from engines.router import FixedPair
    preference = ProviderSettings(enabled=True, monthly_cap=Decimal(5), account_kind="paid")
    preference = replace(preference, tested_signature=credential_signature("soniox", "fake-key", preference))
    workers = []
    def worker(protocol, credentials, update, error, **kwargs):
        item = SimpleNamespace(name="soniox", generation=0, error=error,
                               close_stream=Mock(), push_audio=Mock(return_value=True))
        def opened():
            item.generation += 1
            kwargs["on_connected"]()
        item.open_stream = Mock(side_effect=opened)
        workers.append(item)
        return item
    ledger = UsageLedger(tmp_path / "usage.json")
    engine = PaidStreamingInterpreter(SimpleNamespace(get=lambda _: "fake-key"), preference,
        settings=EngineSettings(monthly_cap=Decimal(5), fallback_on_budget=action), ledger=ledger,
        inspect_audio=lambda *a: GateDecision(.9, "es"), worker_factory=worker)
    engine.local_fallback_ready = lambda: False
    stop, clock = threading.Event(), [0]
    fallback = ConversationPipeline(Mock(), Mock(), FixedPair("es", "en"),
                                    emit=lambda *a: None, transcripts=[], stop_event=stop)
    pipeline = LiveConversationPipeline(fallback, engine, clock=lambda: clock[0])
    pipeline.start()
    audio = np.full(16000, .2, np.float32)
    pipeline.push_capture(audio, 16000)
    pipeline.poll()
    spent = ledger.snapshot()["providers"]["soniox"]["estimated_usd"]
    workers[0].error({"message": "Interrupted", "retryable": True})
    pipeline.poll()
    pipeline.push_capture(audio, 16000)
    engine.settings = replace(engine.settings, monthly_cap=Decimal(0))
    clock[0] = 1
    pipeline.poll()
    pipeline.poll()
    assert stop.is_set()
    workers[1].open_stream.assert_not_called()
    workers[1].push_audio.assert_not_called()
    assert ledger.snapshot()["providers"]["soniox"]["estimated_usd"] == spent


@pytest.mark.parametrize("provider", ["elevenlabs", "speechmatics"])
def test_streaming_recognizers_support_pair_hints_and_emit_partial_and_final(provider, tmp_path):
    from engines.streaming_protocols import ElevenLabsProtocol, SpeechmaticsProtocol
    from engines.types import RecognitionEvent
    protocol = ElevenLabsProtocol(languages=("es", "en")) if provider == "elevenlabs" else SpeechmaticsProtocol(model="melia-1", languages=("es", "en"))
    if provider == "elevenlabs":
        assert "model_id=scribe_v3_live" in protocol.endpoint and "multilang_mode=true" in protocol.endpoint
        assert "language_code=spa" in protocol.endpoint and "secondary_languages=eng" in protocol.endpoint
        partial = protocol.parse({"message_type": "partial_transcript", "text": "Hola"})
        final = protocol.parse({"message_type": "committed_transcript", "text": "Hola."})
    else:
        assert protocol.start()["transcription_config"]["language_hints"] == ["es", "en"]
        partial = protocol.parse({"message": "AddPartialTranscript", "metadata": {"transcript": "Hola"}})
        final = protocol.parse({"message": "AddTranscript", "metadata": {"transcript": "Hola.", "end_time": 1}})
    engine = PaidStreamingInterpreter(None, ProviderSettings(), provider=provider, ledger=UsageLedger(tmp_path / "usage.json"))
    events = []
    engine.recognition_only, engine.recognition_callback = True, events.append
    engine._recognizer_update(partial, 1)
    engine._recognizer_update(final, 1)
    assert isinstance(events[0], RecognitionEvent) and not events[0].final
    assert events[1].final and events[1].text == "Hola."
