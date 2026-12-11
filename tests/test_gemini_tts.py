import base64
import io
import json
import wave

import httpx
import pytest


def _identity(model, *, base="https://generativelanguage.googleapis.com", prefix=None):
    from zhenxun.services.ai.core.models import ModelCapabilities, ModelIdentity

    return ModelIdentity(
        provider_name="Gemini",
        model_name=model,
        api_type="gemini",
        api_base=base,
        path_prefix=prefix,
        capabilities=ModelCapabilities(),
        generation_config=None,
    )


def _wav(pcm):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return audio.getvalue()


def test_gemini_speech_default_is_in_provider_preset():
    from zhenxun.services.ai.config.manager import get_default_providers
    from zhenxun.services.ai.config.models import DefaultModelsConfig

    model = "gemini-3.8-flash-tts"
    assert DefaultModelsConfig().tts == f"Gemini/{model}"
    provider = next(p for p in get_default_providers() if p["name"] == "Gemini")
    assert {"model_name": model} in provider["models"]
    explicitly_set = "Gemini/gemini-3.1-flash-tts-preview"
    assert DefaultModelsConfig(tts=explicitly_set).tts == explicitly_set


@pytest.mark.parametrize("model", ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"])
async def test_native_gemini_38_posts_interaction_and_preserves_wav(model):
    from zhenxun.services.ai.core.messages import SpeechRequest
    from zhenxun.services.ai.llm.adapters.gemini import GeminiAdapter

    adapter = GeminiAdapter()
    identity = _identity(model)
    req = adapter.prepare_speech_request(
        identity, "test-key", SpeechRequest(input_text="你好，世界！", voice="Kore")
    )
    wav = _wav(b"\x11\x22\x33\x44")

    def respond(request):
        assert (
            str(request.url)
            == "https://generativelanguage.googleapis.com/v1beta/interactions"
        )
        assert request.headers["x-goog-api-key"] == "test-key"
        assert json.loads(request.content) == {
            "model": model,
            "input": [
                {
                    "type": "user_input",
                    "content": [{"type": "text", "text": "你好，世界！"}],
                }
            ],
            "response_format": {"type": "audio"},
            "generation_config": {"speech_config": [{"voice": "Kore"}]},
        }
        return httpx.Response(
            200,
            json={
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {"type": "text", "text": "metadata"},
                            {
                                "type": "audio",
                                "mime_type": "audio/wav",
                                "data": base64.b64encode(wav).decode(),
                            },
                        ],
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        response = await client.post(req.url, headers=req.headers, json=req.body)
    result = await adapter.parse_speech_response(identity, response)
    assert result.audio_format == "wav"
    assert result.audio_bytes == wav


def test_gemini_38_maps_dialogue_to_speaker_annotations():
    from zhenxun.services.ai.core.messages import SpeechRequest
    from zhenxun.services.ai.core.options import GeminiTTSOptions, TTSConfig
    from zhenxun.services.ai.llm.adapters.gemini import GeminiAdapter

    config = TTSConfig(
        gemini_options=GeminiTTSOptions(
            voice_id="Aoede", multi_speaker=True, second_voice="Puck"
        )
    )
    req = GeminiAdapter().prepare_speech_request(
        _identity("gemini-3.8-flash-tts"),
        "test-key",
        SpeechRequest(
            input_text="Speaker1: First line\nContinued.\nSpeaker2: Second turn",
            voice="Kore",
            config=config,
        ),
    )
    assert req.body["generation_config"]["speech_config"] == {
        "speakers": [
            {"speaker": "Speaker1", "voice": "Aoede"},
            {"speaker": "Speaker2", "voice": "Puck"},
        ]
    }
    assert req.body["input"][0]["content"] == [
        {
            "type": "text",
            "text": "First line\nContinued.",
            "annotations": [{"type": "speech_metadata", "speaker": "Speaker1"}],
        },
        {
            "type": "text",
            "text": "Second turn",
            "annotations": [{"type": "speech_metadata", "speaker": "Speaker2"}],
        },
    ]


@pytest.mark.parametrize(
    ("model", "base", "prefix"),
    [
        (
            "gemini-3.1-flash-tts-preview",
            "https://generativelanguage.googleapis.com",
            None,
        ),
        ("gemini-3.8-flash-tts", "https://gemini-gateway.example", "relay"),
    ],
)
async def test_legacy_and_custom_routes_keep_generate_content(model, base, prefix):
    from zhenxun.services.ai.core.messages import SpeechRequest
    from zhenxun.services.ai.llm.adapters.gemini import GeminiAdapter

    identity = _identity(model, base=base, prefix=prefix)
    adapter = GeminiAdapter()
    req = adapter.prepare_speech_request(
        identity, "test-key", SpeechRequest(input_text="Plain text", voice="Kore")
    )
    root = f"{base}/{prefix}" if prefix else base
    assert req.url == f"{root}/v1beta/models/{model}:generateContent"
    assert req.body["contents"] == [{"parts": [{"text": "Plain text"}]}]
    pcm = b"\x11\x22\x33\x44"
    content = {"parts": [{"inlineData": {"data": base64.b64encode(pcm).decode()}}]}
    response = httpx.Response(200, json={"candidates": [{"content": content}]})
    result = await adapter.parse_speech_response(identity, response)
    assert result.audio_bytes == _wav(pcm)


async def test_gemini_38_rejects_missing_audio():
    from zhenxun.services.ai.core.exceptions import ResponseParseException
    from zhenxun.services.ai.llm.adapters.gemini import GeminiAdapter

    response = httpx.Response(
        200,
        json={
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "no audio"}],
                }
            ]
        },
    )
    with pytest.raises(ResponseParseException, match="未找到音频数据"):
        await GeminiAdapter().parse_speech_response(
            _identity("gemini-3.8-flash-tts"), response
        )


async def test_gemini_38_rejects_headerless_audio_instead_of_marking_it_as_wav():
    from zhenxun.services.ai.core.exceptions import ResponseParseException
    from zhenxun.services.ai.llm.adapters.gemini import GeminiAdapter

    audio = {"type": "audio", "data": base64.b64encode(b"\x00\x01").decode()}
    response = httpx.Response(
        200, json={"steps": [{"type": "model_output", "content": [audio]}]}
    )
    with pytest.raises(ResponseParseException, match="WAV"):
        await GeminiAdapter().parse_speech_response(
            _identity("gemini-3.8-flash-tts"), response
        )
