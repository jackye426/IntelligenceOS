"""Short peer speech remains evidence without admitting short ASR noise."""

import pytest

from marketing_pipeline import config
from marketing_pipeline.tiktok.stages.transcript_utils import is_garbage_transcript


@pytest.mark.parametrize("account", ["endobowelsurgeon", "drleewarren", "robotic.endosurgeon"])
@pytest.mark.parametrize("speech", ["Bowel endometriosis.", "Stop.", "Choose hope."])
def test_peers_retain_short_speech(account, speech, monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", account)
    assert not is_garbage_transcript(speech)


@pytest.mark.parametrize("speech", ["", "   ", "...", "[Music]", "Music.", "Uh!", "yeah", "you", "music music music", "thanks for watching"])
def test_peer_short_speech_still_filters_noise(speech, monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", "drleewarren")
    assert is_garbage_transcript(speech)


@pytest.mark.parametrize("speech", ["Bowel endometriosis.", "Stop.", "Choose hope."])
def test_docmap_keeps_its_existing_minimum_length(speech, monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", "docmap")
    assert is_garbage_transcript(speech)


def test_explicit_topic_gate_does_not_reintroduce_peer_length_filter(monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", "endobowelsurgeon")
    assert not is_garbage_transcript("Bowel endometriosis.", caption_hint="Bowel surgery", apply_topic_gate=True)
