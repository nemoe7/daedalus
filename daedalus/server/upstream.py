"""The upstream HTTP client, one candidate request, and the OpenAI error shape."""

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Mapping
from contextvars import ContextVar
from typing import Any

import httpx
from fastapi.responses import JSONResponse

from daedalus import providers, store
from daedalus.providers import hooks
from daedalus.providers.base import error_detail, error_text, hide_inputs
from daedalus.routing import limits, loops, router
from daedalus.server.logs import elapsed

logger = logging.getLogger("daedalus")


TIMEOUT_SECONDS = 600.0


# The wait for data from the provider. Each data event starts it again, so a slow
# stream is not cut off. Keep-alive bytes do not start it again.
WAIT_SECONDS = 60.0


# Characters of a provider error body that the dashboard keeps.
DETAIL_LIMIT = 4000

# The pool of the shared client. One chat request races at most `affinity.count + 1`
# models, and `affinity.count` stops at 10. Every connection stays warm.
MAX_CONNECTIONS = 64

# Client headers that daedalus owns: credentials, transport, and proxy headers.
KEPT_BACK = frozenset(
  {
    "authorization",
    "cookie",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "host",
    "accept",
    "accept-encoding",
    "content-type",
    "content-length",
    "content-encoding",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "forwarded",
    "via",
    "x-real-ip",
  }
)
# Open WebUI sends the name, e-mail, id, and role of its user in `x-openwebui-user-*`.
KEPT_BACK_PREFIXES = ("proxy-", "x-forwarded-", "tailscale-", "x-openwebui-user-")
OWUI_CHAT_ID = "x-openwebui-chat-id"
# A chat ID names the user's conversation. It stays inside daedalus unless the operator opts in.
FORWARD_OWUI_CHAT_ID = False
# The client headers of the current request that go on to each provider.
_forwarded: ContextVar[httpx.Headers] = ContextVar("forwarded")
_client: httpx.AsyncClient | None = None
# Limits that keep rate-limit headers of each answer. API sets it.
LIMITS: limits.Limits | None = None
# Cooldown lane of media attempt that runs now. Without it, model is lane.
LANE: ContextVar[str | None] = ContextVar("lane", default=None)


def observe(lane: str, headers: httpx.Headers, body: bytes = b"") -> None:
  """Give the limit headers and error body of one answer to the limits."""
  if LIMITS is not None:
    LIMITS.observe(lane, headers, body)


def new_client() -> httpx.AsyncClient:
  """A client with timeouts and the pool of the router."""
  return httpx.AsyncClient(
    timeout=httpx.Timeout(TIMEOUT_SECONDS, read=WAIT_SECONDS),
    limits=httpx.Limits(
      max_connections=MAX_CONNECTIONS, max_keepalive_connections=MAX_CONNECTIONS
    ),
  )


def get_client() -> httpx.AsyncClient:
  global _client
  if _client is None:
    _client = new_client()
  return _client


def set_client(client: httpx.AsyncClient | None) -> None:
  """Replace or clear the shared upstream client."""
  global _client
  _client = client


async def close() -> None:
  """Close the upstream client on shutdown."""
  if _client is not None:
    await _client.aclose()
    set_client(None)


def error_response(
  status: int,
  message: str,
  error_type: str,
  headers: dict[str, str] | None = None,
  *,
  locale_key: str | None = None,
  locale_params: dict[str, str] | None = None,
) -> JSONResponse:
  """Answer in the OpenAI error shape with optional locale metadata."""
  error = {"message": message, "type": error_type, "code": status}
  if locale_key is not None:
    error.update(locale_key=locale_key, locale_params=locale_params or {})
  return JSONResponse(
    status_code=status,
    content={"error": error},
    headers=headers,
  )


def unknown_model(model: str) -> JSONResponse:
  """The 404 answer for a name that the model list does not hold, with the nearest listed id."""
  near = store.catalog_name(model)
  hint = f"The Models page lists {near}." if near else "See the Models page."
  return error_response(404, f"Unknown model {model}. {hint}", "model_not_found")


def cooling_response(seconds: float, detail: str = "") -> JSONResponse:
  """The 429 answer when Daedalus blocks each model of the request locally."""
  wait = max(1, math.ceil(seconds))
  prefix = f"Daedalus rate limit ({detail})" if detail else "Daedalus rate limit"
  return error_response(
    429,
    f"{prefix}: each model of this request is rate limited locally. Retry in {wait}s.",
    "rate_limit_exceeded",
    {"Retry-After": str(wait)},
  )


