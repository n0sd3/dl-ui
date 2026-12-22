"""The iOS shortcut's work, run as a tool of its own (in the jail, through the job's proxy):
look a link up, or download one of its items as the Photos app takes it (H.264/AAC, JPEG).

usage: shortcut_run.py <spec.json> <yt-dlp arguments>...
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

NOTE = "[dlui-sc] "
MOST_ITEMS = 20
THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0 Safari/537.36"
)
BROWSER = {
    "User-Agent": UA,
    "Accept": "text/html",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Site": "none",
}
MEDIA_SUFFIXES = (".mp4", ".m4a", ".mov", ".webm", ".mkv", ".jpg")


def say(**note) -> None:
    print(NOTE + json.dumps(note, ensure_ascii=False), flush=True)


def safe_name(title: str | None) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "video").strip()[:80].strip() or "video"


def fill_heights(info: dict) -> dict:
    """Some sites name the resolution only in the format's id; without it 240p "beats" 1080p."""
    for one in [info, *(info.get("entries") or [])]:
        for f in (one or {}).get("formats") or []:
            match = re.search(r"(?<!\d)(\d{3,4})p(?![a-z])", str(f.get("format_id", "")), re.I)
            if match and not f.get("height"):
                f["height"] = int(match[1])
    return info


def heights(info: dict) -> list[int]:
    """The resolutions the source really has (the smaller side, as yt-dlp measures)."""
    return sorted(
        {
            min(f["height"], f.get("width") or f["height"])
            for f in info.get("formats") or []
            if f.get("height") and f.get("vcodec") != "none"
        }
    )


def video_choices(found: list[int]) -> list[tuple[str, int]]:
    """(label with the real resolution, the cap asked of yt-dlp)."""
    if not found:
        return [(f"Vídeo {cap}p", cap) for cap in (1080, 720, 480)]
    choices, seen = [], set()
    for cap in (1080, 720, 480):
        real = max((h for h in found if h <= cap), default=min(found))
        if real not in seen:
            seen.add(real)
            choices.append((f"Vídeo {real}p", cap))
    return choices


def image_url(media: dict) -> str | None:
    """The largest: the one Instagram serves as it is (without "stp")."""
    urls = [t["url"] for t in media.get("thumbnails") or [] if t.get("url")]
    return next((u for u in urls if "stp=" not in u), urls[0] if urls else None)


def picture(info: dict, media: dict) -> str | None:
    """The image of an Instagram item without video. (Only there: elsewhere, a page without
    video doesn't make its thumbnail the content.)"""
    if info.get("extractor_key") == "Instagram" and not media.get("formats"):
        return image_url(media)
    return None


def find_post(page: str, code: str) -> dict | None:
    """The post asked for, in the JSON in its page (which has replies and suggestions too)."""

    def walk(node):
        if isinstance(node, dict):
            if node.get("code") == code and "media_type" in node:
                return node
            node = list(node.values())
        if isinstance(node, list):
            for value in node:
                if found := walk(value):
                    return found
        return None

    for blob in re.findall(r'<script type="application/json"[^>]*>(.*?)</script>', page, re.S):
        if code in blob:
            try:
                post = walk(json.loads(blob))
            except ValueError:
                continue
            if post:
                return post
    return None


def threads_media(post: dict) -> list[dict]:
    linked = (post.get("text_post_app_info") or {}).get("linked_inline_media")
    for source in (post, linked or {}):
        media = []
        for part in source.get("carousel_media") or [source]:
            videos = part.get("video_versions") or []
            images = (part.get("image_versions2") or {}).get("candidates") or []
            if videos:
                media.append({"kind": "video", "url": videos[0]["url"]})
            elif images:
                best = max(images, key=lambda i: i.get("width", 0) * i.get("height", 0))
                media.append({"kind": "image", "url": best["url"]})
        if media:
            return media
    return []


def entries_of(info: dict) -> list[tuple[int, dict]]:
    """(place in the playlist, item), without the videos a page repeats."""
    found, seen = [], set()
    for number, media in enumerate(list(info.get("entries") or [])[:MOST_ITEMS], 1):
        if not media:
            continue
        address = media.get("url") or next(
            (f.get("url") for f in reversed(media.get("formats") or [])), None
        )
        if address and address in seen:
            continue
        seen.add(address)
        found.append((number, media))
    return found


