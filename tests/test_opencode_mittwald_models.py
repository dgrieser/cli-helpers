import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "lib/cli-helpers/opencode-mittwald-models"
loader = importlib.machinery.SourceFileLoader("opencode_mittwald_models", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
    loader.exec_module(mod)

DEEPSEEK = """---
title: DeepSeek-V4.1-Flash-1214
slug: /platform/aihosting/models/deepseek-v4-1-flash-1214
---

It supports and is suitable for:

- Text generation within a chat completion (text to text)
- Thinking / reasoning for step-by-step problem solving, with a reasoning depth you can set from 1 to 100
- Tool-calling for coding agents and agentic workflows
- Image understanding (vision), including several images per request

The following limitations apply:

- Maximum context length: 1,048,576 tokens, input and output together
- Maximum output length: 262,144 tokens per request
"""

KOLIBRI = """---
title: Kolibri-1.1
---

- Text generation within a chat completion (text to text), in German and English
- Tool-calling for agentic workflows, with `tool_choice` set to `auto`
- Maximum context length: 1,048,576 tokens, input and output together
- Text only, no image or audio input
"""

GPT_OSS = """---
title: gpt-oss-120b
---

- Maximum context length: 131,072 tokens
- "built-in tools" like web browsing not supported for security reasons. Standard tool-calling remains available.
"""

RERANKER = """---
title: Qwen3-VL-Reranker-2B
---

- Accessible only via `/v1/rerank` — not via `/v1/chat/completions`
- Not for text generation, tool calling, or conversation
"""


class ParsePageTest(unittest.TestCase):
    def test_reads_the_plain_lines(self):
        self.assertEqual(mod.parse_page(DEEPSEEK), {
            "chat": True, "reasoning": True, "tool_call": True, "vision": True,
            "context": 1048576, "output": 262144,
        })

    def test_text_only_and_missing_lines(self):
        facts = mod.parse_page(KOLIBRI)
        self.assertEqual(facts["vision"], False)
        self.assertNotIn("reasoning", facts)
        self.assertNotIn("output", facts)

    def test_unclear_chat_and_non_chat_models(self):
        self.assertNotIn("chat", mod.parse_page(GPT_OSS))
        self.assertTrue(mod.parse_page(GPT_OSS)["tool_call"])
        self.assertEqual(mod.parse_page(RERANKER)["chat"], False)
        self.assertEqual(mod.parse_page(RERANKER)["tool_call"], False)

    def test_page_url_falls_back_to_the_file_name(self):
        self.assertEqual(mod.page_url(GPT_OSS, "40-gpt-oss-120b.mdx"),
                         "https://developer.mittwald.de/docs/v2/platform/aihosting/models/gpt-oss-120b/")
        self.assertTrue(mod.page_url(DEEPSEEK, "77-x.mdx").endswith("/deepseek-v4-1-flash-1214/"))


class ListModelsTest(unittest.TestCase):
    def test_rejects_answers_without_models(self):
        for answer in ('{}', '{"data": []}', '{"data": [{"object": "model"}]}', '[]'):
            with patch.object(mod, "fetch", lambda url, headers=None: answer):
                with self.assertRaises(ValueError):
                    mod.list_models("https://x/v1", "key")

    def test_lists_models(self):
        with patch.object(mod, "fetch", lambda url, headers=None: '{"data": [{"id": "A", "mode": "chat"}]}'):
            self.assertEqual(mod.list_models("https://x/v1", "key"), {"A": {"chat": True}})


class ApiFactsTest(unittest.TestCase):
    def test_litellm_model_info(self):
        self.assertEqual(
            mod.api_facts({"id": "x", "mode": "chat", "max_input_tokens": 1048576, "max_output_tokens": 262144}),
            {"chat": True, "context": 1048576, "output": 262144})
        self.assertEqual(mod.api_facts({"id": "x", "mode": "embedding"}), {"chat": False})
        self.assertEqual(mod.api_facts({"id": "x", "owned_by": "openai"}), {})


class DescribeTest(unittest.TestCase):
    def test_without_a_terminal_unknowns_stay_open(self):
        answers = {}
        facts, pending = mod.describe("Kolibri-1.1", (KOLIBRI, "url"), answers, mod.Asker(False))
        self.assertEqual(facts["output"], mod.DEFAULT_OUTPUT)
        self.assertFalse(facts["reasoning"])
        self.assertEqual(pending, ["reasoning", "output", "temperature", "top_p"])
        self.assertEqual(answers, {})

    def test_stored_answers_are_used(self):
        answers = {"gpt-oss-120b": {"chat": True, "reasoning": True, "vision": False, "output": 4096,
                                    "levels": ["high", "low"], "temperature": 1.0, "top_p": None}}
        facts, pending = mod.describe("gpt-oss-120b", (GPT_OSS, "url"), answers, mod.Asker(False))
        self.assertEqual(pending, [])
        entry = mod.model_entry("gpt-oss-120b", facts)
        self.assertEqual(entry["limit"], {"context": 131072, "output": 4096})
        self.assertEqual(entry["options"], {"reasoningEffort": "high", "temperature": 1.0})
        self.assertEqual(entry["variants"], {"low": {"reasoningEffort": "low"}})
        self.assertEqual(entry["modalities"]["input"], ["text"])

    def test_asks_and_stores(self):
        asker = mod.Asker(True)
        replies = iter(["n", "", "0.7", ""])
        with patch("builtins.input", lambda: next(replies)), patch("sys.stderr"):
            answers = {}
            facts, pending = mod.describe("Kolibri-1.1", (KOLIBRI, "url"), answers, asker)
        self.assertEqual(pending, [])
        self.assertEqual(answers["Kolibri-1.1"],
                         {"reasoning": False, "output": mod.DEFAULT_OUTPUT, "temperature": 0.7, "top_p": None})
        self.assertEqual(facts["temperature"], 0.7)


    def test_asks_the_context_length_when_nothing_tells_it(self):
        replies = iter(["y", "y", "n", "n", "64000", "", "", ""])
        with patch("builtins.input", lambda: next(replies)), patch("sys.stderr"):
            answers = {}
            facts, pending = mod.describe("Mystery", None, answers, mod.Asker(True))
        self.assertEqual(pending, [])
        self.assertEqual(mod.model_entry("Mystery", facts)["limit"], {"context": 64000, "output": mod.DEFAULT_OUTPUT})


class MainTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.config = self.dir / "opencode.json"
        self.answers = self.dir / "answers.json"
        base = {"options": {"baseURL": "https://llm.aihosting.mittwald.de/v1"}}
        self.config.write_text(json.dumps({
            "model": "mittwald/DeepSeek-V4.1-Flash-1214",
            "provider": {
                "mittwald": {**base, "models": {"Old-Model": {}, "gpt-oss-120b": {"mine": True}}},
                "expired": {**base, "models": {"Keep-Me": {}}},
                "other": {"options": {"baseURL": "https://example.com/v1"}, "models": {"x": {}}},
                "infra": {"options": {"baseURL": "https://litellm-infra.llm-1.m3.services/v1"}},
            },
        }))

    def run_main(self, *extra):
        pages = {"kolibri-1.1": (KOLIBRI, "u0"), "deepseek-v4.1-flash-1214": (DEEPSEEK, "u1"), "gpt-oss-120b": (GPT_OSS, "u2"),
                 "qwen3-vl-reranker-2b": (RERANKER, "u3")}

        def list_models(base_url, key):
            if key == "refused":
                return None
            if "litellm" in base_url:
                return {"Kolibri-1.1": {"chat": True, "context": 500000, "output": 1000},
                        "No-Context": {"chat": True},
                        "DeepSeek-V4.1-Flash-1214": {"chat": True, "context": 2000, "output": 1000}}
            return {"DeepSeek-V4.1-Flash-1214": {}, "Qwen3-VL-Reranker-2B": {}, "gpt-oss-120b": {}}

        argv = ["x", "--config", str(self.config), "--answers", str(self.answers), "--no-input", *extra]
        with patch.object(sys, "argv", argv), \
                patch.object(mod, "keyring_key", lambda p: "refused" if p == "expired" else "key"), \
                patch.object(mod, "list_models", list_models), \
                patch.object(mod, "load_docs", lambda: pages), \
                patch("sys.stderr"):
            self.assertEqual(mod.main(), 0)
        return json.loads(self.config.read_text())

    def test_replaces_models_keeps_open_ones_and_refused_providers(self):
        config = self.run_main()
        models = config["provider"]["mittwald"]["models"]
        self.assertEqual(sorted(models), ["DeepSeek-V4.1-Flash-1214", "gpt-oss-120b"])
        self.assertEqual(models["gpt-oss-120b"], {"mine": True})
        self.assertEqual(models["DeepSeek-V4.1-Flash-1214"]["limit"], {"context": 1048576, "output": 262144})
        self.assertEqual(config["provider"]["expired"]["models"], {"Keep-Me": {}})
        self.assertEqual(config["provider"]["other"]["models"], {"x": {}})
        # the proxy's own limits come before the page's
        infra = config["provider"]["infra"]["models"]
        self.assertEqual(sorted(infra), ["DeepSeek-V4.1-Flash-1214", "Kolibri-1.1"])
        self.assertEqual(infra["Kolibri-1.1"]["limit"], {"context": 500000, "output": 1000})
        # limits of one deployment do not leak into another provider's
        self.assertEqual(infra["DeepSeek-V4.1-Flash-1214"]["limit"], {"context": 2000, "output": 1000})
        self.assertEqual(models["DeepSeek-V4.1-Flash-1214"]["limit"], {"context": 1048576, "output": 262144})
        self.assertFalse(self.answers.exists())

    def test_default_model_only_where_none_and_set_up(self):
        config = self.run_main("--default-model", "mittwald/gpt-oss-120b")
        self.assertEqual(config["model"], "mittwald/DeepSeek-V4.1-Flash-1214")
        data = json.loads(self.config.read_text())
        del data["model"]
        self.config.write_text(json.dumps(data))
        self.assertNotIn("model", self.run_main("--default-model", "mittwald/Missing"))
        self.assertEqual(self.run_main("--default-model", "infra/Kolibri-1.1")["model"], "infra/Kolibri-1.1")

    def test_reads_jsonc(self):
        text = self.config.read_text()
        self.config.write_text("// mine\n" + text[:-1] + ",}")
        config = self.run_main()
        self.assertIn("DeepSeek-V4.1-Flash-1214", config["provider"]["mittwald"]["models"])

    def test_dry_run_changes_nothing(self):
        before = self.config.read_text()
        self.run_main("--dry-run")
        self.assertEqual(self.config.read_text(), before)

    def test_unreadable_docs_keep_the_models(self):
        before = self.config.read_text()
        with patch.object(mod, "load_docs", side_effect=urllib.error.URLError("down")):
            argv = ["x", "--config", str(self.config), "--answers", str(self.answers), "--no-input"]
            with patch.object(sys, "argv", argv), patch.object(mod, "keyring_key", lambda p: "key"), \
                    patch.object(mod, "list_models", lambda b, k: {"A": {}}), patch("sys.stderr"):
                self.assertEqual(mod.main(), 0)
        self.assertEqual(self.config.read_text(), before)

    def test_failed_model_list_keeps_that_provider(self):
        def list_models(base_url, key):
            raise urllib.error.HTTPError(base_url, 502, "bad gateway", {}, None)

        before = self.config.read_text()
        argv = ["x", "--config", str(self.config), "--answers", str(self.answers), "--no-input"]
        with patch.object(sys, "argv", argv), patch.object(mod, "keyring_key", lambda p: "key"), \
                patch.object(mod, "list_models", list_models), patch("sys.stderr"):
            self.assertEqual(mod.main(), 0)
        self.assertEqual(self.config.read_text(), before)


if __name__ == "__main__":
    unittest.main()
