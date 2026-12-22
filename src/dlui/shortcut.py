"""The protocol of the iPhone shortcut "Baixador pessoal", under /api/shortcut (with an API
token, ``Authorization: Bearer``):

- ``POST /api/shortcut`` (a form: ``text``, what was shared; ``opt``, the shortcut's switches)
  looks the link up and answers a menu; nothing is downloaded.
- ``GET /api/shortcut/wait/{token}`` queues the item chosen and says ``wait``, ``ok`` or
  ``erro``.
- ``GET /api/shortcut/get/{token}`` sends its file.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import secrets
import shutil
import socket
import time
from dataclasses import dataclass, replace
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

from dlui import safefs, sandbox
from dlui.api import Opened, Svc, resolve_proxy_id
from dlui.downloaders.shortcut_run import NOTE
from dlui.queue import JobError
from dlui.runner import run_process
from dlui.services import Services
from dlui.store import CANCELLED, COMPLETED, FAILED

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/shortcut", include_in_schema=False)

TOOL = "shortcut"
TTL = 3600.0  # how long a download link lasts, in seconds
POLL = 20.0  # how long a status question waits before answering "wait"
LOOK_UP = 55.0  # the shortcut gives up after about a minute without an answer
TRIES = 2  # failed runs after which the shortcut is told, rather than kept waiting
COOKIES = "cookies.txt"  # in /config/cookies, used where it's there
DONE = {
    "done_ask": "Pronto!",
    "done_photos": "Abrir Fotos",
    "done_files": "Abrir Arquivos",
    "done_close": "Fechar",
}


@dataclass
class Ticket:
    """One item the shortcut may download."""

    url: str
    mode: str
    height: int
    index: int
    at: float
    job_id: str | None = None


tickets: dict[str, Ticket] = {}
_lock = asyncio.Lock()


def message(text: str) -> dict[str, Any]:
    return {"ask": text, "auto": ["Aviso"], "items": {"Aviso": {"alert": text}}, **DONE}


def enabled(options: dict[str, Any], name: str) -> bool:
    return str(options.get(name, True)).strip().lower() not in ("0", "false", "no", "não", "nao")


def is_public(url: str) -> bool:
    """Refuse the local network's addresses (the jail does too; this says so at once)."""
    try:
        host = urlsplit(url).hostname
        found = socket.getaddrinfo(host, None) if host else []
    except (OSError, ValueError, UnicodeError):
        return False
    return bool(found) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in found)


def parse_form(content_type: str, body: bytes) -> dict[str, str]:
    if content_type.startswith("multipart/"):
        head = b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n"
        parsed = BytesParser(policy=HTTP).parsebytes(head + body)
        return {
            str(p.get_param("name", header="content-disposition")): p.get_payload(
                decode=True
            ).decode("utf-8", "replace")
            for p in parsed.iter_parts()
        }
    return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}


async def look_up(svc: Services, url: str) -> dict[str, Any]:
    """The menu's choices for ``url``: shortcut_run's, in the jail, as a job of it would run."""
    tool = svc.registry.get(TOOL)
    proxy_id = await resolve_proxy_id(svc, None)
    cookies = COOKIES if (svc.settings.cookies_dir / COOKIES).is_file() else None
    job = svc.manager.make_job(url, TOOL, tool, None, proxy_id, cookies)
    _, ctx = await svc.manager._context(job)
    found: dict[str, Any] = {}

    async def on_line(line: str, stream: str) -> None:
        if line.startswith(NOTE):
            found.update(json.loads(line[len(NOTE) :]))

    cancel = asyncio.Event()
    timer = asyncio.get_running_loop().call_later(LOOK_UP, cancel.set)
    try:
        # Public addresses only, even where the link's own name resolves to a local one
        if not ctx.proxy:
            ctx = replace(ctx, reach=(await sandbox.pinned(None))[1])
        await run_process(
            tool.command({"do": "look", "url": url}, ctx),
            cwd=ctx.job_dir,
            env=svc.manager._env(ctx),
            on_line=on_line,
            cancel=cancel,
            jail=sandbox.tools_jail(ctx, "the shortcut's lookup"),
        )
    finally:
        timer.cancel()
        await asyncio.to_thread(shutil.rmtree, ctx.job_dir, True)
    if "choices" not in found:
        why = "o site demorou demais" if cancel.is_set() else found.get("error")
        raise JobError(why or "erro desconhecido (veja o log do servidor)")
    return found["choices"]


def ticket_for(url: str, mode: str, height: int, index: int) -> str:
    """The same request gets the same link (and its file) for an hour."""
    now = time.monotonic()
    for token, ticket in list(tickets.items()):
        if now - ticket.at > TTL:
            del tickets[token]
    for token, ticket in tickets.items():
        if (ticket.url, ticket.mode, ticket.height, ticket.index) == (url, mode, height, index):
            ticket.at = now
            return token
    token = secrets.token_urlsafe(24)
    tickets[token] = Ticket(url, mode, height, index, now)
    return token


