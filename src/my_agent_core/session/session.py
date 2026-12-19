# pyright: reportUnusedCallResult=false, reportAttributeAccessIssue=false
"""Session 管理：树结构会话 + JSONL 文件持久化（纯正 Tau 只追加多态体系，配 my-agent-llm Message）。

一个会话 = 一棵树（entry 带 id/parent_id）+ current_id 指针。rewind = 移动指针、
旧分支保留。文件格式为纯粹的 SessionEntry 流：第 1 行是 SessionInfoEntry，后续每行为 MessageEntry/CompactionEntry 等。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from my_agent_llm import Message, MessageContent

from .entries import (
    CodemodeStoreEntry,
    CompactionEntry,
    CustomEntry,
    LeafEntry,
    MessageEntry,
    SessionEntry,
    SessionHeaderEntry,
    SessionInfoEntry,
    entry_to_message,
)
from .jsonl import _APPEND_BOUNDARY, _COMPACTION_FLOOR, _SNAPSHOT_SIZE, _journal_layout, entry_from_json_line
from .storage import JsonlSessionStorage, _LogPosition
from .tree import path_to_entry


def _message_entry(role: str, content: MessageContent, parent_id: str | None, metadata: dict) -> MessageEntry:
    return MessageEntry(
        id=uuid4().hex[:8],
        parent_id=parent_id,
        message=Message(role=cast(Any, role), content=content, metadata=metadata or None),
    )


class SessionTree:
    """树：entries（id→entry）+ current_id 指针 + root_id。"""

    def __init__(self) -> None:
        self.entries: dict[str, SessionEntry] = {}
        self.current_id: str | None = None
        self.root_id: str | None = None

    def add_entry(
        self, role: str, content: MessageContent, parent_id: str | None = None, **metadata: Any
    ) -> MessageEntry:
        """追加到 current 下（或指定 parent）。首个 entry 成为根。"""
        entry = _message_entry(role, content, self.current_id if parent_id is None else parent_id, metadata)
        self._append(entry)
        return entry

    def _append(self, entry: SessionEntry) -> None:
        self.entries[entry.id] = entry
        self.current_id = entry.id
        if self.root_id is None:
            self.root_id = entry.id

    def get_current_path(self) -> list[SessionEntry]:
        """根 → current 的路径（Agent 上下文用）。空树返回 []。"""
        if self.current_id is None:
            return []
        return self.get_path_to_entry(self.current_id)

    def get_path_to_entry(self, entry_id: str) -> list[SessionEntry]:
        """根 → entry_id 的路径（fork 用）。不存在抛 ValueError。"""
        if entry_id not in self.entries:
            raise ValueError(f"Entry {entry_id} not found")
        try:
            return path_to_entry(self.entries, entry_id)
        except Exception as exc:
            raise ValueError(str(exc)) from exc

    def rewind(self, entry_id: str) -> None:
        """移动 current 指针到已有节点；新 entry 将在其下追加（长新枝）。不存在抛 ValueError。"""
        if entry_id not in self.entries:
            raise ValueError(f"Entry {entry_id} not found")
        self.current_id = entry_id

    @classmethod
    def from_jsonl_iter(cls, lines: Iterable[str]) -> SessionTree:
        """从迭代器恢复树。中途某行损坏抛 ValueError（带行号），尾行由 load 处理。"""
        tree = cls()
        for idx, line in enumerate(lines, start=2):  # start=2 因为 line 1 是 session_info
            line = line.strip()
            if not line:
                continue
            try:
                entry = entry_from_json_line(line)
            except Exception as exc:
                raise ValueError(f"Corrupted entry at line {idx}: {exc}") from exc
            tree._append(entry)
        return tree


class Session:
    """一个会话 = 树 + 路径 + JSONL 文件（纯正 Tau 多态 SessionEntry 流）。

    文件第 1 行是 SessionInfoEntry，后续每行是一个多态 SessionEntry。
    """

    def __init__(
        self, *, path: Path, cwd: str | None = None, metadata: dict | None = None, persistence_enabled: bool = True
    ):
        """新建会话（纯对话，不含 system）。不立即写文件。"""
        self.path = Path(path)
        self.id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
        self.created_at = datetime.now().isoformat()
        self.cwd = str(cwd) if cwd else str(Path.cwd())
        self.tree = SessionTree()
        self.compaction_floor: str | None = None
        self.metadata = metadata or {}  # 额外元数据（子代理：agent_type/parent_session_id），进 SessionInfoEntry
        self.persistence_enabled = persistence_enabled
        self._storage: JsonlSessionStorage | None = None
        self._position = _LogPosition()
        self._legacy_snapshot = False

    @classmethod
    def load(cls, path: Path) -> Session:
        """从 JSONL 文件恢复整棵树。首行非 SessionInfoEntry → ValueError；
        非尾行损坏 → ValueError（带行号）；尾行撕裂 → 丢弃该行（宽容兜底）。"""
        path = Path(path).resolve()
        if not path.exists():
            raise ValueError(f"Session file {path} not found")
        storage = JsonlSessionStorage(path)
        entries, position = storage.read_snapshot()
        if not entries:
            raise ValueError(f"Session file {path} is empty")

        first_entry, *records = entries
        if not isinstance(first_entry, (SessionInfoEntry, SessionHeaderEntry)):
            raise ValueError(f"Session file {path}: line 1 must be a valid SessionHeaderEntry or SessionInfoEntry")

        meta = dict(getattr(first_entry, "metadata", {}) or {})
        snapshot_size, replay_from = _journal_layout(first_entry, records)
        legacy = _SNAPSHOT_SIZE not in meta and replay_from == snapshot_size
        meta.pop(_SNAPSHOT_SIZE, None)

        tree = SessionTree()
        for entry in records[:snapshot_size]:
            tree._append(entry)

        if getattr(first_entry, "name", None):
            meta["name"] = first_entry.name
        if getattr(first_entry, "title", None):
            meta["title"] = first_entry.title
        if getattr(first_entry, "parent_session", None):
            meta["parent_session"] = first_entry.parent_session
            meta["parent_session_path"] = first_entry.parent_session
        for e in tree.entries.values():
            if isinstance(e, SessionInfoEntry):
                sub_name = getattr(e, "name", None) or getattr(e, "title", None)
                if sub_name:
                    meta["name"] = sub_name
                    meta["title"] = sub_name

        cur = meta.pop("current_id", tree.current_id)
        if cur is None or (isinstance(cur, str) and cur in tree.entries):
            tree.current_id = cur
        root = meta.pop("root_id", tree.root_id)
        if root is None or (isinstance(root, str) and root in tree.entries):
            tree.root_id = root

        session = cls(path=path, cwd=first_entry.cwd)
        session.id = first_entry.id
        created = getattr(first_entry, "created_at", None)
        if created is not None:
            session.created_at = datetime.fromtimestamp(created).isoformat()
        session.tree = tree
        session.compaction_floor = meta.pop(_COMPACTION_FLOOR, None)
        session.metadata = meta
        session._storage = storage
        session._position = position
        session._legacy_snapshot = legacy
        for entry in records[replay_from:]:
            session._apply_record(entry)
        return session

    def add_message(
        self, role: str, content: MessageContent, parent_id: str | None = None, **metadata: Any
    ) -> MessageEntry:
        """在活动分支追加一条消息并落盘。"""
        entry = _message_entry(role, content, parent_id, metadata)
        self.append_entry(entry)
        return entry

    def _hydrate_message_images(self, message: Message) -> Message:
        """从磁盘资产目录透明水合图片的 Base64 数据并还原为规范格式。"""
        if not isinstance(message.content, list):
            return message
        has_hydrated = False
        hydrated_blocks = []
        for part in message.content:
            if isinstance(part, dict) and part.get("type") == "image":
                raw_data = part.get("data")
                asset_path = part.get("asset_path")
                if not raw_data and asset_path:
                    try:
                        from .assets import load_image_asset

                        loaded_b64 = load_image_asset(self.path.parent, asset_path)
                        part = {
                            "type": "image",
                            "data": loaded_b64,
                            "mime_type": part.get("mime_type", "image/png"),
                        }
                        has_hydrated = True
                    except Exception:
                        pass
                elif raw_data and "asset_path" in part:
                    part = {
                        "type": "image",
                        "data": raw_data,
                        "mime_type": part.get("mime_type", "image/png"),
                    }
                    has_hydrated = True
            hydrated_blocks.append(part)
        if has_hydrated:
            return message.model_copy(update={"content": hydrated_blocks})
        return message

    def get_current_path_entries(self) -> list[SessionEntry]:
        """当前路径上的所有多态 SessionEntry 列表（按时序从根到叶）。"""
        return self.tree.get_current_path()

    def get_current_path_messages(self, hydrate_images: bool = True) -> list[Message]:
        """当前路径上的对话消息列表（MessageEntry 原样透出，BranchSummaryEntry 投影为摘要消息）。

        hydrate_images=True 时自动从会话资产目录水合图片 Base64 数据，确保送给 LLM Provider 时具备完整视觉内容。
        """
        raw_msgs: list[Message] = []
        for entry in self.tree.get_current_path():
            msg = entry_to_message(entry)
            if msg is not None:
                raw_msgs.append(msg)
        if not hydrate_images:
            return raw_msgs
        return [self._hydrate_message_images(m) for m in raw_msgs]

    def add_summary_cache(
        self,
        summary: str,
        *,
        covered_count: int,
        retained_tail: list[dict],
        tokens_before: int,
        summary_usage: dict | None = None,
        summary_model: str | None = None,
    ) -> None:
        """写一条 CompactionEntry（不动 current_id）+ 更新 compaction_floor。"""
        metadata: dict[str, Any] = {
            "retained_tail": retained_tail,
            "covered_count": covered_count,
            _COMPACTION_FLOOR: self.tree.current_id,
            "tokens_before": tokens_before,
        }
        if summary_usage is not None:
            metadata["summary_usage"] = summary_usage
        if summary_model is not None:
            metadata["summary_model"] = summary_model
        entry = CompactionEntry(
            parent_id=self.tree.current_id,
            summary=summary,
            replaces_entry_ids=[],
            metadata=metadata,
        )
        self._append_record(entry)
        self._apply_record(entry)

    def get_full_history_messages(self) -> list[Message]:
        """完整对话历史（等同于 get_current_path_messages，排除非 MessageEntry 节点）。"""
        return self.get_current_path_messages()

    def get_latest_compaction_cache(self) -> dict | None:
        """最新一条 CompactionEntry → {summary, covered_count, retained_tail}；无则 None。"""
        cache_entries = [
            e
            for e in self.tree.entries.values()
            if isinstance(e, CompactionEntry) or getattr(e, "type", None) == "compaction"
        ]
        if not cache_entries:
            return None
        latest = max(cache_entries, key=lambda e: len(self.tree.get_path_to_entry(e.id)))
        md = getattr(latest, "metadata", {}) or {}
        try:
            covered_count = int(md.get("covered_count", 0))
        except (ValueError, TypeError):
            covered_count = 0
        summary_text = latest.summary if isinstance(latest, CompactionEntry) else getattr(latest, "summary", "")
        return {
            "summary": summary_text,
            "covered_count": covered_count,
            "retained_tail": list(md.get("retained_tail", [])),
        }

    def rewind(self, entry_id: str | None) -> None:
        """追加活动叶节点指针。None 表示回到第一条消息之前。"""
        self.append_entry(LeafEntry(leaf_id=entry_id))

    def _check_rewind(self, entry_id: str | None) -> None:
        if self.compaction_floor is not None and (entry_id is None or not self._after_floor(entry_id)):
            raise ValueError(
                f"Cannot rewind past compaction floor {self.compaction_floor}: "
                f"entry {entry_id} is prior to compacted history"
            )
        if entry_id is not None and entry_id not in self.tree.entries:
            raise ValueError(f"Entry {entry_id} not found")

    def _after_floor(self, entry_id: str) -> bool:
        """entry_id 是否在 compaction_floor（含）之后长出的节点：等于 floor，或沿 parent 链能走到 floor。"""
        if entry_id == self.compaction_floor:
            return True
        cur = self.tree.entries.get(entry_id)
        while cur is not None and cur.parent_id is not None:
            if cur.parent_id == self.compaction_floor:
                return True
            cur = self.tree.entries.get(cur.parent_id)
        return False

    def save(self) -> None:
        """显式保存整棵树，供初始化或直接修改会话状态后的快照使用。"""
        self._save_snapshot(self.tree, self.compaction_floor)

    def _header(self, tree: SessionTree, compaction_floor: str | None) -> SessionInfoEntry:
        meta = dict(self.metadata)
        meta["current_id"] = tree.current_id
        meta["root_id"] = tree.root_id
        meta[_COMPACTION_FLOOR] = compaction_floor
        meta[_SNAPSHOT_SIZE] = len(tree.entries)

        created_at_val: float | None = None
        try:
            if isinstance(self.created_at, str):
                created_at_val = datetime.fromisoformat(self.created_at).timestamp()
            elif isinstance(self.created_at, (int, float)):
                created_at_val = float(self.created_at)
        except Exception:
            created_at_val = None

        return SessionInfoEntry(
            id=self.id,
            cwd=self.cwd,
            title=meta.get("name") or meta.get("title"),
            created_at=created_at_val,
            metadata=meta,
        )

    def _save_snapshot(self, tree: SessionTree, compaction_floor: str | None) -> None:
        if not self.persistence_enabled:
            return
        self._position = self.storage.replace_snapshot(
            [self._header(tree, compaction_floor), *tree.entries.values()],
            position=self._position,
            assets_dir=self.path.parent,
        )
        self._legacy_snapshot = False

    def _append_record(self, entry: SessionEntry) -> None:
        if not self.persistence_enabled:
            return
        if self._position.revision is None:
            self._position = self.storage.replace_snapshot(
                [self._header(self.tree, self.compaction_floor), *self.tree.entries.values(), entry],
                position=self._position,
                assets_dir=self.path.parent,
            )
            return

        entries = [entry]
        if self._legacy_snapshot:
            entries.insert(0, SessionInfoEntry(metadata={_APPEND_BOUNDARY: self.id}))
        self._position = self.storage.append_sync(entries, position=self._position, assets_dir=self.path.parent)
        self._legacy_snapshot = False

    def _apply_record(self, entry: SessionEntry) -> None:
        if isinstance(entry, LeafEntry):
            if entry.leaf_id is None or entry.leaf_id in self.tree.entries:
                self.tree.current_id = entry.leaf_id
            return
        if isinstance(entry, CompactionEntry) and _COMPACTION_FLOOR in entry.metadata:
            self.tree.entries[entry.id] = entry
            self.compaction_floor = entry.metadata[_COMPACTION_FLOOR]
            return
        if isinstance(entry, SessionInfoEntry):
            if entry.title:
                self.metadata["name"] = entry.title
                self.metadata["title"] = entry.title
            if entry.cwd:
                self.cwd = entry.cwd
        self.tree._append(entry)

    def append_entry(self, entry: SessionEntry, *, attach_to_current: bool = True) -> None:
        """先持久化记录，再更新当前会话树。"""
        if isinstance(entry, LeafEntry):
            self._check_rewind(entry.leaf_id)
        parent_id = entry.parent_id
        if not isinstance(entry, LeafEntry) and attach_to_current and parent_id is None:
            parent_id = self.tree.current_id
        record = entry if parent_id == entry.parent_id else entry.model_copy(update={"parent_id": parent_id})
        self._append_record(record)
        if record is not entry:
            object.__setattr__(entry, "parent_id", parent_id)
        self._apply_record(entry)

    def add_custom_entry(
        self,
        custom_type: str,
        data: dict[str, Any],
        parent_id: str | None = None,
        **extra: Any,
    ) -> SessionEntry:
        """追加一条自定义或状态条目并原子落盘。"""
        pid = parent_id if parent_id is not None else self.tree.current_id
        if custom_type == "codemode-store":
            entry = CodemodeStoreEntry(
                parent_id=pid,
                data=data,
                **extra,
            )
        else:
            entry = CustomEntry(
                parent_id=pid,
                custom_type=custom_type,
                data=data,
                **extra,
            )
        self.append_entry(entry)
        return entry

    def reset(self) -> None:
        """清空树 + 原子重写（纯对话，不含 system）。唯一破坏性操作。"""
        tree = SessionTree()
        self._save_snapshot(tree, None)
        self.tree = tree
        self.compaction_floor = None

    def fork(self, entry_id: str, new_path: Path | None = None) -> Session:
        """从某 entry 分叉为新会话：复制根到 entry 的路径为新会话（新 id/路径，独立演化）。"""
        if entry_id not in self.tree.entries:
            raise ValueError(f"Entry {entry_id} not found")
        if new_path is None:
            sid = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
            new_path = self.path.parent / f"{sid}.jsonl"
        new_session = Session(
            path=new_path, cwd=self.cwd, metadata=dict(self.metadata), persistence_enabled=self.persistence_enabled
        )
        for entry in self.tree.get_path_to_entry(entry_id):
            if isinstance(entry, MessageEntry):
                new_session.add_message(entry.role, entry.content, **entry.metadata)
            elif isinstance(entry, (CodemodeStoreEntry, CustomEntry)):
                copied = entry.model_copy(update={"parent_id": new_session.tree.current_id, "id": uuid4().hex[:8]})
                new_session.append_entry(copied)
        return new_session

    @property
    def storage(self) -> JsonlSessionStorage:
        """底层只追加存储对象。"""
        if self._storage is None:
            self._storage = JsonlSessionStorage(self.path.resolve())
        return self._storage

    def get_state(self) -> Any:
        """获取从根到当前 current_id 的 SessionState 状态快照。"""
        from my_agent_core.session.memory import SessionState

        return SessionState(
            messages=tuple(self.get_current_path_messages()),
            active_leaf_id=self.tree.current_id,
        )
