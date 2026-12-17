"""Anthropic Messages API Provider"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import httpx

from app.ai import call_budget, usage_tracker
from app.ai.provider import (
    CACHE_BLOCKS_KEY,
    CACHE_BREAK_KEY,
    CONNECT_DOWN_TTL,
    CONNECT_ERRORS,
    DOWN_HINT,
    LLMProvider,
    StreamDelta,
    THINKING_BLOCKS_KEY,
    TRANSIENT_ERRORS,
    ToolCall,
    clean_headers,
    endpoint_is_down,
    ensure_conversation_turn,
    get_shared_http_client,
    http_error_detail,
    is_retryable_status,
    iter_sse_data_lines,
    mark_endpoint_down,
    retry_delay_seconds,
    strip_provider_keys,
)

logger = logging.getLogger(__name__)


def tools_to_anthropic(tools: list[dict]) -> list[dict]:
    """OpenAI function schema → Anthropic 工具格式（统一入口约定为 OpenAI 风格）。"""
    out = []
    for tool in tools or []:
        fn = tool.get("function") or {}
        out.append({
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def messages_to_anthropic(messages: list[dict]) -> list[dict]:
    """把统一（OpenAI 风格）的对话消息翻译成 Anthropic 格式。

    - assistant 带 tool_calls（或扩展思考块）→ assistant content 里的 thinking/text/tool_use 块；
    - role="tool"（工具结果）→ user content 里的 tool_result 块；
    - 其余消息原样透传（system 已由调用方剥离）。
    """
    out: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        thinking_blocks = list(msg.get(THINKING_BLOCKS_KEY) or [])
        if role == "assistant" and (msg.get("tool_calls") or thinking_blocks):
            content: list[dict] = [dict(b) for b in thinking_blocks if isinstance(b, dict)]
            if msg.get("content"):
                content.append({"type": "text", "text": msg["content"]})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                content.append({
                    "type": "tool_use",
                    "id": call.get("id", ""),
                    "name": fn.get("name", ""),
                    "input": args,
                })
            out.append({"role": "assistant", "content": content})
        elif role == "tool":
            out.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id", ""),
                    "content": msg.get("content", ""),
                }],
            })
        else:
            cleaned = {k: v for k, v in msg.items() if k != THINKING_BLOCKS_KEY} if THINKING_BLOCKS_KEY in msg else msg
            out.append(cleaned)
    return out


def _with_cache_break(msg: dict) -> dict:
    """在这条消息的末尾打缓存断点（返回副本，不改调用方数据）。

    字符串 content 要先展开成 text 块才能挂 cache_control；带 tool_calls 的 assistant
    消息由 messages_to_anthropic 另行翻译，这里不碰（历史尾部本就不会是它）。
    """
    content = msg.get("content")
    mark = {"type": "ephemeral", "ttl": "1h"}
    if isinstance(content, str) and content and not msg.get("tool_calls"):
        return {**msg, "content": [{"type": "text", "text": content, "cache_control": mark}]}
    if isinstance(content, list) and content:
        return {**msg, "content": [*content[:-1], {**content[-1], "cache_control": mark}]}
    return msg


def _apply_json_response_format(
    system_blocks: list[dict] | None, response_format: dict | None,
) -> list[dict] | None:
    """Anthropic 无原生 OpenAI response_format 字段：在系统块尾部附加严格 JSON 约束。"""
    if not isinstance(response_format, dict):
        return system_blocks
    rtype = response_format.get("type")
    if rtype == "json_object":
        instruction = (
            "输出格式硬约束：只输出一个合法 JSON object，不要 Markdown 代码围栏，不要前后解释文字。"
        )
    elif rtype == "json_schema":
        schema = (response_format.get("json_schema") or {}).get("schema")
        schema_str = json.dumps(schema, ensure_ascii=False) if isinstance(schema, dict) else ""
        instruction = (
            "输出格式硬约束：只输出一个严格符合下方 JSON Schema 的 JSON object，"
            "不要 Markdown 代码围栏，不要前后解释文字。"
            + (f"\nSchema: {schema_str}" if schema_str else "")
        )
    else:
        return system_blocks
    blocks = list(system_blocks or [])
    blocks.append({"type": "text", "text": instruction})
    return blocks


class AnthropicProvider(LLMProvider):
    """Anthropic Messages API 实现"""

    def __init__(
        self,
        model: str = "claude-sonnet-4-20250514",
        base_url: str = "",
        api_key: str = "",
        extra_headers: dict[str, str] | None = None,
    ):
        self.model = model
        self._api_key = api_key
        self._extra_headers = clean_headers(extra_headers)
        self._client = get_shared_http_client(timeout=120.0)
        base = base_url.rstrip("/") if base_url else "https://api.anthropic.com"
        self._api_url = f"{base}/v1/messages"
        self.last_usage: dict | None = None

    def _set_usage(self, u: dict | None) -> None:
        """把 Anthropic 的 {input_tokens, output_tokens} 归一为 OpenAI 形态，下游统一读 prompt_tokens。

        缓存读写量一并带出（``cache_read_input_tokens`` / ``cache_creation_input_tokens``）：
        没有命中率可观测的缓存等于没接——命中率长期为 0 就说明前缀里混进了每轮都变的东西。
        注意 Anthropic 的 ``input_tokens`` 只含**未命中缓存**的部分，故真实输入总量是三者之和；
        下游的占用估算要的是总量，这里就把 prompt_tokens 归一成总量，免得每个调用方各算一次。
        """
        if not u:
            return
        pt = u.get("input_tokens")
        ct = u.get("output_tokens")
        if pt is None and ct is None:
            return
        cache_read = u.get("cache_read_input_tokens") or 0
        cache_write = u.get("cache_creation_input_tokens") or 0
        prompt_total = (pt or 0) + cache_read + cache_write
        self.last_usage = {
            "prompt_tokens": prompt_total,
            "completion_tokens": ct or 0,
            "total_tokens": prompt_total + (ct or 0),
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
        }
        usage_tracker.add(self.last_usage)   # 累进本局用量（此前只写 last_usage、系统性漏记）

    def _headers(self) -> dict[str, str]:
        # 自定义头放在后面：同名覆盖默认
        return {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            **self._extra_headers,
        }

    def _split_system(
        self, messages: list[dict], *, keep_thinking_blocks: bool = False,
    ) -> tuple[list[dict] | None, list[dict]]:
        """把**开头连续**的 system 消息拆成 Anthropic 的 system blocks。

        两个要点：

        1. **只有开头连续的 system 消息才是「系统提示」。** 夹在历史中间的 system 消息是
           位置敏感的（滚动剧情摘要、回合边界提示、格式提醒、文风纠偏）——它们靠所处位置
           表达「这段已展示」「接下来该生成」。此前的实现把**每一条** system 消息都 join
           到顶部，上下文层精心设计的插入位置在 Anthropic 路径上一律失效。现在它们留在
           原位，转成 user 消息（Anthropic 的 messages 只收 user/assistant，连续同 role
           由服务端合并成一轮，不破坏交替）。

        2. **prompt caching 断点。** 上下文层把系统提示按稳定性切好挂在 CACHE_BLOCKS_KEY 上
           （静态手册 → 半静态模组数据 → 每轮变的台账/记忆）。缓存是前缀匹配，故只给前两块
           打断点：第三块每轮都变，打了也永远不命中。断点上限是每请求 4 个，这里用 2 个。
           块太小（不足模型的最小可缓存前缀）时服务端静默不缓存、也不计缓存写入费，
           因此无需按大小判断要不要打。
           易变档挪到历史尾部之后（settings.kp_volatile_tail），上下文层会在快照前那条
           历史消息上挂 CACHE_BREAK_KEY：在那里再打第 3 个断点，整段剧情历史跨回合命中。
           下一轮新增的消息一般不到 20 个块，落在服务端的回溯窗口内，能找回上一轮的断点。
        """
        system_blocks: list[dict] = []
        rest: list[dict] = []
        in_leading_system = True
        for msg in messages:
            if msg.get("role") == "system":
                if in_leading_system:
                    blocks = msg.get(CACHE_BLOCKS_KEY) or [msg.get("content", "")]
                    system_blocks.extend(
                        {"type": "text", "text": b} for b in blocks if b
                    )
                else:
                    rest.append({**msg, "role": "user"})
                continue
            in_leading_system = False
            rest.append(msg)
        rest = [_with_cache_break(m) if m.get(CACHE_BREAK_KEY) else m for m in rest]
        if keep_thinking_blocks:
            rest = [
                {k: v for k, v in m.items() if k not in (CACHE_BLOCKS_KEY, CACHE_BREAK_KEY)}
                for m in rest
            ]
        else:
            rest = strip_provider_keys(rest)
        # Anthropic 的 messages 不能为空：上游只给了 system 时补一条 user 回合（同 OpenAI 兼容端）。
        rest = ensure_conversation_turn(rest)

        if not system_blocks:
            return None, rest
        # 跑团回合间隔常以分钟计（玩家思考、打字、掷骰），5 分钟的默认 TTL 会让缓存在
        # 回合之间大量过期——那样每轮都是一次缓存写入（1.25×），比不缓存还贵。故用 1h：
        # 写入 2×、读取 0.1×，一局几十轮下来净省极多。
        for block in system_blocks[:2]:
            block["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        return system_blocks, rest

    async def _iter_stream_events(
        self, payload: dict, produced: list[bool], *, timeout: float | None = None,
    ) -> AsyncIterator[dict]:
        """流式请求 Anthropic SSE，具备端点熔断与首个可见输出前的 429/5xx/断连重试。"""
        if endpoint_is_down(self._api_url):
            raise httpx.ConnectError(DOWN_HINT)
        last_exc: Exception | None = None
        kwargs = {"timeout": timeout} if timeout is not None else {}
        for attempt in range(3):
            try:
                async with self._client.stream(
                    "POST", self._api_url, headers=self._headers(), json=payload, **kwargs,
                ) as resp:
                    if getattr(resp, "status_code", 200) >= 400:
                        try:
                            await resp.aread()
                        except Exception:
                            pass
                    resp.raise_for_status()
                    async for line in iter_sse_data_lines(resp, self._api_url):
                        data_str = line[6:]
                        if data_str.strip() == "[DONE]":
                            return
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        yield chunk
                return
            except CONNECT_ERRORS as e:
                mark_endpoint_down(self._api_url)
                logger.warning(
                    "连不上 Anthropic 模型服务（%.0fs 内不再尝试）：%s", CONNECT_DOWN_TTL, e,
                )
                raise
            except TRANSIENT_ERRORS as e:
                if produced[0]:
                    raise
                last_exc = e
                delay = retry_delay_seconds(attempt)
                logger.warning("Anthropic 流式传输中断（未产出可见内容），重试 %d/3：%s", attempt + 1, e)
            except httpx.HTTPStatusError as e:
                detail = http_error_detail(e)
                if detail:
                    logger.error("Anthropic 请求被拒绝：HTTP %s：%s", e.response.status_code, detail)
                if not is_retryable_status(e.response.status_code) or produced[0]:
                    raise
                last_exc = e
                delay = retry_delay_seconds(attempt, response=e.response)
                logger.warning(
                    "Anthropic HTTP %s（未产出可见内容），%.1fs 后重试 %d/3",
                    e.response.status_code, delay, attempt + 1,
                )
            if attempt < 2:
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def complete(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        timeout: float | None = None,
    ) -> str:
        call_budget.reserve()
        system_blocks, user_messages = self._split_system(messages)
        system_blocks = _apply_json_response_format(system_blocks, response_format)
        payload: dict = {
            "model": self.model,
            "messages": user_messages,
            "temperature": temperature,
            # Anthropic 强制要求 max_tokens，无法省略；未指定时给一个宽松上限（仅为
            # 输出天花板，不按上限计费），避免对正常生成造成限制。
            "max_tokens": max_tokens if max_tokens is not None else 8192,
            # 与 OpenAICompatProvider.complete 同口径：内部走流式，避免长 JSON 撞非流式读超时。
            "stream": True,
        }
        if system_blocks:
            payload["system"] = system_blocks

        parts: list[str] = []
        u_start: dict = {}
        u_out = 0
        produced = [False]
        async for chunk in self._iter_stream_events(payload, produced, timeout=timeout):
            event_type = chunk.get("type", "")
            if event_type == "message_start":
                u_start = ((chunk.get("message") or {}).get("usage") or {}) or u_start
            elif event_type == "message_delta":
                u_out = (chunk.get("usage") or {}).get("output_tokens") or u_out
            elif event_type == "content_block_delta":
                delta = chunk.get("delta") or {}
                if delta.get("type") in (None, "", "text_delta"):
                    text = delta.get("text", "")
                    if text:
                        produced[0] = True
                        parts.append(text)
            elif event_type == "message_stop":
                self._set_usage({**u_start, "output_tokens": u_out})
                break
        result = "".join(parts)
        usage_tracker.record_llm_io(
            model=self.model, messages=messages, response=result,
            usage=self.last_usage, kind="complete",
        )
        return result

    def supports_vision(self) -> bool:
        return True  # Claude 3+ 系列均支持视觉

    async def complete_vision(
        self, prompt: str, images: list[tuple[str, str]], max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str:
        content: list[dict] = [
            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}
            for b64, mime in images
        ]
        content.append({"type": "text", "text": prompt})
        payload = {
            "model": self.model,
            "max_tokens": max_tokens or 4096,
            "temperature": 0.4,
            "messages": [{"role": "user", "content": content}],
            "stream": True,
        }
        parts: list[str] = []
        u_start: dict = {}
        u_out = 0
        produced = [False]
        async for chunk in self._iter_stream_events(payload, produced, timeout=timeout):
            event_type = chunk.get("type", "")
            if event_type == "message_start":
                u_start = ((chunk.get("message") or {}).get("usage") or {}) or u_start
            elif event_type == "message_delta":
                u_out = (chunk.get("usage") or {}).get("output_tokens") or u_out
            elif event_type == "content_block_delta":
                delta = chunk.get("delta") or {}
                text = delta.get("text", "")
                if text:
                    produced[0] = True
                    parts.append(text)
            elif event_type == "message_stop":
                self._set_usage({**u_start, "output_tokens": u_out})
                break
        return "".join(parts)

    def supports_tools(self) -> bool:
        return True

    async def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamDelta]:
        call_budget.reserve()
        system_blocks, user_messages = self._split_system(messages, keep_thinking_blocks=True)
        payload: dict = {
            "model": self.model,
            "messages": messages_to_anthropic(user_messages),
            "temperature": temperature,
            "max_tokens": max_tokens if max_tokens is not None else 8192,
            "stream": True,
        }
        if system_blocks:
            payload["system"] = system_blocks
        if tools:
            payload["tools"] = tools_to_anthropic(tools)

        # tool_use / thinking / redacted_thinking 块的聚合状态
        pending_tool: dict | None = None
        pending_thinking: dict | None = None
        u_start: dict = {}
        u_out = 0
        produced = [False]
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        emitted_calls: list[ToolCall] = []
        try:
            async for chunk in self._iter_stream_events(payload, produced):
                event_type = chunk.get("type", "")
                if event_type == "message_start":
                    u_start = ((chunk.get("message") or {}).get("usage") or {}) or u_start
                elif event_type == "message_delta":
                    u_out = (chunk.get("usage") or {}).get("output_tokens") or u_out
                if event_type == "content_block_start":
                    block = chunk.get("content_block") or {}
                    btype = block.get("type")
                    if btype == "tool_use":
                        pending_tool = {
                            "id": block.get("id", ""),
                            "name": block.get("name", ""),
                            "json": "",
                        }
                    elif btype == "thinking":
                        pending_thinking = {
                            "type": "thinking",
                            "thinking": str(block.get("thinking") or ""),
                            "signature": str(block.get("signature") or ""),
                        }
                    elif btype == "redacted_thinking":
                        pending_thinking = {
                            "type": "redacted_thinking",
                            "data": str(block.get("data") or ""),
                        }
                elif event_type == "content_block_delta":
                    delta = chunk.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "input_json_delta" and pending_tool is not None:
                        pending_tool["json"] += delta.get("partial_json", "")
                    elif dtype == "thinking_delta" and pending_thinking is not None:
                        piece = delta.get("thinking", "")
                        if piece:
                            pending_thinking["thinking"] += piece
                            reasoning_parts.append(piece)
                            yield StreamDelta(kind="reasoning", text=piece)
                    elif dtype == "signature_delta" and pending_thinking is not None:
                        pending_thinking["signature"] += delta.get("signature", "")
                    else:
                        text = delta.get("text", "")
                        if text:
                            produced[0] = True
                            text_parts.append(text)
                            yield StreamDelta(kind="text", text=text)
                elif event_type == "content_block_stop":
                    if pending_tool is not None:
                        try:
                            args = json.loads(pending_tool["json"]) if pending_tool["json"] else {}
                            if not isinstance(args, dict):
                                args = {}
                        except json.JSONDecodeError:
                            logger.warning("工具调用参数 JSON 解析失败: %s", pending_tool["json"][:200])
                            args = {}
                        call = ToolCall(id=pending_tool["id"], name=pending_tool["name"], arguments=args)
                        produced[0] = True
                        emitted_calls.append(call)
                        yield StreamDelta(kind="tool_call", tool_call=call)
                        pending_tool = None
                    elif pending_thinking is not None:
                        yield StreamDelta(kind="thinking_block", extra=pending_thinking)
                        pending_thinking = None
                elif event_type == "message_stop":
                    self._set_usage({**u_start, "output_tokens": u_out})
                    break
        finally:
            if text_parts or emitted_calls or reasoning_parts:
                usage_tracker.record_llm_io(
                    model=self.model, messages=messages,
                    response="".join(text_parts), reasoning="".join(reasoning_parts),
                    tool_calls=emitted_calls, usage=self.last_usage, kind="stream_chat",
                )

    async def stream(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        call_budget.reserve()
        system_blocks, user_messages = self._split_system(messages)
        payload: dict = {
            "model": self.model,
            "messages": user_messages,
            "temperature": temperature,
            "max_tokens": max_tokens if max_tokens is not None else 8192,
            "stream": True,
        }
        if system_blocks:
            payload["system"] = system_blocks

        u_start: dict = {}
        u_out = 0
        produced = [False]
        text_parts: list[str] = []
        try:
            async for chunk in self._iter_stream_events(payload, produced):
                event_type = chunk.get("type", "")
                if event_type == "message_start":
                    u_start = ((chunk.get("message") or {}).get("usage") or {}) or u_start
                elif event_type == "message_delta":
                    u_out = (chunk.get("usage") or {}).get("output_tokens") or u_out
                if event_type == "content_block_delta":
                    delta = chunk.get("delta", {})
                    text = delta.get("text", "")
                    if text:
                        produced[0] = True
                        text_parts.append(text)
                        yield text
                elif event_type == "message_stop":
                    self._set_usage({**u_start, "output_tokens": u_out})
                    break
        finally:
            if text_parts:
                usage_tracker.record_llm_io(
                    model=self.model, messages=messages, response="".join(text_parts),
                    usage=self.last_usage, kind="stream",
                )