async def answer(svc: Services, fields: dict[str, str], base: str) -> dict[str, Any]:
    try:
        options = json.loads(fields.get("opt") or "{}")
    except ValueError:
        options = {}
    if not isinstance(options, dict):
        options = {}
    text = fields.get("text", "")
    match = re.search(r"https?://\S+", text)
    if not match:
        if text.strip():
            return message("Não encontrei um link nesse texto.")
        label = "Colar um link"
        reply = {"ask": "Nenhum link recebido", "items": {label: {"prompt": "Cole o link"}}, **DONE}
        # "auto" makes the shortcut use the clipboard without asking.
        reply["list" if enabled(options, "show_menu") else "auto"] = [label]
        return reply
    url = match[0]
    if not await asyncio.to_thread(is_public, url):
        return message("Endereço inválido ou não permitido.")
    try:
        found = await look_up(svc, url)
    except Exception as error:  # whatever it is, the phone is told
        log.warning("shortcut: couldn't read a link: %s", error)
        return message(f"Não consegui ler esse link: {str(error)[:300]}")

    title, items = found["title"], {}
    for choice in found["items"]:
        mode, index = choice["mode"], choice["index"]
        ext = {"image": "jpg", "audio": "m4a"}.get(mode, "mp4")
        token = ticket_for(url, mode, choice["height"], index)
        entry = {
            "name": f"{title}{f' {index}' if index else ''}.{ext}",
            "get": f"{base}/get/{token}",
            "wait": f"{base}/wait/{token}",
        }
        if mode == "audio":
            entry["to_files"] = True
        items[choice["label"]] = entry
    reply = {"ask": title, "items": items, **DONE}
    labels = list(items)
    if enabled(options, "ask_format"):
        reply["multi" if found["multi"] else "list"] = labels
    else:
        reply["auto"] = labels if found["multi"] else labels[:1]
    return reply


@router.post("")
async def post(request: Request, svc: Svc) -> dict[str, Any]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 65536:
            return message("Texto grande demais.")
    fields = parse_form(request.headers.get("content-type", ""), body)
    base = f"{str(request.base_url).rstrip('/')}/api/shortcut"
    return await answer(svc, fields, base)


def saved_file(svc: Services, files: list[str]) -> Path | None:
    for name in reversed(files):
        path = Path(name)
        path = path if path.is_absolute() else svc.settings.download_dir / path
        if safefs.is_file(path, svc.settings.download_dir):
            return path
    return None


async def state(svc: Services, ticket: Ticket, start: bool) -> tuple[str, Path | None]:
    """("ok", its file), ("wait", None) or ("erro", None); queues it first, if ``start``."""
    async with _lock:
        job = None
        if ticket.job_id:
            with contextlib.suppress(JobError):
                job = await svc.manager.get_job(ticket.job_id)
            if job and job.status == COMPLETED:
                if path := await asyncio.to_thread(saved_file, svc, job.files):
                    return "ok", path
                job = None  # its file was deleted since
        if job is None:
            if not start:
                return "erro", None
            tool = svc.registry.get(TOOL)
            proxy_id = await resolve_proxy_id(svc, None)
            cookies = COOKIES if (svc.settings.cookies_dir / COOKIES).is_file() else None
            options = {"mode": ticket.mode, "height": str(ticket.height),
                       "index": str(ticket.index)}  # fmt: skip
            job = svc.manager.make_job(ticket.url, TOOL, tool, options, proxy_id, cookies)
            try:
                await svc.manager.add_jobs([job])
            except JobError:  # queued already (from before a restart of this hour's links)
                same = [
                    j
                    for j in await svc.manager.list_jobs()
                    if j.tool == TOOL and j.url == ticket.url and j.options == job.options
                    and j.status not in (COMPLETED, FAILED, CANCELLED)
                ]  # fmt: skip
                if not same:
                    return "erro", None
                job = same[0]
            ticket.job_id = job.id
    failed = job.status in (FAILED, CANCELLED) or (job.error and job.attempts >= TRIES)
    return ("erro" if failed else "wait"), None


@router.get("/wait/{token}")
async def wait(token: str, svc: Svc) -> PlainTextResponse:
    word = "erro"
    if (ticket := tickets.get(token)) and time.monotonic() - ticket.at <= TTL:
        until = time.monotonic() + POLL
        start = True
        while True:
            word, _ = await state(svc, ticket, start)
            start = False  # one question queues it once: a removed job isn't added again
            ticket.at = time.monotonic()
            if word != "wait" or time.monotonic() >= until:
                break
            await asyncio.sleep(0.5)
    return PlainTextResponse(word)


async def _cut() -> Any:
    raise ConnectionAbortedError("nothing to send")
    yield b""  # pragma: no cover


@router.get("/get/{token}")
async def get(token: str, request: Request, svc: Svc) -> Response:
    path = None
    if (ticket := tickets.get(token)) and time.monotonic() - ticket.at <= TTL:
        _, path = await state(svc, ticket, start=False)
    if path is None:
        # A broken answer: the shortcut reports an error, rather than saving one as the video.
        return StreamingResponse(_cut(), headers={"Content-Length": "1"})
    fd, info, _ = await asyncio.to_thread(safefs.served, path, svc.settings.download_dir)
    kind = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".m4a": "audio/mp4"}.get(path.suffix)
    return Opened(
        fd,
        info,
        media_type=kind or "application/octet-stream",
        filename=path.name,
    )