def cooldown_note(model: str, info: Mapping[str, Any]) -> dict[str, Any]:
  """Describe one candidate blocked by a local Daedalus cooldown."""
  when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(info["until"]))
  scope = f" on {info['key']}" if info["key"] != model else ""
  span = f", backoff span {info['span']:g}s" if info.get("span") else ""
  text = (
    f"Daedalus local cooldown ({info['reason']}{scope}): "
    f"{info['seconds']:.3f}s remaining until {when}{span}."
  )
  entry = note(model, "cooldown", None, text)
  entry["cooldown"] = {"seconds": info["seconds"], "reason": info["reason"]}
  return entry


def pacing_note(model: str, info: Mapping[str, Any]) -> dict[str, Any]:
  """Describe one candidate blocked by local Daedalus pacing."""
  scope = f" on {info['scope']}" if info["scope"] != model else ""
  text = (
    f"Daedalus local pacing ({info['kind']}{scope}): "
    f"{info['used']}/{info['limit']} in {info['window']}, "
    f"{info['seconds']:.3f}s remaining."
  )
  return note(model, "paced", None, text)


def reject_cooling(
  request: Any,
  model: str,
  seconds: float,
  reason: str,
  notes: list[dict[str, Any]],
  details: list[str],
) -> JSONResponse:
  """Record attempt notes, request state fields, and a warning log line before returning 429."""
  wait = max(0.0, seconds)
  request.state.attempts = notes
  request.state.reason = reason
  request.state.wait = f"{wait:.3f}s"
  joined = ",".join(details)
  logger.warning(
    "rejected %s 429 %s wait=%.3fs models=%s",
    model,
    reason,
    wait,
    joined,
  )
  return cooling_response(seconds, f"{reason} on {joined}" if joined else reason)


def failure_text(exc: Exception) -> str:
  """The error type and its message, for one log line."""
  detail = error_text(str(exc)) if str(exc) else ""
  return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


class UpstreamStatus(Exception):
  """An upstream error status, with the short error text, headers, and full body."""

  def __init__(
    self,
    status: int,
    detail: str = "",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
  ) -> None:
    super().__init__(status)
    self.status = status
    self.detail = detail
    self.headers = httpx.Headers(headers or {})
    self.body = body
    self.behavior = None


class BadRequestError(UpstreamStatus):
  """HTTP 400 or 422: the provider does not accept the request."""


class AuthenticationError(UpstreamStatus):
  """HTTP 401 or 403: the provider does not accept the key."""


class NotFoundError(UpstreamStatus):
  """HTTP 404: provider does not know model or path."""


class RateLimitError(UpstreamStatus):
  """HTTP 429: the provider rate limit."""


class ServerError(UpstreamStatus):
  """HTTP 500 or higher: a provider fault."""


STATUS_ERRORS: dict[int, type[UpstreamStatus]] = {
  400: BadRequestError,
  401: AuthenticationError,
  403: AuthenticationError,
  404: NotFoundError,
  422: BadRequestError,
  429: RateLimitError,
}


class RateLimited:
  """A short provider rate limit, with the retry delay the provider names."""

  def __init__(self, retry_seconds: float | None = None) -> None:
    self.retry_seconds = retry_seconds

  @property
  def safe_line(self) -> str:
    if self.retry_seconds:
      return f"Rate limited by the provider. Retry in {int(self.retry_seconds)}s."
    return "Rate limited by the provider. Retry shortly."


class DailyCap:
  """A provider daily cap, with the reset time its headers carry."""

  def __init__(self, reset_epoch: float) -> None:
    self.reset_epoch = reset_epoch

  @property
  def safe_line(self) -> str:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.reset_epoch))
    return f"Daily limit reached. Resets {when}."


class HighDemand:
  """A provider 503 for a model at high demand: no weight penalty, safe line."""

  @property
  def safe_line(self) -> str:
    """The user-facing line for one high-demand 503."""
    return "The upstream provider is temporarily at high demand. Try again later."


class HarnessGate:
  """A provider gate in the calling harness. Its message explains the rule."""

  def __init__(self, message: str) -> None:
    self.message = message

  @property
  def safe_line(self) -> str:
    return self.message


