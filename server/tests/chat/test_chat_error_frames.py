"""An error sent in reply to a chat message names the chat.

The chat page drops any frame without a ``session_id`` once a chat is open, so
a refusal sent without one left the page waiting for an answer for ever.
"""

import re
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[2] / "main_chatbot.py").read_text()


def test_every_refusal_of_a_chat_message_names_its_session():
    # From where a chat message's session is read to where the workflow starts.
    start = SOURCE.index("session_id = data.get('session_id')  # Extract session_id")
    replies = SOURCE[start:SOURCE.index("effective_session_id = session_id or", start)]
    frames = re.findall(r'"type": "error",\n(.*)\n', replies)
    assert len(frames) >= 16
    # At the top level, right after the type: the page does not look inside "data".
    assert [line.strip() for line in frames] == ['"session_id": session_id,'] * len(frames)
