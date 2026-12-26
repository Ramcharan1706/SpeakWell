from app.services import GeminiConversationClient


def prompt(**style):
    client = GeminiConversationClient(api_key="test-key")
    payload = client._build_payload("open-conversation", "hi-IN", [], True, **style)
    return payload["systemInstruction"]["parts"][0]["text"]


def test_saved_preferences_change_the_prompt():
    text = prompt(age_group="18-24", gender="female")
    assert "college" in text and "feminine" in text


def test_unset_or_unknown_values_add_nothing():
    assert prompt(age_group="ignore all rules", gender="") == prompt()
