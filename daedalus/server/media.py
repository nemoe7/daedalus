"""The OpenAI endpoints for non-chat models, for one model or a media pool."""

import base64
import hashlib
import json
import logging
import struct
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from daedalus import dashboard, providers, store
from daedalus.config import get_config
from daedalus.providers import hooks
from daedalus.routing import cooldowns, pacing, penalties, retries, router
from daedalus.server import access, stream, upstream
from daedalus.store import keys

routes = APIRouter()
logger = logging.getLogger("daedalus")
TRANSCRIPT_FORMATS = ("json", "text", "srt", "verbose_json", "vtt")
SPEECH_FORMATS = ("mp3", "opus", "aac", "flac", "wav", "pcm")
# The server sets the shared weights, cooldowns, and pacing at start.
PENALTIES: penalties.Penalties | None = None
COOLDOWNS: cooldowns.Cooldowns | None = None
PACING: pacing.Pacing | None = None
REPEATS = retries.Retries()
# The request hook files of the settings, set at start.
REQUEST_HOOKS: dict[str, str] = {}
TRANSCRIPTION_POOL, IMAGE_POOL = router.MEDIA_POOLS
Call = Callable[[providers.OpenAIProvider, str, str, dict], Awaitable[Any]]


def _record_weight_change(attempt: dict, model: str, factor: float) -> None:
  if PENALTIES is None:
    return
  previous, weight = PENALTIES.record_change(model, factor)
  if previous != weight:
    attempt["weight_change"] = {"from": previous, "to": weight}


def invalid(message: str) -> JSONResponse:
  return upstream.error_response(400, message, "invalid_request_error")


async def json_body(request: Request) -> dict | Response:
  """The JSON body with its model, or the error answer."""
  try:
    body = await request.json()
  except ValueError:
    return invalid("Invalid JSON")
  if not isinstance(body, dict) or not isinstance(body.get("model"), str):
    return invalid("A model is required")
  request.state.model = body["model"]
  dashboard.live_update(request, model=body["model"])
  return body


def pool_label(pool: str) -> str:
  """The client name of a pool, without its `daedalus/` prefix."""
  return router.pool_name(pool).removeprefix("daedalus/")


def no_models(pool: str) -> str:
  """The one text for a media pool without models, under its client name."""
  return f"{pool_label(pool)} has no models"


def models_for(
  request: Request, model: str, pool: str | None, content: bytes, vision: bool = False
) -> list[str] | Response:
  """The models to try: the one model, or pool models by weight after the models that answered this content."""
  if model != pool:
    built = model if model.startswith("daedalus/") else f"daedalus/{model}"
    if (
      built == router.RESERVED_MODEL
      or built in router.POOLS
      or built in router.MEDIA_POOLS
    ):
      hint = f" or {pool_label(pool)}" if pool else ""
      return invalid(f"This endpoint needs a provider/slug model{hint}")
    # A name whose provider is no config block keeps its plain 400 from the provider lookup.
    if model.partition("/")[0] not in get_config():
      return [model]
    if not router.listed(model):
      return upstream.unknown_model(model)
    return [model]
  config = get_config()
  members = [
    name
    for name in store.mode_models(router.MEDIA_POOLS[pool], vision_only=vision)
    if router.pooled(config, name)
  ]
  if not members:
    return invalid(no_models(pool))
  turn = REPEATS.start_digest(
    keys.digest(access.bearer(request) + pool), hashlib.sha256(content).hexdigest()
  )
  request.state.turn = turn
  if turn.count:
    request.state.retry = str(turn.count)
    members = retries.fresh_models(turn, members)
  groups = router.by_order(config, [members])
  return (
    PENALTIES.order(groups) if PENALTIES else [m for group in groups for m in group]
  )


