# SPDX-License-Identifier: BSD-3-Clause
"""Provider-facing metadata for authenticated conversation context."""

import re


_CHAT_HEADER = "X-OpenWebUI-Chat-Id"
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*\Z")


def forward_conversation_header(headers, metadata, user_id, enabled, owned_chat, owns_session):
    """Keep operator headers, and attach only a validated conversation identifier."""
    result = {key: value for key, value in headers.items() if key.lower() != _CHAT_HEADER.lower()}
    if not enabled or not isinstance(metadata, dict):
        return result
    chat_id = metadata.get("chat_id")
    if not isinstance(chat_id, str) or len(chat_id) > 256 or not _SAFE_ID.fullmatch(chat_id):
        return result
    if chat_id.startswith("temporary:"):
        parts = chat_id.split(":")
        allowed = len(parts) == 3 and owns_session(parts[1], user_id)
    elif chat_id.startswith("local:"):
        # A local fallback needs the authenticated socket context of this turn.
        allowed = owns_session(metadata.get("session_id"), user_id)
    else:
        allowed = owned_chat(chat_id, user_id) is not None
    if allowed:
        result[_CHAT_HEADER] = chat_id
    return result
