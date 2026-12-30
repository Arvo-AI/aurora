"""Texts through Linq: what counts as a phone number, which webhooks are trusted,
and what a text says."""

import base64
import hashlib
import hmac
import re

import pytest

from utils.notifications import text_service as ts

SECRET_BYTES = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(SECRET_BYTES).decode()


def _signed(body: bytes, timestamp: int, message_id: str = "msg_1", key: bytes = SECRET_BYTES) -> dict:
    signed = message_id.encode() + b"." + str(timestamp).encode() + b"." + body
    signature = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return {"webhook-id": message_id, "webhook-timestamp": str(timestamp), "webhook-signature": "v1," + signature}


@pytest.mark.parametrize("raw, expected", [
    ("+14155550123", "+14155550123"),
    ("415 555 0123", "+14155550123"),
    ("(415) 555-0123", "+14155550123"),
    ("1 415.555.0123", "+14155550123"),
    ("+44 20 7946 0958", "+442079460958"),
])
def test_phone_numbers_are_normalised(raw, expected):
    assert ts.normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "12345", "+0123456789", "+1 415 555 01x3", None, 4155550123, "442079460958"])
def test_what_is_not_a_phone_number_is_refused(raw):
    assert ts.normalize_phone(raw) is None


def test_a_masked_number_keeps_only_its_ends():
    assert ts.mask_phone("+14155550123") == "+1******0123"
    assert ts.mask_phone("") == "****"


