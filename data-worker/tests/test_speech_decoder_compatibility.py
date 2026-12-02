"""Exercise the actual Whisper/PyAV boundary that failed in production."""
import io
import wave

import pytest


def test_installed_whisper_decodes_real_pcm_without_removed_av_arguments():
    pytest.importorskip("faster_whisper")
    from faster_whisper.audio import decode_audio

    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(b"\x00\x00" * 32000)
    stream.seek(0)
    samples = decode_audio(stream, sampling_rate=16000)
    assert len(samples) == 32000
    assert samples.dtype.name == "float32"
    assert not samples.any()
