from __future__ import annotations

import json
import re
import time
from importlib.resources import files
from pathlib import Path

import pytest
from conftest import OTHER, SUBAGENT, THREAD, command, edit, event, item, meta, write_rollout
from fastapi.testclient import TestClient

from yourturn.app import create_app
from yourturn.engine import SessionHub
from yourturn.heuristics import QUIET_SECONDS


def client(codex_home: Path) -> TestClient:
    return TestClient(create_app(codex_home), base_url="http://127.0.0.1")


def test_inbox_shows_loading_until_the_first_chat_snapshot(codex_home: Path) -> None:
    page = client(codex_home).get("/").text

    assert '<p class="empty card" id="inbox-loading" role="status">Loading chats…</p>' in page


def test_board_serves_the_app_page_with_its_view_and_rail_entry(codex_home: Path) -> None:
    response = client(codex_home).get("/board")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert 'id="board-view"' in response.text and 'id="nav-board"' in response.text


def test_launcher_renders_two_pages_and_escapes_configured_names(codex_home: Path, tmp_path: Path) -> None:
    (tmp_path / "launcher.toml").write_text(
        '[[shortcut]]\nslot = 5\nlabel = "Ghostty & Tools"\napp = "Ghostty"\n'
        '[[shortcut]]\nslot = 9\nlabel = "Restart"\ncommand = ["make", "restart"]\n')
    app = TestClient(create_app(codex_home, state_path=tmp_path / "state.json"), base_url="http://127.0.0.1")
    page = app.get("/deck").text
    assert page.count('class="deck-launch-grid deck-launch-page"') == 2
    assert page.count('class="deck-launch-card deck-launch-placeholder"') == 14
    assert 'data-open-app="slot-5" data-icon="app" aria-label="Open Ghostty &amp; Tools on this Mac"' in page
    assert 'data-open-app="slot-9" data-icon="command" aria-label="Restart: run in Terminal on this Mac"' in page
    assert '{{LAUNCHER_PAGES}}' not in page


def test_default_launcher_keeps_the_built_in_tiles(codex_home: Path, tmp_path: Path) -> None:
    page = TestClient(create_app(codex_home, state_path=tmp_path / "state.json"), base_url="http://127.0.0.1").get("/deck").text
    assert 'data-open-app="slot-1" data-icon="codex" aria-label="Open Codex on this Mac"' in page
    assert 'aria-label="Open Claude Code on this Mac"' in page
    assert 'data-open-settings data-icon="settings" aria-label="Open Your Turn settings"' in page


def test_only_configured_slots_can_launch_and_keep_origin_checks(codex_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "launcher.toml").write_text(
        '[[shortcut]]\nslot = 5\nlabel = "Ghostty"\napp = "Ghostty"\n'
        f'[[shortcut]]\nslot = 6\nlabel = "Tests"\ncommand = ["uv", "run", "pytest", "-q; rm -rf ~"]\ncwd = "{tmp_path}"\n'
        '[[shortcut]]\nslot = 7\nlabel = "Settings"\nsettings = true\n')
    calls = []
    monkeypatch.setattr("yourturn.app.sys.platform", "darwin")
    monkeypatch.setattr("yourturn.app.subprocess.run", lambda args, **kwargs: calls.append((args, kwargs)))
    app = TestClient(create_app(codex_home, state_path=tmp_path / "state.json"), base_url="http://127.0.0.1")
    assert app.post("/api/open-app/slot-5", json={}).status_code == 204
    assert calls[-1] == (["open", "-a", "Ghostty"], {"check": True, "capture_output": True, "timeout": 10})
    # A command opens a generated script in Terminal; each argument stays one quoted word.
    assert app.post("/api/open-app/slot-6", json={}).status_code == 204
    script = tmp_path / "launcher" / "slot-6.command"
    assert calls[-1][0] == ["open", "-a", "Terminal", str(script)]
    body = script.read_text()
    assert f"cd {tmp_path} || exit 1" in body or f"cd '{tmp_path}' || exit 1" in body
    assert "uv run pytest '-q; rm -rf ~'" in body
    assert script.stat().st_mode & 0o777 == 0o700
    for key in ["slot-1", "slot-7", "Ghostty", "Terminal", "command"]:
        assert app.post(f"/api/open-app/{key}", json={}).status_code == 404
    assert app.post("/api/open-app/slot-5", json={}, headers={"Origin": "https://example.com"}).status_code == 403
    assert app.post("/api/open-app/slot-5", data={}).status_code == 403
    assert len(calls) == 2
    monkeypatch.setattr("yourturn.app.sys.platform", "linux")
    assert app.post("/api/open-app/slot-5", json={}).status_code == 501
    assert len(calls) == 2


