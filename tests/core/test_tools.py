"""tools.py 离线测试：schema 生成（装饰期）+ Tool 类能力（执行期）。

无需 API key。测试清单对应 docs/core/01-tool-system.md。
"""

from typing import Literal

import pytest
from pydantic import BaseModel

from my_agent_core.tools import Tool, ToolResult, tool

# ---------- 异步与并发能力 ----------


@pytest.mark.anyio
async def test_tool_async_and_sync_functions():
    """Tool.execute 统一支持 async 协程与普通同步函数（线程池包装）。"""
    import asyncio

    @tool(is_parallel_safe=True)
    async def async_add(a: int, b: int) -> int:
        await asyncio.sleep(0.01)
        return a + b

    @tool
    def sync_mul(a: int, b: int) -> int:
        return a * b

    assert async_add.is_parallel_safe is True
    assert sync_mul.is_parallel_safe is False

    res1 = await async_add.execute({"a": 2, "b": 3})
    assert res1.ok is True
    assert res1.data == 5

    res2 = await sync_mul.execute({"a": 4, "b": 5})
    assert res2.ok is True
    assert res2.data == 20


# ---------- 执行期：嵌套模型参数 ----------


@pytest.mark.anyio
async def test_tool_nested_model_argument_preserves_instance():
    """嵌套 BaseModel 参数必须按模型实例传入，不能被 model_dump 拍扁成 dict。"""

    class EditOp(BaseModel):
        path: str
        old_text: str
        new_text: str

    class PatchSpec(BaseModel):
        edits: list[EditOp]
        dry_run: bool = False

    @tool
    def apply_patch(spec: PatchSpec) -> str:
        assert isinstance(spec, PatchSpec), type(spec)
        assert all(isinstance(e, EditOp) for e in spec.edits)
        return f"{len(spec.edits)} edits"

    result = await apply_patch.execute(
        {
            "spec": {
                "edits": [
                    {"path": "a.py", "old_text": "x = 1", "new_text": "x = 2"},
                    {"path": "b.py", "old_text": "y = 1", "new_text": "y = 2"},
                ]
            }
        }
    )
    assert result.ok is True
    assert result.data == "2 edits"


@pytest.mark.anyio
async def test_tool_list_of_models_preserves_instances():
    """list[BaseModel] 参数同样必须保留模型实例。"""

    class EditOp(BaseModel):
        path: str
        old_text: str
        new_text: str

    @tool
    def apply_edits(edits: list[EditOp]) -> str:
        assert all(isinstance(e, EditOp) for e in edits)
        return f"{len(edits)} edits"

    result = await apply_edits.execute(
        {
            "edits": [
                {"path": "a.py", "old_text": "x = 1", "new_text": "x = 2"},
                {"path": "b.py", "old_text": "y = 1", "new_text": "y = 2"},
            ]
        }
    )
    assert result.ok is True
    assert result.data == "2 edits"


# ---------- 装饰期：schema 生成（规格 §7 #1–#8） ----------


def test_schema_basic_types():
    """#1 基本类型 → JSON Schema 类型名。"""

    @tool
    def f(a: int, b: str, c: float, d: bool) -> None:
        """doc"""

    params = f.to_openai_schema()["function"]["parameters"]
    assert params["type"] == "object"
    assert params["required"] == ["a", "b", "c", "d"]
    assert params["properties"]["a"]["type"] == "integer"
    assert params["properties"]["b"]["type"] == "string"
    assert params["properties"]["c"]["type"] == "number"
    assert params["properties"]["d"]["type"] == "boolean"


def test_schema_zero_params():
    """#2 零参数工具。"""

    @tool
    def f() -> str:
        """doc"""
        return ""

    params = f.to_openai_schema()["function"]["parameters"]
    assert params["type"] == "object"
    assert params["properties"] == {}


def test_schema_default_values():
    """#3 默认值参数 → 不进 required，schema 含 default。"""

    @tool
    def f(city: str, retries: int = 3) -> None:
        """doc"""

    params = f.to_openai_schema()["function"]["parameters"]
    assert params["required"] == ["city"]
    assert params["properties"]["retries"]["type"] == "integer"
    assert params["properties"]["retries"]["default"] == 3


