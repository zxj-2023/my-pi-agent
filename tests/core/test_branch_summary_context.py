"""Branch summary projection tests.

BranchSummaryEntry 必须投影为注入新分支上下文的 user 消息（对标 Pi branch summary），
且不得进入 system prompt、不得破坏工具调用配对。
"""

from __future__ import annotations

from pathlib import Path

from my_agent_core.session import Session
from my_agent_core.session.entries import BranchSummaryEntry
from my_agent_core.session.memory import SessionState
from my_agent_core.tool_history import clean_provider_context


def _session_with_branch_summary(tmp_path: Path) -> tuple[Session, BranchSummaryEntry]:
    session = Session(path=tmp_path / "s.jsonl")
    session.add_message("user", "hello")
    session.add_message("assistant", "world")
    summary = BranchSummaryEntry(
        parent_id=session.tree.current_id,
        summary="## Goal\nTry approach A",
        details={"abandoned_from": "leaf_1", "abandoned_count": 2, "lca": "root"},
    )
    session.tree.entries[summary.id] = summary
    session.tree.current_id = summary.id
    session.save()
    return session, summary


def test_get_current_path_messages_includes_branch_summary(tmp_path: Path) -> None:
    session, _ = _session_with_branch_summary(tmp_path)
    msgs = session.get_current_path_messages()
    assert [m.role for m in msgs] == ["user", "assistant", "user"]
    assert msgs[-1].metadata["type"] == "branch_summary"
    assert "## Goal" in msgs[-1].content
    assert "Try approach A" in msgs[-1].content
    assert msgs[-1].content.startswith("The following is a summary of a branch")


def test_branch_summary_survives_session_reload(tmp_path: Path) -> None:
    session, _ = _session_with_branch_summary(tmp_path)
    reloaded = Session.load(session.path)
    msgs = reloaded.get_full_history_messages()
    assert any((m.metadata or {}).get("type") == "branch_summary" for m in msgs)


def test_empty_branch_summary_is_skipped(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "s.jsonl")
    session.add_message("user", "hello")
    summary = BranchSummaryEntry(parent_id=session.tree.current_id, summary="   ")
    session.tree.entries[summary.id] = summary
    session.tree.current_id = summary.id
    msgs = session.get_current_path_messages()
    assert [m.role for m in msgs] == ["user"]


def test_session_state_fold_includes_branch_summary(tmp_path: Path) -> None:
    session, _ = _session_with_branch_summary(tmp_path)
    state = SessionState.from_entries(
        list(session.tree.entries.values()), leaf_id=session.tree.current_id
    )
    assert [m.role for m in state.messages] == ["user", "assistant", "user"]
    assert (state.messages[-1].metadata or {}).get("type") == "branch_summary"


def test_branch_summary_keeps_tool_pairing(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "s.jsonl")
    session.add_message(
        "assistant",
        "",
        tool_calls=[{"id": "c1", "name": "read", "args": {"path": "a.txt"}}],
    )
    tool_entry = session.add_message("tool", "ok", tool_call_id="c1")
    summary = BranchSummaryEntry(parent_id=tool_entry.id, summary="## Goal\nX")
    session.tree.entries[summary.id] = summary
    session.tree.current_id = summary.id

    view = clean_provider_context(session.get_current_path_messages())
    roles = [m.role for m in view]
    assert roles == ["assistant", "tool", "user"]
    assert (view[-1].metadata or {}).get("type") == "branch_summary"
