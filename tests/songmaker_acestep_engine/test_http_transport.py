"""The ACE-Step transport opens plain http and nothing else."""

from __future__ import annotations

import pytest

from songmaker_acestep_engine.http_transport import HttpRequest


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("file:///etc/hostname", id="local-file"),
        pytest.param("ftp://127.0.0.1/audio.wav", id="ftp"),
        pytest.param("https://127.0.0.1/health", id="tls-the-child-never-speaks"),
    ],
)
def test_open_http_refuses_a_scheme_other_than_http(url: str) -> None:
    with pytest.raises(ValueError, match="plain http"):
        HttpRequest(url)
