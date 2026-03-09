import unittest

from whatsapp_groq_agent.agent import enforce_policy, generate_reply, load_config


class PolicyTests(unittest.TestCase):
    def test_enforce_policy_marks_stop_as_do_not_contact(self) -> None:
        reply = enforce_policy(
            reply={"message": "ignored", "next_state": "OPEN", "tags": []},
            inbound_text="please stop messaging me",
            requested_sample=False,
            conversation={},
        )

        self.assertEqual(reply["next_state"], "DO_NOT_CONTACT")
        self.assertTrue(reply["do_not_contact"])
        self.assertIn("opt_out", reply["tags"])

    def test_generate_reply_falls_back_when_groq_is_disabled(self) -> None:
        config = load_config()
        config.groq_enabled = False
        dataset = {
            "key": "dental_la",
            "niche": "dental clinics",
            "geography": "Los Angeles",
            "record_count": 2,
            "coverage": {"phone": 100},
            "price_500": 75,
            "price_1000": 120,
            "price_full": 190,
            "fields": ["name", "phone"],
        }
        conversation = {"next_state": "OPEN", "followups_sent": 0}
        lead = {"name": "North Star Dental", "city": "Los Angeles", "state": "CA"}

        reply = generate_reply(
            config=config,
            system_prompt="Return JSON only.",
            lead=lead,
            dataset=dataset,
            conversation=conversation,
            inbound_text="",
            is_opening=True,
        )

        self.assertEqual(reply["next_state"], "OPEN")
        self.assertIn("outreach", reply["tags"])
        self.assertIn("Los Angeles", reply["message"])


if __name__ == "__main__":
    unittest.main()
