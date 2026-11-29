# Windows 2.0.11

Temporary cloud streaming failures show Reconnecting and retry with delays of
1, 2 and 4 seconds, allowing up to 15 seconds before switching to the local
backup. Fresh capture is buffered during backoff and passes through the normal
speech and spending gates when retried. Budget limits, provider quotas and
rejected credentials still take effect immediately. Stop cancels retries.

Healthy streams no longer hit a forced two-minute wall-clock timeout. Setup,
the first provider response and final draining retain bounded waits. Delayed
translations show a waiting notice after 8 seconds and have up to 20 seconds
without an update before falling back.

Capture and recovery serialize access to the stateful speech detector. Stream
shutdown also serializes with reservation and upload, preventing an in-flight
operation from reopening the stream after Stop. Local backup startup failures
stop cleanly with a Models action and retain existing transcript text.

The complete source suite passed **932 tests**. Synthetic concurrent inference
reproduced an unprotected TorchScript failure; the protected version completed
4,000 calls across two threads. The exact native heap-corruption crash reported
on November 29 has not been reproduced. See [investigation and recovery details](CLOUD_RECOVERY.md).

Verification uses fake cloud transports and synthetic audio. No owner meeting
audio, real cloud credentials or paid inference were used.

The same protected 4,000-call stress check also passed with the release build's
CPU-only PyTorch 2.13.0 and Silero VAD 6.2.3 dependencies.

The freshly rebuilt Windows executable passed all **21 frozen runtime dependency
checks**. Its own packaged speech detector also completed the protected 4,000-call
check across two threads, using synthetic audio and the bundled model files.

The portable ZIP passed a full CRC check and all staged file-size checks. All
**33 inspected embedded modules** match the source, including both GUI entry
points and every changed production module. Bundled engine data and VB-CABLE
resources match source. App and installer product versions are 2.0.11; signing
status remains unchanged (NotSigned).

| Artifact | Bytes | SHA-256 |
| --- | ---: | --- |
| TranslitoSetup-2.0.11.exe | 257,077,744 | `b0252f3a3316ad0f300b0a0a9221f6e76578b1975a8cd91292b49b6b7dcb2608` |
| TranslitoPortable-2.0.11.zip | 374,251,444 | `306f10b82b748814ddb0ce53c1a400076fbe9b3d3fb591cbdd28e39a896eaa1f` |