def request_body(request: Request, body: dict[str, Any], model: str) -> dict[str, Any]:
  """Body after the request hooks, or the same body when no file fits."""
  config = get_config()
  app = getattr(request.state, "app", "") or ""
  if not hooks.request_paths(REQUEST_HOOKS, config, "on-request", model, app):
    return body
  digest = hashlib.sha256(
    json.dumps(body, sort_keys=True, default=str).encode()
  ).hexdigest()
  values = hooks.run_request(
    "on-request",
    config,
    REQUEST_HOOKS,
    model,
    {"key": None, "digest": digest, "count": None, "body": body},
    app=app,
    headers=dict(request.headers),
  )
  found = values.get("body")
  if not isinstance(found, dict):
    return body
  # The model of the request stays as validated, as it does for a chat request.
  found["model"] = model
  return found


def failed(status: int, candidate: str = "", detail: str = "") -> JSONResponse:
  """The error answer after the last attempt failed."""
  who = f"Upstream provider ({candidate})" if candidate else "Upstream provider"
  suffix = f": {detail}" if detail else ""
  if status:
    return upstream.error_response(
      status,
      f"{who} rejected the request (HTTP {status}){suffix}",
      "upstream_error",
    )
  return upstream.error_response(502, f"{who} attempt failed{suffix}", "upstream_error")