class GatewayError:
  """A structured gateway or upstream error with a clean, redacted note line."""

  def __init__(self, message: str) -> None:
    self.message = message

  @property
  def safe_line(self) -> str:
    return self.message


def inner_error_text(raw_meta: Any) -> str:
  """Return the clean error text inside a gateway `metadata.raw` field, or an empty string."""
  parsed: Any = raw_meta
  if isinstance(raw_meta, str):
    stripped = raw_meta.strip()
    if not stripped:
      return ""
    try:
      parsed = json.loads(stripped)
    except ValueError:
      if stripped.startswith(("{", "[")):
        return ""
      return " ".join(hide_inputs(stripped).split())[:500]
  if not isinstance(parsed, dict):
    return ""
  nested = parsed.get("error")
  candidates = (
    nested.get("message") if isinstance(nested, dict) else None,
    nested if isinstance(nested, str) else None,
    parsed.get("message"),
    parsed.get("msg"),
    parsed.get("detail"),
  )
  found = next(
    (item.strip() for item in candidates if isinstance(item, str) and item.strip()), ""
  )
  return " ".join(hide_inputs(found).split())[:500] if found else ""


def gateway_error(
  payload: Any, error: Any, meta: dict[str, Any], text: str
) -> GatewayError | None:
  """Build a clean `GatewayError` for structured Kilo or OpenRouter payloads, or return None."""
  if not isinstance(payload, dict):
    return None
  provider_meta = payload.get("providerMetadata")
  gateway = provider_meta.get("gateway") if isinstance(provider_meta, dict) else None
  routing = gateway.get("routing") if isinstance(gateway, dict) else None
  resolved = routing.get("resolvedProvider") if isinstance(routing, dict) else None
  error_type = error.get("type") if isinstance(error, dict) else None
  if isinstance(provider_meta, dict) or error_type == "AI_APICallError":
    clean = " ".join(text.split()) or "The upstream provider rejected the request."
    if isinstance(resolved, str) and resolved.strip():
      name = hide_inputs(resolved.strip())
      if name.lower() not in clean.lower():
        return GatewayError(f"Upstream {name} rejected the request: {clean}")
    return GatewayError(clean)
  low = text.strip().lower()
  if (
    "provider_name" not in meta
    and "raw" not in meta
    and low != "provider returned error"
    and "user_id" not in payload
  ):
    return None
  provider_name = meta.get("provider_name")
  name = (
    hide_inputs(provider_name.strip())
    if isinstance(provider_name, str) and provider_name.strip()
    else ""
  )
  inner = inner_error_text(meta.get("raw"))
  outer = " ".join(text.split()) if low not in ("", "provider returned error") else ""
  detail = inner or outer
  if name and detail:
    return GatewayError(f"Upstream {name} returned an error: {detail}")
  if name:
    return GatewayError(f"Upstream {name} returned an error.")
  return GatewayError(detail or "The upstream provider returned an error.")


def epoch_seconds(value: str) -> float:
  """One reset header value as epoch seconds, reading millisecond values down."""
  found = float(value)
  return found / 1000 if found > 1e11 else found


def retry_delay(payload: Any, headers: Mapping[str, str], text: str) -> float | None:
  """The retry wait a provider body, header, or message names, in seconds."""
  error = payload.get("error") if isinstance(payload, dict) else None
  details = error.get("details") if isinstance(error, dict) else None
  for detail in details or []:
    delay = detail.get("retryDelay") if isinstance(detail, dict) else None
    if isinstance(delay, str) and delay.endswith("s"):
      return float(delay[:-1])
  after = headers.get("Retry-After") or headers.get("retry-after")
  if after:
    return float(after)
  found = re.search(r"retry in ([\d.]+)s", text, re.IGNORECASE)
  return float(found.group(1)) if found else None