def choices(info: dict) -> dict:
    """What the menu offers: {"title", "multi", "items": [{label, mode, height, index}]}."""
    title = safe_name(info.get("title"))

    def item(label, mode, height=0, index=0):
        return {"label": label, "mode": mode, "height": height, "index": index}

    if (media := info.get("threads")) is not None:
        if len(media) > 1:
            items = [
                item(f"Foto {n}", "image", index=n)
                if one["kind"] == "image"
                else item(f"Vídeo {n}", "video", 1080, n)
                for n, one in enumerate(media[:MOST_ITEMS], 1)
            ]
            return {"title": title, "multi": True, "items": items}
        if media[0]["kind"] == "image":
            return {"title": title, "multi": False, "items": [item("Foto", "image")]}
        items = [item("Vídeo", "video", 1080), item("Só o áudio", "audio")]
        return {"title": title, "multi": False, "items": items}
    if info.get("ext") == "unknown_video":  # the generic extractor "found" the page itself
        raise ValueError("não achei vídeo nesse link")
    if found := entries_of(info):
        items = [
            item(f"Foto {n}", "image", index=n)
            if picture(info, media)
            else item(f"Item {n}", "video", 1080, n)
            for n, media in found
        ]
        return {"title": title, "multi": True, "items": items}
    if picture(info, info):
        return {"title": title, "multi": False, "items": [item("Foto", "image")]}
    items = [item(label, "video", cap) for label, cap in video_choices(heights(info))]
    return {"title": title, "multi": False, "items": [*items, item("Só o áudio", "audio")]}


# --- what runs as the tool ------------------------------------------------------------------


def fetch(ydl, url: str, target: Path, limit: int | None = None) -> None:
    """``url`` to a file, as yt-dlp connects (its proxy and cookies)."""
    from yt_dlp.networking import Request

    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("endereço de mídia não permitido")
    response = ydl.urlopen(Request(url, headers={"User-Agent": UA}))
    with response, target.open("wb") as out:
        done = 0
        while chunk := response.read(1 << 20):
            done += len(chunk)
            if limit and done > limit:
                raise ValueError("arquivo grande demais")
            out.write(chunk)


def threads(ydl, url: str) -> dict:
    from yt_dlp.networking import Request

    with ydl.urlopen(Request(url, headers=BROWSER)) as response:
        final = urlsplit(response.url)
        page = response.read(8 << 20).decode("utf-8", "replace")
    match = re.search(r"/post/([A-Za-z0-9_-]+)", final.path)
    post = find_post(page, match[1]) if match and final.hostname in THREADS_HOSTS else None
    media = threads_media(post) if post else []
    if not media:
        raise ValueError("não achei foto nem vídeo nesse post (ele pode ser privado ou só texto)")
    caption = (post.get("caption") or {}).get("text")
    author = (post.get("user") or {}).get("username", "threads")
    code = match[1]
    return {
        "title": caption or f"Post de {author}",
        "threads": media,
        "id": code,
        "extractor_key": "Threads",
    }


def look_up(ydl, url: str) -> dict:
    if urlsplit(url).hostname in THREADS_HOSTS:
        return threads(ydl, url)
    return ydl.extract_info(url, download=False, process=False)


def resolve(ydl, info: dict, flat: bool = True) -> dict:
    """An unprocessed result, its redirects followed and its entries listed."""
    for _ in range(5):
        if info.get("_type") not in ("url", "url_transparent"):
            break
        inner = ydl.extract_info(info["url"], download=False, process=False)
        if info["_type"] == "url_transparent":
            inner = {**inner, **{k: v for k, v in info.items() if v and k not in ("_type", "url")}}
        info = inner
    if info.get("entries") is not None:
        info["entries"] = list(itertools.islice(info["entries"], MOST_ITEMS))
    return fill_heights(info)


def run(*argv: str) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=6 * 3600)
    if done.returncode:
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        raise RuntimeError(lines[-1] if lines else f"{argv[0]} falhou")
    return done.stdout.strip()


def codec(path: Path) -> str:
    return run(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path),
    )  # fmt: skip


def check_media(path: Path) -> None:
    """Refuse what isn't a photo, video or audio, such as an error page saved as the video."""
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0"]
    if path.suffix not in MEDIA_SUFFIXES or not run(*probe, str(path)):
        path.unlink(missing_ok=True)
        raise ValueError("o site não entregou um arquivo de mídia")


def to_h264(path: Path) -> Path:
    """Older iPhones' Photos opens neither AV1 nor VP9."""
    if path.suffix == ".mp4" and codec(path).split("\n")[0] in ("h264", "hevc", ""):
        return path
    say(stage="convertendo para H.264")
    temp = path.with_name(f".{path.stem[:100]}.h264.mp4")
    run(
        "ffmpeg", "-v", "error", "-y", "-i", str(path), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "21", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(temp),
    )  # fmt: skip
    target = path.with_suffix(".mp4")
    os.replace(temp, target)
    if target != path:
        path.unlink()
    return target


def progress(status: dict) -> None:
    total = status.get("total_bytes") or status.get("total_bytes_estimate")
    if status.get("status") == "downloading" and total:
        say(progress=100 * status.get("downloaded_bytes", 0) / total)


