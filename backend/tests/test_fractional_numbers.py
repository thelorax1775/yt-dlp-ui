import pytest


class TestFractionalNumbersInInfo:
    def test_info_fractional_duration_and_filesize(self, client, backend):
        backend.subprocess.metadata = {
            "title": "t",
            "duration": 212.5,
            "formats": [
                {
                    "format_id": "1",
                    "ext": "mp4",
                    "height": 720,
                    "vcodec": "avc1",
                    "filesize_approx": 1234.5,
                }
            ],
        }

        response = client.get("/api/info", params={"url": "https://x.invalid/v"})
        assert response.status_code == 200, response.text

        body = response.json()
        assert body["duration"] == 212
        assert body["formats"][0]["filesize"] == 1234
        assert body["resolutions"][0]["filesize"] == 1234

    def test_info_whole_number_still_works(self, client, backend):
        backend.subprocess.metadata = {
            "title": "t",
            "duration": 212,
            "formats": [
                {
                    "format_id": "1",
                    "ext": "mp4",
                    "height": 720,
                    "vcodec": "avc1",
                    "filesize_approx": 1234,
                }
            ],
        }

        response = client.get("/api/info", params={"url": "https://x.invalid/v"})
        assert response.status_code == 200, response.text

        body = response.json()
        assert body["duration"] == 212
        assert body["formats"][0]["filesize"] == 1234
        assert body["resolutions"][0]["filesize"] == 1234


class TestFractionalNumbersInSearch:
    def test_search_fractional_duration_and_view_count(self, client, backend, monkeypatch):
        from services import search as s

        async def fake_run_ytdlp_json(args):
            if any(str(a).startswith("ytsearch") for a in args):
                return {
                    "entries": [
                        {
                            "id": "abc",
                            "title": "x",
                            "duration": 10.5,
                            "view_count": 3.0,
                        }
                    ]
                }
            return {"title": "x", "duration": 10.5}

        monkeypatch.setattr(s, "run_ytdlp_json", fake_run_ytdlp_json)

        response = client.get("/api/search", params={"q": "x"})
        assert response.status_code == 200, response.text

        body = response.json()
        assert body["results"][0]["duration"] == 10
        assert body["results"][0]["view_count"] == 3

    def test_search_whole_number_still_works(self, client, backend, monkeypatch):
        from services import search as s

        async def fake_run_ytdlp_json(args):
            if any(str(a).startswith("ytsearch") for a in args):
                return {
                    "entries": [
                        {
                            "id": "abc",
                            "title": "x",
                            "duration": 10,
                            "view_count": 3,
                        }
                    ]
                }
            return {"title": "x", "duration": 10}

        monkeypatch.setattr(s, "run_ytdlp_json", fake_run_ytdlp_json)

        response = client.get("/api/search", params={"q": "x"})
        assert response.status_code == 200, response.text

        body = response.json()
        assert body["results"][0]["duration"] == 10
        assert body["results"][0]["view_count"] == 3


def test_metadata_with_null_title_does_not_500(client, backend):
    backend.subprocess.metadata = {"title": None, "formats": []}
    r = client.get("/api/info", params={"url": "https://example.invalid/v"})
    assert r.status_code == 200, (r.status_code, r.text)
    assert r.json()["title"] == "Unknown"