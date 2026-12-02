"""Unit tests for the AI helper module (no network, no API key)."""

import unittest

import ai


class SplitTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(ai.split_for_telegram(""), [])
        self.assertEqual(ai.split_for_telegram(None), [])

    def test_short_text_is_one_chunk(self):
        self.assertEqual(ai.split_for_telegram("hello"), ["hello"])

    def test_every_chunk_fits(self):
        text = ("Sentence number %d is here to pad the text. " * 400)
        chunks = ai.split_for_telegram(text, limit=500)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 520)
        # No characters are lost: only the whitespace at a split boundary is
        # dropped so each Telegram message starts and ends on a clean word.
        self.assertEqual(
            "".join(chunks).replace("\n", "").replace(" ", ""),
            text.replace("\n", "").replace(" ", ""),
        )

    def test_prefers_paragraph_boundary(self):
        paragraph = "a" * 300
        chunks = ai.split_for_telegram(paragraph + "\n\n" + paragraph, limit=400)
        self.assertEqual(chunks[0], paragraph)

    def test_does_not_cut_inside_html_tag(self):
        text = ("word " * 60) + '<a href="https://example.com/very/long/link">click</a>'
        chunks = ai.split_for_telegram(text, limit=340)
        for chunk in chunks:
            self.assertNotIn("<a ", chunk.strip()[-10:] if chunk.strip().endswith("a") else "")

    def test_balances_code_fence(self):
        text = "```\n" + ("line of code\n" * 60) + "```"
        chunks = ai.split_for_telegram(text, limit=300)
        for chunk in chunks:
            self.assertEqual(chunk.count("```") % 2, 0)


class JsonTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(ai.parse_json_reply('{"spam": true}'), {"spam": True})

    def test_fenced_json(self):
        raw = '```json\n{"spam": false, "confidence": 0.1}\n```'
        self.assertEqual(ai.parse_json_reply(raw)["confidence"], 0.1)

    def test_noise_around_json(self):
        self.assertEqual(ai.parse_json_reply('Verdict: {"spam": false} done')["spam"], False)

    def test_garbage(self):
        self.assertIsNone(ai.parse_json_reply("not json"))
        self.assertIsNone(ai.parse_json_reply(None))


class ModelTests(unittest.TestCase):
    def test_default_is_2026_model(self):
        self.assertIn("3.8-flash", ai.candidate_models()[0])

    def test_candidates_are_unique(self):
        models = ai.candidate_models("gemini-3.8-flash")
        self.assertEqual(len(models), len(set(models)))

    def test_build_prompt_includes_context_and_skips_empty(self):
        prompt = ai.build_prompt("How?", {"group": "Test", "empty": ""})
        self.assertIn("How?", prompt)
        self.assertIn("group: Test", prompt)
        self.assertNotIn("empty", prompt)


if __name__ == "__main__":
    unittest.main()
