import unittest
from types import SimpleNamespace

from whatsapp_groq_agent.groq_client import GroqJSONClient


class _FakeCompletions:
    def __init__(self, content: str) -> None:
        self._content = content

    def create(self, **_: object) -> SimpleNamespace:
        message = SimpleNamespace(content=self._content)
        choice = SimpleNamespace(message=message)
        return SimpleNamespace(choices=[choice])


class _FakeChat:
    def __init__(self, content: str) -> None:
        self.completions = _FakeCompletions(content)


class _FakeGroq:
    def __init__(self, content: str) -> None:
        self.chat = _FakeChat(content)


class GroqClientTests(unittest.TestCase):
    def test_groq_client_parses_json_payload(self) -> None:
        client = GroqJSONClient(api_key="test-key", model="test-model", timeout_seconds=15)
        client.client = _FakeGroq(
            '{"message":"hi","next_state":"OPEN","tags":["test"],"escalate_to_human":false,"do_not_contact":false}'
        )

        payload = client.generate_json(system_prompt="system", user_prompt="user")

        self.assertEqual(payload["message"], "hi")
        self.assertEqual(payload["next_state"], "OPEN")

    def test_groq_client_returns_empty_dict_on_invalid_json(self) -> None:
        client = GroqJSONClient(api_key="test-key", model="test-model", timeout_seconds=15)
        client.client = _FakeGroq("not-json")

        payload = client.generate_json(system_prompt="system", user_prompt="user")

        self.assertEqual(payload, {})


if __name__ == "__main__":
    unittest.main()
