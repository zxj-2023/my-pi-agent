"""工具声明与分发 —— 核心模型与装饰器（Pydantic 驱动）。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, get_type_hints, overload

from pydantic import BaseModel, ConfigDict, RootModel, ValidationError, create_model


DEFAULT_TOOL_MAX_BYTES = 50 * 1024  # 51,200 bytes (50KB)
DEFAULT_TOOL_MAX_LINES = 2000


def truncate_tool_output(
    content: str,
    max_bytes: int = DEFAULT_TOOL_MAX_BYTES,
    max_lines: int = DEFAULT_TOOL_MAX_LINES,
) -> str:
    """对齐 Pi 原厂 truncate.ts：在工具执行期对超长输出进行不可变截断（50KB 或 2000行）。

    保证工具输出进入会话消息历史时即已定型，永不随后续轮次发生就地篡改。
    """
    if not content:
        return ""

    encoded = content.encode("utf-8", errors="replace")
    total_bytes = len(encoded)
    lines = content.splitlines(keepends=True)
    total_lines = len(lines)

    truncated_by_bytes = total_bytes > max_bytes
    truncated_by_lines = total_lines > max_lines

    if not truncated_by_bytes and not truncated_by_lines:
        return content

    # 1. 先按行截断（保留前 max_lines 行）
    if truncated_by_lines:
        lines = lines[:max_lines]
        content = "".join(lines)
        encoded = content.encode("utf-8", errors="replace")

    # 2. 再按字节截断（确保不超过 max_bytes）
    if len(encoded) > max_bytes:
        cut_bytes = encoded[:max_bytes]
        content = cut_bytes.decode("utf-8", errors="ignore")
        last_nl = content.rfind("\n")
        if last_nl > 0:
            content = content[: last_nl + 1]

    orig_kb = total_bytes / 1024
    trunc_kb = len(content.encode("utf-8")) / 1024
    notice = f"\n[Output truncated: showing {len(content.splitlines())} of {total_lines} lines ({trunc_kb:.1f}KB of {orig_kb:.1f}KB)]"
    return content.rstrip() + notice


@dataclass
class ToolResult:
    """工具执行结果：成功/失败 + 数据或错误消息 + 结构化元数据。"""

    ok: bool
    data: Any = None
    error: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    terminate: bool = False

    @property
    def content(self) -> str:
        """输出文本内容便捷属性。"""
        return str(self.data if self.ok else (self.error or ""))

    def serialize(self) -> Any:
        """转成写入 messages 的内容。多模态内容块列表完整保留，普通文本执行 50KB/2000行 截断。"""
        if not self.ok:
            raw = self.error or "Unknown error"
            return truncate_tool_output(str(raw))
        if isinstance(self.data, list):
            # 检查是否为多模态内容块列表 (ContentBlock)
            is_multimodal = any(isinstance(item, dict) and item.get("type") in ("image", "text") for item in self.data)
            if is_multimodal:
                return self.data
        return truncate_tool_output(str(self.data))


_FRAMEWORK_RESERVED_PARAMS: frozenset[str] = frozenset({"on_update", "signal", "tool_call_id"})


def _validated_model_kwargs(model: BaseModel) -> dict[str, Any]:
    """按顶层字段规则组装工具参数，保留校验后的 Python 对象。"""
    if isinstance(model, RootModel):
        return {**model.root}

    model_type = type(model)
    by_alias = model_type.model_config.get("serialize_by_alias", False)
    # 直接读取已存储的字段，避免同名属性遮蔽，也允许校验后删除字段。
    values = vars(model)
    kwargs: dict[str, Any] = {}
    for name, info in model_type.model_fields.items():
        if info.exclude or name not in values:
            continue
        value = values[name]
        exclude_if = getattr(info, "exclude_if", None)
        if exclude_if is not None and exclude_if(value):
            continue
        alias = info.serialization_alias
        kwargs[alias if by_alias and alias is not None else name] = value

    kwargs.update(model.__pydantic_extra__ or {})
    computed_fields = model_type.model_computed_fields
    if isinstance(computed_fields, property):  # 早期 Pydantic v2 通过实例公开此属性。
        computed_fields = model.model_computed_fields
    for name, computed_info in computed_fields.items():
        value = getattr(model, name)
        exclude_if = getattr(computed_info, "exclude_if", None)
        if exclude_if is not None and exclude_if(value):
            continue
        alias = computed_info.alias
        kwargs[alias if by_alias and alias is not None else name] = value
    return kwargs


class Tool:
    """一个可被模型调用的工具：函数本体 + 参数模型/原始Schema + 协议转换 + 超时与并发配置。"""

    func: Callable[..., Any]
    name: str
    description: str
    prompt_snippet: str
    prompt_guidelines: list[str]
    raw_schema: dict[str, Any] | None
    timeout: float | None
    is_parallel_safe: bool
    is_async: bool
    params_model: type[BaseModel] | None
    is_mcp: bool = False
    hidden: bool = False

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        prompt_snippet: str | None = None,
        prompt_guidelines: Sequence[str] | None = None,
        params_model: type[BaseModel] | None = None,
        raw_schema: dict[str, Any] | None = None,
        timeout: float | None = None,
        is_parallel_safe: bool = False,
        is_mcp: bool = False,
        hidden: bool = False,
    ):
        self.func = func
        self.name = name or func.__name__
        self.description = description or (inspect.getdoc(func) or "")
        self.prompt_snippet = prompt_snippet if prompt_snippet is not None else self._extract_summary(self.description)
        self.prompt_guidelines = list(prompt_guidelines) if prompt_guidelines else []
        self.raw_schema = raw_schema
        self.timeout = timeout
        self.is_parallel_safe = is_parallel_safe
        self.is_mcp = is_mcp
        self.hidden = hidden
        self.is_async = inspect.iscoroutinefunction(func)
        sig = inspect.signature(func)
        self._accepts_on_update = "on_update" in sig.parameters
        self._accepts_signal = "signal" in sig.parameters
        self._accepts_tool_call_id = "tool_call_id" in sig.parameters
        self.params_model = params_model or (None if raw_schema else self._create_params_model(func))

    @staticmethod
    def _extract_summary(desc: str) -> str:
        """从 description 中安全提取第一句作为 prompt_snippet 极简概要。"""
        if not desc:
            return ""
        line = desc.strip().split("\n")[0].strip()
        if not line:
            return ""
        for sep in (". ", "。", "."):
            if sep in line:
                line = line.split(sep)[0].strip()
                break
        return line

    def _create_params_model(self, func: Callable[..., Any]) -> type[BaseModel]:
        """从函数签名动态建模（pydantic create_model）。"""
        hints = get_type_hints(func)
        fields: dict[str, Any] = {}
        for param_name, param in inspect.signature(func).parameters.items():
            if param_name in _FRAMEWORK_RESERVED_PARAMS:
                continue
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                raise TypeError(
                    f"tool '{func.__name__}': parameter '{param_name}' is "
                    "*args/**kwargs, which is not supported（不支持）"
                )
            if param_name not in hints:
                raise TypeError(
                    f"tool '{func.__name__}': parameter '{param_name}' has no type annotation（没有类型标注）"
                )
            default = ... if param.default is inspect.Parameter.empty else param.default
            fields[param_name] = (hints[param_name], default)

        try:
            model = create_model(
                f"{func.__name__}_Args",
                __config__=ConfigDict(extra="forbid"),  # 多余参数 → 校验错误
                **fields,
            )
            return model
        except Exception as exc:  # 无法建模的类型 → 装饰时明确失败
            raise TypeError(f"tool '{func.__name__}': cannot build parameter schema: {exc}") from exc

    def to_openai_schema(self) -> dict[str, Any]:
        """生成 OpenAI tools 参数。"""
        if self.raw_schema is not None:
            params = self.raw_schema
        elif self.params_model is not None:
            params = self.params_model.model_json_schema()
        else:
            params = {}
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": params,
            },
        }

    async def execute(
        self,
        args: dict[str, Any],
        signal: Any | None = None,
        on_update: Callable[[Any], None] | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        """校验 + 执行，永不抛（错误全部转 ToolResult）。自动适配 sync/async 函数。"""
        if signal is not None:
            is_canc = getattr(signal, "is_cancelled", None)
            cancelled = is_canc() if callable(is_canc) else getattr(signal, "cancelled", False)
            if cancelled:
                return ToolResult(ok=False, error="Tool call interrupted by user")

        accepting_updates = True

        def guarded_on_update(partial: Any) -> None:
            if accepting_updates and on_update is not None:
                on_update(partial)

        extra_kwargs: dict[str, Any] = {}
        if self._accepts_on_update:
            extra_kwargs["on_update"] = guarded_on_update
        if self._accepts_signal:
            extra_kwargs["signal"] = signal
        if self._accepts_tool_call_id and tool_call_id is not None:
            extra_kwargs["tool_call_id"] = tool_call_id

        try:
            call_args: tuple[dict[str, Any], ...]
            if self.params_model is None:
                call_args = (args,)
                kwargs = extra_kwargs
            else:
                try:
                    validated = self.params_model.model_validate(args)
                except ValidationError as exc:
                    return ToolResult(ok=False, error=str(exc))
                call_args = ()
                kwargs = _validated_model_kwargs(validated)
                kwargs.update(extra_kwargs)

            def func_call() -> Any:
                return self.func(*call_args, **kwargs)

            async def async_func_call() -> Any:
                return await self.func(*call_args, **kwargs)

            if self.is_async:
                if self.timeout is not None and self.timeout > 0:
                    result = await asyncio.wait_for(async_func_call(), timeout=self.timeout)
                else:
                    result = await async_func_call()
            else:
                if self.timeout is not None and self.timeout > 0:
                    result = await asyncio.wait_for(asyncio.to_thread(func_call), timeout=self.timeout)
                else:
                    result = await asyncio.to_thread(func_call)
        except asyncio.TimeoutError:
            return ToolResult(ok=False, error=f"Tool '{self.name}' timed out after {self.timeout}s")
        except Exception as exc:  # 工具错误 → 消息，喂回模型
            return ToolResult(ok=False, error=f"Error executing tool '{self.name}': {exc}")
        finally:
            accepting_updates = False

        if isinstance(result, ToolResult):
            return result
        return ToolResult(ok=True, data=result)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """直接调用工具函数本体。"""
        return self.func(*args, **kwargs)


@overload
def tool(
    func: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    prompt_snippet: str | None = None,
    prompt_guidelines: Sequence[str] | None = None,
    params_model: type[BaseModel] | None = None,
    raw_schema: dict[str, Any] | None = None,
    timeout: float | None = None,
    is_parallel_safe: bool = False,
) -> Tool: ...


@overload
def tool(
    func: None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    prompt_snippet: str | None = None,
    prompt_guidelines: Sequence[str] | None = None,
    params_model: type[BaseModel] | None = None,
    raw_schema: dict[str, Any] | None = None,
    timeout: float | None = None,
    is_parallel_safe: bool = False,
) -> Callable[[Callable[..., Any]], Tool]: ...


def tool(
    func: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    prompt_snippet: str | None = None,
    prompt_guidelines: Sequence[str] | None = None,
    params_model: type[BaseModel] | None = None,
    raw_schema: dict[str, Any] | None = None,
    timeout: float | None = None,
    is_parallel_safe: bool = False,
) -> Tool | Callable[[Callable[..., Any]], Tool]:
    """@tool 装饰器：支持 @tool 与 @tool(name=..., description=..., params_model=...)。

    schema 生成由 pydantic 驱动：参数类型支持 pydantic 全集（list/dict/Optional/嵌套等），
    允许默认值；无标注参数与 *args/**kwargs 在装饰时抛 TypeError（明确失败）。
    """

    def decorator(f: Callable[..., Any]) -> Tool:
        return Tool(
            func=f,
            name=name,
            description=description,
            prompt_snippet=prompt_snippet,
            prompt_guidelines=prompt_guidelines,
            params_model=params_model,
            raw_schema=raw_schema,
            timeout=timeout,
            is_parallel_safe=is_parallel_safe,
        )

    if func is None:
        return decorator
    return decorator(func)
