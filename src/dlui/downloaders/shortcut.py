"""The iOS shortcut's downloads, as jobs of the queue (shortcut_run does the work). Added by
``dlui.shortcut`` only: Auto never picks it."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from dlui import safefs
from dlui.downloaders.base import JobState, RunContext
from dlui.downloaders.shortcut_run import NOTE
from dlui.downloaders.ytdlp import YtDlp
from dlui.options import OptionSpec

_RUN = Path(__file__).with_name("shortcut_run.py")


class Shortcut(YtDlp):
    id = "shortcut"
    name = "Atalho"
    description = "Vídeos, áudios e fotos para o atalho do iPhone (H.264 e JPEG)"
    options = (
        OptionSpec(
            "mode",
            "Tipo",
            "select",
            "video",
            (("video", "Vídeo"), ("audio", "Só o áudio"), ("image", "Foto")),
        ),
        OptionSpec("height", "Resolução máxima", "text", "1080", pattern=r"\d{1,4}"),
        OptionSpec("index", "Item", "text", "0", pattern=r"\d{1,2}", advanced=True),
    )
    retired = {}
    sized_by = frozenset()
    can_list = False
    quick_title = False

    def plugin_entries(self, config_dir: Path) -> dict[str, Path]:
        return {}  # yt-dlp's (plugins_of), which are listed as its own

    def score(self, url: str) -> int:
        return 0

    def knows_site(self, url: str) -> bool:
        return False

    def variant(self, options: dict[str, Any]) -> str:
        return f"{options.get('mode')} {options.get('height')} {options.get('index')}"

    def command(self, spec: dict[str, Any], ctx: RunContext) -> list[str]:
        """shortcut_run, to do what ``spec`` says, with yt-dlp set up as this job's is."""
        path = ctx.job_dir / f"shortcut-{spec['do']}.json"
        safefs.write(path, ctx.job_dir, json.dumps(spec, ensure_ascii=False))
        # _shared's options (proxy, cookies, plugins), without the yt-dlp it starts with
        shared = self._shared({"quality": "best"}, ctx, quality=False)[1:]
        return [sys.executable or "python3", "-I", str(_RUN), str(path), *shared]

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        spec = {
            "do": "get",
            "url": url,
            "mode": options["mode"],
            "height": int(options["height"]),
            "index": int(options["index"]),
            "root": str(ctx.download_dir),
            "scratch": str(ctx.job_dir),
            "tag": hashlib.sha256(url.encode()).hexdigest()[:12],
        }
        return self.command(spec, ctx)

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if not line.startswith(NOTE):
            return None
        try:
            note = json.loads(line[len(NOTE) :])
        except ValueError:
            return None
        if "progress" in note:
            state.set_progress(note["progress"])
            return True
        if "title" in note:
            state.set_title(note["title"])
        if "stage" in note:
            state.update(stage=note["stage"])
            state.set_progress(None)
        if "file" in note:
            state.add_file(note["file"])
            state.set_progress(100)
        if "error" in note:
            state.add_error(note["error"])
        return None
