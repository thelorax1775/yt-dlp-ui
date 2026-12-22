"""Input size limits and audio format validation for the public API."""

URL_PREFIX = "http://a/"


def _url(length: int) -> str:
    return URL_PREFIX + "x" * (length - len(URL_PREFIX))


def test_download_accepts_url_of_2048_chars(client):
    response = client.post("/api/download", json={"url": _url(2048)})

    assert response.status_code == 200, response.text


def test_download_rejects_url_longer_than_2048_chars(client):
    response = client.post("/api/download", json={"url": _url(2049)})

    assert response.status_code == 422, response.text


def test_download_rejects_format_id_longer_than_128_chars(client):
    response = client.post(
        "/api/download",
        json={"url": "http://example.invalid/video", "format_id": "f" * 129},
    )

    assert response.status_code == 422, response.text


def test_download_accepts_format_id_of_128_chars(client):
    response = client.post(
        "/api/download",
        json={"url": "http://example.invalid/video", "format_id": "f" * 128},
    )

    assert response.status_code == 200, response.text


def test_settings_rejects_invalid_audio_formats(client, db):
    for value in ("", "--exec id", "ogg2"):
        response = client.post("/api/settings", json={"audio_format": value})

        assert response.status_code == 422, value
        assert db("SELECT audio_format FROM settings WHERE id = 1") == [("mp3",)]


def test_settings_accepts_valid_audio_format(client, db):
    response = client.post("/api/settings", json={"audio_format": "mp3"})

    assert response.status_code == 200, response.text
    assert db("SELECT audio_format FROM settings WHERE id = 1") == [("mp3",)]


def test_settings_stores_audio_format_in_lowercase(client, db):
    response = client.post("/api/settings", json={"audio_format": "M4A"})

    assert response.status_code == 200, response.text
    assert response.json()["audio_format"] == "m4a"
    assert db("SELECT audio_format FROM settings WHERE id = 1") == [("m4a",)]
