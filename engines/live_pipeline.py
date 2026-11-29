"""Desktop row and voice policy around a streaming interpreter and Free fallback."""
from collections import deque
from dataclasses import replace
from datetime import datetime
import queue
import re
import math
import threading
import time
from uuid import uuid4

import numpy as np

from audio_processing import resample_audio
from engines.lid import language_tag, LATIN_LANGUAGES
from engines.cancellation import generation_scope
from engines.protect import protect
from engines.router import route_utterance


_TERMINAL = re.compile(r"[.!?؟。][\s\"'”’»)]*$")
_RECONNECT_SECONDS = 15
_RECONNECT_ATTEMPTS = 3
_TRANSLATION_WARNING_SECONDS = 8
_TRANSLATION_TIMEOUT_SECONDS = 20


def _offset(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+(?:\.\d+)?s", value):
        return None
    result = float(value[:-1])
    return result if math.isfinite(result) else None


class LiveConversationPipeline:
    def __init__(self, fallback, interpreter, *, lid=None, clock=time.monotonic, noise_gate=0):
        self.fallback, self.interpreter, self.lid = fallback, interpreter, lid
        self.conversation, self.mode = fallback.conversation, fallback.mode
        self.emit, self.transcripts, self.stop_event = fallback.emit, fallback.transcripts, fallback.stop_event
        self.player, self.voice = fallback.speech_player, fallback.voice
        self.clock, self.noise_gate = clock, noise_gate
        self.events, self.retained, self.pending = queue.Queue(), deque(), []
        self.live, self.started = True, False
        self.input_row = self.output_row = self.audio_row = None
        self.last_output_row = None
        self.latest_input_row, self.orphan_target = None, []
        self.sample_count, self.transport_base, self.confirmed_end = 0, 0, 0
        self.capture_lock = threading.RLock()
        self.capture_origin = None
        self.played_chunks = set()
        self.epoch, self.retry_at, self.retry_count = 0, None, 0
        self._router_privacy = []
        self.recovering = False
        self.reconnect_at = self.reconnect_deadline = None
        self.reconnect_attempts = 0
        self.reconnect_audio, self.reconnect_samples = deque(), 0

    def start(self):
        self.started = True
        self.epoch += 1
        epoch = self.epoch
        target = self.conversation.my_language if self.mode == "listen" else self.conversation.audience_language
        try:
            pair = ((self.conversation.source,self.conversation.target) if hasattr(self.conversation,"source") else ("en",self.conversation.other_language))
            self.interpreter.start(pair, target, False,
                lambda kind, data=None: self.events.put((kind, data, epoch))
                if epoch == self.epoch or (kind == "budget" and self.reconnect_deadline is not None) else None)
        except Exception:
            self.live = False
            self.emit("hint", "Live Translate is not configured or its tested key changed. Continuing with the Free profile.")

    def push_capture(self, samples, sample_rate):
        if self.stop_event.is_set() or not self.live or self.recovering:
            return
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim == 2:
            audio = audio.mean(axis=1)
        if audio.ndim != 1 or not np.isfinite(audio).all():
            raise ValueError("Live capture requires finite mono or multichannel audio")
        audio = resample_audio(audio, sample_rate, 16000)
        if self.noise_gate and audio.size and float(np.sqrt(np.mean(audio ** 2))) < self.noise_gate:
            audio = np.zeros_like(audio)
        with self.capture_lock:
            if self.stop_event.is_set() or not self.live:
                return
            if self.capture_origin is None:
                self.capture_origin = self.clock() - len(audio) / 16000
            self.sample_count += len(audio)
            if self.reconnect_at is not None:
                # Keep fresh capture local during backoff. Replays still pass
                # through the new session's speech and spending gates.
                available = max(0, _RECONNECT_SECONDS * 16000 - self.reconnect_samples)
                if available:
                    self.reconnect_audio.append(audio[:available].copy())
                    self.reconnect_samples += min(len(audio), available)
                return
            if not self.interpreter.push_audio(audio):
                self.events.put(("fallback", "Live Translate stopped accepting audio. Continuing with the Free profile."))

    def mark_chunk(self, chunk):
        with self.capture_lock:
            return replace(chunk, stream_end_s=self.sample_count / 16000)

    def notify_speech(self, timestamp):
        self.fallback.notify_speech(timestamp)

    def feed(self, chunk):
        self.poll()
        if self.stop_event.is_set():
            return
        if not self.live:
            self._recover_at_boundary(chunk)
        if not self.live:
            self.fallback.feed(chunk)
            return
        if getattr(self.interpreter,"gates_target_language",False) is True and self.lid is not None:
            target = self.conversation.my_language if self.mode == "listen" else self.conversation.audience_language
            detect = getattr(self.lid,"detect_any",None) or self.lid.detect
            decision = detect(chunk.samples)
            if decision.language == target:
                from engines.router import FixedPair, RecognizerRouter
                original, policy, variety = self.fallback.recognizer, self.fallback.conversation, self.fallback.variety
                local = getattr(original,"local",None)
                if local is None and isinstance(original,RecognizerRouter):
                    local = next((p.engine for p in original.providers if not p.network),None)
                local = local or original
                self.fallback.recognizer = local
                self.fallback.variety = target
                self.fallback.conversation = FixedPair(target,target,same_language_speech=self.conversation.same_language_speech)
                before = len(self.transcripts)
                try:
                    self.fallback.feed(chunk)
                    if len(self.transcripts) > before:
                        self.transcripts[-1]["not_sent"] = True
                        self.emit("transcript_update",self.transcripts[-1].copy())
                finally:
                    self.fallback.recognizer, self.fallback.conversation = original, policy
                    self.fallback.variety = variety
                return
        self.retained.append(chunk)
        # Cheap local pair-LID preserves the original voice without waiting for
        # cloud timestamps or running another full recognizer. It only applies
        # to the explicitly selected original-voice policy.
        if (self.mode == "speak" and self.player and self.lid is not None
                and self.conversation.same_language_speech == "passthrough"):
            decision = self.lid.detect(chunk.samples)
            if not self.stop_event.is_set() and decision.language == self.conversation.audience_language:
                pcm = (np.clip(chunk.samples, -1, 1) * 32767).astype("<i2").tobytes()
                self.player.play_stream(pcm, rate=chunk.sample_rate)
                self.played_chunks.add(id(chunk))
        self._prune()

    def _new_row(self):
        entry = {"id": uuid4().hex, "timestamp": datetime.now().isoformat(), "mode": self.mode,
                 "engine": self.interpreter.name, "asr_engine": self.interpreter.name, "mt_engine": self.interpreter.name,
                 "source_text": "", "arabic_text": "", "translated_text": "", "english_text": "",
                 "source_language": None, "target_language": self.conversation.my_language if self.mode == "listen"
                 else self.conversation.audience_language, "translation_pending": True, "mt_called": False}
        state = {"entry": entry, "updated": self.clock(), "source_done": False, "target_done": False,
                 "spoken": False, "end": None}
        self.pending.append(state)
        self.transcripts.append(entry)
        self.emit("transcript", entry.copy())
        return state

    def _route(self, state):
        entry = state["entry"]
        tag = language_tag(entry["source_text"], self.conversation.other_language,
                           acoustic_language=entry["source_language"])
        if hasattr(self.conversation,"source"):
            tag = entry["source_language"] or self.conversation.source
        entry["language_tag"] = tag
        route = route_utterance(tag, self.mode, self.conversation)
        entry["pass_through"] = not route.translate
        terms = self.fallback.glossary.translations() if self.fallback.glossary else {}
        state["protection"] = protect(entry["source_text"], "llm",
            latin=route.target == "en" and route.source not in LATIN_LANGUAGES,
            other_script=route.protect_other_script, terms=list(terms) if route.protect_glossary else [])
        return route

    def _source(self, data):
        if data.get("utterance_id"):
            self.input_row = next((state for state in self.pending if state["entry"].get("utterance_id") == data["utterance_id"]), None)
        if self.input_row is None:
            self.input_row = self._new_row()
            if data.get("utterance_id"):
                self.input_row["entry"]["utterance_id"] = data["utterance_id"]
        state, text = self.input_row, data["text"]
        if text and "source_shown_at" not in state["entry"]:
            state["entry"]["source_shown_at"] = self.clock()
        self.latest_input_row = state
        entry = state["entry"]
        state["raw_source"] = text if data.get("replace") else state.get("raw_source", "") + text
        entry["source_provisional"] = not data.get("finished", False)
        entry["source_text"] = (self.fallback.glossary.restore_english(state["raw_source"])[0]
                                if self.fallback.glossary else state["raw_source"])
        entry["arabic_text"] = entry["source_text"]
        from engines.languages import canonical_code
        entry["source_language"] = canonical_code(data.get("language") or entry["source_language"] or "", preferred=self.conversation.other_language) or None
        state["updated"] = self.clock()
        ended = _offset(data.get("end_offset"))
        if ended is not None:
            state["end"] = self.transport_base + ended
            if self.capture_origin is not None:
                entry["speech_end_at"] = self.capture_origin + state["end"]
        route = self._route(state)
        if data.get("speech_end_at") is not None:
            entry["speech_end_at"] = data["speech_end_at"]
            if self.capture_origin is not None:
                state["end"] = data["speech_end_at"]-self.capture_origin
        if not route.translate:
            self.orphan_target.clear()
        self.emit("source", entry["source_text"])
        self.emit("arabic", entry["source_text"])
        self.emit("transcript_update", entry.copy())
        if route.translate and self.orphan_target:
            waiting, self.orphan_target = self.orphan_target, []
            for fragment in waiting:
                self._target(fragment)
        if data.get("finished") or _TERMINAL.search(entry["source_text"]):
            state["source_done"] = True
            self.input_row = None
            if not route.translate:
                self._commit(state)
            elif state.get("target_ended"):
                self._commit(state)

    def _target(self, data):
        if data.get("utterance_id"):
            self.output_row = next((state for state in self.pending if state["entry"].get("utterance_id") == data["utterance_id"]), None)
        if self.output_row and not self.output_row["entry"]["translation_pending"]:
            following = next((state for state in self.pending if state is not self.output_row and not state["target_done"]
                              and state["entry"]["source_text"] and self._route(state).translate), None)
            if following:
                self.output_row = following
        if self.output_row is None:
            self.output_row = next((state for state in self.pending if not state["target_done"]
                                    and state["entry"]["source_text"] and self._route(state).translate), None)
            if self.output_row is None:
                if self.latest_input_row and not self._route(self.latest_input_row).translate:
                    return
                self.output_row = self.last_output_row
        if self.output_row is None:
            self.orphan_target.append(data)
            return
        state, entry = self.output_row, self.output_row["entry"]
        self.last_output_row = state
        if state.get("use_free_voice"):
            if data.get("finished"):
                state["target_done"] = True
                self.output_row = None
            return
        raw = data["text"] if data.get("replace") else state.get("raw_target", "") + data["text"]
        state["raw_target"] = raw
        entry["translated_text"] = (" ".join(raw.split()[:-3]) if data.get("provisional") and len(raw.split()) > 3 else raw)
        entry["english_text"] = entry["translated_text"]
        entry["mt_called"] = True
        state["updated"] = self.clock()
        self.audio_row = state
        if state.pop("waiting_hint", False):
            self.emit("status", "listening")
        self.emit("target", entry["translated_text"])
        self.emit("english", entry["translated_text"])
        self.emit("transcript_update", entry.copy())
        if data.get("finished") or _TERMINAL.search(entry["translated_text"]):
            state["target_ended"] = True
            self._commit(state)
        if data.get("finished"):
            state["target_done"] = True
            self.output_row = None

    def _commit(self, state, *, cancelled=False, interrupted=False):
        entry = state["entry"]
        if state.get("raw_target"):
            entry["translated_text"] = entry["english_text"] = state["raw_target"]
        entry["translation_pending"] = False
        if cancelled:
            entry["translation_cancelled"] = True
        if interrupted:
            entry["translation_interrupted"] = True
        route = self._route(state)
        if route.translate and state["protection"].spans and not state["source_done"] and not cancelled and not interrupted:
            entry["translation_pending"] = True
            self.emit("transcript_update", entry.copy())
            return
        if route.translate and entry["translated_text"] and not cancelled and not interrupted and not self.stop_event.is_set():
            protection = state["protection"]
            output = entry["translated_text"]
            if protection.spans and not protection.verify(output):
                # Live Translate cannot accept glossary instructions. A line
                # that changes protected terms uses the shared Free translator
                # and local voice instead of playing that line's native audio.
                terms = self.fallback.glossary.translations() if self.fallback.glossary else {}
                terms = {term: "" for term in terms} if route.target == "en" or route.protect_glossary else {}
                try:
                    with generation_scope(self.stop_event):
                        translated = self.fallback.translator.translate(entry["source_text"], route.source, route.target,
                                                                         context=[], glossary=terms)
                    if not protection.verify(translated.text):
                        raise ValueError("Protected terms were not retained")
                    entry.update(translated_text=translated.text, english_text=translated.text, mt_engine=translated.provider)
                    state["use_free_voice"] = True
                    self.emit("hint", "Live preview changed a protected term. Using Free translation and voice for this line.")
                    self.emit("engine", {"mt": translated.provider, "stage": "mt", "fallback": True})
                except Exception:
                    entry.update(translated_text="", english_text="", translation_error="Protected terms could not be verified; source text was kept.")
                    state["use_free_voice"] = True
            state["verified"] = bool(entry["translated_text"])
            if self.mode == "speak" and self.player and not self.stop_event.is_set():
                if state.get("use_free_voice"):
                    state["audio"] = []
                    if not state["spoken"] and entry["translated_text"]:
                        self.player.enqueue(entry["translated_text"], route.target, self.voice)
                        state["spoken"] = True
                else:
                    for packet in state.pop("audio", []):
                        self.player.play_stream(packet["pcm"], rate=packet["rate"])
        if not route.translate:
            entry["translated_text"] = entry["english_text"] = ""
            if route.secondary_target and not state.get("secondary_done") and not cancelled and not interrupted and not self.stop_event.is_set():
                state["secondary_done"] = True
                terms = self.fallback.glossary.translations() if self.fallback.glossary else {}
                if route.secondary_target == "en" or self.conversation.keep_english_terms:
                    terms = {term: "" for term in terms}
                elif route.secondary_target != "ar":
                    terms = {}
                try:
                    with generation_scope(self.stop_event):
                        result = self.fallback.translator.translate(entry["source_text"], route.source, route.secondary_target,
                                                                    context=[], glossary=terms)
                    entry.update(translated_text=result.text, english_text=result.text, secondary_translation=True,
                                 target_language=route.secondary_target, mt_engine=result.provider, mt_called=True)
                    state["secondary_text"] = result.text
                except Exception:
                    entry["translation_error"] = "Secondary translation was unavailable."
            elif state.get("secondary_text"):
                entry["translated_text"] = entry["english_text"] = state["secondary_text"]
        if not cancelled and not interrupted and not entry.get("translation_error"):
            self.emit("delay", self.fallback.delays.record(entry, self.clock()))
        self.emit("transcript_update", entry.copy())
        if (not cancelled and not interrupted and state["end"] is not None
                and (not route.translate or entry["translated_text"])):
            self.confirmed_end = max(self.confirmed_end, state["end"])
            self._prune()
        if (not state["spoken"] and not self.stop_event.is_set() and self.mode == "speak"
                and self.player and not route.translate and route.speech == "voice"):
            self.player.enqueue(entry["source_text"], route.target, self.voice)
            state["spoken"] = True

    def _prune(self):
        while self.retained and self.retained[0].stream_end_s is not None and self.retained[0].stream_end_s <= self.confirmed_end:
            self.played_chunks.discard(id(self.retained.popleft()))

    def _fallback(self, message):
        if not self.live:
            return
        with self.capture_lock:
            self.live = False
            self.epoch += 1
            self.interpreter.stop(timeout=0)
            self.reconnect_at = self.reconnect_deadline = None
            self.reconnect_audio.clear()
            self.reconnect_samples = 0
        if self.player:
            self.player.reset_stream()
        self.emit("hint", message)
        reason = ("key rejected" if "key" in message.lower() else
                  "budget used up" if "budget" in message.lower() else
                  "provider quota reached" if "quota" in message.lower() else "couldn't be reached")
        self.retry_count += 1
        self.retry_at = self.clock() + min(300, 60 * 2 ** min(self.retry_count - 1, 3)) if reason == "couldn't be reached" else None
        if not self._router_privacy:
            for candidate in (self.fallback.recognizer, self.fallback.translator):
                router = getattr(candidate, "router", candidate)
                if hasattr(router, "offline_only"):
                    self._router_privacy.append((router, router.offline_only))
                    router.offline_only = True
        self.emit("engine_fallback", reason)
        self.emit("engine", {"asr": "On this PC", "mt": "On this PC", "fallback": True})
        for state in self.pending:
            if state["entry"]["translation_pending"]:
                self._commit(state, interrupted=True)
        policy = getattr(getattr(self.interpreter, "guard", None), "fallback_on_budget",
                         getattr(getattr(self.interpreter, "settings", None), "fallback_on_budget", "local"))
        ready = getattr(self.interpreter, "local_fallback_ready", lambda: True)
        if policy == "stop" or not ready():
            self.retry_at = None
            self.retained.clear()
            self.emit("setup_required", {"action": "models", "message":
                "Session stopped by your fallback setting." if policy == "stop" else
                "Local backup is still preparing. Continue when setup finishes, or reconnect cloud."})
            self.stop_event.set()
            return
        if self.retained:
            self.emit("hint", "Recovering retained audio with Free. Some overlapping text may repeat.")
        while self.retained and not self.stop_event.is_set():
            chunk = self.retained.popleft()
            player = self.fallback.speech_player
            if id(chunk) in self.played_chunks:
                self.fallback.speech_player = None
            try:
                self.fallback.feed(chunk)
            except Exception:
                # Recovery is also called by the idle poll, outside the audio
                # worker's per-chunk error handler. Keep the UI alive if local
                # model loading fails and retain the existing transcript.
                self.retry_at = None
                self.retained.clear()
                self.emit("setup_required", {"action": "models", "message":
                    "The local backup could not start. Check Models or reconnect cloud to continue."})
                self.stop_event.set()
            finally:
                self.fallback.speech_player = player
        self.played_chunks.clear()

    def _connection_failed(self, failure):
        if not self.live:
            return
        if not failure.get("retryable"):
            self._fallback(failure["message"])
            return
        with self.capture_lock:
            self.epoch += 1
            self.interpreter.stop(timeout=0)
            if self.reconnect_deadline is None:
                self.reconnect_deadline = self.clock() + _RECONNECT_SECONDS
                self.reconnect_attempts = 0
                self.emit("hint", "Cloud connection interrupted. Retrying for up to 15 seconds before using this PC.")
            self.reconnect_at = self.clock() + 2 ** self.reconnect_attempts
        self.emit("status", "Reconnecting…")

    def _retry_connection(self):
        if self.reconnect_deadline is None:
            return
        now = self.clock()
        if now >= self.reconnect_deadline:
            self._fallback("Cloud could not reconnect after 15 seconds. Continuing on this PC.")
            return
        if (self.reconnect_at is None or now < self.reconnect_at
                or self.reconnect_attempts >= _RECONNECT_ATTEMPTS):
            return
        with self.capture_lock:
            if self.stop_event.is_set():
                return
            self.reconnect_attempts += 1
            self.transport_base = (self.sample_count - self.reconnect_samples) / 16000
            self.start()
            if not self.live:
                # Startup authorization changed while reconnecting. Use the
                # normal readiness/fallback path instead of an unguarded feed.
                self.live = True
                self._fallback("The tested cloud key is unavailable. Continuing on this PC.")
                return
            self.reconnect_at = None
            while self.reconnect_audio and not self.stop_event.is_set():
                audio = self.reconnect_audio.popleft()
                self.reconnect_samples -= len(audio)
                if not self.interpreter.push_audio(audio):
                    self.events.put(("fallback", "Cloud stopped accepting audio. Continuing on this PC."))
                    break

    def _recover_at_boundary(self, chunk):
        """Only new speech can retry cloud; local audio is never uploaded later."""
        import os
        if (self.retry_at is None or self.clock() < self.retry_at or self.stop_event.is_set()
                or os.environ.get("OFFLINE_ONLY") == "1" or chunk.kind != "audio"):
            return
        # Finish the previous local utterance before switching its route.
        self.fallback.flush()
        if self.stop_event.is_set():
            return
        while not self.events.empty():
            self.events.get_nowait()
        self.live, self.recovering = True, True
        self.start()  # Constructs a guarded stream; no paid socket opens here.
        if not self.live:
            self.recovering = False
            self.retry_at = self.clock() + 60
            return
        self.retry_at = None
        for router, private in self._router_privacy:
            router.offline_only = private
        self._router_privacy.clear()
        self.input_row = self.output_row = self.audio_row = self.last_output_row = None
        self.latest_input_row, self.orphan_target = None, []
        self.pending.clear()
        with self.capture_lock:
            self.sample_count, self.capture_origin, self.confirmed_end, self.transport_base = 0, None, 0, 0
        # This chunk has not been handled locally. Subsequent capture blocks
        # go through push_capture normally; older local chunks are discarded.
        self.recovering = False
        self.push_capture(chunk.samples, chunk.sample_rate)
        self.emit("hint", "Cloud is available again. Resuming on new speech.")

    def _handle(self, kind, data, *, text_only=False):
        text_only = text_only or not self.live
        if kind == "input_transcription":
            self._source(data)
        elif kind == "output_transcription":
            self._target(data)
        elif kind == "timing":
            entry = next((e for e in self.transcripts if e.get("utterance_id") == data.get("utterance_id")), None)
            if entry is not None:
                end, shown = data.get("speech_end_at"), entry.get("target_shown_at")
                if end is not None and (shown is None or end <= shown):
                    entry["speech_end_at"] = end
                    if shown is not None:
                        self.emit("delay", self.fallback.delays.record(entry, shown))
                    self.emit("transcript_update", entry.copy())
        elif text_only:
            return
        elif kind == "budget":
            self.emit("budget",data)
            if data.get("action") == "stop":
                self.stop_event.set()
            else:
                self._fallback("Monthly budget reached. Continuing on this PC.")
        elif kind in {"gap", "hint"}:
            self.emit(kind, data)
        elif kind == "connected":
            reconnected = self.reconnect_deadline is not None
            self.reconnect_at = self.reconnect_deadline = None
            self.reconnect_attempts = 0
            self.retry_count = 0
            if reconnected:
                self.emit("hint", "Cloud reconnected. Continuing with your selected engine.")
                data = {"resumed": False, "offset_s": self.transport_base}
            if data and not data.get("resumed"):
                self.transport_base = data.get("offset_s", 0)
                for state in self.pending:
                    if state["entry"]["translation_pending"]:
                        self._commit(state, interrupted=True)
                self.input_row = self.output_row = self.audio_row = None
                self.last_output_row = None
                self.latest_input_row, self.orphan_target = None, []
            stages = {"asr": self.interpreter.name, "fallback": False}
            if self.interpreter.name in {"soniox", "gemini-live"} and getattr(self.interpreter, "native_translation", True):
                stages["mt"] = self.interpreter.name
            self.emit("engine", stages)
            self.emit("status", "listening")
        elif kind in {"reconnecting", "interrupted"}:
            if self.player:
                self.player.reset_stream()
            self.audio_row = None
            self.emit("status", "Reconnecting…" if kind == "reconnecting" else "listening")
        elif kind == "status":
            self.emit("status", data)
        elif kind == "audio":
            state = self.audio_row or next((state for state in self.pending if not state["target_done"]
                                           and state["entry"]["source_text"] and self._route(state).translate), None)
            if self.mode == "speak" and self.player and state and self._route(state).translate:
                if state.get("use_free_voice"):
                    return
                if state["protection"].spans and not state.get("verified"):
                    state.setdefault("audio", []).append(data)
                else:
                    self.player.play_stream(data["pcm"], rate=data["rate"])
        elif kind == "turn_complete":
            self.audio_row = None
        elif kind == "fallback":
            self._fallback(data)
        elif kind == "stream_error":
            self._connection_failed(data)

    def _drain_events(self, *, text_only=False):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            kind, data = event[:2]
            # A budget decision still applies if its stream failed just before
            # it was delivered. Other stale callbacks cannot end a new retry.
            if len(event) == 3 and event[2] != self.epoch and kind != "budget":
                continue
            self._handle(kind, data, text_only=text_only)

    def poll(self):
        if self.stop_event.is_set():
            return
        if not self.live:
            self.fallback.poll()
            return
        self._drain_events()
        if self.stop_event.is_set():
            return
        self._retry_connection()
        if not self.live:
            for state in self.pending:
                if state["entry"]["translation_pending"]:
                    self._commit(state, interrupted=True)
            self.fallback.poll()
            return
        if self.reconnect_deadline is not None:
            return
        now = self.clock()
        for state in self.pending:
            if not state["target_done"] and now - state["updated"] >= 1.2:
                if self._route(state).translate and not state["entry"]["translated_text"]:
                    waiting = now - state["updated"]
                    if waiting >= _TRANSLATION_TIMEOUT_SECONDS:
                        self._fallback("Cloud returned no translation for 20 seconds. Continuing on this PC.")
                        break
                    if waiting >= _TRANSLATION_WARNING_SECONDS and not state.get("waiting_hint"):
                        state["waiting_hint"] = True
                        self.emit("status", "Waiting for translation…")
                        self.emit("hint", "Cloud translation is taking longer. Keeping your selected engine while waiting for the result.")
                    continue
                state["source_done"] = state["target_done"] = True
                self._commit(state)
                if self.input_row is state:
                    self.input_row = None
                if self.output_row is state:
                    self.last_output_row = state
                    self.output_row = None
        # Retain source entries in transcripts, not in the controller work list.
        self.pending[:] = [state for state in self.pending if not state["target_done"] or state is self.audio_row]

    def flush(self):
        self.poll()
        if not self.live:
            return self.fallback.flush()
        for state in self.pending:
            self._commit(state)

    def cancel(self):
        self.interpreter.stop(timeout=.2)
        # Keep text already produced before Stop; never play queued audio here.
        self._drain_events(text_only=True)
        for state in self.pending:
            if state["entry"]["translation_pending"]:
                self._commit(state, cancelled=True)
        self.fallback.cancel()
        self.retained.clear()
        self.reconnect_audio.clear()
        self.reconnect_samples = 0
        self.reconnect_at = self.reconnect_deadline = None
        self.played_chunks.clear()
        self.pending.clear()
        self.orphan_target.clear()
        self.input_row = self.output_row = self.audio_row = self.last_output_row = self.latest_input_row = None

    def stop(self):
        self.interpreter.stop(timeout=.2)
