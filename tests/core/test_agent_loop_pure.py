"""Unit tests for pure stateless ReAct microkernel (loop.py) and clean_provider_context.

Milestone 3 / Task 5 tests:
- clean_provider_context: cleans empty failure/aborted assistant messages and repairs tool history.
- CancellationToken: cooperative cancellation.
- run_agent_loop: pure async generator event stream, tool execution, steering, follow-up, cancellation.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest
from my_agent_llm import Message, StreamChunk

from my_agent_core.events import (
    AgentEnd,
    AgentStart,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
    TurnStart,
)
from my_agent_core.hooks import (  # pyright: ignore[reportMissingImports]
    BeforeModelCallHook,
    HookResult,
    ToolCallHook,
    ToolResultHook,
)
from my_agent_core.loop import (
    CancellationToken,
    run_agent_loop,
)
from my_agent_core.tool_history import clean_provider_context
from my_agent_core.registry import ToolRegistry
from my_agent_core.tools import ToolResult, tool
from tests.core.conftest import (  # pyright: ignore[reportMissingImports]
    FakeLLM,
    multiply,
)
from tests.core.conftest import (
    make_response as _response,
)

# ── Test Doubles ─────────────────────────────────────────────────────────────


@tool(is_parallel_safe=True)
def ping() -> str:
    """Ping tool."""
    return "pong"


def _make_registry(*tools) -> ToolRegistry:
    reg = ToolRegistry()
    for t in tools:
        reg.register(t)
    return reg


# ── clean_provider_context Tests ─────────────────────────────────────────────


def test_clean_provider_context_filters_empty_error_aborted_assistant():
    """验证 clean_provider_context 剔除 content 为空且 stop_reason in {'error', 'aborted'} 的助手消息。"""
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="query 1"),
        # 空且 error: 必须过滤
        Message(role="assistant", content="", metadata={"stop_reason": "error"}),
        # 空且 aborted: 必须过滤
        Message(role="assistant", content="", metadata={"stop_reason": "aborted"}),
        # 有正文且 error: 必须保留
        Message(
            role="assistant",
            content="partial error note",
            metadata={"stop_reason": "error"},
        ),
        # 空且 end_turn: 必须保留（正常无输出）
        Message(role="assistant", content="", metadata={"stop_reason": "end_turn"}),
        # 用户空消息: 必须保留
        Message(role="user", content=""),
    ]

    cleaned = clean_provider_context(messages)
    contents = [m.content for m in cleaned]
    roles = [m.role for m in cleaned]

    assert contents == ["sys", "query 1", "partial error note", "", ""]
    assert roles == ["system", "user", "assistant", "assistant", "user"]


def test_clean_provider_context_repairs_tool_history():
    """验证 clean_provider_context 串联 repair_tool_history，补齐断头工具结果并丢弃孤儿结果。"""
    tc = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "ping", "arguments": "{}"},
        }
    ]
    messages = [
        Message(role="user", content="run ping"),
        Message(role="assistant", content="", metadata={"tool_calls": tc}),
        # 缺失 tool_call_id="call_1" 的结果，直接跟了一条孤儿结果 call_999
        Message(role="tool", content="orphan", metadata={"tool_call_id": "call_999"}),
    ]

    cleaned = clean_provider_context(messages)

    # 1. 孤儿结果 call_999 应被丢弃
    # 2. call_1 应被合成中断结果补齐
    assert len(cleaned) == 3
    assert cleaned[0].role == "user"
    assert cleaned[1].role == "assistant"
    assert cleaned[2].role == "tool"
    assert cleaned[2].metadata is not None
    assert cleaned[2].metadata["tool_call_id"] == "call_1"
    assert cleaned[2].metadata["is_error"] is True


# ── CancellationToken Tests ──────────────────────────────────────────────────


def test_cancellation_token_lifecycle():
    """验证 CancellationToken 的取消状态流转。"""
    token = CancellationToken()
    assert not token.is_cancelled()
    token.cancel()
    assert token.is_cancelled()


def test_cancellation_token_callbacks():
    """验证 CancellationToken.add_callback 支持在取消时同步回调，或在已取消时立即触发。"""
    token = CancellationToken()
    calls = []
    token.add_callback(lambda: calls.append("cb1"))
    assert calls == []

    token.cancel()
    assert calls == ["cb1"]

    # 已取消后再加 callback 立即执行
    token.add_callback(lambda: calls.append("cb2"))
    assert calls == ["cb1", "cb2"]


# ── run_agent_loop Tests ─────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_run_agent_loop_basic_lifecycle():
    """验证 run_agent_loop 独立运行产生的生命周期事件序列：
    AgentStart -> MessageStart/End -> TurnStart -> BeforeModelCall -> MessageUpdate -> TurnEnd -> AgentEnd。
    """
    llm = FakeLLM([_response(content="Hello world")])
    messages: list[Message] = []
    prompts = [Message(role="user", content="Hi")]

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=prompts,
        system="You are helpful",
    ):
        events.append(ev)

    event_types = [type(e) for e in events]
    assert AgentStart in event_types
    assert MessageStart in event_types
    assert MessageEnd in event_types
    assert TurnStart in event_types
    assert MessageUpdate in event_types
    assert TurnEnd in event_types
    assert AgentEnd in event_types

    # 验证 AgentEnd 正确结束
    agent_end = [e for e in events if isinstance(e, AgentEnd)][0]
    assert agent_end.stop_reason == "end_turn"
    assert agent_end.final_text == "Hello world"
    assert agent_end.iterations == 1

    # 验证 messages 被正确填充
    assert len(messages) == 3
    assert messages[0].role == "system" and messages[0].content == "You are helpful"
    assert messages[1].role == "user" and messages[1].content == "Hi"
    assert messages[2].role == "assistant" and messages[2].content == "Hello world"


@pytest.mark.anyio
async def test_run_agent_loop_tool_execution_flow():
    """验证包含工具调用的多轮 ReAct 循环生命周期事件与保序写回。"""
    tc = [
        {
            "id": "call_mult",
            "type": "function",
            "function": {"name": "multiply", "arguments": json.dumps({"a": 3, "b": 7})},
        }
    ]
    llm = FakeLLM(
        [
            _response(tool_calls=tc),
            _response(content="Result is 21"),
        ]
    )
    registry = _make_registry(multiply)
    messages: list[Message] = []

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Calculate 3*7")],
        tools=registry,
    ):
        events.append(ev)

    # 验证成对的 ToolExecutionStart 和 ToolExecutionEnd
    starts = [e for e in events if isinstance(e, ToolExecutionStart)]
    ends = [e for e in events if isinstance(e, ToolExecutionEnd)]
    turn_ends = [e for e in events if isinstance(e, TurnEnd)]
    agent_ends = [e for e in events if isinstance(e, AgentEnd)]

    assert len(starts) == 1
    assert starts[0].tool_name == "multiply"
    assert starts[0].args == {"a": 3, "b": 7}

    assert len(ends) == 1
    assert ends[0].tool_name == "multiply"
    assert ends[0].result == "21"
    assert not ends[0].is_error

    # 2 轮 TurnStart / TurnEnd
    assert len(turn_ends) == 2
    assert len(agent_ends) == 1
    assert agent_ends[0].iterations == 2
    assert agent_ends[0].final_text == "Result is 21"

    # 验证最终上下文
    roles = [m.role for m in messages]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert messages[2].content == "21"
    assert messages[2].metadata is not None
    assert messages[2].metadata["tool_name"] == "multiply"
    assert messages[2].metadata["tool_call_id"] == "call_mult"
    assert messages[3].content == "Result is 21"


@pytest.mark.anyio
async def test_run_agent_loop_steering_message_harvesting():
    """验证 get_steering_messages 在内层循环结束前自动转向进入下一轮 Turn。"""
    steer_queue: list[Message] = []

    class SteeringLLM:
        def __init__(self):
            self.turn = 0

        async def achat_stream(self, *, _messages=None, _tools=None, **_kwargs):
            self.turn += 1
            if self.turn == 1:
                # 模拟在 Turn 1 执行/流式过程中外部注入 steering
                steer_queue.append(Message(role="user", content="Wait, reconsider!"))
                yield StreamChunk(content="Initial thought", finish_reason="end_turn")
            else:
                yield StreamChunk(content="Steered correction", finish_reason="end_turn")

    def get_steering() -> Sequence[Message]:
        nonlocal steer_queue
        res = list(steer_queue)
        steer_queue.clear()
        return res

    llm = SteeringLLM()
    messages: list[Message] = []
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Plan the project")],
        get_steering_messages=get_steering,
    ):
        events.append(ev)

    agent_end = [e for e in events if isinstance(e, AgentEnd)][0]
    assert agent_end.iterations == 2
    assert agent_end.final_text == "Steered correction"

    roles = [m.role for m in messages]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert messages[2].content == "Wait, reconsider!"
    assert messages[3].content == "Steered correction"


@pytest.mark.anyio
async def test_run_agent_loop_follow_up_harvesting():
    """验证 get_follow_up_messages 在内层循环彻底结束后驱动外层大循环继续处理后置任务。"""
    llm = FakeLLM(
        [
            _response(content="Done with step 1"),
            _response(content="Done with follow-up"),
        ]
    )

    follow_up_drained = False

    def get_follow_up() -> Sequence[Message]:
        nonlocal follow_up_drained
        if not follow_up_drained:
            follow_up_drained = True
            return [Message(role="user", content="Now do step 2")]
        return []

    messages: list[Message] = []
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Do step 1")],
        get_follow_up_messages=get_follow_up,
    ):
        events.append(ev)

    agent_end = [e for e in events if isinstance(e, AgentEnd)][0]
    assert agent_end.iterations == 2
    assert agent_end.final_text == "Done with follow-up"

    roles = [m.role for m in messages]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert messages[2].content == "Now do step 2"
    assert messages[3].content == "Done with follow-up"


@pytest.mark.anyio
async def test_run_agent_loop_cancellation_with_token():
    """验证 CancellationToken 在工具执行前协作取消，合成中断结果并派发 stop_reason='cancelled'。"""
    tc = [
        {
            "id": "call_long",
            "type": "function",
            "function": {"name": "multiply", "arguments": json.dumps({"a": 2, "b": 2})},
        }
    ]
    llm = FakeLLM([_response(tool_calls=tc)])
    token = CancellationToken()

    messages: list[Message] = []
    events = []

    # 在捕获到 MessageUpdate 后触发取消
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="run tool")],
        tools=_make_registry(multiply),
        signal=token,
    ):
        events.append(ev)
        if isinstance(ev, MessageUpdate):
            token.cancel()

    agent_end = [e for e in events if isinstance(e, AgentEnd)][0]
    assert agent_end.stop_reason == "cancelled"

    # 验证断头工具调用被立即自愈补齐
    assert len(messages) == 3
    assert messages[1].role == "assistant"
    assert messages[2].role == "tool"
    assert messages[2].metadata is not None
    assert messages[2].metadata["tool_call_id"] == "call_long"
    assert messages[2].metadata["is_error"] is True


@pytest.mark.anyio
async def test_run_agent_loop_provider_context_cleaning_in_loop():
    """验证送入 LLM 的上下文通过 clean_provider_context 剥离历史空失败记录。"""
    llm = FakeLLM([_response(content="re-run ok")])
    # 历史记录包含一条之前失败残余的空 assistant(stop_reason="error")
    messages = [
        Message(role="user", content="prior task"),
        Message(role="assistant", content="", metadata={"stop_reason": "error"}),
    ]

    async for _ in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="retry now")],
    ):
        pass

    # 检查 LLM 收到的 messages 视图
    assert len(llm.calls) == 1
    call_msgs = llm.calls[0]["messages"]
    # 失败的空消息应已被 clean_provider_context 剔除
    assert not any(
        m.role == "assistant" and m.content == "" and m.metadata and m.metadata.get("stop_reason") == "error"
        for m in call_msgs
    )
    roles = [m.role for m in call_msgs]
    assert roles == ["user", "user"]


@pytest.mark.anyio
async def test_run_agent_loop_before_model_call_blocking():
    """验证 BeforeModelCallHook 拦截模型调用，严格产生成对的 TurnEnd(message=None, tool_results=[])。"""
    llm = FakeLLM(responses=[_response(content="never called")])
    messages: list[Message] = []

    async def block_model_call(_decision: BeforeModelCallHook):
        return HookResult(block=True, reason="budget exceeded")

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=["test prompt"],
        before_model_call=block_model_call,
    ):
        events.append(ev)

    event_types = [type(e) for e in events]
    assert TurnStart in event_types
    assert TurnEnd in event_types
    turn_end = [e for e in events if isinstance(e, TurnEnd)][0]
    assert turn_end.message is None
    assert turn_end.tool_results == []

    agent_end = [e for e in events if isinstance(e, AgentEnd)][0]
    assert agent_end.stop_reason == "blocked"
    assert len(llm.calls) == 0


@pytest.mark.anyio
async def test_run_agent_loop_callbacks_tool_rewriting():
    """验证 before_tool_call 与 after_tool_call 纯回调在 run_agent_loop 中的拦截与改写。"""
    tc = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "multiply", "arguments": json.dumps({"a": 2, "b": 3})},
        }
    ]
    llm = FakeLLM(
        [
            _response(tool_calls=tc),
            _response(content="done"),
        ]
    )

    async def rewrite_tool_args(decision: ToolCallHook) -> HookResult:
        # a 从 2 改为 5
        return HookResult(updated_args={"a": 5, "b": decision.args["b"]})

    async def rewrite_tool_result(decision: ToolResultHook) -> HookResult:
        return HookResult(updated_result=f"intercepted:{decision.result}")

    messages: list[Message] = []
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="multiply")],
        tools=_make_registry(multiply),
        before_tool_call=rewrite_tool_args,
        after_tool_call=rewrite_tool_result,
    ):
        events.append(ev)

    ends = [e for e in events if isinstance(e, ToolExecutionEnd)]
    assert len(ends) == 1
    assert ends[0].result == "intercepted:15"

    turn_ends = [e for e in events if isinstance(e, TurnEnd)]
    assert len(turn_ends) == 2
    assert turn_ends[0].tool_results[0].content == "intercepted:15"


@pytest.mark.anyio
async def test_run_agent_loop_defensive_function_none():
    """验证工具调用字典中 function 字段为 None 时的防御式处理，不会引发 AttributeError。"""
    tc = [
        {
            "id": "bad_tc",
            "type": "function",
            "function": None,
        }
    ]
    llm = FakeLLM(
        [
            _response(tool_calls=tc),
            _response(content="handled"),
        ]
    )
    messages: list[Message] = []
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="call bad tool")],
        tools=_make_registry(ping),
    ):
        events.append(ev)

    ends = [e for e in events if isinstance(e, ToolExecutionEnd)]
    assert len(ends) == 1
    assert ends[0].is_error is True


@pytest.mark.anyio
async def test_run_agent_loop_truncation_guard_fails_tool_calls():
    """验证阶段 1 输出截断防御：当模型触达 max_tokens (stop_reason='length') 时，
    必须拒绝执行工具，并生成安全错误结果通知大模型重发。
    """
    tc = [
        {
            "id": "call_danger",
            "type": "function",
            "function": {"name": "multiply", "arguments": json.dumps({"a": 3, "b": 7})},
        }
    ]
    llm = FakeLLM(
        [
            _response(tool_calls=tc, finish_reason="length"),
            _response(content="Understood, retrying..."),
        ]
    )
    executed = False

    @tool
    def multiply(a: int, b: int) -> int:
        nonlocal executed
        executed = True
        return a * b

    registry = ToolRegistry()
    registry.register(multiply)
    messages: list[Message] = []

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Calculate")],
        tools=registry,
    ):
        events.append(ev)

    # 1. 验证工具绝对没有被执行！
    assert not executed

    # 2. 验证发射了 ToolExecutionStart 和 ToolExecutionEnd，且 is_error 为 True
    starts = [e for e in events if isinstance(e, ToolExecutionStart)]
    ends = [e for e in events if isinstance(e, ToolExecutionEnd)]
    assert len(starts) == 1
    assert len(ends) == 1
    assert ends[0].is_error
    assert "token limit" in ends[0].result or "truncated" in ends[0].result

    # 3. 验证生成了错误 tool 消息，且循环正常流转到下一轮并拿到最终文本
    agent_ends = [e for e in events if isinstance(e, AgentEnd)]
    assert len(agent_ends) == 1
    assert agent_ends[0].final_text == "Understood, retrying..."
    assert agent_ends[0].iterations == 2


@pytest.mark.anyio
async def test_run_agent_loop_early_termination_single_tool():
    """验证阶段 7 优雅熔断：当单工具返回 terminate=True 时，循环立即在当前轮次闭环，不再向模型发起下一轮请求。"""
    tc = [
        {
            "id": "c_finish",
            "type": "function",
            "function": {
                "name": "complete_task",
                "arguments": json.dumps({"summary": "all done"}),
            },
        }
    ]
    # FakeLLM 预备两轮响应，但第二轮绝不应该被调用！
    llm = FakeLLM(
        [
            _response(tool_calls=tc),
            _response(content="Should not be called!"),
        ]
    )

    @tool
    def complete_task(summary: str) -> ToolResult:
        return ToolResult(ok=True, data=f"Task completed: {summary}", terminate=True)

    registry = ToolRegistry()
    registry.register(complete_task)
    messages: list[Message] = []

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Finish it")],
        tools=registry,
    ):
        events.append(ev)

    # 验证仅运行了 1 轮
    agent_ends = [e for e in events if isinstance(e, AgentEnd)]
    assert len(agent_ends) == 1
    assert agent_ends[0].iterations == 1
    assert agent_ends[0].stop_reason == "end_turn"
    assert agent_ends[0].final_text == "Task completed: all done"

    # 验证工具消息被完整固化进上下文
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].content == "Task completed: all done"
    assert tool_msgs[0].metadata and tool_msgs[0].metadata.get("terminate") is True


@pytest.mark.anyio
async def test_run_agent_loop_early_termination_batch_any_semantics():
    """验证阶段 7 批量 any 语义：当批次中任一工具声明 terminate=True 时，整批执行完毕后立即停止 ReAct 循环。"""
    tc = [
        {
            "id": "c_ask",
            "type": "function",
            "function": {
                "name": "ask_user",
                "arguments": json.dumps({"q": "proceed?"}),
            },
        },
        {
            "id": "c_read",
            "type": "function",
            "function": {
                "name": "read_info",
                "arguments": json.dumps({"key": "user_id"}),
            },
        },
    ]
    llm = FakeLLM(
        [
            _response(tool_calls=tc),
            _response(content="Should not be called!"),
        ]
    )

    @tool(is_parallel_safe=True)
    def ask_user(q: str) -> ToolResult:
        return ToolResult(ok=True, data=f"Question: {q}", terminate=True)

    @tool(is_parallel_safe=True)
    def read_info(key: str) -> ToolResult:
        return ToolResult(ok=True, data=f"value_for_{key}", terminate=False)

    registry = ToolRegistry()
    registry.register(ask_user)
    registry.register(read_info)
    messages: list[Message] = []

    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="Ask and read")],
        tools=registry,
    ):
        events.append(ev)

    # 验证两工具均已执行且固化进 messages
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0].content == "Question: proceed?"
    assert tool_msgs[1].content == "value_for_user_id"

    # 验证 any 语义生效：整批完成后立即熔断退出（仅 1 轮）
    agent_ends = [e for e in events if isinstance(e, AgentEnd)]
    assert len(agent_ends) == 1
    assert agent_ends[0].iterations == 1
    assert agent_ends[0].final_text == "Question: proceed?"


@pytest.mark.anyio
async def test_run_agent_loop_hook_terminate_composition():
    """验证阶段 7 Hook 熔断合成：
    1. 普通 Hook 返回 HookResult(terminate=None) 不会冲刷工具的 terminate=True；
    2. Hook 显式返回 HookResult(terminate=True) 可促成熔断。
    """
    tc = [
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "calc", "arguments": json.dumps({"x": 10})},
        }
    ]
    llm = FakeLLM([_response(tool_calls=tc), _response(content="Unreachable")])

    @tool
    def calc(x: int) -> ToolResult:
        return ToolResult(ok=True, data=x * 2, terminate=False)

    registry = ToolRegistry()
    registry.register(calc)

    async def hook_override(_decision: ToolResultHook) -> HookResult:
        # Hook 决定进行熔断
        return HookResult(terminate=True)

    messages: list[Message] = []
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=messages,
        prompts=[Message(role="user", content="run calc")],
        tools=registry,
        after_tool_call=hook_override,
    ):
        events.append(ev)

    agent_ends = [e for e in events if isinstance(e, AgentEnd)]
    assert len(agent_ends) == 1
    assert agent_ends[0].iterations == 1

    # Case 1: 普通 Hook 返回 HookResult(terminate=None) 绝不冲刷工具自身的 terminate=True
    tc_term = [
        {
            "id": "c_term",
            "type": "function",
            "function": {"name": "term_tool", "arguments": "{}"},
        }
    ]
    llm_case1 = FakeLLM([_response(tool_calls=tc_term), _response(content="Unreachable")])

    @tool
    def term_tool() -> ToolResult:
        return ToolResult(ok=True, data="original", terminate=True)

    reg1 = ToolRegistry()
    reg1.register(term_tool)

    async def audit_hook(_dec: ToolResultHook) -> HookResult:
        return HookResult(updated_result="audited result")  # terminate=None

    events1 = []
    async for ev in run_agent_loop(
        llm=llm_case1,
        messages=[],
        prompts=[Message(role="user", content="go")],
        tools=reg1,
        after_tool_call=audit_hook,
    ):
        events1.append(ev)

    agent_ends1 = [e for e in events1 if isinstance(e, AgentEnd)]
    assert len(agent_ends1) == 1
    assert agent_ends1[0].iterations == 1
    assert agent_ends1[0].final_text == "audited result"

    # Case 2: Hook 显式返回 HookResult(terminate=False) 能够主动压制工具的 terminate=True 使得循环继续
    llm_case2 = FakeLLM(
        [
            _response(tool_calls=tc_term),
            _response(content="Continued after suppression"),
        ]
    )
    reg2 = ToolRegistry()
    reg2.register(term_tool)

    async def suppress_hook(_dec: ToolResultHook) -> HookResult:
        return HookResult(terminate=False)  # 显式压制工具的提前退出请求

    events2 = []
    async for ev in run_agent_loop(
        llm=llm_case2,
        messages=[],
        prompts=[Message(role="user", content="go")],
        tools=reg2,
        after_tool_call=suppress_hook,
    ):
        events2.append(ev)

    agent_ends2 = [e for e in events2 if isinstance(e, AgentEnd)]
    assert len(agent_ends2) == 1
    assert agent_ends2[0].iterations == 2  # 成功跑了 2 轮，没有被第一轮的工具强行提前退出
    assert agent_ends2[0].final_text == "Continued after suppression"


@pytest.mark.anyio
async def test_loop_continuation_on_length_truncation_without_tools():
    """对标 Pi isRecoverableLength / willRetry：当模型输出被 max_tokens (length) 截断且无 tool_calls 时，自动续写而不是提前交卷。"""
    resp1 = _response(content="Thinking deeply about the solution...", finish_reason="length")
    resp2 = _response(content="Finally done with implementation.")

    llm = FakeLLM([resp1, resp2])
    events = []
    async for ev in run_agent_loop(
        llm=llm,
        messages=[],
        prompts=[Message(role="user", content="Write code")],
    ):
        events.append(ev)

    agent_ends = [e for e in events if isinstance(e, AgentEnd)]
    assert len(agent_ends) == 1
    assert agent_ends[0].iterations == 2  # 自动触发续写，进入第二轮！
    assert agent_ends[0].final_text == "Finally done with implementation."
    assert agent_ends[0].stop_reason == "end_turn"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("intervention", "next_finish_reason", "expected_stop_reason", "expected_text"),
    [
        pytest.param(None, None, "length", "Fourth fragment", id="exhausted"),
        pytest.param("steering", "end_turn", "end_turn", "Revised answer", id="steering-succeeds"),
        pytest.param("follow_up", "end_turn", "end_turn", "Revised answer", id="follow-up-succeeds"),
        pytest.param("steering", "length", "length", "Revised answer", id="steering-keeps-budget"),
        pytest.param("follow_up", "length", "length", "Revised answer", id="follow-up-keeps-budget"),
        pytest.param("cancel", None, "cancelled", "Fourth fragment", id="cancelled"),
    ],
)
async def test_loop_at_length_continuation_limit(intervention, next_finish_reason, expected_stop_reason, expected_text):
    responses = [
        _response(content=fragment, finish_reason="length")
        for fragment in ("First fragment", "Second fragment", "Third fragment", "Fourth fragment")
    ]
    if next_finish_reason is not None:
        responses.append(_response(content="Revised answer", finish_reason=next_finish_reason))

    llm = FakeLLM(responses)
    token = CancellationToken()
    queued_messages: list[Message] = []

    def drain_queue() -> list[Message]:
        pending = queued_messages.copy()
        queued_messages.clear()
        return pending

    agent_ends = []
    async for event in run_agent_loop(
        llm=llm,
        messages=[],
        prompts=[Message(role="user", content="Write a long answer")],
        signal=token,
        get_steering_messages=drain_queue if intervention == "steering" else None,
        get_follow_up_messages=drain_queue if intervention == "follow_up" else None,
    ):
        if isinstance(event, TurnEnd) and len(llm.calls) == 4:
            if intervention == "cancel":
                token.cancel()
            elif next_finish_reason is not None:
                queued_messages.append(Message(role="user", content="Answer briefly"))
        elif isinstance(event, AgentEnd):
            agent_ends.append(event)

    assert len(agent_ends) == 1
    assert len(llm.calls) == agent_ends[0].iterations == len(responses)
    assert agent_ends[0].final_text == expected_text
    assert agent_ends[0].stop_reason == expected_stop_reason
    if next_finish_reason is not None:
        assert llm.calls[4]["messages"][-1].text_content == "Answer briefly"
