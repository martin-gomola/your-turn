"""Loopback-only Your Turn server: an inbox of agent chats (Codex, Claude Code, Cursor) and a per-turn summary of each."""

from __future__ import annotations

import asyncio
import hashlib
from html import escape
import json
import os
import secrets
import shlex
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from yourturn import __version__
from yourturn.config import DEFAULT_HISTORY_DAYS, LAUNCHER_ICONS, Shortcut, load_launcher
from yourturn.engine import SessionHub
from yourturn.model import UUID, Harness, SessionKey
from yourturn.state import InboxState

LOOPBACK_HOSTS = ["127.0.0.1", "localhost", "[::1]"]
POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; manifest-src 'self'; "
    "frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)
ASSET_TYPES = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml", ".webp": "image/webp", ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/manifest+json"}


def write_launch_script(folder: Path, shortcut: Shortcut) -> Path:
    """A `.command` file Terminal runs in a new window: every argument shell-quoted, so the file never splices text
    into a shell line. Rewritten on each launch from the loaded config, readable and runnable only by its owner."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{shortcut.key}.command"
    lines = ["#!/bin/zsh -l", f"# Your Turn launcher: {shortcut.label}"]
    if shortcut.cwd:
        lines.append(f"cd {shlex.quote(shortcut.cwd)} || exit 1")
    lines.append(shlex.join(shortcut.command))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _static(name: str) -> str:
    return files("yourturn").joinpath("static", name).read_text(encoding="utf-8")


# Event streams never end on their own, so uvicorn would wait for them forever on shutdown: the process
# would linger, keep pages saying "Live" and hold the port. Close open streams after this many seconds.
SHUTDOWN_SECONDS = 2


def create_app(
    codex_home: Path, poll_seconds: float = POLL_SECONDS, should_stop: Callable[[], bool] = lambda: False,
    history_days: int = DEFAULT_HISTORY_DAYS, claude_home: Path | None = None,
    cursor_home: Path | None = None, cursor_user_dir: Path | None = None, state_path: Path | None = None,
    phone_token: str | None = None, lan_hosts: tuple[str, ...] = (),
    instance_id: str | None = None, shutdown_token: str | None = None,
    request_shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    """`phone_token` with `lan_hosts`: also answer on those LAN addresses, but only to a client that shows the token."""
    app = FastAPI(title="Your Turn", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[*LOOPBACK_HOSTS, *lan_hosts])
    origins = {"127.0.0.1", "localhost", "::1", *lan_hosts}
    hub = SessionHub.for_codex_home(codex_home, claude_home=claude_home, cursor_home=cursor_home, cursor_user_dir=cursor_user_dir)
    state = InboxState(state_path) if state_path else InboxState()
    # One file defines every launcher tile (apps, commands, settings); see load_launcher.
    launcher = load_launcher(state.path.parent / "launcher.toml")
    shortcuts = {shortcut.key: shortcut for shortcut in launcher if shortcut and not shortcut.settings}
    launcher_scripts = state.path.parent / "launcher"
    launcher_cards = []
    for shortcut in launcher:
        if shortcut:
            label = shortcut.label
            action = "data-open-settings" if shortcut.settings else f'data-open-app="{shortcut.key}"'
            accessible = ("Open Your Turn settings" if shortcut.settings
                          else f"{label}: run in Terminal on this Mac" if shortcut.command else f"Open {label} on this Mac")
            # data-icon carries the brand tint (Codex green, Claude orange), whichever slot the file puts it in.
            launcher_cards.append(f'<button class="deck-launch-card" type="button" {action} data-icon="{shortcut.icon}" aria-label="{escape(accessible, quote=True)}">'
                                  f'<svg aria-hidden="true"><use href="#{LAUNCHER_ICONS[shortcut.icon]}"/></svg><span>{escape(label)}</span></button>')
        else:
            launcher_cards.append('<div class="deck-launch-card deck-launch-placeholder" aria-hidden="true">'
                                  '<span class="deck-launch-placeholder-mark">+</span><span>Empty</span></div>')
    launcher_pages = "".join(f'<div class="deck-launch-grid deck-launch-page" {"inert" if page else ""} role="group" aria-label="Shortcuts page {page + 1} of 2">'
                             + "".join(launcher_cards[page * 8:(page + 1) * 8]) + '</div>' for page in range(2))

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = PAGE_POLICY
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Chat data is never stored; pages and shipped files revalidate instead, so switching views stays fast and
        # the browser can keep the previous page in memory for Back.
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    if phone_token:
        @app.middleware("http")
        async def phone_gate(request: Request, call_next: Any) -> Response:
            """Loopback and `/assets/` pass; a LAN client needs the token from the QR (`?t=`) once, then its cookie.

            `/assets/` holds only shipped files, and Chrome's installer fetches the manifest icons without the cookie.
            """
            if request.client and request.client.host in ("127.0.0.1", "::1") or request.url.path.startswith("/assets/"):
                return await call_next(request)
            offered = request.query_params.get("t")
            if not secrets.compare_digest(offered or request.cookies.get("yt", ""), phone_token):
                return Response("Scan the QR code that `your-turn serve --phone` prints.", status_code=403)
            response: Response = await call_next(request)
            if offered:
                response.set_cookie("yt", phone_token, max_age=400 * 86400, httponly=True, samesite="lax")
            return response

    served = {Harness(adapter.name) for adapter in hub.adapters}

    def checked(thread: str) -> SessionKey:
        """Resolve `<harness>:<uuid>` or a bare `<uuid>` (Codex, same rule as `SessionHub.detail`) to a session key.

        Malformed ids -> 400; a well-formed key for a harness with no session source -> 404.
        """
        try:
            key = SessionKey.parse(thread)
        except ValueError:
            raise HTTPException(status_code=400, detail="thread must be a session key or Codex thread id") from None
        if key.harness not in served:
            raise HTTPException(status_code=404, detail="no session source for this harness")
        # Codex thread ids, Claude Code session ids and Cursor composer ids are all UUIDs.
        if not UUID.match(key.native_id):
            raise HTTPException(status_code=400, detail="thread must be a session key or Codex thread id")
        return key

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"app": "your-turn", "version": __version__, "pid": os.getpid(), "instance": instance_id}

    if shutdown_token and request_shutdown:
        @app.post("/api/shutdown", status_code=204)
        async def shutdown(request: Request) -> None:
            if (not request.client or request.client.host not in ("127.0.0.1", "::1")
                    or not secrets.compare_digest(request.headers.get("X-Your-Turn-Token", "").encode(), shutdown_token.encode())):
                raise HTTPException(status_code=403)
            request_shutdown()

    @app.get("/board", response_class=HTMLResponse)
    @app.get("/deck", response_class=HTMLResponse)
    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        page = (_static("index.html").replace("{{APP_VERSION}}", __version__)
                .replace("{{HISTORY_DAYS}}", str(history_days))
                .replace("{{LAUNCHER_PAGES}}", launcher_pages)
                .replace("{{APP_LAUNCH_AVAILABLE}}", str(sys.platform == "darwin").lower()))
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/fullscreen", response_class=HTMLResponse)
    def fullscreen() -> HTMLResponse:
        return HTMLResponse(_static("fullscreen.html"), headers={"Cache-Control": "no-cache"})

    @app.get("/assets/{name}")
    def asset(name: str, request: Request) -> Response:
        media_type = ASSET_TYPES.get(Path(name).suffix)
        if media_type is None or name not in {entry.name for entry in files("yourturn").joinpath("static").iterdir()}:
            raise HTTPException(status_code=404)
        body = files("yourturn").joinpath("static", name).read_bytes()
        # Revalidated on every load (an update or a local edit shows at once), answered 304 when unchanged.
        tag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
        headers = {"Cache-Control": "no-cache", "ETag": tag}
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers=headers)
        return Response(body, media_type=media_type, headers=headers)

    @app.get("/api/inbox")
    def inbox() -> list[dict[str, Any]]:
        return hub.inbox_dicts(history_days)

    @app.get("/api/threads/{thread}")
    def thread_state(thread: str) -> dict[str, Any]:
        data = hub.detail_dict(checked(thread))
        if data is None:
            raise HTTPException(status_code=404, detail="no session file for this thread")
        return data

    def from_this_page(request: Request) -> None:
        """JSON from this page only: a cross-site form cannot send JSON, and a cross-site fetch carries its Origin."""
        origin = request.headers.get("origin")
        if not request.headers.get("content-type", "").startswith("application/json") or (
                origin and urlsplit(origin).hostname not in origins):
            raise HTTPException(status_code=403)

    @app.post("/api/open/{thread}", status_code=204)
    async def open_on_host(thread: str, request: Request) -> None:
        """Open the chat in its app on this computer: only the chat's own link, never a URL the page sends.

        Every browser uses it: a phone has no such app, and embedded browsers drop custom-scheme links.
        """
        from_this_page(request)
        key = checked(thread)
        data = await asyncio.to_thread(hub.detail_dict, key)
        if data is None:
            raise HTTPException(status_code=404, detail="no session file for this thread")
        uri = f"codex://threads/{key.native_id}" if key.harness == Harness.CODEX else (data.get("handoff") or {}).get("open_uri")
        if not uri:
            raise HTTPException(status_code=404, detail="this chat has no app link")
        try:
            await asyncio.to_thread(subprocess.run, ["open" if sys.platform == "darwin" else "xdg-open", uri],
                                    check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(status_code=502, detail="could not open the app on this computer") from None

    @app.post("/api/open-app/{app}", status_code=204)
    async def open_app(app: str, request: Request) -> None:
        """Resolve a configured slot key; the browser never supplies an app name, command or folder."""
        from_this_page(request)
        shortcut = shortcuts.get(app)
        if shortcut is None:
            raise HTTPException(status_code=404, detail="unknown shortcut")
        if sys.platform != "darwin":
            raise HTTPException(status_code=501, detail="app shortcuts are available on macOS")
        args = ["open", "-a", "Terminal", str(write_launch_script(launcher_scripts, shortcut))] if shortcut.command else ["open", "-a", shortcut.app]
        try:
            await asyncio.to_thread(subprocess.run, args, check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise HTTPException(status_code=502, detail="could not open the shortcut on this Mac") from None

    @app.post("/api/state", status_code=204)
    async def write_state(request: Request) -> None:
        """Mark results seen or reminders dismissed for every browser; streams push the change to the others."""
        from_this_page(request)
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400) from None

        def entries(name: str, nullable: bool) -> dict[str, Any]:
            values = body.get(name) or {} if isinstance(body, dict) else None
            if not isinstance(values, dict) or not all(isinstance(v, str) or (nullable and v is None) for v in values.values()):
                raise HTTPException(status_code=400, detail=f"{name} must map chat keys to strings")
            return {str(checked(key)): value for key, value in values.items()}

        seen, dismissed = entries("seen", False), entries("dismissed", True)
        stamps = body.get("dismissed_at", {})
        if not isinstance(stamps, dict) or not all(type(v) is int and 0 <= v <= 2**53 - 1 for v in stamps.values()):
            raise HTTPException(status_code=400, detail="dismissed_at must map chat keys to timestamps")
        stamps = {str(checked(key)): value for key, value in stamps.items()}
        if not stamps.keys() <= dismissed.keys():
            raise HTTPException(status_code=400, detail="timestamps require a matching dismissal or restore")
        keep = {row["key"] for row in await asyncio.to_thread(hub.inbox_dicts, history_days)}
        await asyncio.to_thread(state.update, seen, dismissed, keep, stamps)

    @app.get("/api/stream")
    async def stream(request: Request, thread: str | None = None) -> StreamingResponse:
        key: SessionKey | None = checked(thread) if thread else None

        def current(last: str | None) -> tuple[str, Any]:
            """Blocking file reads; called off the event loop so one large chat cannot stall every stream."""
            if key is not None:
                data = hub.detail_dict(key)
                return (f"{data['version']}:{data['quiet']}" if data else "missing"), data
            if last is None:
                # Warm the entry cache so the first marker already knows which chats are quiet.
                hub.inbox_dicts(history_days)
            marker = hub.inbox_fingerprint(history_days)
            return marker, hub.inbox_dicts(history_days) if marker != last else None

        def next_batch(batches: Any) -> tuple[list[dict[str, Any]], int, int] | None:
            try:
                return next(batches)
            except StopIteration:
                return None

        async def events() -> AsyncIterator[str]:
            last, idle, shared = None, 0.0, -1
            while not should_stop() and not await request.is_disconnected():
                if state.version != shared:
                    shared = state.version
                    yield f"event: state\ndata: {json.dumps(state.snapshot())}\n\n"
                if key is None and last is None:
                    batches = iter(hub.inbox_batches(history_days))
                    while batch := await asyncio.to_thread(next_batch, batches):
                        rows, scanned, total = batch
                        yield f"event: inbox-progress\ndata: {json.dumps({'chats': rows, 'scanned': scanned, 'total': total})}\n\n"
                marker, data = await asyncio.to_thread(current, last)
                if marker != last:
                    last, idle = marker, 0.0
                    yield f"event: {'thread' if thread else 'inbox'}\ndata: {json.dumps(data)}\n\n"
                elif idle >= HEARTBEAT_SECONDS:
                    idle = 0.0
                    yield ": heartbeat\n\n"
                await asyncio.sleep(poll_seconds)
                idle += poll_seconds

        return StreamingResponse(events(), media_type="text/event-stream")

    return app
