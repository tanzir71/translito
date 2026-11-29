# Cloud connection recovery

Temporary paid-stream connection failures keep the chosen cloud engine selected
while the controller retries with delays of 1, 2 and 4 seconds. A 15-second deadline
bounds the whole outage; a successful provider response ends recovery. During backoff,
up to 15 seconds of fresh capture stays in memory. Buffered capture goes through
the new session's normal speech and spending gates. Stop discards the buffer.

Authentication, provider quota and budget decisions take effect immediately.
Budget changes during an outage also apply to buffered audio before a new socket
opens. Stale transport callbacks cannot claim that a failed connection recovered.
The saved provider preference remains unchanged during local fallback.

The streaming transport no longer imposes a 120-second wall-clock lifetime on
healthy streams. Connection setup, the first provider response, provider readiness
and final draining remain bounded. CostGuard still closes idle streams and rotates long audio sessions.
Errors during an intentional idle/Stop close do not trigger local fallback.

A missing translation first shows a waiting notice at 8 seconds. Local fallback
only starts after 20 seconds without an update, giving delayed cloud output time
to arrive. A local backup load failure during idle polling stops the session with
a Models action and preserves its transcript.

## November 29 crash investigation

Windows recorded an installed 2.0.9 crash at 12:42:55 Bangladesh time with exception
`0xc0000374` (heap corruption). The local dump contains PyTorch tensor destruction
and TorchScript executor addresses on the exception thread's stack. This identifies
the native runtime involved; it does not prove which earlier operation corrupted
the heap or whether the transport timeout triggered this particular switch.

The capture/recovery handoff allowed concurrent access to a stateful Silero
detector. Capture upload, retry construction and replay now share the pipeline's
capture lock. Each detector also serializes both inference methods so its recurrent
tensors cannot be updated simultaneously from different threads.

Stop/close also serializes with usage reservation and socket upload. A spending
reservation already in flight when Stop is requested cannot reopen the stream
after shutdown. Slow speech inspection remains outside that lock.

A synthetic child-process stress check reproduced a TorchScript `torch.cat`
failure with concurrent, unprotected calls to one detector. The same check with
the inference lock completed 4,000 calls across two threads. This reproduces the
shared-state failure, not the exact native heap-corruption exception from the dump.
No owner audio or cloud credentials were used for verification.

## Automated coverage

`test_live_pipeline.py`, `test_paid_streaming.py` and `test_audio_processing.py`
cover bounded retries, late translations, buffered capture, cancellation, stale
callbacks, immediate budget decisions, budget edits during reconnect, unavailable
local backups, local model load errors, inference serialization and healthy streams
that span more than two minutes of simulated wall-clock time. All cloud traffic
in these tests uses fake transports.
