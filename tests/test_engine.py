"""Engine (TurnFolder / SessionHub), Codex adapter, and app id-alias tests on tmp_path fixtures only."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from yourturn.app import create_app
from yourturn.engine import MAX_LOG, SessionHub, TurnFolder
from yourturn.harness.base import DECISION_TOOL, END_NOT_RECORDED, AgentMessage, CommandRun, FilesEdited, TurnEnded, TurnStarted, Usage
from yourturn.harness.codex import CodexAdapter, record_to_events
from yourturn.heuristics import QUIET_SECONDS
from yourturn.model import SessionKey, SessionRef

SID = "019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5b"
SID_B = "019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5c"
UNKNOWN = "019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5d"


def test_telemetry_counts_deltas_without_recounting_cumulative_history():
    from datetime import datetime, timezone

    folder = TurnFolder(SessionRef(harness="codex", session_id=SID))
    at = datetime(2026, 11, 4, 12, 0, 10, tzinfo=timezone.utc)
    folder.fold(Usage(ts=at, total={"total_tokens": 10000}, last={"total_tokens": 100}))
    folder.fold(Usage(ts=at, total={"total_tokens": 10250}, last={"total_tokens": 250}))
    folder.fold(Usage(ts=at, total={"total_tokens": 10250}))
    folder.fold(Usage(ts=at, total={"total_tokens": 50}, last={"total_tokens": 50}))
    assert folder.inbox_fields()["usage_minutes"] == [["2026-11-04T12:00:00Z", 400]]
    folder.fold(AgentMessage(ts=at, text="Done"))
    folder.fold(AgentMessage(ts=at, text="More"))
    assert folder.inbox_fields()["message_minutes"] == ["2026-11-04T12:00:00Z"]
    assert folder.inbox_fields()["total_tokens"] == 50


def test_worktree_removed_only_for_a_missing_worker_folder(tmp_path: Path) -> None:
    folder = TurnFolder(SessionRef(harness="codex", session_id=SID))
    for cwd, removed in [("", False), (str(tmp_path / "gone"), False), (str(tmp_path / ".delegate-code/gone"), True),
                         (str(tmp_path / ".relay/gone/src"), True), (str(tmp_path), False)]:
        folder.cwd = cwd
        assert folder.inbox_fields()["worktree_removed"] is removed, cwd
    (tmp_path / ".delegate-code/here").mkdir(parents=True)
    folder.cwd = str(tmp_path / ".delegate-code/here")
    assert folder.inbox_fields()["worktree_removed"] is False
    # Only the worktree root counts: a removed subfolder inside a live worktree is not a removed worktree.
    (tmp_path / ".relay/live").mkdir(parents=True)
    for cwd in [".delegate-code/here/tmp-sub", ".relay/live/src/gone", ".delegate-code/", ".delegate-code"]:
        folder.cwd = str(tmp_path / cwd) + ("/" if cwd.endswith("/") else "")
        assert folder.inbox_fields()["worktree_removed"] is False, cwd


def _ts(second: int) -> str:
    return f"2026-10-31T10:00:{second:02d}.000Z"


def _meta(sid: str, *, subagent: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": sid, "cwd": "/work/repo", "timestamp": _ts(0), "cli_version": "0.50.0"}
    if subagent:
        payload["source"] = {"subagent": {"parent": SID}}
    return {"timestamp": _ts(0), "type": "session_meta", "payload": payload}


def _event(second: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {"timestamp": _ts(second), "type": "event_msg", "payload": payload}


def _item(second: int, item: dict[str, Any]) -> dict[str, Any]:
    return _event(second, {"type": "item_completed", "item": item})


def _turn(start: int = 1, turn_id: str = "t1") -> list[dict[str, Any]]:
    """One complete turn: prompt, a check command, an edit, a final answer, usage, completion."""
    return [
        {"timestamp": _ts(start), "type": "turn_context", "payload": {"model": "gpt-5"}},
        _event(start, {"type": "task_started", "turn_id": turn_id}),
        _item(start + 1, {"type": "UserMessage", "content": [{"type": "text", "text": "Fix the bug"}]}),
        _item(start + 2, {"type": "CommandExecution", "command": ["bash", "-lc", "uv run pytest"], "exit_code": 0}),
        _item(start + 3, {"type": "FileChange", "changes": {"src/app.py": {}}, "status": "completed"}),
        _item(start + 4, {"type": "AgentMessage", "content": [{"type": "text", "text": "Done."}]}),
        _event(
            start + 5,
            {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}},
        ),
        _event(start + 6, {"type": "task_complete", "turn_id": turn_id}),
    ]


def _lines(records: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def _write(home: Path, sid: str, records: list[dict[str, Any]]) -> Path:
    day = home / "sessions" / "2026" / "10" / "31"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-10-31T10-00-00-{sid}.jsonl"
    path.write_text(_lines(records), encoding="utf-8")
    return path


def _events(records: list[dict[str, Any]]) -> list[Any]:
    return [event for record in records for event in record_to_events(record)]


def _ref(sid: str = SID) -> SessionRef:
    return SessionRef(harness="codex", session_id=sid)


# --- TurnFolder ----------------------------------------------------------------------------------


def test_folder_completed_turn() -> None:
    folder = TurnFolder(_ref())
    events = _events([_meta(SID), *_turn()])
    folder.fold_many(events)

    assert folder.version == len(events)
    assert folder.status == "done"
    assert folder.cwd == "/work/repo"
    assert folder.model == "gpt-5"
    turn = folder.turns[-1]
    assert turn.index == 1
    assert turn.status == "done"
    assert turn.ended_at == _ts(7)
    assert turn.prompt == "Fix the bug"
    assert turn.files == ["src/app.py"]
    assert folder.token_usage["total_tokens"] == 15
    kinds = [step.kind for step in folder.steps]
    assert kinds[0] == "turn" and kinds[-1] == "turn"
    assert {"user", "command", "edit"} <= set(kinds)
    # The turn's last agent message is promoted to its final answer.
    assert "answer" in kinds and "message" not in kinds


def test_turn_sectors_split_agent_time_and_skip_waits_on_the_user() -> None:
    from datetime import datetime, timezone

    from yourturn.harness.base import ApprovalPending

    folder = TurnFolder(_ref())
    records = [_meta(SID), *_turn()]
    records.insert(-3, _item(5, {"type": "Reasoning", "summary_text": []}))
    folder.fold_many(_events(records))
    # Prompt at 2, command at 3, edit at 4, silent reasoning at 5, answer at 5.
    assert folder.turns[-1].sectors == {"run": 1.0, "edit": 1.0, "think": 1.0}
    assert folder.turns[-1].context_end == folder.context_used

    at = lambda second: datetime(2026, 10, 31, 10, 1, second, tzinfo=timezone.utc)  # noqa: E731
    folder.fold(TurnStarted(ts=at(0), turn_id="t2"))
    folder.fold(ApprovalPending(ts=at(2), pending=True, text="Run tests?"))
    folder.fold(ApprovalPending(ts=at(40), pending=False))
    folder.fold(CommandRun(ts=at(45), command="uv run pytest", exit_code=0))
    assert folder.turns[-1].sectors == {}

    laps = folder.inbox_fields()["laps"]
    assert [lap["turn"] for lap in laps] == [1, 2]
    assert laps[0]["sectors"] == {"run": 1, "edit": 1, "think": 1} and laps[0]["status"] == "done"
    assert laps[1]["ended_at"] == ""


def test_folder_aborted_turn_is_interrupted() -> None:
    folder = TurnFolder(_ref())
    folder.fold_many(
        _events([_event(1, {"type": "task_started", "turn_id": "t1"}), _event(2, {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"})])
    )
    assert folder.status == "interrupted"
    assert folder.turns[-1].status == "interrupted"
    assert folder.steps[-1].status == "failed"


def test_folder_new_turn_closes_open_turn() -> None:
    folder = TurnFolder(_ref())
    folder.fold_many(_events([_event(1, {"type": "task_started", "turn_id": "t1"}), _event(2, {"type": "task_started", "turn_id": "t2"})]))
    assert [turn.index for turn in folder.turns] == [1, 2]
    assert folder.turns[0].status == "interrupted"
    assert folder.status == "working"


def test_folder_mid_turn_tail_creates_turn_lazily() -> None:
    folder = TurnFolder(_ref())
    folder.fold_many(_events([_item(1, {"type": "AgentMessage", "content": [{"type": "text", "text": "Working on it"}]})]))
    assert len(folder.turns) == 1 and folder.turns[0].index == 0
    assert folder.status == "working"


def test_folder_question_waits_then_user_answers() -> None:
    folder = TurnFolder(_ref())
    question = {"title": "Pick one", "options": ["a", "b"]}
    folder.fold_many(
        _events(
            [
                _event(1, {"type": "task_started", "turn_id": "t1"}),
                _item(2, {"type": "AgentMessage", "content": [{"type": "text", "text": "Which?"}], "questions": [question]}),
                _event(3, {"type": "task_complete", "turn_id": "t1"}),
            ]
        )
    )
    assert folder.status == "waiting"
    assert folder.decisions[-1].question == "Pick one"
    assert folder.decisions[-1].chosen is None
    assert folder.inbox_fields()["question"] == "Pick one"

    folder.fold_many(_events([_item(4, {"type": "UserMessage", "content": [{"type": "text", "text": "a"}]})]))
    assert folder.decisions[-1].chosen == "a"


def _codex(records: list[dict[str, Any]], root: str = "") -> TurnFolder:
    """A folder for a source with real exit codes, as the hub builds it for Codex."""
    folder = TurnFolder(_ref(), exit_codes=CodexAdapter.capabilities.exit_codes, root=root)
    folder.fold_many(_events([_meta(SID), *records]))
    return folder


def _run(second: int, command: str, exit_code: int | None, turn_id: str | None = "t1") -> dict[str, Any]:
    record = _item(second, {"type": "CommandExecution", "command": ["/bin/zsh", "-lc", command], "exit_code": exit_code})
    if turn_id:
        record["payload"]["turn_id"] = turn_id
    return record


def _edit(second: int, path: str) -> dict[str, Any]:
    return _item(second, {"type": "FileChange", "changes": {path: {}}, "status": "completed"})


def _say(second: int, text: str, phase: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"type": "AgentMessage", "content": [{"type": "text", "text": text}]}
    if phase:
        body["phase"] = phase
    return _item(second, body)


def _start(second: int, turn_id: str = "t1", policy: str | None = None) -> list[dict[str, Any]]:
    context: dict[str, Any] = {"model": "gpt-5"} | ({"approval_policy": policy} if policy else {})
    return [{"timestamp": _ts(second), "type": "turn_context", "payload": context}, _event(second, {"type": "task_started", "turn_id": turn_id})]


def _complete(second: int, turn_id: str = "t1", last: str | None = None) -> dict[str, Any]:
    return _event(second, {"type": "task_complete", "turn_id": turn_id} | ({"last_agent_message": last} if last is not None else {}))


def test_codex_check_in_a_long_compound_command_is_proven() -> None:
    command = "node --check src/app.js && git diff --check && " + "true && " * 20 + "\\\n  make test"
    folder = _codex([*_start(1), _edit(2, "/work/repo/src/app.js"), _run(3, command, 0), _complete(4)])
    turn = folder.turns[-1]
    assert [check.exit_code for check in turn.checks] == [0] and len(turn.checks[0].command) <= 120
    assert folder.inbox_fields()["check_state"] == ""


def test_codex_unprovable_check_leaves_edits_unchecked() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "uv run pytest -q || true", 0), _run(4, "pytest", None), _complete(5)])
    assert folder.turns[-1].checks == []
    assert folder.inbox_fields()["check_state"] == "unchecked"
    assert [step.detail for step in folder.steps if step.kind == "command"] == ["check result not proven"] * 2


def test_codex_unprovable_check_does_not_clear_an_edit_after_a_passing_one() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "make test", 0), _edit(4, "/work/repo/app.py"),
                     _run(5, "make test | tail -3", 0), _complete(6)])
    assert folder.turns[-1].edited_after_check is True
    assert folder.inbox_fields()["check_state"] == "unchecked"
    # The latest check after the edit was piped, so the reason names that, not the stale pass before it.
    assert folder.inbox_fields()["check_reason"] == "unproven"


def test_codex_rerun_check_replaces_its_earlier_result() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "cd /work/repo && uv run pytest -q", 1), _run(4, "uv run pytest -q", 0), _complete(5)])
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [("uv run pytest -q", 0)]
    assert folder.inbox_fields()["check_state"] == ""


def test_sources_without_exit_codes_keep_counting_checks_as_before() -> None:
    folder = TurnFolder(_ref())
    folder.fold_many(_events([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "uv run pytest -q", None, turn_id=None), _complete(4)]))
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [("uv run pytest -q", None)]
    assert folder.inbox_fields()["check_state"] == ""


def test_codex_checks_with_the_same_title_keep_their_own_results() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "printf ready\npytest tests/test_a.py", 1),
                     _run(4, "printf ready\npytest tests/test_b.py", 0), _complete(5)])
    turn = folder.turns[-1]
    assert [step.title for step in folder.steps if step.kind == "command"] == ["printf ready", "printf ready"]
    assert [(check.command, check.exit_code) for check in turn.checks] == [("pytest tests/test_a.py", 1), ("pytest tests/test_b.py", 0)]
    assert folder.inbox_fields()["check_state"] == "failed"


def test_codex_checks_sharing_their_first_120_characters_do_not_collide() -> None:
    common = "uv run pytest " + " ".join(f"tests/test_module_{n}.py" for n in range(8))
    assert len(common) > 120
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, common + " -k slow", 1), _run(4, common + " -k fast", 0), _complete(5)])
    turn = folder.turns[-1]
    assert [check.exit_code for check in turn.checks] == [1, 0]
    assert all(len(check.command) <= 120 for check in turn.checks)
    assert folder.inbox_fields()["check_state"] == "failed"


def test_codex_checks_differing_only_inside_quotes_keep_their_own_results() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, 'pytest "tests/test one.py"', 1),
                     _run(4, 'pytest "tests/test  one.py"', 0), _run(5, 'pytest "tests/test one.py"', 1), _complete(6)])
    # Two files; the rerun of the first replaces only its own result. Titles stay shortened for display.
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [
        ('pytest "tests/test one.py"', 0), ('pytest "tests/test one.py"', 1)]
    assert folder.inbox_fields()["check_state"] == "failed"


def test_codex_rerun_of_the_same_check_replaces_its_result_whatever_ran_before_it() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "pytest tests/test_a.py", 1),
                     _run(4, "printf ready\ncd /work/repo && pytest tests/test_a.py", 0), _complete(5)])
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [("pytest tests/test_a.py", 0)]
    assert folder.inbox_fields()["check_state"] == ""


def test_codex_compound_check_is_named_by_its_checks_with_one_shared_result() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "git status --short\nnode --check app.js && make test && ruff check .", 0), _complete(5)])
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [("make test && ruff check .", 0)]
    assert [step.title for step in folder.steps if step.kind == "command"] == ["git status --short"]


def test_api_keeps_the_full_command_and_check_identity_private(tmp_path: Path) -> None:
    secret = "pytest tests/test_private_marker.py"
    _write(tmp_path, SID, [_meta(SID), *_start(1), _edit(2, "/work/repo/app.py"), _run(3, "printf ready\n" + secret, 0), _complete(4)])
    hub = SessionHub.for_codex_home(tmp_path, scan_ttl=0)
    detail, rows = hub.detail_dict(SID), hub.inbox_dicts()
    assert detail is not None and detail["turns"][-1]["checks"][0]["command"] == secret
    assert set(detail["turns"][-1]["checks"][0]) == {"command", "exit_code", "at"}
    text = json.dumps([detail, rows])
    assert "full_command" not in text and "printf ready\\n" not in text and "turn_id" not in text


def test_codex_check_after_set_or_sourced_code_changes_nothing() -> None:
    for setup in ("set -n", "source /dev/stdin", ". /dev/stdin"):
        failed = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "pytest", 1), _run(4, f"{setup}; pytest", 0), _complete(5)])
        assert [(check.command, check.exit_code) for check in failed.turns[-1].checks] == [("pytest", 1)], setup
        assert failed.inbox_fields()["check_state"] == "failed"

        unchecked = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, f"{setup}; pytest", 0), _complete(4)])
        assert unchecked.turns[-1].checks == [] and unchecked.inbox_fields()["check_state"] == "unchecked", setup


def test_codex_late_command_without_turn_id_does_not_change_a_closed_turn() -> None:
    folder = TurnFolder(SessionRef(harness="codex", session_id=SID, cwd="/work/repo"), exit_codes=True)
    folder.fold_many([
        TurnStarted(ts=None, turn_id="t1"), FilesEdited(ts=None, paths=("/work/repo/app.py",)),
        TurnEnded(ts=None, turn_id="t1", reason="completed"), CommandRun(ts=None, command="make test", exit_code=0),
    ])
    assert folder.turns[-1].checks == [] and folder.inbox_fields()["check_state"] == "unchecked"
    assert folder.steps[-1].kind == "command" and folder.steps[-1].title == "make test"


def test_hub_exempts_tmp_only_under_a_confirmed_project_root(tmp_path: Path) -> None:
    repo, plain = tmp_path / "repo", tmp_path / "plain"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    plain.mkdir()
    # The repository root is found from a subfolder cwd; a folder without .git confirms nothing.
    for sid, cwd, path in ((SID, repo, repo / "tmp/probe.py"), (SID_B, repo / "src", repo / "tmp/probe.py"), (UNKNOWN, plain, plain / "tmp/probe.py")):
        records = [{"timestamp": _ts(0), "type": "session_meta", "payload": {"id": sid, "cwd": str(cwd), "timestamp": _ts(0)}},
                   *_start(1), _edit(2, str(path)), _complete(3)]
        _write(tmp_path / "codex", sid, records)
    hub = SessionHub.for_codex_home(tmp_path / "codex", scan_ttl=0)
    assert {row["id"]: row["check_state"] for row in hub.inbox_dicts()} == {SID: "", SID_B: "", UNKNOWN: "unchecked"}
    detail, rows = hub.detail_dict(SID_B), hub.inbox_dicts()
    assert detail is not None and "root" not in detail and all("root" not in row for row in rows)


def test_codex_late_command_result_does_not_change_a_closed_turn() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _say(3, "**Outcome:** Edited.\n**Next step:** none", "final_answer"),
                     _complete(4), _run(5, "make test", 2)])
    turn = folder.turns[-1]
    assert turn.checks == [] and folder.inbox_fields()["check_state"] == "unchecked"
    assert folder.steps[-1].kind == "command" and folder.steps[-1].title == "make test"


def test_codex_command_from_another_turn_does_not_count_in_the_open_one() -> None:
    folder = _codex([*_start(1, "t1"), _complete(2, "t1"), *_start(3, "t2"), _edit(4, "/work/repo/app.py"),
                     _run(5, "make test", 0, turn_id="t1"), _run(6, "uv run pytest -q", 1, turn_id="t2")])
    assert [(check.command, check.exit_code) for check in folder.turns[-1].checks] == [("uv run pytest -q", 1)]


def test_codex_final_answer_wins_over_later_commentary_and_reported_message() -> None:
    folder = _codex([*_start(1), _say(2, "**Outcome:** Fixed.\n**Next step:** none", "final_answer"),
                     _say(3, "Running one more look.", "commentary"), _complete(4, last="Something else.")])
    turn = folder.turns[-1]
    assert (turn.outcome, turn.next_kind) == ("Fixed.", "none")
    assert [step.kind for step in folder.steps].count("answer") == 1


def test_codex_completed_turn_without_final_answer_uses_reported_then_commentary() -> None:
    reported = _codex([*_start(1), _say(2, "I'll run the tests.", "commentary"), _complete(3, last="**Outcome:** All set.\n**Next step:** none")])
    assert (reported.turns[-1].outcome, reported.turns[-1].next_kind) == ("All set.", "none")

    commentary = _codex([*_start(1), _say(2, "Exploring first.", "commentary"), _say(3, "I'll run the tests.", "commentary"), _complete(4, last="")])
    turn = commentary.turns[-1]
    assert turn.outcome == "I'll run the tests." and turn.formatted is False
    assert [step.kind for step in commentary.steps if step.kind in ("answer", "message")] == ["message", "answer"]


def test_codex_reported_answer_equal_to_commentary_is_applied_once() -> None:
    text = "**Outcome:** Done.\n**Next step:** none\n**Decision:** Which cache? -> LRU (over Redis). Simpler."
    folder = _codex([*_start(1), _say(2, text, "commentary"), _complete(3, last=text)])
    assert [step.kind for step in folder.steps].count("answer") == 1
    assert [decision.chosen for decision in folder.decisions] == ["LRU"]


def test_codex_aborted_or_open_turn_gets_no_fallback_answer() -> None:
    aborted = _codex([*_start(1), _say(2, "Halfway there.", "commentary"), _event(3, {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"})])
    assert aborted.turns[-1].outcome == "" and aborted.turns[-1].status == "interrupted"

    still_open = _codex([*_start(1), _say(2, "Halfway there.", "commentary")])
    assert still_open.turns[-1].outcome == ""

    carried = _codex([*_start(1, "t1"), _say(2, "From turn one.", "commentary"), _event(3, {"type": "turn_aborted", "turn_id": "t1", "reason": "interrupted"}),
                      *_start(4, "t2"), _complete(5, "t2")])
    assert carried.turns[-1].outcome == ""


def test_codex_commentary_with_questions_still_waits() -> None:
    question = {"title": "Pick one", "options": ["a", "b"]}
    folder = _codex([*_start(1), _item(2, {"type": "AgentMessage", "phase": "commentary", "content": [{"type": "text", "text": "Which?"}],
                                            "questions": [question]}), _complete(3)])
    assert folder.status == "waiting" and folder.turns[-1].outcome == ""


def test_phaseless_turn_keeps_its_latest_message_and_commands_without_turn_ids() -> None:
    folder = TurnFolder(SessionRef(harness="claude", session_id=SID, cwd="/work/repo"))
    folder.fold_many([
        TurnStarted(ts=None, turn_id=None), AgentMessage(ts=None, text="Checking."), TurnEnded(ts=None, reason="completed"),
        FilesEdited(ts=None, paths=("/work/repo/app.py",)), CommandRun(ts=None, command="uv run pytest -q", exit_code=0),
        AgentMessage(ts=None, text="**Outcome:** Fixed.\n**Next step:** none"), TurnEnded(ts=None, reason="completed"),
    ])
    turn = folder.turns[-1]
    assert (turn.outcome, turn.next_kind) == ("Fixed.", "none")
    assert [check.exit_code for check in turn.checks] == [0] and folder.inbox_fields()["check_state"] == ""
    assert folder.inbox_fields()["approval_policy"] == ""


ANSWER = "**Outcome:** Recorded answer.\n**Next step:** review: the plan"


@pytest.mark.parametrize(("reason", "status"), [(END_NOT_RECORDED, "unknown"), ("completed", "done"), ("interrupted", "interrupted")])
def test_end_without_a_time_still_ends_the_turn(reason: str, status: str) -> None:
    folder = TurnFolder(SessionRef(harness="cursor", session_id=SID, cwd="/work/repo"))
    folder.fold_many([TurnStarted(ts=None), AgentMessage(ts=None, text=ANSWER), TurnEnded(ts=None, reason=reason)])
    assert folder.turns[0].status == status
    folder.fold_many([TurnStarted(ts=None)])
    first, second = folder.turns
    assert (first.status, first.ended_at, second.status) == (status, "", "working")
    if reason != "interrupted":
        assert (first.outcome, first.next_kind, first.next_text) == ("Recorded answer.", "review", "the plan")
    assert [step.title for step in folder.steps if step.title.startswith("Turn 1")].count("Turn 1 stopped") == (reason == "interrupted")


def test_turn_left_open_is_interrupted_by_the_next_start() -> None:
    folder = TurnFolder(SessionRef(harness="cursor", session_id=SID, cwd="/work/repo"))
    folder.fold_many([TurnStarted(ts=None), AgentMessage(ts=None, text=ANSWER), TurnStarted(ts=None)])
    assert [turn.status for turn in folder.turns] == ["interrupted", "working"]


def test_approval_policy_follows_each_turn_context() -> None:
    folder = _codex([*_start(1, "t1", policy="never"), _complete(2, "t1")])
    assert folder.inbox_fields()["approval_policy"] == "never"
    folder.fold_many(_events([*_start(3, "t2")]))
    assert folder.inbox_fields()["approval_policy"] == ""
    assert folder.to_dict()["approval_policy"] == "" and folder.inbox_fields()["status"] == "working"
    assert folder.inbox_fields()["needs_you"] is False


def test_scratch_edits_keep_a_passing_check_valid() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "make test", 0), _edit(4, "/tmp/companion/probe.cjs"),
                     _edit(5, "/work/repo/tmp/render.py"), _complete(6)], root="/work/repo")
    turn = folder.turns[-1]
    assert turn.files == ["/work/repo/app.py", "/tmp/companion/probe.cjs", "/work/repo/tmp/render.py"]
    assert turn.edited_after_check is False and folder.inbox_fields()["check_state"] == ""


def test_scratch_only_edits_need_no_check_but_a_tmp_checkout_does() -> None:
    assert _codex([*_start(1), _edit(2, "/tmp/probe.js"), _complete(3)]).inbox_fields()["check_state"] == ""
    checkout = TurnFolder(_ref(), exit_codes=True)
    checkout.fold_many(_events([{"timestamp": _ts(0), "type": "session_meta", "payload": {"id": SID, "cwd": "/tmp/checkout", "timestamp": _ts(0)}},
                                *_start(1), _edit(2, "/tmp/checkout/app.py"), _complete(3)]))
    assert checkout.inbox_fields()["check_state"] == "unchecked"


# --- CodexAdapter --------------------------------------------------------------------------------


def test_adapter_discovers_rollouts(tmp_path: Path) -> None:
    path = _write(tmp_path, SID, [_meta(SID), *_turn()])
    (tmp_path / "sessions" / "notes.jsonl").write_text("{}\n", encoding="utf-8")
    refs = list(CodexAdapter(home=tmp_path).discover())
    assert refs == [SessionRef(harness="codex", session_id=SID, path=path, cwd="/work/repo")]
    # A root pointing at the Codex home (or at sessions/ itself) finds the same files.
    assert [ref.session_id for ref in CodexAdapter().discover(tmp_path)] == [SID]
    assert [ref.session_id for ref in CodexAdapter().discover(tmp_path / "sessions")] == [SID]


def test_adapter_skips_subagents(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID)])
    _write(tmp_path, SID_B, [_meta(SID_B, subagent=True)])
    assert {ref.session_id for ref in CodexAdapter(home=tmp_path).discover()} == {SID}


def test_adapter_parses_events(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    adapter = CodexAdapter(home=tmp_path)
    (ref,) = adapter.discover()
    events = adapter.open(ref).read_new()
    names = [type(event).__name__ for event in events]
    assert names == ["Meta", "Meta", "TurnStarted", "UserMessage", "CommandRun", "FilesEdited", "AgentMessage", "Usage", "TurnEnded"]
    assert events[4].command == "uv run pytest" and events[4].exit_code == 0
    assert events[5].paths == ("src/app.py",)


def test_adapter_skips_malformed_and_waits_for_partial_lines(tmp_path: Path) -> None:
    path = _write(tmp_path, SID, [_meta(SID)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "event_msg", "payload": {"type": "task_started"\n')  # truncated JSON
        handle.write('not json at all "task_started"\n')
        handle.write('["task_started"]\n')  # valid JSON, not a record
        handle.write(json.dumps(_event(1, {"type": "task_started", "turn_id": "t1"})) + "\n")
        handle.write(json.dumps(_event(2, {"type": "task_complete", "turn_id": "t1"})))  # no newline yet
    adapter = CodexAdapter(home=tmp_path)
    (ref,) = adapter.discover()
    cursor = adapter.open(ref)
    assert [type(event).__name__ for event in cursor.read_new()] == ["Meta", "TurnStarted"]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    assert [type(event).__name__ for event in cursor.read_new()] == ["TurnEnded"]
    assert cursor.read_new() == []


def test_adapter_title_from_session_index(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID)])
    (tmp_path / "session_index.jsonl").write_text(json.dumps({"id": SID, "thread_name": "My chat"}) + "\nnot json\n", encoding="utf-8")
    adapter = CodexAdapter(home=tmp_path)
    (ref,) = adapter.discover()
    assert adapter.title(ref) == "My chat"


# --- SessionHub ----------------------------------------------------------------------------------


def _hub(home: Path) -> SessionHub:
    return SessionHub([CodexAdapter(home=home)], rescan_seconds=0.0)


def test_hub_lists_threads(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    _write(tmp_path, SID_B, [_meta(SID_B)])
    rows = {row["id"]: row for row in _hub(tmp_path).inbox_dicts()}
    assert set(rows) == {SID, SID_B}
    assert (rows[SID]["status"], rows[SID]["title"]) == ("done", "Fix the bug")


def test_hub_detail_accepts_prefixed_and_bare_ids(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    hub = _hub(tmp_path)
    prefixed = hub.detail_dict(f"codex:{SID}")
    bare = hub.detail_dict(SID)
    keyed = hub.detail_dict(SessionKey.parse(SID))
    assert prefixed is not None and prefixed == bare == keyed
    assert prefixed["key"] == f"codex:{SID}" and prefixed["steps"]
    assert prefixed["handoff"]["resume_command"] == f"codex resume {SID}"


def test_hub_unknown_or_malformed_ids_are_none(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID)])
    hub = _hub(tmp_path)
    assert hub.detail_dict(UNKNOWN) is None
    assert hub.detail_dict(f"codex:{UNKNOWN}") is None
    assert hub.detail_dict(f"claude:{SID}") is None
    assert hub.detail_dict("not-a-session") is None
    assert hub.detail_dict("bogus:123") is None


def test_hub_refresh_reads_appended_turns(tmp_path: Path) -> None:
    path = _write(tmp_path, SID, [_meta(SID), *_turn(1, "t1")])
    hub = _hub(tmp_path)
    assert len(hub.detail_dict(SID)["turns"]) == 1
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_lines(_turn(20, "t2")))
    assert len(hub.detail_dict(SID)["turns"]) == 2


# --- App -----------------------------------------------------------------------------------------


def _client(home: Path) -> TestClient:
    app = create_app(home, poll_seconds=0.01, should_stop=lambda: True)
    return TestClient(app, base_url="http://localhost")


def test_app_thread_accepts_prefixed_and_bare_ids(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    client = _client(tmp_path)
    bare = client.get(f"/api/threads/{SID}")
    prefixed = client.get(f"/api/threads/codex:{SID}")
    assert bare.status_code == 200, bare.text
    assert prefixed.status_code == 200, prefixed.text
    assert prefixed.json() == bare.json()


def test_app_thread_rejects_malformed_ids(tmp_path: Path) -> None:
    client = _client(tmp_path)
    for bad in ("garbage", "codex:garbage", "bogus:" + SID, "CODEX:" + SID):
        assert client.get(f"/api/threads/{bad}").status_code == 400, bad


def test_app_thread_unknown_is_404(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    client = _client(tmp_path)
    assert client.get(f"/api/threads/{UNKNOWN}").status_code == 404
    assert client.get(f"/api/threads/codex:{UNKNOWN}").status_code == 404
    assert client.get(f"/api/threads/claude:{SID}").status_code == 404


def test_app_stream_validates_thread_and_stops(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    client = _client(tmp_path)
    # should_stop() is already True, so each stream closes immediately instead of polling forever.
    assert client.get("/api/stream", params={"thread": f"codex:{SID}"}).status_code == 200
    assert client.get("/api/stream", params={"thread": SID}).status_code == 200
    assert client.get("/api/stream", params={"thread": "garbage"}).status_code == 400


# --- API dict parity (the JSON contract app.js reads) -------------------------------------------

OLD = "019a2b3c-4d5e-7f60-8a9b-0c1d2e3f4a5e"

INBOX_KEYS = {
    "id", "cwd", "parent_id", "started_at", "status", "updated_at", "turn_ended_at", "working_since", "outcome", "next_kind", "next_text", "next_basis",
    "question", "options", "attention_key", "check_state", "pending_tool", "approval_policy", "needs_you", "quiet",
    "project", "title", "content_available", "summary", "capabilities", "recap", "decisions", "changed_files",
    "context_used", "context_window", "git_branch", "rate_limits", "rate_limits_at", "usage_minutes", "message_minutes",
    "laps", "tool_calls", "model", "reasoning_effort", "cache_hit",
    "check_reason", "check_passed_at", "worktree_removed", "turn_count", "total_tokens",
    "output_tokens", "active_seconds",
}
DETAIL_KEYS = {
    "id", "title", "cwd", "project", "parent_id", "subagent", "started_at", "updated_at", "status",
    "context_used", "context_window", "token_usage", "last_token_usage", "token_usage_at", "model",
    "reasoning_effort", "model_provider", "git_branch", "cli_version", "activity", "pending_tool", "approval_policy",
    "attention_key", "version", "turns", "steps", "decisions", "needs_you", "quiet", "capabilities", "history_truncated",
    "content_available", "summary", "next_kind", "next_text", "next_basis",
}
TURN_KEYS = {
    "index", "started_at", "ended_at", "status", "prompt", "outcome", "recap", "next_kind", "next_text",
    "formatted", "files", "checks", "edited_after_check", "sectors", "context_end",
}
CHECK_KEYS = {"command", "exit_code", "at"}
STEP_KEYS = {"at", "kind", "title", "detail", "status", "turn"}
DECISION_KEYS = {"at", "source", "question", "options", "chosen", "reason", "turn"}
EXTRA_KEYS = {"harness", "key", "handoff"}


def _rich_records(chosen: str = "patch") -> list[dict[str, Any]]:
    """Turn 1 completes (failed then passing check, code edit, agent decision, final answer, usage);
    turn 2 asks the user a question and waits; turn 3 is aborted."""
    meta = {
        "timestamp": _ts(0),
        "type": "session_meta",
        "payload": {"id": SID, "cwd": "/work/repo", "timestamp": _ts(0), "cli_version": "0.50.0",
                    "model_provider": "openai", "git": {"branch": "main"}},
    }
    decision = {"question": "Patch or rewrite?", "options": ["patch", "rewrite"], "chosen": chosen, "reason": "Smaller diff"}
    usage = {
        "total_token_usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20, "total_tokens": 120},
        "last_token_usage": {"total_tokens": 60},
        "model_context_window": 1000,
    }
    return [
        meta,
        {"timestamp": _ts(1), "type": "turn_context", "payload": {"model": "gpt-5", "effort": "high"}},
        _event(1, {"type": "task_started", "turn_id": "t1"}),
        _item(2, {"type": "UserMessage", "content": [{"type": "text", "text": "Fix the bug"}]}),
        _item(3, {"type": "Reasoning", "summary_text": ["Reading the failing test"]}),
        _item(4, {"type": "CommandExecution", "command": ["bash", "-lc", "uv run pytest"], "exit_code": 1}),
        _item(5, {"type": "FileChange", "changes": {"src/app.py": {}}, "status": "completed"}),
        _item(6, {"type": "CommandExecution", "command": ["bash", "-lc", "uv run pytest"], "exit_code": 0}),
        _item(7, {"type": "McpToolCall", "server": "your-turn", "tool": DECISION_TOOL, "status": "completed", "arguments": decision}),
        _item(8, {"type": "AgentMessage", "phase": "final_answer",
                  "content": [{"type": "text", "text": "Outcome: Fixed the bug.\nNext step: review: the diff"}]}),
        _event(9, {"type": "token_count", "info": usage}),
        _event(10, {"type": "task_complete", "turn_id": "t1", "duration_ms": 9000}),
        _event(11, {"type": "task_started", "turn_id": "t2"}),
        _item(12, {"type": "AgentMessage", "content": [{"type": "text", "text": "One question first."}],
                   "questions": [{"title": "Ship now?", "options": ["Yes", "No"]}]}),
        _event(13, {"type": "task_complete", "turn_id": "t2"}),
        _event(14, {"type": "task_started", "turn_id": "t3"}),
        _event(15, {"type": "turn_aborted", "turn_id": "t3", "reason": "interrupted"}),
    ]


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _rich_home(home: Path) -> Path:
    """The rich chat (fresh), a quiet working chat (no writes for a while), and one outside the history window."""
    path = _write(home, SID, _rich_records())
    quiet = _write(home, SID_B, [_meta(SID_B), _event(1, {"type": "task_started", "turn_id": "t1"})])
    old = _write(home, OLD, [_meta(OLD), *_turn()])
    _age(quiet, QUIET_SECONDS + 60)
    _age(old, 1000 * 86400)
    (home / "session_index.jsonl").write_text(json.dumps({"id": SID, "thread_name": "Rich chat"}) + "\n", encoding="utf-8")
    return path


def _without_extras(data: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in data.items() if name not in EXTRA_KEYS}


def test_inbox_dict_keys_and_values(tmp_path: Path) -> None:
    _rich_home(tmp_path)
    rows = SessionHub.for_codex_home(tmp_path, scan_ttl=0).inbox_dicts()

    assert [row["id"] for row in rows] == [SID, SID_B], "newest file first; out-of-window chats are skipped"
    for row in rows:
        activity_keys = {"activity_summary", "activity_log"} if row["status"] == "working" else set()
        assert set(row) == INBOX_KEYS | EXTRA_KEYS | activity_keys
        assert (row["harness"], row["key"]) == ("codex", f"codex:{row['id']}")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["updated_at"])
        assert isinstance(row["needs_you"], bool) and isinstance(row["quiet"], bool)
        assert isinstance(row["options"], list) and isinstance(row["check_state"], str)
    rich, quiet = rows
    assert (rich["status"], rich["cwd"], rich["project"], rich["title"]) == ("interrupted", "/work/repo", "repo", "Rich chat")
    assert (rich["question"], rich["options"]) == ("Ship now?", ["Yes", "No"])
    assert (rich["turn_ended_at"], rich["next_kind"], rich["outcome"], rich["attention_key"]) == (_ts(15), "unknown", "", "")
    assert rich["quiet"] is False
    assert (rich["context_used"], rich["context_window"], rich["git_branch"]) == (60, 1000, "main")
    assert (quiet["status"], quiet["quiet"], quiet["title"]) == ("working", True, "")


def test_inbox_batches_yield_rows_incrementally(tmp_path: Path) -> None:
    _write(tmp_path, SID, [_meta(SID), *_turn()])
    _write(tmp_path, SID_B, [_meta(SID_B), *_turn()])
    hub = SessionHub.for_codex_home(tmp_path, scan_ttl=0)

    batches = list(hub.inbox_batches(batch_size=1))

    assert [scanned for _, scanned, _ in batches] == [1, 2]
    assert [total for _, _, total in batches] == [2, 2]
    assert {rows[0]["id"] for rows, _, _ in batches} == {SID, SID_B}
    assert {row["id"] for row in hub.inbox_dicts()} == {SID, SID_B}
    assert list(hub.inbox_batches(batch_size=1)) == []


def test_inbox_batches_reject_nonpositive_size(tmp_path: Path) -> None:
    hub = SessionHub.for_codex_home(tmp_path)

    with pytest.raises(ValueError, match="batch_size must be positive"):
        list(hub.inbox_batches(batch_size=0))


def test_working_activity_stream_is_current_turn_only_and_preserves_recorded_commands(tmp_path: Path) -> None:
    records = [_meta(SID), _event(1,{"type":"task_started","turn_id":"t1"}),
               _item(2,{"type":"CommandExecution","command":"old-command","exit_code":0}),
               _event(3,{"type":"task_complete","turn_id":"t1"}),
               _event(4,{"type":"task_started","turn_id":"t2"})]
    path = _write(tmp_path,SID,records)
    hub = SessionHub.for_codex_home(tmp_path,scan_ttl=0)
    row = hub.inbox_dicts()[0]
    assert row["activity_summary"] == ""
    assert row["activity_log"] == []
    commands = ["git diff --check", "sed -n 1,20p src/app.py", "pytest tests/ -k test_deck", "node --test tests/triage.test.mjs"]
    with path.open("a") as output:
        for index,command in enumerate(commands,5):
            output.write(json.dumps(_item(index,{"type":"CommandExecution","command":command,"exit_code":0}))+"\n")
    log = hub.inbox_dicts()[0]["activity_log"]
    assert [event["title"] for event in log] == commands[-MAX_LOG:]
    assert all(event["kind"] == "command" and event["at"] for event in log)


def test_detail_dict_keys_and_values(tmp_path: Path) -> None:
    _rich_home(tmp_path)
    data = SessionHub.for_codex_home(tmp_path, scan_ttl=0).detail_dict(SID)

    assert data is not None
    assert set(data) == DETAIL_KEYS | EXTRA_KEYS
    assert (data["harness"], data["key"]) == ("codex", f"codex:{SID}")
    assert all(set(turn) == TURN_KEYS for turn in data["turns"])
    assert all(set(check) == CHECK_KEYS for turn in data["turns"] for check in turn["checks"])
    assert all(set(step) == STEP_KEYS for step in data["steps"])
    assert all(set(decision) == DECISION_KEYS for decision in data["decisions"])

    assert data["version"] == len(_rich_records())
    assert (data["title"], data["project"], data["status"], data["quiet"]) == ("Rich chat", "repo", "interrupted", False)
    assert (data["started_at"], data["updated_at"], data["subagent"], data["parent_id"]) == (_ts(0), _ts(15), False, "")
    assert (data["model"], data["reasoning_effort"], data["model_provider"], data["git_branch"], data["cli_version"]) == (
        "gpt-5", "high", "openai", "main", "0.50.0")
    assert data["token_usage"] == {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20, "total_tokens": 120}
    assert (data["last_token_usage"], data["token_usage_at"], data["context_used"], data["context_window"]) == (
        {"total_tokens": 60}, _ts(9), 60, 1000)
    assert isinstance(data["needs_you"], bool)

    first, second, third = data["turns"]
    assert (first["index"], first["status"], first["prompt"], first["files"]) == (1, "done", "Fix the bug", ["src/app.py"])
    assert first["checks"] == [{"command": "uv run pytest", "exit_code": 0, "at": _ts(6)}]
    assert first["edited_after_check"] is False
    assert (first["outcome"], first["next_kind"], first["next_text"], first["formatted"]) == ("Fixed the bug.", "review", "the diff", True)
    assert (second["status"], second["next_kind"], second["next_text"]) == ("waiting", "answer", "Ship now?")
    assert (third["status"], third["ended_at"]) == ("interrupted", _ts(15))

    kinds = [step["kind"] for step in data["steps"]]
    assert kinds == ["turn", "user", "thinking", "command", "edit", "command", "decision", "answer", "turn",
                     "turn", "message", "question", "turn", "turn", "turn"]
    finished = data["steps"][8]
    assert (finished["title"], finished["detail"], finished["turn"]) == ("Turn 1 finished", "9s", 1)
    assert (data["steps"][-1]["title"], data["steps"][-1]["status"]) == ("Turn 3 stopped", "failed")
    agent, asked = data["decisions"]
    assert (agent["source"], agent["chosen"], agent["reason"], agent["turn"]) == ("agent", "patch", "Smaller diff", 1)
    assert (asked["source"], asked["question"], asked["options"], asked["chosen"]) == ("asked", "Ship now?", ["Yes", "No"], None)


def test_detail_dict_keeps_full_long_decision_answer(tmp_path: Path) -> None:
    chosen = "Keep the full decision text visible after expanding. " * 4
    _write(tmp_path, SID, _rich_records(chosen=chosen))

    data = SessionHub.for_codex_home(tmp_path, scan_ttl=0).detail_dict(SID)

    assert data is not None
    assert data["decisions"][0]["chosen"] == " ".join(chosen.split())


def test_api_json_equals_hub_dicts(tmp_path: Path) -> None:
    _rich_home(tmp_path)
    client = _client(tmp_path)
    hub = SessionHub.for_codex_home(tmp_path, scan_ttl=0)

    for raw in (SID, f"codex:{SID}"):
        response = client.get(f"/api/threads/{raw}")
        assert response.status_code == 200, response.text
        expected = hub.detail_dict(raw)
        assert expected is not None
        assert _without_extras(response.json()) == _without_extras(json.loads(json.dumps(expected)))
        assert response.json()["key"] == f"codex:{SID}"
    assert client.get("/api/inbox").json() == json.loads(json.dumps(hub.inbox_dicts()))


def test_version_and_fingerprint_change_only_on_append(tmp_path: Path) -> None:
    path = _rich_home(tmp_path)
    hub = SessionHub.for_codex_home(tmp_path, scan_ttl=0)
    hub.inbox_dicts()
    fingerprint = hub.inbox_fingerprint()
    before = hub.detail_dict(SID)
    assert before is not None

    # Nothing changed: same version, same marker.
    again = hub.detail_dict(SID)
    assert again is not None and again["version"] == before["version"]
    assert hub.inbox_fingerprint() == fingerprint

    appended = _turn(20, "t4")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_lines(appended))

    assert hub.inbox_fingerprint() != fingerprint
    after = hub.detail_dict(SID)
    assert after is not None and after["version"] == before["version"] + len(appended)
    assert after["turns"][-1]["index"] == 4 and after["status"] == "done"
    hub.inbox_dicts()
    settled = hub.inbox_fingerprint()
    assert hub.inbox_fingerprint() == settled
    final = hub.detail_dict(SID)
    assert final is not None and final["version"] == after["version"]


def test_fingerprint_changes_when_a_worker_worktree_is_removed(tmp_path: Path) -> None:
    worktree = tmp_path / "repo" / ".delegate-code" / "fix-csv"
    worktree.mkdir(parents=True)
    meta = _meta(SID)
    meta["payload"]["cwd"] = str(worktree)
    _write(tmp_path / "home", SID, [meta, *_turn()])
    hub = SessionHub.for_codex_home(tmp_path / "home", scan_ttl=0)
    assert hub.inbox_dicts()[0]["worktree_removed"] is False
    fingerprint = hub.inbox_fingerprint()
    worktree.rmdir()
    assert hub.inbox_fingerprint() != fingerprint
    assert hub.inbox_dicts()[0]["worktree_removed"] is True


def test_piped_check_leaves_edits_unchecked_as_unproven() -> None:
    folder = _codex([*_start(1), _edit(2, "/work/repo/app.py"), _run(3, "pytest | tail -3", 0), _complete(4)])
    assert folder.inbox_fields()["check_state"] == "unchecked"
    assert folder.inbox_fields()["check_reason"] == "unproven"
    # A code edit after the unproven run leaves no check covering it.
    folder.fold_many(_events([_edit(5, "/work/repo/app.py")]))
    assert folder.inbox_fields()["check_reason"] == "no_check"


def test_turn_count_reports_every_folded_turn_past_the_kept_window() -> None:
    folder = _codex([record for n in range(35) for record in [*_start(10 * n + 1, f"t{n}"), _complete(10 * n + 2, f"t{n}")]])
    assert len(folder.turns) == 30
    assert folder.inbox_fields()["turn_count"] == 35


def test_active_seconds_sum_every_finished_turn() -> None:
    folder = _codex([*_start(1, "t1"), _complete(9, "t1"), *_start(20, "t2"), _complete(50, "t2")])
    assert folder.inbox_fields()["active_seconds"] == 38


def test_inbox_row_ranks_mcp_tool_calls_with_latest_call(tmp_path: Path) -> None:
    def call(n: int, tool: str) -> dict[str, Any]:
        return _item(n, {"type": "McpToolCall", "server": "docs", "tool": tool, "status": "completed", "arguments": {}})

    records = [_meta(SID), _event(1, {"type": "task_started", "turn_id": "t1"}),
               call(2, "search"), call(3, "fetch"), call(4, "search")]
    _write(tmp_path, SID, records)
    tools = SessionHub.for_codex_home(tmp_path, scan_ttl=0).inbox_dicts()[0]["tool_calls"]
    assert [(tool["count"], tool["name"].endswith("search")) for tool in tools] == [(2, True), (1, False)]
    assert tools[0]["last_at"] == _ts(4)


def test_cache_hit_is_cached_share_of_input_or_none() -> None:
    folder = TurnFolder.__new__(TurnFolder)
    folder.token_usage = {"input_tokens": 1000, "cached_input_tokens": 994}
    assert folder._cache_hit() == 99
    folder.token_usage = {"input_tokens": 1000}
    assert folder._cache_hit() is None
