from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace

from muzhik.web import variants


def test_encoding_overlaps_verification_but_a_mismatch_is_rejected(mocker):
    started, compared = Event(), Event()

    def encode(data):
        started.set()
        assert compared.wait(3)
        return b"mp3"

    def compare(reference, recording):
        assert started.wait(3)
        compared.set()
        return {"match": False}

    reference = Future()
    reference.set_result(b"apple")
    mocker.patch.object(variants, "encode_mp3", side_effect=encode)
    mocker.patch.object(variants.audio, "youtube_audio", return_value=(
        {"id": "video", "duration": 210}, b"youtube",
    ))
    mocker.patch.object(variants.audio, "features", return_value=b"features")
    mocker.patch.object(variants.audio, "compare", side_effect=compare)
    assert variants.prepare(
        SimpleNamespace(result_id="video"), {"flags": ["source"]},
        SimpleNamespace(duration=210), reference,
    ) is None
