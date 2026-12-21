"""仅适配 OpenAI Chat Completions 非流式接口。"""

import logging
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .models import LLMError, ProviderConfig, TokenUsage
from .provider import _Provider, _Reply

# SDK 的 DEBUG 参数包含完整请求。只过滤本适配器调用上下文中的诊断记录。
_private_call = ContextVar("pentora_llm_request", default=False)


def _allow_log(record):
    return not _private_call.get()


def _protect_sdk_logs():
    for name in ("openai._base_client", "openai._response", "openai._legacy_response", "httpx",
                 "httpcore.http11", "httpcore.http2", "httpcore.connection"):
        logging.getLogger(name).addFilter(_allow_log)


def _valid_url(value):
    try:
        if not isinstance(value, str) or not value.isascii() or not value.isprintable() or " " in value:
            return False
        url = urlsplit(value)
        return (url.scheme == "https" and bool(url.hostname) and url.port != 0
                and url.username is None and not url.query and not url.fragment
                and "\\" not in value and bool(httpx.URL(value).host))
    except (ValueError, httpx.InvalidURL):
        return False


class OpenAIProvider(_Provider):
    source = "openai"

    @classmethod
    def from_deepseek(cls, key_file: Path, *, config: ProviderConfig | None = None,
                      transport: httpx.AsyncBaseTransport | None = None):
        """仅显式调用时读取本地密钥，固定使用 DeepSeek 官方地址。"""
        try:
            secret = Path(key_file).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            secret = ""
        return cls(config if config is not None else ProviderConfig("deepseek-flash"),
                   api_key=secret, base_url="https://api.deepseek.com", transport=transport)

    def __init__(self, config: ProviderConfig, *, api_key: str, base_url: str,
                 transport: httpx.AsyncBaseTransport | None = None):
        super().__init__(config)
        if (not isinstance(api_key, str) or not api_key or not api_key.isascii()
                or not api_key.isprintable() or any(c.isspace() for c in api_key)
                or not _valid_url(base_url)):
            raise LLMError("invalid_config", "config")
        # 仅显式创建此适配器时加载 SDK。空值阻止 SDK 自动选择环境中的租户及密钥。
        import openai

        self._deepseek = httpx.URL(base_url).host == "api.deepseek.com"
        _protect_sdk_logs()
        client = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                   timeout=config.timeout_seconds)
        self._client = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, organization="", project="", webhook_secret="",
            max_retries=0, timeout=config.timeout_seconds, http_client=client,
        )
        self._client.organization = self._client.project = None

    async def _send(self, key, request, schema):
        import openai
        from openai.types.chat import ChatCompletion

        limit = request.max_output_tokens or self.config.max_output_tokens
        options = {"max_tokens" if self._deepseek else "max_completion_tokens": limit}
        if schema is not None and self._deepseek:
            # DeepSeek 仅支持 JSON 对象模式，结构仍由公共校验流程严格验证。
            options["response_format"] = {"type": "json_object"}
        elif schema is not None:
            options["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "output", "strict": True, "schema": schema},
            }
        token = _private_call.set(True)
        try:
            raw = await self._client.chat.completions.with_raw_response.create(
                model=self.config.model,
                messages=[{"role": m.role, "content": m.content} for m in request.messages],
                stream=False,
                **options,
            )
            # SDK 默认解析可能把布尔值或字符串转成整数，应在类型转换之前严格校验。
            result = ChatCompletion.model_validate(raw.http_response.json(), strict=True)
        except openai.APITimeoutError:
            code = "timeout"
        except openai.APIConnectionError:
            code = "transport"
        except openai.APIStatusError as exc:
            code = {401: "authentication", 403: "permission", 408: "timeout",
                    429: "rate_limited"}.get(exc.status_code, "upstream")
        except Exception:
            code = "protocol"
        else:
            return self._decode(result, key)
        finally:
            _private_call.reset(token)
        raise LLMError(code, "request", key)

    @staticmethod
    def _decode(result, key):
        usage = TokenUsage()
        if result.usage is not None:
            data = result.usage
            details = data.prompt_tokens_details
            usage = TokenUsage(data.prompt_tokens, data.completion_tokens,
                               details.cached_tokens if details else None)
        if (not isinstance(result.model, str) or not result.model.strip()
                or not isinstance(result.choices, list) or len(result.choices) != 1):
            raise LLMError("protocol", "response", key, usage)
        choice = result.choices[0]
        message = choice.message
        if message.refusal:
            return _Reply(None, "refusal", usage, result.model)
        if message.role != "assistant" or message.tool_calls or message.function_call:
            raise LLMError("protocol", "response", key, usage)
        return _Reply(message.content, choice.finish_reason, usage, result.model)

    async def _release(self):
        await self._client.close()