def test_inbox_lists_chats_without_subagents_or_exec_runs(codex_home: Path) -> None:
    write_rollout(codex_home, SUBAGENT, [meta(SUBAGENT, {"subagent": {"thread_spawn": {}}})])
    # `codex exec` runs are scripted, headless sessions with no chat in Codex.
    write_rollout(codex_home, OTHER, [meta(OTHER, "exec"), event("2026-10-27T10:00:00Z", {"type": "task_started"})])
    inbox = client(codex_home).get("/api/inbox").json()

    assert [(entry["id"], entry["status"], entry["title"]) for entry in inbox] == [(THREAD, "waiting", "Fix login")]


def test_needs_you_is_computed_server_side(codex_home: Path) -> None:
    done = [event("2026-10-27T10:00:00Z", {"type": "task_started"})]
    answer = {"type": "AgentMessage", "phase": "final_answer"}
    write_rollout(codex_home, OTHER, [meta(OTHER), *done,
                  item("2026-10-27T10:00:01Z", {**answer, "content": [{"text": "Outcome: Ok\nNext step: review: the diff"}]}),
                  event("2026-10-27T10:00:02Z", {"type": "task_complete"})])
    write_rollout(codex_home, SUBAGENT, [meta(SUBAGENT), *done,
                  item("2026-10-27T10:00:01Z", {**answer, "content": [{"text": "Outcome: Ok\nNext step: none"}]}),
                  event("2026-10-27T10:00:02Z", {"type": "task_complete"})])
    app = client(codex_home)

    inbox = {entry["id"]: entry["needs_you"] for entry in app.get("/api/inbox").json()}
    assert inbox == {THREAD: True, OTHER: True, SUBAGENT: False}
    assert app.get(f"/api/threads/{THREAD}").json()["needs_you"] is True
    assert app.get(f"/api/threads/{SUBAGENT}").json()["needs_you"] is False


