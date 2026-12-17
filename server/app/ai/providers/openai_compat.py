"""OpenAI 兼容协议的 Provider（DeepSeek / OpenAI / 任意 OpenAI 兼容端点）。"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator

import httpx

from app.ai import call_budget

from app.ai import usage_tracker
from app.ai.provider import (
    CONNECT_DOWN_TTL as _CONNECT_DOWN_TTL,
    CONNECT_ERRORS as _CONNECT_ERRORS,
    DOWN_HINT as _DOWN_HINT,
    LLMProvider,
    StreamDelta,
    TRANSIENT_ERRORS as _TRANSIENT_ERRORS,
    ToolCall,
    clean_headers,
    endpoint_is_down as _endpoint_is_down,
    ensure_conversation_turn,
    get_shared_http_client,
    http_error_detail as _http_error_detail,
    is_retryable_status,
    iter_sse_data_lines,
    mark_endpoint_down as _mark_endpoint_down,
    reset_endpoint_health as reset_endpoint_health,
    retry_delay_seconds,
    strip_provider_keys,
)

logger = logging.getLogger(__name__)

# _USAGE_ONCE_NOTE：流式响应里 usage 出现的位置因厂商而异——DeepSeek 挂在收尾内容块、标准
# OpenAI 单独发一个 choices=[] 的块，Gemini 的 OpenAI 兼容端则在多个块里都带着（同一份或
# 累计值）。此前「见到就 usage_tracker.add」会把 Gemini 的一次调用记成几十次，token 虚高
# 数十倍并计入回合预算，回合半路被 BudgetExceeded 拦下（planner 一次调用记成 34 次 / 38 万）。
# 故流内只记住最新一份，**每次请求结束时（含中途失败）记一次账**。


def _fallback_json_schema_response_format(payload: dict) -> bool:
    """上游端点不支持 json_schema 严格结构化输出（返回 400）时降级回 json_object。"""
    rf = payload.get("response_format")
    if isinstance(rf, dict) and rf.get("type") == "json_schema":
        payload["response_format"] = {"type": "json_object"}
        return True
    return False


class ToolCallAggregator:
    """把流式 delta 里下发的 tool_calls 聚合成完整调用。

    两种协议形态都要认：

    · **OpenAI / DeepSeek**：分片带 ``index``，首片给 id 与 function.name，
      后续片只给同一 index 下 function.arguments 的字符串增量。
    · **Gemini 的 OpenAI 兼容层**：**不给 index**，每个分片就是一次完整调用
      （实抓：两次调用分别带各自的 id 与完整 arguments，都没有 index 字段）。

    此前一律 ``int(part.get("index") or 0)``，于是 Gemini 的两次调用都落进 0 号槽，
    arguments 被拼成 ``{"who":…}{"scene_id":…}`` 解析失败，名字还被后者覆盖——
    回传给模型的就是个对不上号的缝合怪，下一轮必然 400。

    没有 index 时的判据是 **function.name**：带名字即一次新调用，只带 arguments 的
    分片续到最后一个槽（万一将来它也改成增量下发，这条仍然成立）。
    arguments 解析失败归一为空 dict——让执行器以缺参错误回给模型重试，而不是断流。
    """

    def __init__(self) -> None:
        self._calls: dict[int, dict] = {}

    def _slot_index(self, part: dict, fn: dict) -> int:
        index = part.get("index")
        if index is not None:
            return int(index)
        if fn.get("name") or not self._calls:
            return max(self._calls) + 1 if self._calls else 0
        return max(self._calls)          # 无名分片：续上一次调用的 arguments

    def add(self, delta_tool_calls: list[dict]) -> None:
        for part in delta_tool_calls or []:
            fn = part.get("function") or {}
            slot = self._calls.setdefault(
                self._slot_index(part, fn),
                {"id": "", "name": "", "arguments": "", "extra_content": {}},
            )
            if part.get("id"):
                slot["id"] = part["id"]
            if part.get("extra_content"):
                # 供应商私有字段（如 Gemini 的思考签名）：原样收好，回传时要带回去
                slot["extra_content"] = part["extra_content"]
            if fn.get("name"):
                slot["name"] = fn["name"]
            if fn.get("arguments"):
                slot["arguments"] += fn["arguments"]

    def flush(self) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for index in sorted(self._calls):
            slot = self._calls[index]
            if not slot["name"]:
                continue  # 无名分片是坏流，丢弃
            try:
                arguments = json.loads(slot["arguments"]) if slot["arguments"] else {}
                if not isinstance(arguments, dict):
                    arguments = {}
            except json.JSONDecodeError:
                logger.warning("工具调用参数 JSON 解析失败: %s", slot["arguments"][:200])
                arguments = {}
            calls.append(ToolCall(
                id=slot["id"] or f"call_{index}", name=slot["name"], arguments=arguments,
                extra_content=slot.get("extra_content") or {},
            ))
        self._calls.clear()
        return calls


class OpenAICompatProvider(LLMProvider):
    """OpenAI 兼容协议的通用 Provider（DeepSeek / OpenAI / 任意 OpenAI 兼容端点）。"""

    def __init__(
        self, model: str = "deepseek-chat", base_url: str = "", api_key: str = "",
        vision: bool = False, reasoning_effort: str = "",
        thinking_disabled: bool = False,
        extra_headers: dict[str, str] | None = None,
    ):
        self.model = model
        self._api_key = api_key
        self._extra_headers = clean_headers(extra_headers)
        self._vision = vision  # 配置里的显式「支持视觉」开关
        # 思考强度（reasoning_effort：low/high/max）。空=不带该参数，用模型默认档。
        # 它**只调强度、关不掉思考**——要关走下面的 thinking_disabled。
        self._reasoning_effort = (reasoning_effort or "").strip()
        self._thinking_disabled = bool(thinking_disabled)
        self._client = get_shared_http_client(timeout=120.0)
        base = base_url.rstrip("/") if base_url else "https://api.deepseek.com"
        self._api_url = f"{base}/chat/completions"
        # 最近一次调用的服务端真实 usage（prompt/completion/total_tokens）。每次 complete/stream
        # 结束后更新——调用方须在下一次调用前读取（生成串行化，主叙事后、validator 前读即拿到主叙事那次）。
        self.last_usage: dict | None = None

    def _headers(self) -> dict[str, str]:
        # 自定义头放在后面：同名覆盖默认（有的服务要把鉴权头换成自己的那套）
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }

    def _apply_reasoning(self, payload: dict) -> dict:
        """按配置带上思考开关与强度；四条调用路径都经过这里，改一处即全覆盖。

        两者管的不是一回事，别混：
          · ``thinking={"type":"disabled"}`` 是**开关**——思考默认是开的，这是关掉它的唯一途径；
          · ``reasoning_effort`` 只调**强度**（low/high/max），关不掉思考。

        为什么要能关：思考内容会被 complete() 丢弃（只收 delta.content），时间照花、产物照扔。
        实测一个回合 91% 的输出是思考，落到正文的只有 1.1k。而 DeepSeek 思考默认开、effort
        默认 high，所以「什么都不设」恰恰是最费的一档。
        不认这两个字段的服务会忽略它们，故对其他 OpenAI 兼容后端也安全。
        """
        if self._thinking_disabled:
            payload["thinking"] = {"type": "disabled"}
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort
            payload.pop("temperature", None)
        return payload

    def _warn_empty_completion(self) -> None:
        """流正常结束却一个字都没产出时，指出最可能的原因。

        ``complete()`` 只收 ``delta.content``——``reasoning_content`` 按设计丢弃。于是遇上
        「把话全说进思考里」的模型，结构化副任务（评估裁判、planner、摘要）拿到的就是空串，
        在上层表现成「输出无法解析」，而那一层完全看不出根因在这儿。

        判据是「产出了 completion_tokens、其中几乎全是 reasoning，但 content 为空」。
        非思考模型返回空串则多半是供应商侧异常，另给一条中性提示。
        """
        u = self.last_usage or {}
        details = u.get("completion_tokens_details") or {}
        rt = int(details.get("reasoning_tokens") or 0)
        ct = int(u.get("completion_tokens") or 0)
        if rt > 0:
            logger.warning(
                "模型返回空内容，但产出了 %.1fk 思考 token（共 %.1fk 输出）——这些思考内容会被"
                "丢弃，正文却是空的。结构化任务（评估裁判/planner/摘要）会因此拿到空串。"
                "去「设置 → AI 配置 → 编辑配置 → 能力」勾上「关闭模型思考」；"
                "注意「思考等级」只调强度、关不掉思考。model=%s",
                rt / 1000, ct / 1000, self.model,
            )
        else:
            logger.warning("模型返回空内容（无思考 token）：model=%s，多半是供应商侧异常", self.model)

    async def complete(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        timeout: float | None = None,
    ) -> str:
        call_budget.reserve()
        # **内部走流式**再拼回完整字符串：长输出（如模组解析）用非流式常被 DeepSeek 等
        # 中途掐断连接（RemoteProtocolError: incomplete chunked read）——流式增量下发能避免。
        # 对外仍是「给完整结果」的语义。stream_options.include_usage 让流式收尾块带真实 usage。
        payload: dict = {
            "model": self.model,
            "messages": ensure_conversation_turn(strip_provider_keys(messages)),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = response_format
        self._apply_reasoning(payload)

        # 瞬时传输错误（连接被中途掐断/抖动/超时）与 5xx 重试最多 3 次；4xx 立即抛；
        # 「连不上」既不重试也不尝试——刚有别的调用撞上就直接短路（见 _endpoint_is_down）。
        if _endpoint_is_down(self._api_url):
            raise httpx.ConnectError(_DOWN_HINT)
        last_exc: Exception | None = None
        for attempt in range(3):
            usage: dict | None = None
            try:
                parts: list[str] = []
                async with self._client.stream(
                    "POST", self._api_url, headers=self._headers(), json=payload,
                    **({"timeout": timeout} if timeout is not None else {}),
                ) as resp:
                    # 流式响应默认不读取错误正文；先读完 4xx/5xx，后续日志才能给出供应商的
                    # 具体参数错误（且只记录返回体，不记录请求体/API Key）。
                    if getattr(resp, "status_code", 200) >= 400:
                        try:
                            await resp.aread()
                        except Exception:
                            pass
                    resp.raise_for_status()
                    async for line in iter_sse_data_lines(resp, self._api_url):
                        data_str = line[6:]
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue   # 心跳/非 JSON 行
                        if chunk.get("usage"):
                            usage = self.last_usage = chunk["usage"]
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        content = (choices[0].get("delta") or {}).get("content")
                        if content:
                            parts.append(content)
                text = "".join(parts)
                if not text.strip():
                    self._warn_empty_completion()
                usage_tracker.record_llm_io(
                    model=self.model, messages=messages, response=text,
                    usage=self.last_usage, kind="complete",
                )
                return text
            except _CONNECT_ERRORS as e:
                # 连不上是确定性故障，重试同一个端点没有意义；顺手把端点标记为不可达，
                # 本回合后续的 planner / 队友 / KP 叙事直接短路，不再各等各的三次。
                _mark_endpoint_down(self._api_url)
                logger.warning(
                    "连不上模型服务（%.0fs 内不再尝试）：%s", _CONNECT_DOWN_TTL, e,
                )
                raise
            except _TRANSIENT_ERRORS as e:
                last_exc = e
                logger.warning("补全传输中断，重试 %d/3：%s", attempt + 1, e)
                delay = retry_delay_seconds(attempt)
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if code == 400 and _fallback_json_schema_response_format(payload):
                    logger.info("上游不支持 json_schema 结构化输出，降级回 json_object 重试")
                    last_exc = e
                    delay = 0.0
                elif not is_retryable_status(code):
                    raise            # 非 429 的 4xx（鉴权/参数）不重试
                else:
                    last_exc = e
                    delay = retry_delay_seconds(attempt, response=e.response)
                    logger.warning("补全 HTTP %s，%.1fs 后重试 %d/3", code, delay, attempt + 1)
            finally:
                # 一次请求只记一次账：见 _USAGE_ONCE_NOTE。
                usage_tracker.add(usage)
            if attempt < 2:
                if delay > 0:
                    await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    # 视觉能力按模型名启发式判断（deepseek-chat 等纯文本模型返回 False）
    _VISION_HINTS = ("gpt-4o", "gpt-4.1", "gpt-4-vision", "o4", "vision", "claude",
                     "gemini", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "glm-4v", "llava", "internvl", "yi-vision")

    def supports_vision(self) -> bool:
        if self._vision:   # 配置里显式开了视觉 → 直接认可（覆盖名字猜测）
            return True
        m = (self.model or "").lower()
        return any(h in m for h in self._VISION_HINTS)

    async def complete_vision(
        self, prompt: str, images: list[tuple[str, str]], max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str:
        """据图片 + 提示词生成文本。**内部走流式**，理由与 complete() 完全相同。

        此前这里是一次非流式 POST，于是同时踩中两个坑：
        - 非流式的读超时覆盖**整个等待过程**——模型要把整份产物生成完才有第一个字节。
          模组解析一次要输出几千 token 的 JSON，客户端 120s 的读超时必然先到，
          报出来的还是个 message 为空的 ReadTimeout（用户实测）。流式下读超时的语义
          变成「块与块之间」，长输出天然不受影响。
        - 长输出被中途掐断（RemoteProtocolError）——complete() 当初改流式就是为了这个，
          而视觉解析的输出比它更长，反倒一直留在非流式路径上。
        """
        content: list[dict] = [{"type": "text", "text": prompt}]
        for b64, mime in images:
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        payload: dict = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.4,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        self._apply_reasoning(payload)

        kwargs = {"timeout": timeout} if timeout is not None else {}
        parts: list[str] = []
        usage: dict | None = None
        try:
            async with self._client.stream(
                "POST", self._api_url, headers=self._headers(), json=payload, **kwargs,
            ) as resp:
                if getattr(resp, "status_code", 200) >= 400:
                    # 流式响应默认不读错误正文；先读完才拿得到「图片格式/数量/尺寸被拒」这类具体原因
                    try:
                        await resp.aread()
                    except Exception:
                        pass
                    raise RuntimeError(f"视觉接口返回 {resp.status_code}：{(resp.text or '')[:500]}")
                async for line in iter_sse_data_lines(resp, self._api_url):
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue   # 心跳/非 JSON 行
                    if chunk.get("usage"):
                        usage = self.last_usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if choices and (piece := (choices[0].get("delta") or {}).get("content")):
                        parts.append(piece)
        finally:
            usage_tracker.add(usage)   # 一次请求只记一次账：见 _USAGE_ONCE_NOTE
        text = "".join(parts)
        if not text.strip():
            self._warn_empty_completion()
        return text

    def supports_tools(self) -> bool:
        return True  # OpenAI 兼容协议均有 tools 字段；个别端点不支持时由配置层关闭

    async def _iter_stream_chunks(
        self, payload: dict, produced: list[bool],
    ) -> AsyncIterator[dict]:
        """流式打开请求并逐行解析出 JSON chunk（[DONE] 收流、坏 JSON/心跳跳过）。

        **首个可见输出之前**遇瞬时传输错误/5xx 自动重试（最多 3 次）——对应上游「响应头都没发
        就断连」（httpx.RemoteProtocolError: Server disconnected）。一旦调用方已 yield 过可见
        token/工具调用（``produced[0]`` 置真），就绝不重试、原样抛：重试会把已下发的内容重复一遍。
        4xx（鉴权/参数）不重试。调用方在 yield 可见内容后须把 produced[0] 置真。
        """
        if _endpoint_is_down(self._api_url):
            raise httpx.ConnectError(_DOWN_HINT)
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                async with self._client.stream(
                    "POST", self._api_url, headers=self._headers(), json=payload,
                ) as resp:
                    if getattr(resp, "status_code", 200) >= 400:
                        try:
                            await resp.aread()
                        except Exception:
                            pass
                    resp.raise_for_status()
                    async for line in iter_sse_data_lines(resp, self._api_url):
                        data_str = line[6:]
                        if data_str == "[DONE]":
                            return
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue  # 心跳/非 JSON 行
                        yield chunk
                return
            except _CONNECT_ERRORS as e:
                _mark_endpoint_down(self._api_url)
                logger.warning(
                    "连不上模型服务（%.0fs 内不再尝试）：%s", _CONNECT_DOWN_TTL, e,
                )
                raise
            except _TRANSIENT_ERRORS as e:
                if produced[0]:
                    raise            # 已下发可见内容 → 不能重试（会重复）
                last_exc = e
                delay = retry_delay_seconds(attempt)
                logger.warning("流式建连/传输中断（未产出可见内容），重试 %d/3：%s", attempt + 1, e)
            except httpx.HTTPStatusError as e:
                detail = _http_error_detail(e)
                if detail:
                    logger.error("流式请求被上游拒绝：HTTP %s：%s", e.response.status_code, detail)
                if not is_retryable_status(e.response.status_code) or produced[0]:
                    raise            # 非 429 的 4xx 或已产出 → 不重试
                last_exc = e
                delay = retry_delay_seconds(attempt, response=e.response)
                logger.warning(
                    "流式 HTTP %s（未产出可见内容），%.1fs 后重试 %d/3",
                    e.response.status_code, delay, attempt + 1,
                )
            if attempt < 2:
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamDelta]:
        call_budget.reserve()
        payload: dict = {
            "model": self.model,
            "messages": ensure_conversation_turn(strip_provider_keys(messages)),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},   # 收尾块附真实 usage
        }
        if tools:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        self._apply_reasoning(payload)

        aggregator = ToolCallAggregator()
        produced = [False]
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        emitted_calls: list[ToolCall] = []
        usage: dict | None = None
        try:
            async for chunk in self._iter_stream_chunks(payload, produced):
                # usage 可能挂在收尾内容块上（DeepSeek）、单独的 choices=[] 块（标准 OpenAI），
                # 或每块都带（Gemini）——见到就抓最新一份，收流后只记一次账（_USAGE_ONCE_NOTE）。
                if chunk.get("usage"):
                    usage = self.last_usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                reasoning_content = delta.get("reasoning_content")
                if reasoning_content:
                    # DeepSeek 思考模型在工具结果续接时要求把本轮 reasoning_content 原样带回。
                    # 它不是玩家可见文本，由 agent loop 单独收集并挂回 assistant 消息。
                    reasoning_parts.append(reasoning_content)
                    yield StreamDelta(kind="reasoning", text=reasoning_content)
                content = delta.get("content")
                if content:
                    produced[0] = True
                    text_parts.append(content)
                    yield StreamDelta(kind="text", text=content)
                if delta.get("tool_calls"):
                    aggregator.add(delta["tool_calls"])
                # finish_reason=tool_calls 时该轮调用分片已齐；等到此处才 flush，
                # 保证参数字符串完整（分片乱序/中途 flush 都会产出半截 JSON）。
                if choices[0].get("finish_reason"):
                    for call in aggregator.flush():
                        produced[0] = True
                        emitted_calls.append(call)
                        yield StreamDelta(kind="tool_call", tool_call=call)
            # 兜底：个别端点不发 finish_reason 直接 [DONE]
            for call in aggregator.flush():
                produced[0] = True
                emitted_calls.append(call)
                yield StreamDelta(kind="tool_call", tool_call=call)
        finally:
            usage_tracker.add(usage)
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
        payload: dict = {
            "model": self.model,
            "messages": ensure_conversation_turn(strip_provider_keys(messages)),
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},   # 收尾块附真实 usage
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        self._apply_reasoning(payload)

        produced = [False]
        text_parts: list[str] = []
        usage: dict | None = None
        try:
            async for chunk in self._iter_stream_chunks(payload, produced):
                if chunk.get("usage"):
                    usage = self.last_usage = chunk["usage"]
                # 有些 OpenAI 兼容服务会发 choices=[] 的块（usage 统计 / 内容过滤 /
                # keep-alive），不能用 choices[0] 硬取，否则 IndexError 整段断流。
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    produced[0] = True
                    text_parts.append(content)
                    yield content
        finally:
            usage_tracker.add(usage)
            if text_parts:
                usage_tracker.record_llm_io(
                    model=self.model, messages=messages, response="".join(text_parts),
                    usage=self.last_usage, kind="stream",
                )
