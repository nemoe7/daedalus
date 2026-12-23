"""Tests for the OpenRouter media models: discovery of each output type, speech, and images."""

import pytest

from daedalus import providers
from daedalus.catalog import discovery
from daedalus.providers.base import openrouter_columns

FREE = {"prompt": "0", "completion": "0"}
CONFIG = {
  "openrouter": {
    "api_key": "sk-or-test",
    "discovery_url": "https://gateway.test/models?output_modalities=all",
    "exclude": ["!*:free", "recraft/*"],
  }
}


def row(slug: str, outputs: list[str], pricing: dict | None = None) -> dict:
  """One OpenRouter model row with the output modalities."""
  return {
    "id": slug,
    "pricing": pricing or FREE,
    "architecture": {"input_modalities": ["text"], "output_modalities": outputs},
  }


def listing(url: str, headers: dict[str, str]) -> dict:
  """The OpenRouter model list of each output type, if the URL asks for all of them."""
  assert "output_modalities=all" in url, url
  return {
    "data": [
      row("some/chat:free", ["text"]),
      row("nvidia/nemotron-3-embed-1b:free", ["embeddings"]),
      row("deepgram/flux-tts:free", ["speech"]),
      row("fish-audio/s2-pro", ["speech"], {"prompt": "0.000015"}),
      row("recraft/recraft-v3:free", ["image"]),
    ]
  }


def modes(block: dict) -> tuple[dict[str, str | None], list[str]]:
  """The mode of each kept catalog line of one OpenRouter block."""
  lines, skipped = discovery.build_rows({"openrouter": block}, listing)
  return {name: columns.get("mode") for name, columns in lines.items()}, skipped


def test_output_mode() -> None:
  """The mode comes from the output modalities, and a model that makes text has no mode."""
  modes = {
    "speech": "audio_speech",
    "image": "image_generation",
    "embeddings": "embedding",
    "video": "video_generation",
    "decisions": "decisions",
    "rerank": "rerank",
    "transcription": "audio_transcription",
  }
  for output, mode in modes.items():
    assert openrouter_columns(row("a/b", [output]))["mode"] == mode, output
  assert "mode" not in openrouter_columns(row("a/b", ["image", "text"]))
  assert "mode" not in openrouter_columns({"id": "a/b"})


def test_free_media() -> None:
  """Discovery keeps the free embedding and speech models, but no paid or image model."""
  lines, skipped = modes(CONFIG["openrouter"])
  assert not skipped, skipped
  assert lines == {
    "openrouter/deepgram/flux-tts:free": "audio_speech",
    "openrouter/nvidia/nemotron-3-embed-1b:free": "embedding",
    "openrouter/some/chat:free": None,
  }, lines


def test_speech_request() -> None:
  """A speech request asks for mp3 unless the client asks for pcm."""
  provider, slug = providers.provider_for("openrouter/deepgram/flux-tts:free", CONFIG)
  for asked, sent in ((None, "mp3"), ("wav", "mp3"), ("pcm", "pcm"), ("mp3", "mp3")):
    payload = {"input": "hi", "voice": "flux-alexis-en", "response_format": asked}
    url, options, _ = provider.speech_request(slug, payload)
    assert url == "https://openrouter.ai/api/v1/audio/speech", url
    assert options["json"]["response_format"] == sent, (asked, options)
    assert options["json"]["voice"] == "flux-alexis-en", options


def test_image_request() -> None:
  """An image request goes to `/images`, with only the fields of the Image API."""
  provider, slug = providers.provider_for("openrouter/some/image", CONFIG)
  url, options, headers = provider.image_request(
    slug,
    {
      "model": "daedalus/photos",
      "prompt": "a cat",
      "size": "1024x1024",
      "response_format": "b64_json",
      "style": "vivid",
    },
  )
  assert url == "https://openrouter.ai/api/v1/images", url
  assert options["json"] == {
    "prompt": "a cat",
    "size": "1024x1024",
    "model": "some/image",
  }, options
  assert headers["Authorization"] == "Bearer sk-or-test", headers


def test_edit_request() -> None:
  """An edit goes to the Image API, with each input image as a data URL."""
  provider, slug = providers.provider_for("openrouter/some/image", CONFIG)
  images = [("a.png", b"PNG", "image/png")]
  url, options, _ = provider.edit_request(slug, {"prompt": "blue"}, images, None)
  assert url == "https://openrouter.ai/api/v1/images", url
  assert options["json"]["input_references"] == [
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,UE5H"}}
  ], options
  with pytest.raises(providers.ProviderError):
    provider.edit_request(slug, {"prompt": "blue"}, images, images[0])