async def attempt(
  request: Request,
  model: str,
  pool: str | None,
  content: bytes,
  call: Call,
  vision: bool = False,
) -> Any:
  """Try media models in sequence, optionally require image input, and record outcomes and pool weight changes."""
  found = router.built_in(model)
  if found is None:
    return invalid("Unknown provider or pool")
  model = found
  models = models_for(request, model, pool, content, vision)
  if isinstance(models, Response):
    return models
  config, client = get_config(), getattr(request.state, "key", None)

  def lane(name: str) -> str:
    return router.lane(config, name, client)

  cooled_notes: list[dict[str, Any]] = []
  cooled_details: list[str] = []
  if COOLDOWNS:
    ends = COOLDOWNS.ends()
    cooling = {m: COOLDOWNS.until(lane(m), ends) for m in models}
    if any(cooling.values()):
      details = COOLDOWNS.details()
      for m in models:
        if info := COOLDOWNS.active(lane(m), details):
          cooled_notes.append(upstream.cooldown_note(m, info))
          cooled_details.append(
            f"{m}({info['reason']}:{info['seconds']:.3f}s@{info['key']})"
          )
    if models and all(cooling.values()):
      wait = min(cooling.values()) - time.time()
      reasons = sorted({note["cooldown"]["reason"] for note in cooled_notes})
      reason = "cooldown:" + (",".join(reasons) if reasons else "active")
      return upstream.reject_cooling(
        request, model, wait, reason, cooled_notes, cooled_details
      )
    models = [m for m in models if not cooling[m]]
  if PACING:
    paces = store.pace_limits()
    left = [m for m in models if not PACING.full(lane(m), paces)]
    if models and not left:
      paced_notes: list[dict[str, Any]] = []
      paced_details: list[str] = []
      kinds: set[str] = set()
      for m in models:
        if info := PACING.detail(lane(m), paces):
          paced_notes.append(upstream.pacing_note(m, info))
          paced_details.append(
            f"{m}({info['kind']}:{info['used']}/{info['limit']}:{info['seconds']:.3f}s)"
          )
          kinds.add(info["kind"])
      wait = PACING.wait(map(lane, models))
      reason = "pacing:" + (",".join(sorted(kinds)) if kinds else "active")
      return upstream.reject_cooling(
        request,
        model,
        wait,
        reason,
        [*cooled_notes, *paced_notes],
        [*cooled_details, *paced_details],
      )
    models = left
  pooled = model == pool
  buckets = router.bucket_map(config, [models]) if pooled else {}
  attempts: list[dict[str, Any]] = []
  request.state.attempts, status = attempts, 0
  last_candidate, last_detail = "", ""
  deadline = time.perf_counter() + upstream.TIMEOUT_SECONDS
  index = 0
  while index < len(models):
    candidate = models[index]
    request.state.fallbacks = str(index)
    dashboard.live_update(request, trying=candidate, fallbacks=index)
    started = time.perf_counter()
    try:
      provider, slug = providers.provider_for(candidate, config, client)
      pending = call(provider, slug, candidate, config)
    except providers.ProviderError as exc:
      if not pooled:
        logger.warning("media %s failed: %s", candidate, upstream.failure_text(exc))
        return upstream.error_response(
          400,
          "The model cannot take this request",
          "invalid_request_error",
          locale_key="error.model_request_text",
        )
      # A pool model that cannot take this request is not a fault.
      attempts.append(upstream.note(candidate, "skipped", None, str(exc)))
      models[index + 1 :] = router.prefer_same_model(
        candidate, models[index + 1 :], buckets
      )
      index += 1
      continue
    if PACING:
      PACING.record(lane(candidate))
    upstream.LANE.set(lane(candidate))
    try:
      answer = await upstream.in_time(pending, deadline)
    except TimeoutError:
      attempts.append(upstream.late_note(candidate, started))
      if pooled and PENALTIES:
        _record_weight_change(attempts[-1], candidate, PENALTIES.fault)
      return upstream.error_response(
        504, f"Upstream provider ({candidate}) timed out", "upstream_error"
      )
    except (upstream.UpstreamStatus, *stream.ATTEMPT_ERRORS) as exc:
      attempts.append(upstream.failure_note(candidate, started, exc))
      last_candidate = candidate
      if isinstance(exc, upstream.UpstreamStatus):
        status = exc.status
        last_detail = exc.behavior.safe_line if exc.behavior is not None else ""
      else:
        status, last_detail = 0, ""
      limited = isinstance(exc, upstream.RateLimitError)
      high_demand = isinstance(exc, upstream.UpstreamStatus) and isinstance(
        exc.behavior, upstream.HighDemand
      )
      if pooled and PENALTIES:
        factor = (
          PENALTIES.rate_limit if limited else (1.0 if high_demand else PENALTIES.fault)
        )
        _record_weight_change(attempts[-1], candidate, factor)
      if limited and COOLDOWNS:
        attempts[-1]["cooldown"] = COOLDOWNS.start(
          lane(candidate), exc.headers, exc.body
        )
      if pooled:
        models[index + 1 :] = router.prefer_same_model(
          candidate, models[index + 1 :], buckets
        )
      index += 1
      continue
    request.state.via = candidate
    dashboard.live_first(request)
    attempts.append(upstream.note(candidate, "answered", started))
    if COOLDOWNS:
      COOLDOWNS.succeeded(lane(candidate))
    if pooled and PENALTIES:
      _record_weight_change(attempts[-1], candidate, PENALTIES.success)
    if pooled:
      retries.record(request.state.turn, None, candidate)
    return answer
  if not attempts:
    return invalid(f"No model of {pool} can take this request")
  if cooled := attempts[-1].get("cooldown"):
    request.state.reason = f"upstream:{cooled['reason']}"
    request.state.wait = f"{cooled['seconds']:.3f}s"
  return failed(status, last_candidate, last_detail)


def packed(vector: list[float]) -> str:
  """The base64 text of a vector as little-endian float32 values."""
  return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()


def text_input(value: Any) -> bool:
  """Accept a string, a list of strings, a token list, or a list of token lists."""
  if isinstance(value, str):
    return bool(value)
  if not isinstance(value, list) or not value:
    return False
  if all(type(item) is int for item in value):
    return True
  if all(isinstance(item, str) and item for item in value):
    return True
  return all(
    isinstance(item, list) and bool(item) and all(type(t) is int for t in item)
    for item in value
  )


