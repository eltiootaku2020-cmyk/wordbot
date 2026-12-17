import asyncio

from canon_manager.providers import MockProvider


def test_mock_narrator_returns_separate_story_and_change_proposal():
    payload = {
        "user_message": "Hola, linda",
        "context": {
            "recipient": {"id": "maelis", "name": "Maelis Orven"},
            "participants": [
                {"id": "maelis", "name": "Maelis Orven"},
                {"id": "ivar", "name": "Ivar Dalen"},
                {"id": "brina", "name": "Brina Solcor"}
            ]
        }
    }
    result = asyncio.run(MockProvider().generate(payload))
    assert "Apenas te conozco" in result.narration
    assert result.events[0].entity_id == "maelis"
    assert any(change.field == "confidence" and change.numeric_value == -1 for change in result.state_changes)
    assert any(change.field == "impression" for change in result.state_changes)



def test_manual_parser_accepts_one_fenced_json_block_with_surrounding_helper_text():
    from canon_manager.providers import parse_narrator_response

    fence = chr(96) * 3
    raw = (
        "Aquí está la respuesta:\n" + fence + "json\n"
        + '{ "narration": "Maelis asiente.", "events": [], "state_changes": [], '
        + '"elapsed_minutes": 1, "movements": [], "inventory_ops": [], '
        + '"resource_ops": [], "power_uses": [], "pending": [] }\n'
        + fence + "\n"
    )
    parsed = parse_narrator_response(raw)
    assert parsed.narration == "Maelis asiente."


def test_manual_parser_rejects_duplicate_json_keys():
    import pytest
    from canon_manager.providers import parse_narrator_response

    with pytest.raises(ValueError, match="duplicada"):
        parse_narrator_response('{"narration":"Primera","narration":"Segunda"}')


def test_manual_parser_rejects_multiple_json_fences():
    import pytest
    from canon_manager.providers import parse_narrator_response

    fence = chr(96) * 3
    raw = fence + "json\n{}\n" + fence + "\n" + fence + "json\n{}\n" + fence
    with pytest.raises(ValueError, match="único bloque"):
        parse_narrator_response(raw)


def test_manual_parser_accepts_one_json_object_surrounded_by_prose_and_braces_in_strings():
    import json
    from canon_manager.models import NarratorResponse
    from canon_manager.providers import parse_narrator_response

    payload = NarratorResponse(
        narration='El cartel dice: {“salida”} y alguien añadió } al margen.',
        events=[], state_changes=[], elapsed_minutes=1,
        movements=[], inventory_ops=[], resource_ops=[], power_uses=[], pending=[]
    ).model_dump()
    raw = "Respuesta revisada (no copies esta explicación):\n" + json.dumps(payload, ensure_ascii=False) + "\nFin de la respuesta."
    parsed = parse_narrator_response(raw)
    assert parsed.narration == payload["narration"]


def test_manual_parser_rejects_two_json_objects_even_if_both_are_valid():
    import json
    import pytest
    from canon_manager.models import NarratorResponse
    from canon_manager.providers import parse_narrator_response

    payload = NarratorResponse(
        narration="Respuesta.", events=[], state_changes=[], elapsed_minutes=1,
        movements=[], inventory_ops=[], resource_ops=[], power_uses=[], pending=[]
    ).model_dump()
    one = json.dumps(payload, ensure_ascii=False)
    with pytest.raises(ValueError):
        parse_narrator_response("Borrador:\n" + one + "\nVersión final:\n" + one)


def test_provider_usage_normalization_keeps_missing_counts_unknown():
    from canon_manager.providers import _provider_usage

    usage = _provider_usage(
        "openai", "gpt-test",
        {"input_tokens": 11, "output_tokens": "unknown", "total_tokens": 11},
        input_keys=("input_tokens",),
        output_keys=("output_tokens",),
        total_keys=("total_tokens",),
    )
    assert usage == {
        "status": "reported",
        "provider": "openai",
        "model": "gpt-test",
        "input_tokens": 11,
        "output_tokens": None,
        "total_tokens": 11,
    }


def test_manual_chat_provider_marks_token_usage_unavailable():
    from canon_manager.providers import ManualChatProvider

    provider = ManualChatProvider("chatgpt_web")
    assert provider.usage_metadata["status"] == "unavailable"
    assert "no expone métricas" in provider.usage_metadata["reason"]





def test_openai_and_gemini_providers_capture_only_reported_usage(monkeypatch):
    import json
    from canon_manager.models import NarratorResponse
    from canon_manager.providers import GeminiProvider, OpenAIProvider

    narrator_payload = NarratorResponse(
        narration="La escena continúa.",
        events=[], state_changes=[], elapsed_minutes=1,
        movements=[], inventory_ops=[], resource_ops=[], power_uses=[], pending=[]
    ).model_dump()
    narrator_json = json.dumps(narrator_payload, ensure_ascii=False)

    class FakeResponse:
        is_error = False
        status_code = 200
        text = ""

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    class FakeAsyncClient:
        def __init__(self, response_data):
            self.response_data = response_data

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            return FakeResponse(self.response_data)

    openai = OpenAIProvider("test-key", "gpt-test")
    monkeypatch.setattr(
        "canon_manager.providers.httpx.AsyncClient",
        lambda timeout: FakeAsyncClient({
            "output": [{
                "type": "message",
                "content": [{"type": "output_text", "text": narrator_json}],
            }],
            "usage": {
                "input_tokens": 31, "output_tokens": 14, "total_tokens": 45,
                "input_tokens_details": {"cached_tokens": 4},
            },
        }),
    )
    asyncio.run(openai.generate({"user_message": "Continúa", "context": {}}))
    assert openai.usage_metadata == {
        "status": "reported", "provider": "openai", "model": "gpt-test",
        "input_tokens": 31, "output_tokens": 14, "total_tokens": 45,
    }

    gemini = GeminiProvider("test-key", "gemini-test")
    monkeypatch.setattr(
        "canon_manager.providers.httpx.AsyncClient",
        lambda timeout: FakeAsyncClient({
            "candidates": [{
                "content": {"parts": [{"text": narrator_json}]},
            }],
            "usageMetadata": {
                "promptTokenCount": 51, "candidatesTokenCount": 19, "totalTokenCount": 70,
            },
        }),
    )
    asyncio.run(gemini.generate({"user_message": "Continúa", "context": {}}))
    assert gemini.usage_metadata == {
        "status": "reported", "provider": "gemini", "model": "gemini-test",
        "input_tokens": 51, "output_tokens": 19, "total_tokens": 70,
    }