def mapped_behavior(
  status: int, headers: Mapping[str, str], raw: bytes
) -> (
  RateLimited
  | DailyCap
  | HarnessGate
  | GatewayError
  | providers.UpstreamOverload
  | None
):
  """Map one upstream error body to a known behavior. Return None when no rule matches."""
  text = error_text(raw)
  low = text.lower()
  payload: Any = {}
  try:
    payload = json.loads(raw)
  except ValueError:
    payload = {}
  error = payload.get("error") if isinstance(payload, dict) else None
  meta = error.get("metadata") if isinstance(error, dict) else None
  meta = meta if isinstance(meta, dict) else {}
  inner = meta.get("headers") if isinstance(meta.get("headers"), dict) else {}
  reset = inner.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset")
  if status == 403 and (
    "routing_funnel" in meta
    or "failed_routing_step" in meta
    or "agentic harness" in low
  ):
    return HarnessGate(text)
  if status == 429 and reset and "daily limit" in low:
    return DailyCap(epoch_seconds(str(reset)))
  if (
    "overloaded" in low
    or "not enough capacity" in low
    or "capacity exceeded" in low
    or (isinstance(error, dict) and error.get("type") == "backend_out_of_capacity")
  ):
    return providers.UpstreamOverload(text)
  if status == 429 and (
    retry_delay(payload, headers, text) is not None
    or "remedy_hint" in meta
    or "resource_exhausted" in low
    or "rate limit" in low
  ):
    return RateLimited(retry_delay(payload, headers, text))
  if status == 503 and "high demand" in low and "try again later" in low:
    return HighDemand()
  return gateway_error(payload, error, meta, text)


def status_error(
  status: int, detail: str, headers: Mapping[str, str], body: bytes
) -> UpstreamStatus:
  """The error class of one upstream status, with its mapped behavior when known."""
  kind = STATUS_ERRORS.get(status, ServerError if status >= 500 else UpstreamStatus)
  error = kind(status, detail, headers, body)
  error.behavior = mapped_behavior(status, headers, body)
  return error


def note(
  model: str,
  result: str,
  started: float | None = None,
  error: str = "",
  ended: float | None = None,
) -> dict[str, Any]:
  """Describe one dashboard attempt using the supplied end time or the current time."""
  end = time.perf_counter() if ended is None else ended
  seconds = None if started is None else round(end - started, 3)
  return {"model": model, "result": result, "seconds": seconds, "error": error}


def status_line(exc: UpstreamStatus) -> str:
  """The note text of one upstream status: its behavior's safe line, or the relay."""
  return exc.behavior.safe_line if exc.behavior else exc.detail


def failure_note(model: str, started: float, exc: Exception) -> dict[str, Any]:
  """One failed attempt, with the full provider error text when there is one."""
  if isinstance(exc, UpstreamStatus):
    return note(model, f"HTTP {exc.status}", started, status_line(exc))
  if isinstance(exc, loops.LoopError):
    return note(model, "loop", started, str(exc))
  return note(model, "failed", started, failure_text(exc))


# The request fields that limit the output tokens.
OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")


# The effort names in rank order, lowest first. A gateway maps a name it lists to itself.
def nearest_effort(asked: str, listed: list[str]) -> str | None:
  """Select an exact or next listed effort at or above the asked rank, capped at the top, or None without a match."""
  ranks = router.EFFORT_RANKS
  if asked in listed:
    return asked
  if asked not in ranks:
    return None
  rank = ranks.index(asked)
  known = [name for name in listed if name in ranks]
  if asked != "none":
    known = [name for name in known if name != "none"] or known
  if not known:
    return None
  above = [name for name in known if ranks.index(name) >= rank]
  if above:
    return min(above, key=ranks.index)
  return max(known, key=ranks.index)


def with_defaults(candidate: str, body: dict[str, Any]) -> dict[str, Any]:
  """Apply stored effort defaults, map recognized efforts to supported names, and cap requested output limits."""
  found = store.model_limits(candidate)
  changed = dict(body)
  if "reasoning_effort" not in body:
    effort = found.get("reasoning_effort")
    if effort is not None:
      changed["reasoning_effort"] = effort
  listed = found.get("supported_efforts")
  effort = changed.get("reasoning_effort")
  if isinstance(effort, str) and isinstance(listed, list):
    chosen = nearest_effort(effort, listed)
    if chosen is not None:
      changed["reasoning_effort"] = chosen
  limit = found.get("max_output_tokens")
  for field in OUTPUT_FIELDS:
    asked = body.get(field)
    if limit is None or isinstance(asked, bool) or not isinstance(asked, int):
      continue
    changed[field] = min(asked, limit)
  return changed