def test_schema_optional():
    """#4 Optional：无默认值仍必填（anyOf 形式）；= None 时可选。"""

    @tool
    def f(a: int | None, b: int | None = None) -> None:
        """doc"""

    params = f.to_openai_schema()["function"]["parameters"]
    props = params["properties"]
    assert params["required"] == ["a"]
    assert props["a"]["anyOf"] == [{"type": "integer"}, {"type": "null"}]
    assert props["b"]["anyOf"] == [{"type": "integer"}, {"type": "null"}]
    assert props["b"]["default"] is None


def test_schema_complex_types():
    """#5 list / dict / Literal / 嵌套 BaseModel。"""

    class Address(BaseModel):
        city: str

    @tool
    def f(
        tags: list[str],
        meta: dict[str, int],
        mode: Literal["fast", "slow"],
        addr: Address,
    ) -> None:
        """doc"""

    params = f.to_openai_schema()["function"]["parameters"]
    props = params["properties"]
    assert props["tags"]["type"] == "array"
    assert props["tags"]["items"] == {"type": "string"}
    assert props["meta"]["type"] == "object"
    assert props["meta"]["additionalProperties"] == {"type": "integer"}
    assert props["mode"]["enum"] == ["fast", "slow"]
    assert props["addr"] == {"$ref": "#/$defs/Address"}
    assert params["$defs"]["Address"]["properties"]["city"]["type"] == "string"


def test_reject_missing_annotation():
    """#7a 无类型标注 → 装饰时 TypeError。"""
    with pytest.raises(TypeError, match="没有类型标注"):

        @tool
        def f(city) -> None:  # noqa: ANN001
            """doc"""


def test_reject_varargs():
    """#7b *args / **kwargs → 装饰时 TypeError。"""
    with pytest.raises(TypeError, match="不支持"):

        @tool
        def f(*args: int) -> None:
            """doc"""

    with pytest.raises(TypeError, match="不支持"):

        @tool
        def g(**kwargs: int) -> None:
            """doc"""


def test_name_and_description():
    """#8 name / description 取自函数名 / docstring。"""

    @tool
    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return ""

    assert get_weather.name == "get_weather"
    assert get_weather.description == "Get the weather for a city."


# ---------- Tool 类能力（新增） ----------


def test_tool_name_override():
    """name 覆盖：@tool(name=...)。"""
    from my_agent_core.tools import tool as _tool

    @_tool(name="get_weather_v2")
    def f(city: str) -> str:
        """doc"""
        return ""

    assert f.name == "get_weather_v2"


def test_tool_description_override():
    """description 覆盖：@tool(description=...)。"""
    from my_agent_core.tools import tool as _tool

    @_tool(description="Override desc")
    def f(city: str) -> str:
        """Original doc"""
        return ""

    assert f.description == "Override desc"


@pytest.mark.anyio
async def test_tool_params_model_override():
    """params_model 覆盖：外部传入 BaseModel。"""
    from pydantic import BaseModel as BM

    from my_agent_core.tools import tool as _tool

    class MyArgs(BM):
        city: str

    @_tool(params_model=MyArgs)
    def f(city: str) -> str:
        """doc"""
        return city

    assert f.params_model is MyArgs
    result = await f.execute({"city": "北京"})
    assert result.ok and result.data == "北京"


def test_tool_factory_usage():
    """@tool() 带括号与 @tool 不带括号两种用法等价。"""
    from my_agent_core.tools import tool as _tool

    @_tool()
    def a(x: int) -> int:
        """doc"""
        return x

    @_tool
    def b(x: int) -> int:
        """doc"""
        return x

    assert a.name == "a" and b.name == "b"
    # 两种用法等价：参数结构一致（title/类名噪音不同，比较语义字段）
    assert (
        a.to_openai_schema()["function"]["parameters"]["properties"]
        == b.to_openai_schema()["function"]["parameters"]["properties"]
    )
    assert (
        a.to_openai_schema()["function"]["parameters"]["required"]
        == b.to_openai_schema()["function"]["parameters"]["required"]
    )


def test_tool_callable():
    """__call__ 直接调用函数本体。"""

    @tool
    def multiply(a: int, b: int) -> int:
        """Multiply two integers."""
        return a * b

    assert multiply(6, 7) == 42


@pytest.mark.anyio
async def test_tool_execute_success():
    """execute 成功 → ToolResult(ok=True, data=...)。"""

    @tool
    def multiply(a: int, b: int) -> int:
        """Multiply two integers."""
        return a * b

    result = await multiply.execute({"a": 6, "b": 7})
    assert result.ok is True
    assert result.data == 42
    assert result.error is None


