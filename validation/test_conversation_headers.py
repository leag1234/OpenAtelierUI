# SPDX-License-Identifier: BSD-3-Clause
"""Outgoing conversation context and ownership, including task metadata."""

import ast
import asyncio
import importlib.util
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    source = ROOT / f"backend/open_webui/utils/{name}.py"
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HEADER = "X-OpenWebUI-Chat-Id"
headers = load("conversation_headers")
static = load("openai_static_headers")


class ConversationHeaderTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.user = NS(id="member", name="Member", email="member@example.invalid", role="admin")
        self.owned = lambda chat, user: object() if (chat, user) == ("owned", "member") else None
        self.sessions = lambda session, user: (session, user) == ("socket-A", "member")

    def dispatch(self, metadata, enabled=True, configured=None):
        calls = self.calls

        class Reply:
            status = 200
            headers = {"Content-Type": "application/json"}
            async def json(self):
                return {"choices": []}
            def raise_for_status(self):
                pass
            def close(self):
                pass

        class Session:
            def __init__(self, **kwargs):
                pass
            async def request(self, **kwargs):
                calls.append(kwargs)
                return Reply()
            async def close(self):
                pass

        async def models(request, user):
            return {}

        source = ROOT / "backend/open_webui/routers/openai.py"
        tree = ast.parse(source.read_text())
        route = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                     and node.name == "generate_chat_completion")
        namespace = {
            "router": NS(post=lambda *args: lambda fn: fn), "Request": object,
            "Depends": lambda dependency: dependency, "get_verified_user": object(),
            "Optional": __import__("typing").Optional, "BYPASS_MODEL_ACCESS_CONTROL": False,
            "ENABLE_FORWARD_USER_INFO_HEADERS": enabled, "Models": NS(get_model_by_id=lambda _: None),
            "get_all_models": models, "Chats": NS(get_chat_by_id_and_user_id=self.owned),
            "socket_session_belongs_to_user": self.sessions, "json": json,
            "aiohttp": NS(ClientSession=Session, ClientTimeout=lambda **kwargs: None),
            "AIOHTTP_CLIENT_TIMEOUT": 10, "merge_static_headers": static.merge_static_headers,
            "forward_conversation_header": headers.forward_conversation_header,
        }
        exec(compile(ast.Module(body=[route], type_ignores=[]), str(source), "exec"), namespace)
        config = NS(OPENAI_API_CONFIGS={"0": {"headers": configured}},
                    OPENAI_API_BASE_URLS=["http://fixture.invalid/v1"], OPENAI_API_KEYS=["synthetic"])
        request = NS(app=NS(state=NS(config=config, OPENAI_MODELS={"model": {"urlIdx": 0}})))
        asyncio.run(namespace["generate_chat_completion"](
            request, {"model": "model", "messages": [], "metadata": metadata}, self.user
        ))
        self.assertNotIn("metadata", json.loads(calls[-1]["data"]))
        return calls[-1]["headers"]

    def test_saved_turns_and_conversation_tasks(self):
        for task in (None, "title_generation", "tags_generation", "follow_up_generation"):
            result = self.dispatch({"chat_id": "owned", "task": task}, configured={"Origin": "http://local.invalid"})
            self.assertEqual(result[HEADER], "owned")
            self.assertEqual(result["X-OpenWebUI-User-Id"], "member")
            self.assertEqual(result["Origin"], "http://local.invalid")

    def test_absence_disabled_foreign_and_malformed(self):
        for metadata, enabled in ((None, True), ({}, True), ({"chat_id": "owned"}, False),
                                  ({"chat_id": "foreign"}, True), ({"chat_id": "bad\r\nheader"}, True),
                                  ({"chat_id": 42}, True)):
            result = self.dispatch(metadata, enabled, {"x-openwebui-chat-id": "foreign"})
            self.assertFalse(any(key.lower() == HEADER.lower() for key in result))
            self.assertEqual("X-OpenWebUI-User-Id" in result, enabled)

    def test_temporary_session_isolation(self):
        for chat_id in ("temporary:socket-A:chat-one", "local:local-chat"):
            result = self.dispatch({"chat_id": chat_id, "session_id": "socket-A"})
            self.assertEqual(result[HEADER], chat_id)
        for chat_id in ("temporary:socket-B:chat-one", "local:local-chat"):
            result = self.dispatch({"chat_id": chat_id, "session_id": "socket-B"})
            self.assertNotIn(HEADER, result)


if __name__ == "__main__":
    unittest.main()