def test_working_chat_turns_quiet_when_its_file_stops_changing(codex_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_rollout(codex_home, OTHER, [meta(OTHER), event("2026-10-27T10:00:00Z", {"type": "task_started"})])
    sessions = SessionHub.for_codex_home(codex_home)
    assert {entry["id"]: entry["quiet"] for entry in sessions.inbox_dicts()} == {THREAD: False, OTHER: False}
    before = sessions.inbox_fingerprint()

    later = time.time() + QUIET_SECONDS + 1
    monkeypatch.setattr(time, "time", lambda: later)
    assert sessions.inbox_fingerprint() != before, "turning quiet must reach the live inbox without a file write"
    assert {entry["id"]: entry["quiet"] for entry in sessions.inbox_dicts()} == {THREAD: False, OTHER: True}, "a finished chat is never quiet"
    assert sessions.detail_dict(OTHER)["quiet"] is True
    assert sessions.detail_dict(THREAD)["quiet"] is False


def test_inbox_reports_failed_and_unchecked_turns(codex_home: Path) -> None:
    start = event("2026-10-27T10:00:00Z", {"type": "task_started"})
    end = event("2026-10-27T10:00:09Z", {"type": "task_complete"})
    write_rollout(codex_home, OTHER, [meta(OTHER), start, edit("2026-10-27T10:00:01Z", "/w/repo/a.py"),
                                      command("2026-10-27T10:00:02Z", "uv run pytest", 0),
                                      edit("2026-10-27T10:00:03Z", "/w/repo/b.py"), end])
    write_rollout(codex_home, SUBAGENT, [meta(SUBAGENT), start, edit("2026-10-27T10:00:01Z", "/w/repo/a.py"),
                                         command("2026-10-27T10:00:02Z", "uv run pytest", 0), end])
    docs = "0d3e1000-0000-7000-8000-000000000004"
    write_rollout(codex_home, docs, [meta(docs), start, edit("2026-10-27T10:00:01Z", "/w/repo/docs/SYNC.md"), end])
    search = "0d3e1000-0000-7000-8000-000000000005"
    write_rollout(codex_home, search, [meta(search), start, command("2026-10-27T10:00:01Z", "uv run pytest -q", 1),
                                       command("2026-10-27T10:00:02Z", "cd /w/repo && uv run pytest -q", 0),
                                       command("2026-10-27T10:00:03Z", "rg -n pytest pyproject.toml", 1), end])
    states = {entry["id"]: entry["check_state"] for entry in client(codex_home).get("/api/inbox").json()}

    assert states == {THREAD: "failed", OTHER: "unchecked", SUBAGENT: "", docs: "", search: ""}


def test_deleted_chat_is_not_found_instead_of_an_error(codex_home: Path) -> None:
    app = client(codex_home)
    assert app.get(f"/api/threads/{THREAD}").status_code == 200
    (codex_home / "sessions/2026/10/27" / f"rollout-2026-10-27T11-03-04-{THREAD}.jsonl").unlink()

    assert app.get(f"/api/threads/{THREAD}").status_code == 404


def test_stream_sends_the_current_inbox_first(codex_home: Path) -> None:
    polls = iter([False, True])
    app = TestClient(create_app(codex_home, poll_seconds=0, should_stop=lambda: next(polls, True)), base_url="http://127.0.0.1")

    with app.stream("GET", "/api/stream") as response:
        body = response.read().decode()
    # The shared state comes first, so the first inbox already shows dismissed reminders.
    events = [block for block in body.split("\n\n") if block]
    inbox_events = [block for block in events if block.startswith("event: inbox\n")]
    assert events[0].startswith("event: state\n")
    assert any(block.startswith("event: inbox-progress\n") for block in events)
    assert inbox_events
    data = inbox_events[-1].split("\n", 1)[1]
    assert [entry["id"] for entry in json.loads(data.removeprefix("data: "))] == [THREAD]


def test_thread_state_and_bad_ids(codex_home: Path) -> None:
    app = client(codex_home)

    state = app.get(f"/api/threads/{THREAD}").json()
    assert (state["title"], state["turns"][0]["next_kind"]) == ("Fix login", "answer")
    assert app.get("/api/threads/not-a-thread").status_code == 400
    assert app.get(f"/api/threads/{OTHER}").status_code == 404
    assert app.get("/api/stream?thread=../x").status_code == 400


def test_serves_page_with_policy_and_only_loopback(codex_home: Path) -> None:
    app = client(codex_home)
    page = app.get("/")

    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    assert app.get("/assets/app.js").headers["content-type"].startswith("text/javascript")
    assert app.get("/assets/icon-alert.svg").headers["content-type"].startswith("image/svg+xml")
    assert app.get("/assets/manifest.webmanifest").json()["display"] == "standalone"
    assert "manifest-src 'self'" in page.headers["content-security-policy"]
    # The full-screen page frames the app; other sites still cannot.
    assert "frame-ancestors 'self'" in page.headers["content-security-policy"]
    shell = app.get("/fullscreen")
    assert shell.status_code == 200 and '<iframe id="app"' in shell.text
    assert all(app.get(path).status_code == 200 for path in re.findall(r'(?:src|href)="(/assets/[^"]+)"', shell.text))
    referenced = re.findall(r'(?:src|href)="(/assets/[^"]+)"', page.text)
    assert referenced and all(app.get(path).status_code == 200 for path in referenced)
    assert app.get("/assets/secrets.txt").status_code == 404
    assert app.get("/assets/index.html").status_code == 404
    assert app.get("/assets/missing.js").status_code == 404
    assert app.get("/assets/..%2Fapp.py").status_code == 404
    evil = TestClient(create_app(codex_home), base_url="http://evil.example")
    assert evil.get("/").status_code == 400


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("icon.svg", "image/svg+xml"),
        ("icon-dark.svg", "image/svg+xml"),
        ("icon-alert.svg", "image/svg+xml"),
        ("icon-dark-alert.svg", "image/svg+xml"),
        ("favicon.ico", "image/x-icon"),
        ("favicon-dark.ico", "image/x-icon"),
        ("favicon-alert.ico", "image/x-icon"),
        ("favicon-dark-alert.ico", "image/x-icon"),
        ("app-icon-light-180.png", "image/png"),
        ("app-icon-dark-180.png", "image/png"),
        ("app-icon-light-192.png", "image/png"),
        ("app-icon-dark-192.png", "image/png"),
        ("app-icon-light-512.png", "image/png"),
        ("app-icon-dark-512.png", "image/png"),
    ],
)
def test_serves_theme_aware_brand_icons(codex_home: Path, name: str, content_type: str) -> None:
    response = client(codex_home).get(f"/assets/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type


@pytest.mark.parametrize("name", ["header-light.webp", "header-dark.webp", "brand-leaf.webp"])
def test_serves_binary_artwork_without_text_decoding(codex_home: Path, name: str) -> None:
    app = client(codex_home)
    response = app.get(f"/assets/{name}")
    expected = files("yourturn").joinpath("static", name).read_bytes()
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert response.content == expected
    assert response.content[:4] == b"RIFF"
    assert response.headers["content-security-policy"].find("img-src 'self'") >= 0
    assert app.get("/assets/missing.webp").status_code == 404
    assert app.get("/assets/..%2Fheader-light.webp").status_code == 404


def test_page_footer_uses_application_version(codex_home: Path) -> None:
    from yourturn import __version__

    html = client(codex_home).get("/").text
    footer = html[html.index('<footer class="footer">'):html.index("</footer>")]
    assert f"<span>v{__version__}</span>" in footer
    assert "{{APP_VERSION}}" not in html


def test_help_uses_configured_history(codex_home: Path) -> None:
    app = TestClient(create_app(codex_home, history_days=7), base_url="http://127.0.0.1")
    html = app.get("/").text
    assert "last 7 days" in html
    assert "{{HISTORY_DAYS}}" not in html


def test_inbox_and_thread_serve_claude_next_to_codex(codex_home: Path, tmp_path: Path) -> None:
    from test_claude_adapter import SID as CLAUDE, _turn, _write

    claude_home = tmp_path / "claude"
    _write(claude_home, _turn())
    polls = iter([False, True])
    app = TestClient(create_app(codex_home, claude_home=claude_home, should_stop=lambda: next(polls, True), poll_seconds=0),
                     base_url="http://127.0.0.1")

    inbox = app.get("/api/inbox").json()
    rows = {entry["key"]: entry for entry in inbox}
    assert set(rows) == {f"codex:{THREAD}", f"claude:{CLAUDE}"}
    assert [entry["updated_at"] for entry in inbox] == sorted((entry["updated_at"] for entry in inbox), reverse=True)
    claude = rows[f"claude:{CLAUDE}"]
    assert (claude["harness"], claude["title"], claude["project"], claude["status"]) == ("claude", "Fix parser", "my-repo", "done")
    assert claude["handoff"]["resume_command"] == f"cd /work/my-repo && claude --resume {CLAUDE}"
    assert claude["handoff"]["open_uri"] == "claude://code/new?folder=%2Fwork%2Fmy-repo"
    assert rows[f"codex:{THREAD}"]["handoff"]["resume_command"] == f"codex resume {THREAD}"

    response = app.get(f"/api/threads/claude:{CLAUDE}")
    assert response.status_code == 200, response.text
    detail = response.json()
    assert (detail["key"], detail["harness"], detail["model_provider"], detail["status"]) == (
        f"claude:{CLAUDE}", "claude", "anthropic", "done")
    assert detail["turns"][-1]["outcome"] == "Fixed the bug."
    assert app.get(f"/api/threads/codex:{THREAD}").status_code == 200
    assert app.get(f"/api/threads/{THREAD}").json()["key"] == f"codex:{THREAD}"
    assert app.get("/api/threads/claude:not-a-uuid").status_code == 400
    assert app.get(f"/api/threads/cursor:{CLAUDE}").status_code == 404

    with app.stream("GET", f"/api/stream?thread=claude:{CLAUDE}") as stream:
        body = "".join(stream.iter_text())
    assert body.split("\n\n", 1)[1].startswith("event: thread\n") and f'"key": "claude:{CLAUDE}"' in body


def test_phone_mode_needs_the_token_once_then_its_cookie(codex_home: Path, tmp_path: Path) -> None:
    # TestClient's peer is "testclient", not loopback, so it stands in for the iPhone.
    app = create_app(codex_home, state_path=tmp_path / "state.json", phone_token="secret", lan_hosts=("172.20.10.2",))
    phone = TestClient(app, base_url="http://172.20.10.2")
    assert phone.get("/api/inbox").status_code == 403
    assert phone.get("/").status_code == 403
    assert phone.get("/assets/app-icon-light-512.png").status_code == 200
    assert phone.get("/?t=wrong").status_code == 403
    visit = phone.get("/?t=secret")
    # Lax, not Strict: Chrome sends no Strict cookie when the installed Android app opens from the home screen.
    assert visit.status_code == 200 and "samesite=lax" in visit.headers["set-cookie"].lower()
    assert phone.get("/api/inbox").status_code == 200  # the cookie from the QR visit
    assert phone.post("/api/state", json={}, headers={"origin": "http://172.20.10.2:8787"}).status_code == 204
    assert TestClient(phone.app, base_url="http://evil.example").get("/?t=secret").status_code == 400


def test_phone_opens_the_chat_link_on_this_computer_only(codex_home: Path, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    write_rollout(codex_home, THREAD, [meta(THREAD)])
    opened: list[list[str]] = []
    monkeypatch.setattr("yourturn.app.subprocess.run", lambda args, **_: opened.append(args))
    app = create_app(codex_home, state_path=tmp_path / "state.json", phone_token="secret", lan_hosts=("172.20.10.2",))
    phone = TestClient(app, base_url="http://172.20.10.2", cookies={"yt": "secret"})
    page = {"origin": "http://172.20.10.2:8787"}
    assert phone.post(f"/api/open/{THREAD}", json={}, headers=page).status_code == 204
    assert opened[-1][-1] == f"codex://threads/{THREAD}"  # Built from the chat, never from the request.
    assert phone.post(f"/api/open/{THREAD}", json={}, headers={"origin": "http://evil.example"}).status_code == 403
    assert phone.post(f"/api/open/{THREAD}", content="{}", headers=page).status_code == 403  # Not JSON: a form.
    assert phone.post(f"/api/open/{OTHER}", json={}, headers=page).status_code == 404
    assert TestClient(app, base_url="http://172.20.10.2").post(f"/api/open/{THREAD}", json={}).status_code == 403
    assert len(opened) == 1
    # Without phone mode the local page uses it too: embedded browsers drop custom-scheme links.
    assert client(codex_home).post(f"/api/open/{THREAD}", json={}).status_code == 204
    assert client(codex_home).post(f"/api/open/{THREAD}", json={}, headers={"origin": "http://evil.example"}).status_code == 403
    assert len(opened) == 2


def test_pages_and_assets_revalidate_but_chat_data_is_never_stored(codex_home: Path) -> None:
    app = client(codex_home)
    assert app.get("/api/inbox").headers["cache-control"] == "no-store"
    assert app.get("/deck").headers["cache-control"] == "no-cache"  # Lets Back restore the page from memory.
    first = app.get("/assets/app.js")
    assert first.headers["cache-control"] == "no-cache" and first.headers["etag"]
    again = app.get("/assets/app.js", headers={"if-none-match": first.headers["etag"]})
    assert again.status_code == 304 and not again.content