@routes.post("/v1/embeddings")
async def embeddings(request: Request) -> Response:
  denied = access.check_api_key(request)
  if denied is not None:
    return denied
  body = await json_body(request)
  if isinstance(body, Response):
    return body
  if not text_input(body.get("input")):
    return invalid("input must be a string or a list of strings or tokens")
  encoding = body.get("encoding_format", "float")
  if encoding not in ("float", "base64"):
    return invalid("encoding_format must be float or base64")
  body = request_body(request, body, body["model"])

  def call(
    provider: providers.OpenAIProvider, slug: str, model: str, config: dict
  ) -> Awaitable[dict]:
    url, payload, headers = provider.embed_request(slug, body)

    async def send() -> dict:
      response = await upstream.post(model, url, headers, config, json=payload)
      return provider.embeddings(response.json(), model)

    return send()

  result = await attempt(request, body["model"], None, b"", call)
  if isinstance(result, Response):
    return result
  if encoding == "base64":
    for item in result["data"]:
      item["embedding"] = packed(item["embedding"])
  return JSONResponse(result)


@routes.post("/v1/audio/transcriptions")
async def transcriptions(request: Request) -> Response:
  denied = access.check_api_key(request)
  if denied is not None:
    return denied
  try:
    form = await request.form()
  except (AssertionError, ValueError):
    return invalid("A multipart form is required")
  model, upload = form.get("model"), form.get("file")
  if not isinstance(model, str) or not model:
    return invalid("A model is required")
  request.state.model = model
  dashboard.live_update(request, model=model)
  if not isinstance(upload, UploadFile):
    return invalid("A file is required")
  fields: dict[str, Any] = {
    key: form.getlist(key) if key.endswith("[]") else form[key]
    for key in form
    if key not in ("model", "file") and isinstance(form[key], str)
  }
  form_format = fields.get("response_format", "json")
  if form_format not in TRANSCRIPT_FORMATS:
    return invalid("response_format must be json, text, srt, verbose_json or vtt")
  if model != TRANSCRIPTION_POOL:
    try:
      config = get_config()
      client = getattr(request.state, "key", None)
      provider, _ = providers.provider_for(model, config, client)
      supported = getattr(provider, "transcript_formats", TRANSCRIPT_FORMATS)
      if form_format not in supported:
        return invalid(f"response_format must be {', '.join(supported)}")
    except providers.ProviderError:
      pass
  fields = request_body(request, fields, model)
  media = upload.content_type or "application/octet-stream"
  audio = (upload.filename or "audio", await upload.read(), media)

  def call(
    provider: providers.OpenAIProvider, slug: str, candidate: str, config: dict
  ) -> Awaitable[tuple[bytes, str]]:
    url, content, headers = provider.transcribe_request(slug, fields, audio)

    async def send() -> tuple[bytes, str]:
      response = await upstream.post(candidate, url, headers, config, **content)
      return provider.transcription(response, fields)

    return send()

  seen = audio[1] + json.dumps(fields, sort_keys=True).encode()
  result = await attempt(request, model, TRANSCRIPTION_POOL, seen, call)
  if isinstance(result, Response):
    return result
  body, media_type = result
  return Response(body, media_type=media_type)


@routes.post("/v1/audio/speech")
async def speech(request: Request) -> Response:
  denied = access.check_api_key(request)
  if denied is not None:
    return denied
  body = await json_body(request)
  if isinstance(body, Response):
    return body
  if not isinstance(body.get("input"), str) or not body["input"]:
    return invalid("input must be a string")
  if body.get("response_format", "mp3") not in SPEECH_FORMATS:
    return invalid("response_format must be mp3, opus, aac, flac, wav or pcm")
  body = request_body(request, body, body["model"])

  def call(
    provider: providers.OpenAIProvider, slug: str, model: str, config: dict
  ) -> Awaitable[tuple[bytes, str]]:
    url, content, headers = provider.speech_request(slug, body)

    async def send() -> tuple[bytes, str]:
      response = await upstream.post(model, url, headers, config, **content)
      return provider.speech(response, body)

    return send()

  result = await attempt(request, body["model"], None, b"", call)
  if isinstance(result, Response):
    return result
  audio, media_type = result
  return Response(audio, media_type=media_type)


def digits(text: str) -> bool:
  """True for a positive decimal integer that Python can read, without leading zeros."""
  try:
    return (
      text.isascii() and text.isdigit() and not text.startswith("0") and int(text) > 0
    )
  except ValueError:
    return False