def without_reasoning(candidate: str, body: dict[str, Any]) -> dict[str, Any]:
  """The body without `reasoning_effort` for a stored model that does not reason."""
  if "reasoning_effort" not in body or store.reasoning_flags().get(candidate, True):
    return body
  return {key: value for key, value in body.items() if key != "reasoning_effort"}


def forward(headers: Mapping[str, str]) -> None:
  """Keep the client headers of the current request that go on to each provider."""
  _forwarded.set(
    httpx.Headers(
      {
        name: value
        for name, value in headers.items()
        if name.lower() not in KEPT_BACK
        and not name.lower().startswith(KEPT_BACK_PREFIXES)
        and (name.lower() != OWUI_CHAT_ID or FORWARD_OWUI_CHAT_ID)
      }
    )
  )


def with_client(headers: Mapping[str, str]) -> httpx.Headers:
  """Client headers of current request, with provider headers on top."""
  merged = httpx.Headers(_forwarded.get(httpx.Headers()))
  merged.update(headers)
  return merged


async def attempt(
  candidate: str,
  body: dict[str, Any],
  config: dict[str, Any],
  sent: dict[str, Any] | None = None,
  client: str | None = None,
  direct: bool = False,
) -> tuple[providers.OpenAIProvider, httpx.Response]:
  """Send a request with its selected client key, optionally record effort, and raise on an upstream error status."""
  asked = "reasoning_effort" in body
  body = without_reasoning(candidate, with_defaults(candidate, body))
  provider, url, payload, headers = providers.prepare(candidate, body, config, client)
  if payload.get("stream") and provider.stream_usage:
    payload = {
      **payload,
      "stream_options": {
        **(payload.get("stream_options") or {}),
        "include_usage": True,
      },
    }
  headers = dict(with_client(headers))
  payload = hooks.run("on-upstream", config, candidate, payload, headers=headers)
  effort = provider.effort(payload)
  if sent is not None and (asked or effort is not None):
    sent["effort"] = effort
  wait = None if direct else router.model_wait(config, candidate, WAIT_SECONDS)
  timeout = httpx.Timeout(TIMEOUT_SECONDS, read=wait)
  upstream = get_client().build_request(
    "POST", url, json=payload, headers=headers, timeout=timeout
  )
  started = time.perf_counter()
  response = await get_client().send(upstream, stream=True)
  status = response.status_code
  lane = router.lane(config, candidate, client)
  if status < 400:
    observe(lane, response.headers)
    logger.info("upstream %s %d %s", candidate, status, elapsed(started))
    return provider, response
  try:
    raw = await response.aread()
  finally:
    await response.aclose()
  observe(lane, response.headers, raw)
  raise rejected(candidate, response, started, raw)


async def in_time(work: Awaitable[Any], deadline: float) -> Any:
  """The result of `work`, or TimeoutError at the deadline."""
  return await asyncio.wait_for(work, max(0.0, deadline - time.perf_counter()))


def late_note(model: str, started: float) -> dict[str, Any]:
  """The attempt that reached the request limit, logged as a failure."""
  exc = TimeoutError(f"No answer in {TIMEOUT_SECONDS:g}s")
  logger.warning("upstream %s failed: %s", model, failure_text(exc))
  return failure_note(model, started, exc)


async def read_body(response: httpx.Response, wait: float) -> bytes:
  """The whole body, or a ReadTimeout after `wait` seconds of only blank bytes."""
  parts, heard = [], time.perf_counter()
  try:
    async for chunk in response.aiter_bytes():
      parts.append(chunk)
      if chunk.strip():
        heard = time.perf_counter()
      else:
        providers.check_wait(heard, wait)
  finally:
    await response.aclose()
  return b"".join(parts)


HARNESS_REFERERS = (
  "aider.chat",
  "all-hands.dev",
  "claude.ai",
  "cline.bot",
  "codegpt.co",
  "codeium.com",
  "continue.dev",
  "cursor.com",
  "dify.ai",
  "geniusplugin.vercel.app",
  "github.com/deepseek-ai/deepseek-harness",
  "github.com/hkuds/nanobot",
  "github.com/oguzbilgic/kern-ai",
  "goose-docs.ai",
  "kilocode.ai",
  "letta.com",
  "mimo.xiaomi.com/coder",
  "nousresearch.com",
  "omp.sh",
  "openai.com/codex",
  "openclaw.ai",
  "opencode.ai",
  "pi.dev",
  "proto.erp.ai",
  "roocode.com",
  "strix.ai",
  "tryaura.dev",
  "windsurf.com",
  "zcode.z.ai",
  "zed.dev",
)

