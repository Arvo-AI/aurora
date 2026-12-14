---
id: chat-access
title: Chat access and sharing
sidebar_label: Chat access and sharing
---

# Chat access and sharing

Every chat in Aurora belongs to the person who started it. By default nobody
else can open it, apart from the people listed below. A chat's owner can also
share it with the rest of the org, so a team can read each other's Aurora
answers without everyone being made an org-wide chat auditor.

## Who can open a chat

| Who | Private chat (default) | Chat shared with the org |
|---|---|---|
| The owner | Read and send | Read and send |
| Admins | Read (chat history audit) | Read |
| Editors | Read only if **Editors can audit chat history** is on | Read |
| Viewers | No | Read |
| Members of another org | No | No |
| Slack guests | No | No |
| Anyone not signed in | No | No |

Incident chats follow the incident (`incidents:read`, and `incidents:write` to
keep chatting), and an action run's chat follows the action (`actions:read`).
Sharing does not change either rule.

Opening someone else's chat is read-only: sending messages, renaming,
cancelling and deleting stay with the owner. The one exception is an incident
chat, which anyone with `incidents:write` can keep chatting in, as before. Readers other than the owner do
not get system or internal messages, or the owner's pending confirmation card.

## Sharing a chat

1. Open the chat and select **Share** above the conversation.
2. Turn on **Visible to everyone in your org**.
3. Select **Copy link** and send it to your team.

The link is the chat's normal address (`/chat?sessionId=…`). It only opens for
signed-in members of the same org, and only while the chat is shared. Turn the
switch off to make the chat private again; the link then stops working for
anyone who could not open the chat before.

Only the chat's owner can share a chat. An org admin can make someone else's
shared chat private again, but cannot share it. Editors who may audit chat
history can read every chat but cannot change who sees one. Every change is
recorded in the audit log (`change_chat_visibility`, with the old and new value
and the chat's owner).

## API

`PUT /chat_api/sessions/<session_id>/visibility` with
`{"visibility": "org"}` or `{"visibility": "private"}`. It requires
`chat:write`, and the caller must be the chat's owner (either value) or an org
admin (`private` only). The
chat's `GET /chat_api/sessions/<session_id>` response includes `visibility`
(`private` or `org`) and `can_share` (whether this caller may switch it from
its current value).

Visibility is stored in `chat_sessions.visibility`. The column is added on
startup with no default and no backfill: an empty value means private, so an
upgrade makes no existing chat visible to anyone new.
