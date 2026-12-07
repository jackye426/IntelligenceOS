import json

import pytest

from peer_enrichment_collect import _public_source_item, EnrichmentError, SourceUnavailable


def test_missing_owned_post_requires_explicit_source_response():
    url = "https://www.tiktok.com/@docmap/video/12345"

    def page(status, message):
        detail = {"statusCode": status, "statusMsg": message}
        data = json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}})
        return ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">' + data + "</script>").encode()

    with pytest.raises(SourceUnavailable) as missing:
        _public_source_item(page(10204, "item doesn't exist"), "docmap", "12345", url)
    assert missing.value.proof["reason"] == "source_reported_missing"
    with pytest.raises(EnrichmentError) as unknown:
        _public_source_item(page(10204, ""), "docmap", "12345", url)
    assert not isinstance(unknown.value, SourceUnavailable)
