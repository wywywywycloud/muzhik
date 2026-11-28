from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

from muzhik import audio


@pytest.mark.parametrize("manifest_only", [False, True])
def test_web_download_skips_manifest_until_needed(mocker, manifest_only):
    factory = mocker.patch.object(audio, "YoutubeDL")
    client = factory.return_value.__enter__.return_value
    client.params = {}
    policies = []

    def extract(url, download):
        policies.append(client.params["extractor_args"].get("youtube", {}).get("skip"))
        if manifest_only and len(policies) == 1:
            raise DownloadError("Requested format is not available.")
        template = factory.call_args.args[0]["outtmpl"]
        path = Path(template % {"ext": "webm"})
        path.write_bytes(b"a" * 10000)
        client.prepare_filename.return_value = str(path)
        return {"id": "song"}

    client.extract_info.side_effect = extract
    info, data = audio.youtube_audio("https://www.youtube.com/watch?v=song", single_attempt=True)
    assert info["id"] == "song" and len(data) == 10000
    assert policies == ([["hls", "dash"], None] if manifest_only else [["hls", "dash"]])


def test_rejection_does_not_trigger_manifest_retry(mocker):
    factory = mocker.patch.object(audio, "YoutubeDL")
    client = factory.return_value.__enter__.return_value
    client.params = {}
    client.extract_info.side_effect = DownloadError("HTTP Error 403: Forbidden")
    with pytest.raises(DownloadError, match="403"):
        audio.youtube_audio("https://www.youtube.com/watch?v=song", single_attempt=True)
    assert client.extract_info.call_count == 1
