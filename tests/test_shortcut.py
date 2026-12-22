"""The iPhone shortcut's protocol (dlui.shortcut) and its choices (shortcut_run)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from dlui import shortcut
from dlui.app import create_app
from dlui.config import Settings
from dlui.downloaders import shortcut_run as run

LINK = "https://example.com/video"


def test_heights_from_format_ids():
    info = {"formats": [{"format_id": "a-1080p_60fps"}, {"format_id": "240p", "height": 240}]}
    run.fill_heights(info)
    assert run.video_choices(run.heights(info)) == [("Vídeo 1080p", 1080), ("Vídeo 240p", 720)]


def test_menu_of_a_video_uses_the_smaller_side():
    info = {"title": "a/b", "formats": [{"height": 1920, "width": 1080}, {"height": 640}]}
    found = run.choices(info)
    assert found["title"] == "a b" and not found["multi"]
    assert [i["label"] for i in found["items"]] == ["Vídeo 1080p", "Vídeo 640p", "Só o áudio"]


def test_album_without_repeats():
    entries = [{"url": "a"}, {"url": "a"}, {"url": "b"}]
    found = run.choices({"title": "x", "entries": entries})
    assert found["multi"]
    assert [(i["label"], i["index"]) for i in found["items"]] == [("Item 1", 1), ("Item 3", 3)]


def test_instagram_picture_unresized():
    media = {"thumbnails": [{"url": "a?stp=s150"}, {"url": "a?x=1"}]}
    assert run.image_url(media) == "a?x=1"
    found = run.choices({"title": "x", "extractor_key": "Instagram", **media})
    assert [i["mode"] for i in found["items"]] == ["image"]


def test_threads_finds_the_post_asked_for():
    carousel = [
        {"image_versions2": {"candidates": [{"url": "p", "width": 1, "height": 1},
                                            {"url": "g", "width": 9, "height": 9}]}},
        {"video_versions": [{"url": "v"}]},
    ]  # fmt: skip
    page = [{"code": "OTHER", "media_type": 1},
            {"code": "ABC", "media_type": 8, "carousel_media": carousel}]  # fmt: skip
    post = run.find_post(f'<script type="application/json">{json.dumps(page)}</script>', "ABC")
    media = run.threads_media(post)
    assert [m["url"] for m in media] == ["g", "v"]
    labels = [i["label"] for i in run.choices({"title": "t", "threads": media})["items"]]
    assert labels == ["Foto 1", "Vídeo 2"]


def test_not_a_video():
    with pytest.raises(ValueError):
        run.choices({"title": "x", "ext": "unknown_video"})


@pytest.fixture
def menu(monkeypatch):
    async def look_up(svc, url):
        return run.choices({"title": "Clip", "formats": [{"height": 720}]})

    monkeypatch.setattr(shortcut, "look_up", look_up)
    monkeypatch.setattr(shortcut, "is_public", lambda url: url == LINK)
    monkeypatch.setattr(shortcut, "tickets", {})


def ask(client: TestClient, text: str, **opt) -> dict:
    return client.post("/api/shortcut", data={"text": text, "opt": json.dumps(opt)}).json()


def test_menu_links_and_switches(client, menu):
    reply = ask(client, f"look {LINK}")
    assert reply["list"] == ["Vídeo 720p", "Só o áudio"]
    assert reply["items"]["Vídeo 720p"]["name"] == "Clip.mp4"
    assert reply["items"]["Só o áudio"]["to_files"] is True
    assert "/api/shortcut/wait/" in reply["items"]["Vídeo 720p"]["wait"]
    assert ask(client, LINK, ask_format="0")["auto"] == ["Vídeo 720p"]
    # the same request, the same links
    assert ask(client, LINK)["items"] == reply["items"]


def test_multipart_form(client, menu):
    reply = client.post("/api/shortcut", files={"text": (None, LINK)}).json()
    assert reply["list"] == ["Vídeo 720p", "Só o áudio"]


def test_without_a_link(client, menu):
    assert ask(client, "")["list"] == ["Colar um link"]
    assert ask(client, "", show_menu="false")["auto"] == ["Colar um link"]
    assert "alert" in ask(client, "no link here")["items"]["Aviso"]
    assert "alert" in ask(client, "http://192.168.0.1/x")["items"]["Aviso"]


def test_unknown_token(client):
    assert client.get("/api/shortcut/wait/nope").text == "erro"
    with pytest.raises(ConnectionAbortedError):
        client.get("/api/shortcut/get/nope")


def test_needs_a_token(tmp_path, menu):
    settings = Settings(
        config_dir=tmp_path / "config",
        download_dir=tmp_path / "downloads",
        min_free_gb=0,
        username="u",
        password="a-long-password",
    )
    with TestClient(create_app(settings)) as c:
        assert "Chave incorreta" in c.post("/api/shortcut", data={"text": LINK}).json()["ask"]
        assert c.get("/api/shortcut/wait/x").status_code == 401