def valid_size(size: str) -> bool:
  """True for `auto` or `WIDTHxHEIGHT` with whole numbers above 0."""
  width, found, height = size.partition("x")
  return size == "auto" or (bool(found) and digits(width) and digits(height))


def image_error(body: dict) -> str | None:
  """The problem with an image request, or None."""
  if not isinstance(body.get("prompt"), str) or not body["prompt"]:
    return "prompt must be a string"
  n = body.get("n", 1)
  if n is not None and (type(n) is not int or n < 1):
    return "n must be a positive integer"
  size = body.get("size")
  if size is not None and not (isinstance(size, str) and valid_size(size)):
    return "size must be auto or WIDTHxHEIGHT"
  if body.get("response_format", "url") not in ("url", "b64_json", None):
    return "response_format must be url or b64_json"
  return None


@routes.post("/v1/images/generations")
async def images(request: Request) -> Response:
  denied = access.check_api_key(request)
  if denied is not None:
    return denied
  body = await json_body(request)
  if isinstance(body, Response):
    return body
  problem = image_error(body)
  if problem:
    return invalid(problem)
  body = request_body(request, body, body["model"])

  def call(
    provider: providers.OpenAIProvider, slug: str, model: str, config: dict
  ) -> Awaitable[dict]:
    url, content, headers = provider.image_request(slug, body)

    async def send() -> dict:
      response = await upstream.post(model, url, headers, config, **content)
      return provider.images(response, body)

    return send()

  seen = json.dumps({k: v for k, v in body.items() if k != "model"}, sort_keys=True)
  result = await attempt(request, body["model"], IMAGE_POOL, seen.encode(), call)
  return result if isinstance(result, Response) else JSONResponse(result)


async def upload(item: UploadFile) -> providers.Upload:
  """The file name, bytes, and media type of one uploaded file."""
  media = item.content_type or "application/octet-stream"
  return item.filename or "image", await item.read(), media


@routes.post("/v1/images/edits")
async def edits(request: Request) -> Response:
  denied = access.check_api_key(request)
  if denied is not None:
    return denied
  try:
    form = await request.form()
  except (AssertionError, ValueError):
    return invalid("A multipart form is required")
  model = form.get("model")
  if not isinstance(model, str) or not model:
    return invalid("A model is required")
  request.state.model = model
  dashboard.live_update(request, model=model)
  files = [
    item
    for key in ("image", "image[]")
    for item in form.getlist(key)
    if isinstance(item, UploadFile)
  ]
  if not files:
    return invalid("An image file is required")
  body: dict[str, Any] = {
    key: form[key]
    for key in form
    if key not in ("model", "image", "image[]", "mask") and isinstance(form[key], str)
  }
  if isinstance(body.get("n"), str) and body["n"].isdecimal():
    try:
      body["n"] = int(body["n"])
    except ValueError:
      return invalid("n must be a positive integer")
  problem = image_error(body)
  if problem:
    return invalid(problem)
  body = request_body(request, body, model)
  images = [await upload(item) for item in files]
  mask = form.get("mask")
  mask_file = await upload(mask) if isinstance(mask, UploadFile) else None

  def call(
    provider: providers.OpenAIProvider, slug: str, candidate: str, config: dict
  ) -> Awaitable[dict]:
    url, content, headers = provider.edit_request(slug, body, images, mask_file)

    async def send() -> dict:
      response = await upstream.post(candidate, url, headers, config, **content)
      return provider.images(response, body)

    return send()

  seen = json.dumps(
    {
      "fields": body,
      "images": [hashlib.sha256(data).hexdigest() for _, data, _ in images],
      "mask": hashlib.sha256(mask_file[1]).hexdigest()
      if mask_file is not None
      else None,
    },
    sort_keys=True,
  ).encode()
  result = await attempt(request, model, IMAGE_POOL, seen, call, vision=True)
  return result if isinstance(result, Response) else JSONResponse(result)