@pytest.mark.anyio
async def test_tool_execute_validation_error():
    """execute 校验失败 → ToolResult(ok=False)，永不抛。"""

    @tool
    def f(a: int) -> int:
        """doc"""
        return a

    result = await f.execute({"a": "abc"})
    assert result.ok is False
    assert result.error is not None
    assert "Input should be a valid integer" in result.error


@pytest.mark.anyio
async def test_tool_execute_tool_exception():
    """execute 工具异常 → ToolResult(ok=False)，永不抛。"""

    @tool
    def boom(x: int) -> int:
        """Always fails."""
        raise RuntimeError("kaboom")

    result = await boom.execute({"x": 1})
    assert result.ok is False
    assert result.error == "Error executing tool 'boom': kaboom"


def test_tool_result_serialize():
    """ToolResult.serialize：成功返回 str(data)，失败返回错误文本。"""
    assert ToolResult(ok=True, data=42).serialize() == "42"
    assert ToolResult(ok=False, error="bad").serialize() == "bad"
    assert ToolResult(ok=False).serialize() == "Unknown error"


def test_tool_result_meta():
    """ToolResult 支持携带结构化元数据 meta。"""
    res = ToolResult(ok=True, data="hello", meta={"server": "test_server", "latency_ms": 12})
    assert res.ok is True
    assert res.meta["server"] == "test_server"
    assert res.meta["latency_ms"] == 12


@pytest.mark.anyio
async def test_tool_with_raw_schema_and_timeout():
    """Tool 支持传入 raw_schema 与 timeout，绕过 pydantic 函数注解推导。"""
    raw_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "limit": {"type": "integer", "default": 10},
        },
        "required": ["query"],
    }

    def my_handler(args: dict) -> str:
        return f"Query: {args.get('query')}, Limit: {args.get('limit', 10)}"

    tool_instance = Tool(
        func=my_handler,
        name="external_search",
        description="External search service",
        raw_schema=raw_schema,
        timeout=45.0,
    )

    # 1. 验证 Schema 生成直接使用 raw_schema
    schema = tool_instance.to_openai_schema()
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "external_search"
    assert schema["function"]["description"] == "External search service"
    assert schema["function"]["parameters"] == raw_schema

    # 2. 验证 execute 直接传字典
    res = await tool_instance.execute({"query": "python", "limit": 5})
    assert res.ok is True
    assert res.data == "Query: python, Limit: 5"
    assert tool_instance.timeout == 45.0


@pytest.mark.anyio
async def test_tool_execute_cancelled_signal():
    """Tool.execute 收到已取消 signal 时立即返回中断结果，不执行底层函数。"""
    executed = False

    @tool
    def mutate(val: int) -> int:
        nonlocal executed
        executed = True
        return val * 2

    class DummySignal:
        def is_cancelled(self) -> bool:
            return True

    res = await mutate.execute({"val": 10}, signal=DummySignal())
    assert res.ok is False
    assert res.error == "Tool call interrupted by user"
    assert executed is False


@pytest.mark.anyio
async def test_tool_execute_timeout_enforcement():
    """Tool.execute 严格执行配置的 timeout 超时终结，超时后返回 ToolResult 错误。"""
    import asyncio

    @tool(timeout=0.05)
    async def slow_func(x: int) -> int:
        await asyncio.sleep(0.5)
        return x

    res = await slow_func.execute({"x": 42})
    assert res.ok is False
    assert "timed out after 0.05s" in str(res.error)


def test_truncate_tool_output_noop():
    """正常短输出不做截断，原样保留。"""
    from my_agent_core.tools.core import truncate_tool_output

    text = "Hello world\nLine 2"
    assert truncate_tool_output(text) == text


def test_truncate_tool_output_bytes():
    """超 50KB (51,200 bytes) 输出截断并附带大小提示。"""
    from my_agent_core.tools.core import truncate_tool_output

    large_text = "a" * 100_000
    res = truncate_tool_output(large_text, max_bytes=51_200)
    assert len(res.encode("utf-8")) <= 51_500  # including notice
    assert "[Output truncated" in res
    assert "100.0KB" in res or "97.7KB" in res or "100000" in res or "KB" in res


def test_truncate_tool_output_lines():
    """超 2000 行输出截断，行数不超过 2000。"""
    from my_agent_core.tools.core import truncate_tool_output

    lines = "\n".join([f"Line {i}" for i in range(3000)])
    res = truncate_tool_output(lines, max_lines=2000)
    assert "[Output truncated" in res
    assert len(res.splitlines()) <= 2005  # 2000 lines + notice

