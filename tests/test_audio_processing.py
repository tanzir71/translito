import numpy as np

from audio_processing import (
    AudioChunkProcessor,
    DROP_DIGITAL_SILENCE,
    DROP_NOISE_GATE,
    DROP_NO_SPEECH,
    SpeechActivityDetector,
)


class AcceptSpeech:
    def contains_speech(self, samples, sample_rate):
        return True


class RejectSpeech:
    def contains_speech(self, samples, sample_rate):
        return False


def test_emits_early_when_speech_is_followed_by_pause():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=6.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0,
        speech_detector=AcceptSpeech(),
    )
    speech = np.full(int(sample_rate * 1.6), 0.02, dtype=np.float32)
    pause = np.zeros(int(sample_rate * 0.75), dtype=np.float32)

    results = processor.append(np.concatenate([speech, pause]), sample_rate)

    audio_results = [result for result in results if result.kind == "audio"]
    assert len(audio_results) == 1
    assert 2.2 < audio_results[0].duration_seconds < 2.5
    assert processor.pending_frame_count == 0


def test_steady_ambient_noise_waits_for_the_full_window():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=6.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0,
        speech_detector=AcceptSpeech(),
    )
    first = np.full(int(sample_rate * 2.4), 0.006, dtype=np.float32)
    second = np.full(int(sample_rate * 3.6), 0.006, dtype=np.float32)

    assert processor.append(first, sample_rate) == []
    results = processor.append(second, sample_rate)

    audio_results = [result for result in results if result.kind == "audio"]
    assert len(audio_results) == 1
    assert audio_results[0].duration_seconds == 6.0


def test_mic_noise_gate_drops_quiet_chunks_before_gain():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=1.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0.002,
    )
    quiet_noise = np.full(sample_rate, 0.001, dtype=np.float32)

    results = processor.append(quiet_noise, sample_rate)

    assert len(results) == 1
    assert results[0].kind == DROP_NOISE_GATE
    assert results[0].rms < 0.002
    assert processor.silence_run == 1


def test_zero_noise_gate_allows_quiet_audio_to_be_gain_boosted():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=1.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0,
        speech_detector=AcceptSpeech(),
    )
    quiet_audio = np.full(sample_rate, 0.001, dtype=np.float32)

    results = processor.append(quiet_audio, sample_rate)

    assert len(results) == 1
    assert results[0].kind == "audio"
    assert results[0].peak > 0.1
    assert np.max(np.abs(results[0].samples)) > 0.1


def test_loopback_noise_without_speech_is_dropped_before_gain():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=1.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0,
        speech_detector=RejectSpeech(),
    )

    results = processor.append(np.full(sample_rate, 0.004, dtype=np.float32), sample_rate)

    assert len(results) == 1
    assert results[0].kind == DROP_NO_SPEECH
    assert results[0].samples.size == 0
    assert results[0].peak < 0.005


def test_voice_activity_detector_rejects_non_speech_audio():
    detector = SpeechActivityDetector()
    sample_rate = 16000
    seconds = np.arange(sample_rate, dtype=np.float32) / sample_rate
    tone = 0.1 * np.sin(2 * np.pi * 440 * seconds)
    noise = np.random.default_rng(1).normal(0, 0.01, sample_rate)

    assert not detector.contains_speech(np.zeros(sample_rate, dtype=np.float32), sample_rate)
    assert not detector.contains_speech(tone.astype(np.float32), sample_rate)
    assert not detector.contains_speech(noise.astype(np.float32), sample_rate)


def test_voice_activity_state_is_not_mutated_concurrently_during_handoff(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    import silero_vad
    entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
    overlapped = threading.Event()
    calls = []
    def model(*args):
        calls.append(threading.get_ident())
        if len(calls) > 1:
            overlapped.set()
        entered.set()
        assert release.wait(3)
        return SimpleNamespace(item=lambda: .5)
    monkeypatch.setattr(silero_vad, "load_silero_vad", lambda: model)
    detector = SpeechActivityDetector()
    audio = np.full(512, .1, np.float32)
    def recover():
        attempted.set()
        return detector.speech_probability(audio, 16000)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(detector.speech_probability, audio, 16000)
        try:
            assert entered.wait(2)
            second = pool.submit(recover)
            assert attempted.wait(2)
            assert not overlapped.wait(.1)
            assert not second.done() and len(calls) == 1
        finally:
            release.set()
        assert first.result(3) == second.result(3) == .5
    assert len(calls) == 2


def test_digital_silence_reports_digital_silence_not_noise_gate():
    sample_rate = 16000
    processor = AudioChunkProcessor(
        legacy_fixed_window=True,
        chunk_duration=1.0,
        input_sample_rate=sample_rate,
        target_sample_rate=sample_rate,
        noise_gate_rms=0.002,
    )

    results = processor.append(np.zeros(sample_rate, dtype=np.float32), sample_rate)

    assert len(results) == 1
    assert results[0].kind == DROP_DIGITAL_SILENCE