def download(ydl_class, opts: dict, spec: dict) -> Path:
    url, mode, height, index = spec["url"], spec["mode"], spec["height"], spec["index"]
    scratch = Path(spec["scratch"])
    with ydl_class(opts) as ydl:
        info = look_up(ydl, url)
        if "threads" not in info:
            info = resolve(ydl, info)
        title = safe_name(info.get("title"))
        say(title=title)
        site = re.sub(r"[^A-Za-z0-9]+", "-", info.get("extractor_key") or "site").strip("-")
        folder = Path(spec["root"]) / "atalho" / (site.lower() or "site")
        folder.mkdir(parents=True, exist_ok=True)
        ident = re.sub(r"[^A-Za-z0-9_-]+", "", str(info.get("id") or ""))[:40] or spec["tag"]
        variant = f" {index}" if index else ""
        variant += " audio" if mode == "audio" else f" {height}p" if mode == "video" else ""
        stem = f"{title.encode()[:150].decode('utf-8', 'ignore')} [{ident}]{variant}"

        direct = None  # an address known to hold the media itself
        if media := info.get("threads"):
            if (index or 1) > len(media):
                raise ValueError("o post mudou: compartilhe o link de novo")
            direct = media[(index or 1) - 1]["url"]
        else:
            entries = dict(enumerate(info.get("entries") or [], 1))
            one = entries.get(index) if index else info
            if one is None:
                raise ValueError("o post mudou: compartilhe o link de novo")
            if mode == "image":
                direct = picture(info, one) or image_url(one)
                if not direct:
                    raise ValueError("não achei a imagem")

        if mode == "image":
            source, target = scratch / "origem", folder / f"{stem}.jpg"
            fetch(ydl, direct, source, 50 << 20)
            # JPEG opens in every version of Photos; Instagram mostly serves WebP.
            run(
                "ffmpeg", "-v", "error", "-y", "-i", str(source),
                "-frames:v", "1", "-q:v", "2", str(target),
            )  # fmt: skip
            check_media(target)
            return target
        if direct:
            source = scratch / "origem.mp4"
            fetch(ydl, direct, source)
            check_media(source)
            if mode == "audio":
                target = folder / f"{stem}.m4a"
                run("ffmpeg", "-v", "error", "-y", "-i", str(source), "-vn", "-c:a", "aac",
                    str(target))  # fmt: skip
                return target
            target = folder / f"{stem}.mp4"
            shutil.move(source, target)
            return to_h264(target)

    literal = str(folder / stem).replace("%", "%%")
    more = {"outtmpl": {"default": f"{literal}.%(ext)s"}, "progress_hooks": [progress]}
    if index:
        more |= {"noplaylist": False, "playlist_items": str(index)}
    if mode == "audio":
        more |= {
            "format": "ba[ext=m4a]/ba/b",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
        }
    else:
        # Resolution first, codec second (H.264 and AAC are what Photos takes).
        more |= {
            "format": "bv*+ba/b",
            "merge_output_format": "mp4",
            "format_sort": [f"res:{height}", "vcodec:h264", "acodec:aac"],
        }
    with ydl_class({**opts, **more}) as ydl:
        # The resolutions must be filled in before yt-dlp picks the format.
        info = ydl.extract_info(url, download=False, process=False)
        ydl.process_ie_result(fill_heights(info), download=True)
    wanted = (".m4a",) if mode == "audio" else (".mp4", ".mkv", ".webm", ".mov")
    files = [p for p in folder.iterdir() if p.stem == stem and p.suffix in wanted]
    if not files:
        raise ValueError("o site não entregou um arquivo de mídia")
    path = max(files, key=lambda p: p.stat().st_mtime)
    check_media(path)
    return path if mode == "audio" else to_h264(path)


def main(argv: list[str]) -> int:
    import yt_dlp

    spec = json.loads(Path(argv[0]).read_text("utf-8"))
    try:
        opts = yt_dlp.parse_options(argv[1:]).ydl_opts
        opts |= {
            "ignoreerrors": False,
            "noplaylist": True,
            "concurrent_fragment_downloads": 8,
            "noprogress": True,
        }
        if spec["do"] == "look":
            flat = {"extract_flat": "in_playlist", "ignore_no_formats_error": True}
            with yt_dlp.YoutubeDL({**opts, **flat}) as ydl:
                info = look_up(ydl, spec["url"])
                if "threads" not in info:
                    info = resolve(ydl, info)
                say(choices=choices(info))
        else:
            say(file=str(download(yt_dlp.YoutubeDL, opts, spec)))
    except Exception as error:  # yt-dlp raises all sorts
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).removeprefix("ERROR: ")
        say(error=message[:300])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
