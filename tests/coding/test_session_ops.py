from __future__ import annotations

from pathlib import Path
import pytest
from my_agent_llm import Response

from my_agent_core.session import Session
from my_coding_agent.paths import AgentPaths
from my_coding_agent.session_ops import (
    branch_session_tree,
    build_tree_nodes,
    clone_session_tree,
    compute_session_stats,
    compute_session_usage,
    fork_session_tree,
    list_project_sessions,
    resolve_session_file,
)


def test_compute_session_usage_empty(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "empty.jsonl")
    usage = compute_session_usage(session, "gpt-4o")
    assert usage["input"] == 0
    assert usage["output"] == 0
    assert usage["total"] == 0
    assert usage["cost"] == 0.0


@pytest.mark.anyio
@pytest.mark.parametrize("image_only", [False, True])
async def test_ordered_content_session_views_and_fork(tmp_path: Path, image_only):
    paths = AgentPaths(home=tmp_path / "home")
    session = Session(path=paths.project_session_dir(tmp_path) / "source.jsonl", cwd=str(tmp_path))
    image = {"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"}
    content = [image] if image_only else [{"type": "text", "text": "before"}, image, {"type": "text", "text": "after"}]
    user = session.add_message("user", content)
    text = "" if image_only else "beforeafter"
    assert build_tree_nodes(session)[0][0]["preview"] == text
    assert compute_session_usage(session, "fake")["contextTokens"] == max(1, len(text) // 4)
    session_list = list_project_sessions(paths, tmp_path)
    assert session_list[0]["first_message"] == (text or None)

    forked, prompt, _ = fork_session_tree(session, user.id, paths, tmp_path)
    assert prompt == content
    if text:
        assert forked.metadata["title"] == text
    cloned, _, clone_path = clone_session_tree(session, paths, tmp_path)
    assert Session.load(clone_path).get_full_history_messages()[0].content == content
    assert cloned.get_full_history_messages()[0].content == content
    summary_prompts = []
    summary_kwargs = []

    class SummaryLLM:
        async def achat(self, messages, **kwargs):
            summary_prompts.append(messages[-1].content)
            summary_kwargs.append(kwargs)
            return Response(content="<analysis>thinking</analysis><summary>summary</summary>", model="fake")

    _, editor_content, summary, messages = await branch_session_tree(
        session, user.id, summarize=True, llm=SummaryLLM()
    )
    assert editor_content == content
    assert summary == "summary"
    assert "aGVsbG8=" not in summary_prompts[0]
    assert "## Goal" in summary_prompts[0]
    assert "## Next Steps" in summary_prompts[0]
    assert "## Critical Context" not in summary_prompts[0]
    assert summary_kwargs[0].get("max_tokens") == 2048
    assert any(
        m.role == "user" and (m.metadata or {}).get("type") == "branch_summary"
        for m in messages
    ), "branch summary 必须进入新分支的上下文消息"


def test_compute_session_usage_non_empty(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "usage.jsonl")
    session.add_message("user", "Write a python function")
    session.add_message(
        "assistant",
        "Here is the code",
        usage={
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cache_read_tokens": 500,
            "cache_write_tokens": 100,
            "total_tokens": 1800,
        },
    )

    usage = compute_session_usage(session, "gpt-4o")
    assert usage["input"] == 1000
    assert usage["output"] == 200
    assert usage["cacheRead"] == 500
    assert usage["cacheWrite"] == 100
    assert usage["total"] == 1800
    assert usage["latestCacheHitRate"] > 0
    assert usage["cost"] > 0
    assert usage["contextTokens"] == 1000 + 200 + 500 + 100
    assert usage["cacheHitRate"] == usage["latestCacheHitRate"]


def test_build_tree_nodes_and_stats(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "test.jsonl", cwd=str(tmp_path))
    session.add_message("user", "Hello world")
    session.add_message(
        "assistant",
        "Hi there!",
        usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    )

    nodes, active_leaf, root = build_tree_nodes(session)
    assert len(nodes) >= 2
    assert active_leaf is not None
    assert root is not None

    stats = compute_session_stats(session, default_model="gpt-4o", default_provider="openai")
    assert stats["totalMessages"] == 2
    assert stats["userMessages"] == 1
    assert stats["assistantMessages"] == 1
    assert stats["tokens"]["input"] == 100
    assert stats["tokens"]["output"] == 50


def test_list_and_resolve_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(custom_home))
    paths = AgentPaths()

    work = tmp_path / "work"
    work.mkdir()
    sess_dir = paths.project_session_dir(work)
    sess_dir.mkdir(parents=True, exist_ok=True)

    session = Session(path=sess_dir / "sess-1.jsonl", cwd=str(work))
    session.id = "sess-1"
    session.add_message("user", "first message")
    session.save()

    sessions = list_project_sessions(paths, work, all_projects=False)
    assert len(sessions) == 1
    assert sessions[0]["id"] == "sess-1"
    assert sessions[0]["first_message"] == "first message"

    resolved, matches = resolve_session_file("sess-1", paths, work)
    assert resolved is not None
    assert resolved.name == "sess-1.jsonl"


