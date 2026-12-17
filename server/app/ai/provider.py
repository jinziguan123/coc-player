import asyncio
import logging
import random
import time
import weakref
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

# ── 上下文装配 → Provider 的进程内契约 ──────────────────────────────────────
# 上下文组装方（app.ai.context）可以在**开头的** system 消息上挂这个键，值是把该条系统
# 提示按「稳定性」切开的文本块列表（静态手册 → 半静态模组数据 → 每轮变的台账/记忆）。
# 支持 prompt caching 的 Provider 据此在稳定块末尾打缓存断点；不支持的直接读 content，
# 行为完全不变。
#
# **这不是 API 字段**：Provider 必须在构造请求体前用 strip_provider_keys 剔除，
# 否则会作为未知字段发给服务端（OpenAI 兼容端点会 400）。
CACHE_BLOCKS_KEY = "_cache_blocks"

# 同一契约的另一半：上下文组装方可以在**历史中的某条**消息上挂这个键（值恒为 True），
# 表示「到这条为止是跨回合稳定的前缀」。需要显式断点的 Provider（Anthropic）在这条消息
# 末尾打缓存断点；前缀自动缓存的服务端（DeepSeek / OpenAI）用不上，剔除即可。
CACHE_BREAK_KEY = "_cache_break"

# Anthropic 扩展思考块（含 signature / redacted_thinking）：工具循环回传时由
# AnthropicProvider 消费，其他 Provider（OpenAI 兼容端）经 strip_provider_keys 剔除。
THINKING_BLOCKS_KEY = "_thinking_blocks"

# 仅供 Provider 内部消费、不得出现在请求体里的键（未来新增同类元数据一并加到这里）。
_PROVIDER_ONLY_KEYS = (CACHE_BLOCKS_KEY, CACHE_BREAK_KEY, THINKING_BLOCKS_KEY)


# ── 共享 HTTP 连接池（按事件循环隔离，避免每次 get_llm() 泄漏 AsyncClient）─────────

_HTTP_LIMITS = httpx.Limits(max_connections=64, max_keepalive_connections=16)
_LOOP_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[float, httpx.AsyncClient]
] = weakref.WeakKeyDictionary()