def test_a_webhook_with_the_right_signature_is_trusted(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    body = b'{"event_type":"message.received"}'
    assert ts.verify_webhook(_signed(body, 1_000_000), body, now=1_000_010)


def test_a_changed_body_is_not_trusted(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    headers = _signed(b'{"a":1}', 1_000_000)
    assert not ts.verify_webhook(headers, b'{"a":2}', now=1_000_010)


def test_a_signature_from_another_key_is_not_trusted(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    body = b"{}"
    assert not ts.verify_webhook(_signed(body, 1_000_000, key=b"x" * 32), body, now=1_000_010)


def test_an_old_webhook_is_not_trusted(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    body = b"{}"
    assert not ts.verify_webhook(_signed(body, 1_000_000), body, now=1_000_000 + 301)


@pytest.mark.parametrize("secret", ["whsec_", "whsec_!!!!", "!!!!", "whsec_====", "whsec_not base64"])
def test_a_secret_that_holds_no_key_trusts_nothing(monkeypatch, secret):
    """"whsec_" alone decodes to an empty key, and so does a secret made of
    characters outside base64 when decoding is lenient. Anyone can sign with an
    empty key, so the signature they would produce must not be accepted."""
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", secret)
    body = b'{"event_type":"message.received"}'
    forged = _signed(body, 1_000_000, key=b"")
    assert ts.verify_webhook(forged, body, now=1_000_010) is False


def test_nothing_is_trusted_without_a_secret(monkeypatch):
    monkeypatch.delenv("LINQ_WEBHOOK_SECRET", raising=False)
    body = b"{}"
    assert not ts.verify_webhook(_signed(body, 1_000_000), body, now=1_000_000)


def test_missing_headers_are_not_trusted(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    assert not ts.verify_webhook({}, b"{}", now=1_000_000)


def test_one_good_signature_among_several_is_enough(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    body = b"{}"
    headers = _signed(body, 1_000_000)
    headers["webhook-signature"] = "v1,AAAA " + headers["webhook-signature"]
    assert ts.verify_webhook(headers, body, now=1_000_000)


def test_an_inbound_text_is_read_from_the_current_payload():
    event = {
        "event_type": "message.received", "event_id": "evt_1",
        "data": {
            "id": "m1", "direction": "inbound", "chat": {"id": "chat_9"},
            "sender_handle": {"handle": "+14155550123"},
            "parts": [{"type": "text", "value": "is prod ok?"}, {"type": "media", "value": "x"}],
        },
    }
    assert ts.inbound_message(event) == {
        "event_id": "evt_1", "sender": "+14155550123", "text": "is prod ok?", "chat_id": "chat_9",
        "opted_out": False,
    }


def test_linq_marking_the_chat_opted_out_is_read_from_the_event():
    event = {
        "event_type": "message.received",
        "data": {
            "direction": "inbound", "sender_handle": {"handle": "+14155550123"},
            "chat": {"id": "chat_9", "health_status": {"status": "OPTED_OUT"}},
            "parts": [{"type": "text", "value": "STOP"}],
        },
    }
    assert ts.inbound_message(event)["opted_out"] is True
    event["data"]["chat"]["health_status"]["status"] = "HEALTHY"
    assert ts.inbound_message(event)["opted_out"] is False


@pytest.mark.parametrize("text", ["STOP", "stop", " Stop. ", "UNSUBSCRIBE", "OPTOUT", "opt out", "Opt-Out", "CANCEL", "END", "QUIT"])
def test_a_message_that_is_only_a_stop_word_is_an_opt_out(text):
    assert ts.is_opt_out(text) is True


@pytest.mark.parametrize("text", ["please stop", "stop the deploy", "why did it end?", "START", "", "stop 2", None])
def test_anything_longer_is_not_an_opt_out(text):
    assert ts.is_opt_out(text) is False


def test_start_words_are_an_opt_in_and_nothing_else_is():
    assert all(ts.is_opt_in(text) for text in ("START", "start", "Unstop", "OPTIN", "opt in"))
    assert not any(ts.is_opt_in(text) for text in ("STOP", "start the investigation", "", None))


def test_an_inbound_text_is_read_from_the_older_payload():
    event = {
        "event_type": "message.received", "event_id": "evt_2",
        "data": {"chat_id": "chat_3", "from": "+14155550123",
                 "message": {"parts": [{"type": "text", "value": "123456"}]}},
    }
    assert ts.inbound_message(event)["text"] == "123456"
    assert ts.inbound_message(event)["chat_id"] == "chat_3"


@pytest.mark.parametrize("event", [
    {"event_type": "message.delivered", "data": {}},
    {"event_type": "message.received", "data": {"direction": "outbound", "from": "+14155550123",
                                                "parts": [{"type": "text", "value": "hi"}]}},
    {"event_type": "message.received", "data": {"from": "not a number", "parts": [{"type": "text", "value": "hi"}]}},
    {"event_type": "message.received", "data": {"from": "+14155550123", "parts": [{"type": "media", "value": "x"}]}},
    {"event_type": "message.received"},
    "not an object",
])
def test_everything_else_is_not_an_inbound_text(event):
    assert ts.inbound_message(event) is None


INCIDENT = {
    "incident_id": "932aab46-c5f4-4918-a4db-3a117270c480",
    "severity": "high", "service": "ledger-sync",
    "alert_title": "ledger-sync: replication lag above 120s",
    "aurora_summary": (
        "## Incident Report: ledger-sync Replication Lag\n\n"
        "At 16:29 a **high-severity** alert was raised against the `ledger-sync` service [2]. "
        "Root cause undetermined. " + "No matching resource was found in the connected account. " * 30
    ),
}


def test_there_is_no_text_for_the_start_of_an_investigation():
    """A text when an investigation begins is noise on a phone: the one worth
    sending is the result."""
    assert not hasattr(ts, "investigation_started_text")


def test_the_finished_text_is_the_report_cut_to_fit(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.investigation_completed_text(INCIDENT)
    assert len(text) <= ts.MAX_TEXT_CHARS
    assert text.endswith("/incidents/932aab46-c5f4-4918-a4db-3a117270c480")
    # The heading line is dropped and the markdown markers are gone.
    assert "Incident Report" not in text
    for marker in ("**", "`", "[2]"):
        assert marker not in text
    assert "Root cause undetermined." in text


def test_a_short_report_is_sent_whole(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.investigation_completed_text({**INCIDENT, "aurora_summary": "The node pool ran out of memory."})
    assert "The node pool ran out of memory." in text


def test_an_unknown_service_is_left_out_of_the_headline(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.investigation_completed_text({**INCIDENT, "service": "unknown"})
    assert text.startswith("Aurora: HIGH incident: ")


@pytest.mark.parametrize("limit", [0, 1, 2, 3, 4, 10])
def test_a_cut_never_runs_past_its_limit(limit):
    """With one character of room there is no room for an ellipsis either."""
    assert len(ts._cut("abcdefghijklmnopqrstuvwxyz", limit)) <= limit


def test_a_text_never_exceeds_its_length_however_long_the_headline(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://a.test")
    text = ts.investigation_completed_text({
        "incident_id": "932aab46-c5f4-4918-a4db-3a117270c480", "severity": "low",
        "alert_title": "t" * 394, "aurora_summary": "abcd",
    })
    assert len(text) <= ts.MAX_TEXT_CHARS


def test_a_chat_answer_becomes_one_plain_text():
    answer = "**All 12 pods** are `Running` — nothing is restarting. " + "More detail follows. " * 60
    text = ts.reply_text(answer)
    assert text.startswith("All 12 pods are Running - nothing is restarting.")
    # Longer than a notice may be, and still whole.
    assert len(text) > ts.MAX_TEXT_CHARS and text.endswith("More detail follows.")


def test_a_list_keeps_its_lines():
    answer = "## Two pods restart\n\n* `cart-7f9` ran out of memory\n* `mail-2b1` fails its probe\n\n\n1. First\n2. Second"
    assert ts.reply_text(answer) == (
        "Two pods restart\n\n- cart-7f9 ran out of memory\n- mail-2b1 fails its probe\n\n1. First\n2. Second"
    )


def test_a_code_block_loses_its_fence_only():
    assert ts.reply_text("Run this:\n```bash\nkubectl get pods\n```") == "Run this:\nkubectl get pods"
    # Written on one line, the command is not taken for a fence.
    assert ts.reply_text("Run this:\n```kubectl get pods```\nThen look.") == "Run this:\nkubectl get pods\nThen look."


@pytest.mark.parametrize("code", ["containers[0]", "__init__.py", "{.status.containerStatuses[0].restartCount}", "*.log and *.txt", "ls -a ."])
def test_code_arrives_as_it_was_written(code):
    """A copied command has to work: "[0]" was taken for a citation and "__init__" for bold."""
    assert ts.reply_text("Look at `%s` **first** [1]." % code) == "Look at %s first." % code
    assert ts.reply_text("Run:\n```bash\n%s\n```\n**Then** look." % code) == "Run:\n%s\nThen look." % code


@pytest.mark.parametrize("block", [
    "```kubectl get pods\nkubectl get nodes\n```",
    "```bash\nkubectl get pods\nkubectl get nodes```",
    "- ```bash\nkubectl get pods\nkubectl get nodes\n```",
], ids=["opened with code behind it", "closed behind the code", "opened in a list item"])
def test_a_code_block_ends_where_it_is_closed(block):
    answer = block + "\n**Cause:** see `api` [1].\n## Next"
    assert ts.reply_text(answer) == "kubectl get pods\nkubectl get nodes\nCause: see api.\nNext"


def test_a_code_block_keeps_its_indentation():
    assert ts.reply_text("```yaml\nspec:\n  replicas: 3\n```") == "spec:\n  replicas: 3"


@pytest.mark.parametrize("said", ["orders_db_main is at 81%", "p95 > 200 ms on /cart", "issue #42 is open", "3*4 nodes"])
def test_names_and_comparisons_are_not_taken_for_markdown(said):
    """"orders_db_main" arrived as "ordersdbmain", and "p95 > 200" as "p95 200"."""
    assert ts.reply_text(said) == said
    assert ts.short_plain(said, 200) == said


def test_an_answer_that_is_too_long_ends_on_a_whole_item_and_says_where_the_rest_is(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    items = ["%d. Service number %d was restarted twice during the last hour." % (n, n) for n in range(1, 60)]
    text = ts.reply_text("\n".join(items), "s1")
    assert len(text) <= ts.MAX_REPLY_CHARS
    body, _, rest = text.rpartition("\n\n")
    assert rest == "The rest is in Aurora: https://aurora.example.com/chat?sessionId=s1"
    assert body.splitlines() == items[:len(body.splitlines())]


@pytest.mark.parametrize("limit", range(60, 120))
def test_a_cut_never_ends_on_the_number_of_the_next_item(limit):
    """One line of a report with a numbered list in it: "2." is not a sentence."""
    text = "Three things are wrong. 1. The queue is full. 2. The worker is out of memory. 3. The cache is cold today."
    assert not re.search(r"(^|\s)\d\.$", ts._cut(text, limit))


def test_the_worth_a_look_text_names_the_check_and_links_to_monitoring(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.worth_a_look_text({"name": "aurora-prod-aurora-pod-pending", "asset": "aurora-prod", "hours_failing": 2.4})
    assert text == ("Aurora: worth a look. My check aurora-prod-aurora-pod-pending on aurora-prod "
                    "has been failing for about 2 hours. https://aurora.example.com/checks")


@pytest.mark.parametrize("unset", [None, "", "   "])
def test_without_a_site_address_a_text_carries_no_link(monkeypatch, unset):
    """A bare path like /incidents/abc opens nothing from a phone, so it is left out."""
    if unset is None:
        monkeypatch.delenv("FRONTEND_URL", raising=False)
    else:
        monkeypatch.setenv("FRONTEND_URL", unset)
    finished = ts.investigation_completed_text({
        "incident_id": "abc", "severity": "low", "service": "db",
        "alert_title": "Disk", "aurora_summary": "Disk was full.",
    })
    assert finished == "Aurora: LOW incident on db: Disk. Disk was full."
    notice = ts.worth_a_look_text({"name": "pod-pending", "asset": "prod", "hours_failing": 2.4})
    assert notice == "Aurora: worth a look. My check pod-pending on prod has been failing for about 2 hours."


def test_sending_posts_one_text_part_to_linq(monkeypatch):
    sent = {}

    class Response:
        status_code = 202

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update(url=url, headers=headers, json=json, timeout=timeout)
        return Response()

    monkeypatch.setenv("LINQ_API_TOKEN", "token-for-test")
    monkeypatch.setattr(ts.requests, "post", fake_post)
    assert ts.send_text("+14155550123", "hello") is True
    assert sent["url"] == "https://api.linqapp.com/api/partner/v3/messages"
    assert sent["headers"]["Authorization"] == "Bearer token-for-test"
    assert sent["json"] == {"to": ["+14155550123"], "message": {"parts": [{"type": "text", "value": "hello"}]}}


def test_a_refused_send_is_reported_as_not_sent(monkeypatch):
    class Response:
        status_code = 401

    monkeypatch.setenv("LINQ_API_TOKEN", "token-for-test")
    monkeypatch.setattr(ts.requests, "post", lambda *a, **k: Response())
    assert ts.send_text("+14155550123", "hello") is False


def test_nothing_is_sent_without_a_token(monkeypatch):
    monkeypatch.delenv("LINQ_API_TOKEN", raising=False)
    called = []
    monkeypatch.setattr(ts.requests, "post", lambda *a, **k: called.append(1))
    assert ts.send_text("+14155550123", "hello") is False
    assert called == []


def test_texting_counts_as_set_up_only_with_a_token_and_a_number(monkeypatch):
    monkeypatch.setenv("LINQ_API_TOKEN", "t")
    monkeypatch.delenv("LINQ_PHONE_NUMBER", raising=False)
    assert not ts.is_text_configured()
    monkeypatch.setenv("LINQ_PHONE_NUMBER", "+19492796825")
    assert ts.is_text_configured()
    assert ts.aurora_number() == "+19492796825"


_HEADED_REPORT = """**What Happened**

An alert fired at 05:31 for orphaned deliveries from one installation [2]. 84 webhook deliveries were recorded [5].

**Root cause undetermined.** The dispatcher drops a delivery when no install row matches [3], but why the row is missing was not established [4].

**Impact & Timeline**

Reviews stopped for two repositories on Nov 25.

## Suggested Next Steps

- Check whether the app is still installed.
"""


def test_completed_text_leads_with_the_cause_not_the_narration(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.investigation_completed_text({
        "incident_id": "abc", "severity": "high", "service": "reviewer",
        "alert_title": "Orphaned deliveries", "aurora_summary": _HEADED_REPORT,
    })
    assert text.startswith("Aurora: HIGH incident on reviewer: Orphaned deliveries. Root cause undetermined.")
    assert "What Happened" not in text
    assert "84 webhook" not in text
    # No citation markers, and no space left behind where one was removed.
    for leftover in ("[", " .", " ,"):
        assert leftover not in text
    assert text.endswith(" https://aurora.example.com/incidents/abc")
    assert len(text) <= ts.MAX_TEXT_CHARS


def test_completed_text_uses_a_one_line_report_whole(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    text = ts.investigation_completed_text({
        "incident_id": "abc", "severity": "low", "service": "db",
        "alert_title": "Disk", "aurora_summary": "Disk was full.",
    })
    assert "Disk was full." in text


def test_a_signature_with_odd_characters_is_refused_not_an_error(monkeypatch):
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", SECRET)
    now = 1_800_000_000
    headers = _signed(b"{}", now)
    headers["webhook-signature"] = "v1,caf\u00e9"
    assert ts.verify_webhook(headers, b"{}", now=now) is False


def test_a_phone_number_is_masked_before_trigger_metadata_is_logged():
    shown = ts.loggable_trigger({"source": "text", "phone": "+14155550123", "chat_id": "c1"})
    assert shown == {"source": "text", "phone": "+1******0123", "chat_id": "c1"}
    assert "+14155550123" not in str(shown)
    # Other triggers pass through untouched.
    other = {"source": "pagerduty", "incident_id": "Q1"}
    assert ts.loggable_trigger(other) is other
    assert ts.loggable_trigger(None) is None


class _Redis:
    """Just enough of Redis for the counter: SET NX EX, INCR, TTL, EXPIRE."""

    def __init__(self, expire_fails=False):
        self.values, self.ttls, self.expire_fails = {}, {}, expire_fails

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return None
        self.values[key], self.ttls[key] = int(value), ex
        return True

    def incr(self, key):
        if key not in self.values:
            self.values[key], self.ttls[key] = 0, None
        self.values[key] += 1
        return self.values[key]

    def ttl(self, key):
        return -1 if self.ttls.get(key) is None else self.ttls[key]

    def expire(self, key, seconds):
        if self.expire_fails:
            raise ConnectionError("redis went away")
        self.ttls[key] = seconds


def test_a_counter_is_made_with_its_expiry_so_it_can_never_be_left_without_one(monkeypatch):
    """Counting first and setting the expiry second could leave a counter that
    never resets when the second command failed: a number locked out for good."""
    from utils.notifications import text_recipients

    client = _Redis(expire_fails=True)
    monkeypatch.setattr(text_recipients, "_redis", lambda: client)
    assert [text_recipients.count_within("text_ask:x", 86400) for _ in range(3)] == [1, 2, 3]
    assert client.ttls["text_ask:x"] == 86400


def test_a_counter_that_expired_between_the_two_commands_gets_its_expiry_back(monkeypatch):
    from utils.notifications import text_recipients

    client = _Redis()
    real_set = client.set
    # The key is created with its expiry, then expires before the increment.
    client.set = lambda key, value, nx=False, ex=None: real_set(key, value, nx=nx, ex=ex) and client.values.pop(key) and None
    monkeypatch.setattr(text_recipients, "_redis", lambda: client)
    assert text_recipients.count_within("text_ask:x", 3600) == 1
    assert client.ttls["text_ask:x"] == 3600


def test_typing_dots_are_a_courtesy_that_never_fails_a_question(monkeypatch):
    calls = []

    def post(url, headers, timeout):
        calls.append((url, headers["Authorization"], timeout))
        raise ts.requests.ConnectionError("linq is down")

    monkeypatch.setattr(ts.requests, "post", post)
    monkeypatch.delenv("LINQ_API_TOKEN", raising=False)
    ts.show_typing("chat-1")
    monkeypatch.setenv("LINQ_API_TOKEN", "token")
    ts.show_typing("")
    assert calls == []
    ts.show_typing("chat/1")
    assert calls == [("https://api.linqapp.com/api/partner/v3/chats/chat%2F1/typing", "Bearer token", 3)]


@pytest.mark.parametrize("text, limit, said", [
    ("Search is down", 40, "Search is down."),
    ("Is search down?", 40, "Is search down?"),
    ("", 40, ""),
    ("No order was processed for 20 minutes, so customers may be unable to buy", 60, "No order was processed for 20 minutes."),
    ("Latency is above 4 s (threshold: 2 s) for customers in the EU", 50, "Latency is above 4 s for customers in the EU."),
    ("Search is down for everyone. The index was deleted by a job at noon.", 50, "Search is down for everyone."),
    ("The storefront returns errors on most of the checkout requests", 44, "The storefront returns errors on most..."),
    ("x" * 50, 20, "x" * 17 + "..."),
])
def test_a_sentence_that_another_follows_is_whole(text, limit, said):
    assert ts.short_whole(text, limit) == said and len(said) <= limit