def test_fork_and_clone_session_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(custom_home))
    paths = AgentPaths()
    work = tmp_path / "work"
    work.mkdir()

    session = Session(path=tmp_path / "source.jsonl", cwd=str(work))
    m1 = session.add_message("user", "first message")
    session.add_message("assistant", "first response")
    session.save()

    # Test fork
    forked_session, prompt_text, forked_file = fork_session_tree(session, m1.id, paths, work)
    assert forked_session.id != session.id
    assert forked_session.metadata["forked_from_entry_id"] == m1.id
    assert prompt_text == "first message"
    assert forked_file.is_file()

    # Test clone
    cloned_session, clone_title, cloned_file = clone_session_tree(session, paths, work)
    assert cloned_session.id != session.id
    assert "Clone" in clone_title
    assert cloned_file.is_file()
    assert len(cloned_session.get_full_history_messages()) == 2


@pytest.mark.anyio
async def test_branch_session_tree(tmp_path: Path) -> None:
    session = Session(path=tmp_path / "branch_test.jsonl", cwd=str(tmp_path))
    m1 = session.add_message("user", "Hello")
    m2 = session.add_message("assistant", "World")
    session.save()
    original_log = session.path.read_bytes()

    # Branch back to m1 (user message -> new leaf is parent of m1, i.e. None / root)
    new_leaf, editor_text, summary, messages = await branch_session_tree(
        session=session,
        target_id=m1.id,
        summarize=False,
    )
    assert new_leaf is None
    assert editor_text == "Hello"
    assert len(messages) == 0
    assert session.path.read_bytes().startswith(original_log)
    restored = Session.load(session.path)
    assert restored.tree.current_id is None
    assert set(restored.tree.entries) == {m1.id, m2.id}

    # Branch back to m2 (assistant message -> new leaf is m2)
    new_leaf2, editor_text2, summary2, messages2 = await branch_session_tree(
        session=session,
        target_id=m2.id,
        summarize=False,
    )
    assert new_leaf2 == m2.id
    assert editor_text2 == ""
    assert len(messages2) == 2


def test_clone_legacy_selected_path_with_leaf_record(tmp_path: Path) -> None:
    path = tmp_path / "legacy.jsonl"
    path.write_text(
        '{"type":"session_info","id":"legacy","metadata":{"current_id":"reply"}}\n'
        '{"type":"message","id":"root","message":{"role":"user","content":"question"}}\n'
        '{"type":"leaf","id":"pointer","leafId":"root","parentId":"root"}\n'
        '{"type":"message","id":"reply","parentId":"pointer","message":{"role":"assistant","content":"answer"}}\n',
        encoding="utf-8",
    )
    session = Session.load(path)
    paths = AgentPaths(home=tmp_path / "home")
    _, _, persisted_clone = clone_session_tree(session, paths, tmp_path)

    assert [m.content for m in Session.load(persisted_clone).get_current_path_messages()] == ["question", "answer"]