HARNESS_TITLES = frozenset(
  {
    "aider",
    "aura",
    "claude-code",
    "cline",
    "codegpt",
    "codex",
    "continue",
    "cursor",
    "deepseek-harness",
    "dify",
    "goose",
    "hermes-agent",
    "kern-agent",
    "kilo-code",
    "letta",
    "mimocode",
    "nanobot",
    "omp",
    "openclaw",
    "opencode",
    "openhands",
    "pi",
    "proto-agent",
    "roo-code",
    "strix",
    "windsurf",
    "zcode",
    "zed",
    "zed-editor",
  }
)

HARNESS_CATEGORIES = frozenset(
  {
    "cli-agent",
    "cloud-agent",
    "ide-extension",
    "native-app-builder",
    "personal-agent",
    "programming-app",
  }
)

HARNESS_AGENTS = (
  "aider",
  "claude-cli",
  "claude-code",
  "cline",
  "codex-cli",
  "goose",
  "hermes-agent",
  "kilo-code",
  "openclaw",
  "opencode",
  "openhands",
  "roo-code",
)


def supported_harness(headers: Mapping[str, str] | None) -> bool:
  """Tell if `headers` identify a supported agentic harness listed on `https://openrouter.ai/apps`."""
  if not headers:
    return False
  low = {
    key.lower(): value.strip()
    for key, value in headers.items()
    if isinstance(key, str) and isinstance(value, str)
  }
  referer = (low.get("http-referer") or low.get("referer") or "").lower()
  if referer:
    cleaned = re.sub(r"^https?://(www\.)?", "", referer).rstrip("/")
    for domain in HARNESS_REFERERS:
      if cleaned == domain or cleaned.startswith((f"{domain}/", f"{domain}?")):
        return True
  title = low.get("x-openrouter-title") or low.get("x-title") or ""
  if title:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if slug in HARNESS_TITLES:
      return True
  categories = low.get("x-openrouter-categories") or low.get("x-categories") or ""
  if categories:
    items = {item.strip().lower() for item in categories.split(",") if item.strip()}
    if items & HARNESS_CATEGORIES:
      return True
  agent = low.get("user-agent", "").lower()
  return bool(
    agent
    and any(
      token in agent
      for token in tuple(f"{prefix}/" for prefix in HARNESS_AGENTS) + HARNESS_AGENTS
    )
  )


def rejected(
  candidate: str, response: httpx.Response, started: float, raw: bytes
) -> UpstreamStatus:
  """Log an upstream error status safely, and return the error to raise."""
  status = response.status_code
  error = status_error(status, error_detail(raw, DETAIL_LIMIT), response.headers, raw)
  summary = error.behavior.safe_line if error.behavior else error_text(raw)
  logger.warning("upstream %s %d %s: %s", candidate, status, elapsed(started), summary)
  return error


async def post(
  candidate: str,
  url: str,
  headers: dict[str, str],
  config: Mapping[str, Any] | None = None,
  **content: Any,
) -> httpx.Response:
  """Send one request without a stream, with the model hook, and fail on an upstream error status."""
  started = time.perf_counter()
  headers = dict(with_client(headers))
  # A media hook gets the JSON body, or the form fields of a multipart request.
  field = next(
    (name for name in ("json", "data") if isinstance(content.get(name), dict)), None
  )
  if config is not None and field is not None:
    content[field] = hooks.run(
      "on-upstream", config, candidate, dict(content[field]), headers=headers
    )
  # A whole answer can take longer than the wait for one stream chunk.
  timeout = httpx.Timeout(TIMEOUT_SECONDS)
  response = await get_client().post(url, headers=headers, timeout=timeout, **content)
  # The rate-limit headers and body of a 429 explain the limit, so they count before the error goes out.
  body = response.content if response.status_code >= 400 else b""
  observe(LANE.get() or candidate, response.headers, body)
  if response.status_code >= 400:
    raise rejected(candidate, response, started, response.content)
  logger.info("upstream %s %d %s", candidate, response.status_code, elapsed(started))
  return response