def get_shared_http_client(timeout: float = 120.0) -> httpx.AsyncClient:
    """获取当前事件循环复用的 ``httpx.AsyncClient``。

    - 运行在事件循环内（生产请求与异步任务）：按 ``(loop, timeout)`` 复用连接池，
      保持 TCP/TLS Keep-Alive 并在应用关停时经 ``close_shared_http_clients()`` 统一关闭。
    - 运行在事件循环外（典型如单测里在 ``asyncio.run`` 之前构造 Provider 并打桩
      ``prov._client``）：返回独立实例，避免测试打桩相互串扰。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return httpx.AsyncClient(timeout=timeout, limits=_HTTP_LIMITS)
    bucket = _LOOP_CLIENTS.setdefault(loop, {})
    client = bucket.get(timeout)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout, limits=_HTTP_LIMITS)
        bucket[timeout] = client
    return client


async def close_shared_http_clients() -> None:
    """关闭所有已登记的共享 HTTP 客户端（应用 lifespan 退出时调用）。"""
    clients: list[httpx.AsyncClient] = []
    for bucket in list(_LOOP_CLIENTS.values()):
        clients.extend(bucket.values())
        bucket.clear()
    _LOOP_CLIENTS.clear()
    for client in clients:
        if not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                logger.debug("关闭共享 HTTP 客户端失败（忽略）", exc_info=True)


# ── 共享端点连通性熔断与重试退避（OpenAI / Anthropic 共用）────────────────────

CONNECT_ERRORS = (httpx.ConnectError,)
TRANSIENT_ERRORS = (
    httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError,
    httpx.ReadTimeout, httpx.ConnectTimeout, httpx.PoolTimeout,
) + CONNECT_ERRORS

CONNECT_DOWN_TTL = 15.0
_endpoint_down_at: dict[str, float] = {}
DOWN_HINT = "刚刚连不上模型服务，本次直接跳过重试"


def mark_endpoint_down(url: str) -> None:
    _endpoint_down_at[url] = time.monotonic()


def endpoint_is_down(url: str) -> bool:
    at = _endpoint_down_at.get(url)
    if at is None:
        return False
    if time.monotonic() - at < CONNECT_DOWN_TTL:
        return True
    _endpoint_down_at.pop(url, None)
    return False


def reset_endpoint_health() -> None:
    """清空所有端点的熔断记录（供回合开始、重新生成与测试使用）。"""
    _endpoint_down_at.clear()


def is_retryable_status(status_code: int) -> bool:
    """429（限流）与 5xx（服务端瞬时故障）可退避重试；其余 4xx（鉴权/参数）立即失败。"""
    return status_code == 429 or status_code >= 500


def parse_retry_after(response: httpx.Response | None) -> float | None:
    """解析上游 429/503 返回的 ``Retry-After`` 秒数并夹在 [0.1, 30.0]。"""
    if response is None:
        return None
    headers = getattr(response, "headers", None)
    raw = headers.get("retry-after") if headers else None
    if raw is None:
        return None
    try:
        secs = float(str(raw).strip())
    except ValueError:
        return None
    if secs <= 0:
        return None
    return max(0.1, min(secs, 30.0))


def retry_delay_seconds(attempt: int, *, response: httpx.Response | None = None) -> float:
    """计算第 ``attempt`` 次失败后的退避等待（支持 Retry-After + 指数抖动）。"""
    retry_after = parse_retry_after(response)
    if retry_after is not None:
        return min(30.0, retry_after * random.uniform(1.0, 1.15))
    base = 0.6 * (2 ** max(0, attempt))
    return min(15.0, base * random.uniform(0.85, 1.15))


def http_error_detail(error: httpx.HTTPStatusError) -> str:
    """提取上游 4xx/5xx 的短错误信息，避免日志只剩状态码。"""
    response = error.response
    try:
        data = response.json()
        message = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
        if message:
            return str(message).replace("\n", " ")[:500]
    except Exception:
        pass
    try:
        body = (response.text or "").replace("\n", " ").strip()
    except Exception:
        body = ""
    return body[:500]


# 兜底用的最小用户回合：只在上游组装出「全是 system」的消息时补上，见 ensure_conversation_turn。
FALLBACK_USER_TURN = "（请按以上指示作答。）"


def ensure_conversation_turn(messages: list[dict]) -> list[dict]:
    """保证消息里至少有一条非 system 消息，返回（可能补了一条 user 的）新列表。

    Gemini 的 OpenAI 兼容端会把 system 全挪进 systemInstruction，剩下的 contents 为空就
    400（contents is not specified）；Anthropic 的 messages 也不能为空。DeepSeek/OpenAI
    虽然接受纯 system，但这种请求几乎总是上游组装漏了对话——所以这里不报错、只告警并补
    一条中性的 user 回合，让各家行为一致，同时把问题留在日志里。
    """
    if any(m.get("role") != "system" for m in messages):
        return messages
    logger.warning("请求只含 system 消息（%d 条），已补一条 user 回合；上游上下文组装可能有漏", len(messages))
    return [*messages, {"role": "user", "content": FALLBACK_USER_TURN}]


def strip_provider_keys(messages: list[dict]) -> list[dict]:
    """剔除消息上的进程内元数据键，返回可直接序列化发给服务端的消息列表。

    只在确有该键时才复制 dict，正常路径零额外开销。
    """
    out = []
    for msg in messages:
        if any(k in msg for k in _PROVIDER_ONLY_KEYS):
            msg = {k: v for k, v in msg.items() if k not in _PROVIDER_ONLY_KEYS}
        out.append(msg)
    return out


# ── SSE 流的「假活着」防护 ──────────────────────────────────────────────
#
# httpx 的读超时是「两次收到字节的间隔」。SSE 服务端和中转代理普遍每隔几秒发 ": keep-alive"
# 注释行或空行，读超时被一续再续，永远不会触发；上游一旦挂起（响应头回了、正文再也不来），
# 调用方的 await 就是无限期的。客户端不能把命交给对端：只有 ``data: `` 行才算活着，
# 连续这么多秒没有数据行就判定挂起、抛错收场。
#
# 取 120s 而不是更短：推理模型在正文之前会先流 reasoning_content 增量，那也是数据行，
# 所以正常思考不会误判；只有「什么数据都不给」才会撞上。
#
# 排查记录（2026-09-05 鬼屋一局「KP 正在思考」半小时）：一度怀疑就是这种挂起，抓包后发现
# 数据行其实在流——是推理失控（200s 吐 3.1 万字 reasoning、正文 0 字），归 turn_planner 的
# 墙钟预算管。这一层仍然留着：它管的是另一种同样无法从读超时看出来的故障。
STREAM_STALL_SECONDS = 120.0


class StreamStalled(RuntimeError):
    """服务端回了响应头却迟迟不发数据行（只有心跳）。不是瞬时抖动，不重试。"""


async def iter_sse_data_lines(resp, endpoint: str = "", stall_seconds: float | None = None):
    """逐行读 SSE 响应，只产出 ``data: `` 行；连续 ``stall_seconds`` 没有数据行则抛 StreamStalled。

    心跳/注释/空行被吞掉且**不续命**：代理挂起时正是靠它们把读超时续到永远。
    ``stall_seconds`` 为 None 时读模块级 STREAM_STALL_SECONDS（便于测试与运行时调整）。
    """
    stall = STREAM_STALL_SECONDS if stall_seconds is None else stall_seconds
    lines = resp.aiter_lines().__aiter__()
    deadline = time.monotonic() + stall
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StreamStalled(_stall_message(endpoint, stall))
        try:
            line = await asyncio.wait_for(lines.__anext__(), timeout=remaining)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise StreamStalled(_stall_message(endpoint, stall)) from None
        if line.startswith("data: "):
            deadline = time.monotonic() + stall
            yield line


def _stall_message(endpoint: str, stall: float) -> str:
    where = f"（{endpoint}）" if endpoint else ""
    return (
        f"模型服务{where}回了响应头，但 {stall:.0f}s 内没有任何数据行（只有心跳），判定为挂起。"
        "多见于中转代理对长请求处理出错：换直连端点或缩短上下文后重试。"
    )


def clean_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """整理用户填的自定义请求头：去首尾空白、丢掉空名或空值。名字大小写照用户填的来，
    HTTP 头本身不区分大小写，服务端都认。"""
    out: dict[str, str] = {}
    for name, value in (headers or {}).items():
        n = str(name or "").strip()
        v = str(value or "").strip()
        if n and v:
            out[n] = v
    return out


def model_name(llm_or_agent) -> str | None:
    """取一次生成所用的模型名，供落库时打在旁白 metadata 上（按模型分组统计文风）。

    接受 Provider 本身，或包着 Provider 的 agent（BaseAgent.llm）。拿不到就返回 None，
    调用方据此**不写键**，旧存档与测试里的假 llm 都走这条路。
    """
    for obj in (llm_or_agent, getattr(llm_or_agent, "llm", None)):
        name = getattr(obj, "model", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def model_meta(llm_or_agent) -> dict:
    """旁白 metadata 里的模型戳：{"model": 名字}；拿不到模型名就给空 dict，不写键。"""
    name = model_name(llm_or_agent)
    return {"model": name} if name else {}


@dataclass
class ToolCall:
    """一次完整的工具调用（流式聚合完成后才产出，arguments 已解析为 dict）。"""

    id: str
    name: str
    arguments: dict = field(default_factory=dict)
    #: 供应商挂在这次调用上的私有字段，**回传工具结果时必须原样带回**。
    #: Gemini 的思考模型在第一个调用上挂 ``extra_content.google.thought_signature``
    #: （一段加密的思考上下文），丢了它下一轮就会被拒：
    #: 「Function call is missing a thought_signature in functionCall parts」。
    #: 只在供应商真的下发时才非空，因此对 OpenAI/DeepSeek 这类不认识该字段的后端不产生影响。
    extra_content: dict = field(default_factory=dict)


@dataclass
class StreamDelta:
    """stream_chat 的流式增量：文本片段或一次完整的工具调用。

    - kind="text"：text 为本次增量文本；
    - kind="reasoning"：text 为供应商要求在工具续接时原样回传的思考内容，不对玩家展示；
    - kind="tool_call"：tool_call 为聚合完成的调用（供应商的参数分片由 Provider 内部聚合，
      调用方永远拿到完整调用，不需要自己拼 JSON 片段）。
    """

    kind: str  # "text" | "reasoning" | "tool_call" | "thinking_block"
    text: str = ""
    tool_call: ToolCall | None = None
    extra: dict = field(default_factory=dict)


class LLMProvider(ABC):
    """LLM 服务提供者抽象接口"""

    # 最近一次调用的服务端真实 usage（{prompt_tokens, completion_tokens, total_tokens, ...}）；
    # 不支持的 Provider 保持 None，调用方回落启发式估算。
    last_usage: dict | None = None

    @abstractmethod
    async def complete(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        response_format: dict | None = None,
        timeout: float | None = None,
    ) -> str: ...
    # ``timeout``（秒，None=用 Provider 默认）：**非流式**调用的读超时覆盖整个等待过程——
    # 模型要把整份产物生成完才会有第一个字节，这与流式「块与块之间」的语义完全不同。
    # 模组解析这种一次输出几千 token 的后台任务需要显著更长的值；跑团回合内的调用不该改，
    # 那里宁可早点报错也不能让玩家干等。

    @abstractmethod
    async def stream(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]: ...

    # ── 工具调用（function calling）：默认不支持，具备能力的 Provider 覆盖 ──
    # 消息与工具的**统一格式为 OpenAI 风格**（tools=function schema 列表；对话里 assistant
    # 消息可带 tool_calls、工具结果用 role="tool" + tool_call_id）——非 OpenAI 协议的
    # Provider 在自己内部翻译，调用方（agent loop）不感知协议差异。
    def supports_tools(self) -> bool:
        return False

    async def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamDelta]:
        """流式对话，支持工具调用。tools 为空时等价于 stream()（文本增量包装）。

        默认实现只处理无工具场景，保证所有 Provider 都能被 agent loop 统一调用；
        带 tools 调用一个不支持工具的 Provider 是编排层的 bug——用 supports_tools()
        先分流，而不是靠这里抛错兜底。
        """
        if tools:
            raise NotImplementedError("当前模型不支持工具调用")
        async for text in self.stream(messages, temperature=temperature, max_tokens=max_tokens):
            yield StreamDelta(kind="text", text=text)

    # ── 多模态（视觉）：默认不支持，视觉 Provider 覆盖 ──
    def supports_vision(self) -> bool:
        return False

    async def complete_vision(
        self, prompt: str, images: list[tuple[str, str]], max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str:
        """据若干图片 + 文本提示生成文本（多模态）。images=[(base64, mime), …]。非视觉 Provider 不实现。"""
        raise NotImplementedError("当前模型不支持多模态")

    # ── 文生图不在本抽象里 ──
    # 生图有自己的配置与后端链路，见 app.ai.image_gen 的 ImageGenerator / get_image_llm()。
    # 从前它挂在这里（set_comfyui + OpenAI images 兼职），导致「用 Anthropic 跑团就没法用
    # OpenAI 生图」这类静默失效；现在文本 Provider 只管文本。
