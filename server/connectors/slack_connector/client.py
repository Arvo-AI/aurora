"""
Slack API client for sending and reading messages.
Uses the stored access_token from OAuth to interact with Slack workspace.
"""

import logging
import time
import requests
from typing import Callable, Dict, Any, List, Optional

from connectors.slack_connector import read_limit

logger = logging.getLogger(__name__)

SLACK_API_BASE = "https://slack.com/api"


class SlackAPIError(ValueError):
    """Slack answered ok=false; `error` is the API error code (e.g. not_in_channel).
    Transport failures stay plain ValueError so callers can tell "Slack rejected
    it" (safe to retry differently) from "the request may have gone through"."""

    def __init__(self, error: str):
        # args holds the bare code so cls(*args) (pickle, copy, Celery's
        # exception reconstruction) rebuilds the same instance.
        super().__init__(error)
        self.error = error

    def __str__(self) -> str:
        return f"Slack API error: {self.error}"


class SlackRateLimited(ValueError):
    """Slack answered 429 and the retries are spent. Nothing is wrong with the
    request: `retry_after` is how many seconds Slack asked to wait, or None if
    it did not say. A ValueError like every other failure of a request."""

    def __init__(self, endpoint: str, retry_after: Optional[int] = None):
        super().__init__(endpoint, retry_after)
        self.endpoint = endpoint
        self.retry_after = retry_after

    def __str__(self) -> str:
        return f"Failed to communicate with Slack: rate limited on {self.endpoint}"


class SlackClient:
    """
    Slack API client for Aurora integration.
    Handles message sending, channel listing, and message reading.
    """
    
    def __init__(self, access_token: str, team_id: Optional[str] = None, *, retry_rate_limits: bool = True):
        self.access_token = access_token
        # False: a 429 raises SlackRateLimited at once, for callers that schedule their own retries.
        self.retry_rate_limits = retry_rate_limits
        # The workspace the token belongs to, when the caller knows it. With it,
        # reads of messages are counted against that workspace's rate limit
        # together with the chat reader's (see read_limit).
        self.team_id = team_id
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
    
    @staticmethod
    def _retry_after(response) -> Optional[int]:
        """The seconds Slack asked to wait in Retry-After, or None if it did not say."""
        try:
            return max(0, int(response.headers.get("Retry-After")))
        except (AttributeError, TypeError, ValueError):
            return None

    @classmethod
    def _get_retry_delay(cls, attempt: int, response=None) -> int:
        """Parse Retry-After header or compute exponential backoff, capped at 30s."""
        asked = cls._retry_after(response)
        return min(2 * (attempt + 1) if asked is None else asked, 30)

    def _validate_response(self, result: Dict[str, Any], endpoint: str) -> Dict[str, Any]:
        """Check Slack's ok field; raise ValueError on API-level errors."""
        if result.get('ok', False):
            return result
        error = result.get('error', 'unknown_error')
        # Answers the caller expects and handles itself: not an ERROR line.
        expected = (
            (error == 'name_taken' and endpoint == 'conversations.create')
            or (error == 'thread_not_found' and endpoint == 'conversations.replies')
            # A workspace that has not approved usergroups:read yet (list_slack_user_groups).
            or (error == 'missing_scope' and endpoint == 'usergroups.list')
            # A person who is not in the workspace (text_routing._slack_id).
            or (error == 'users_not_found' and endpoint == 'users.lookupByEmail')
        )
        if not expected:
            logger.error("Slack API error on %s: %s", endpoint, error)
        raise SlackAPIError(error)

    def _make_request(self, method: str, endpoint: str, data: Optional[Dict] = None, timeout: int = 30, max_retries: int = 3) -> Dict[str, Any]:
        """Make a request to Slack API with retry on 429 rate limits.

        A read of messages that waits for its answer (max_retries above 0) goes
        ahead of the chat reader, which shares the same limit and can come back
        later: the reader is told to keep off the method until this call is
        over, and learns of any 429 this call gets."""
        if not self.retry_rate_limits:
            max_retries = 0
        team_id = self.team_id if endpoint in read_limit.METHODS and max_retries > 0 else None
        if not team_id:
            return self._request(method, endpoint, data, timeout, max_retries)

        caller = [read_limit.waiting(team_id, endpoint)]

        def _limited(retry_after: Optional[int]) -> None:
            # The workspace may only now be known as limited: wait from here.
            read_limit.was_limited(team_id, endpoint, retry_after)
            caller[0] = read_limit.waiting(team_id, endpoint, caller[0])

        try:
            result = self._request(method, endpoint, data, timeout, max_retries, _limited)
        except Exception:
            read_limit.answered(team_id, endpoint, caller[0], used=False)
            raise
        read_limit.answered(team_id, endpoint, caller[0])
        return result

    def _send(self, method: str, endpoint: str, data: Optional[Dict], timeout: int):
        url = f"{SLACK_API_BASE}/{endpoint}"
        if method == "GET":
            return requests.get(url, headers=self.headers, params=data, timeout=timeout)
        return requests.post(url, headers=self.headers, json=data, timeout=timeout)

    def _request(self, method: str, endpoint: str, data: Optional[Dict], timeout: int, max_retries: int,
                 limited: Callable[[Optional[int]], None] = lambda _retry_after: None) -> Dict[str, Any]:
        for attempt in range(max_retries + 1):
            try:
                response = self._send(method, endpoint, data, timeout)

                if response.status_code == 429:
                    limited(self._retry_after(response))
                    if attempt >= max_retries:
                        raise SlackRateLimited(endpoint, self._retry_after(response))
                    retry_after = self._get_retry_delay(attempt, response)
                    logger.warning("Rate limited on %s, retrying in %ds (attempt %d/%d)", endpoint, retry_after, attempt + 1, max_retries)
                    time.sleep(retry_after)
                    continue

                response.raise_for_status()
                return self._validate_response(response.json(), endpoint)
                
            except requests.RequestException as e:
                if not self.retry_rate_limits:
                    # The delivery worker schedules its own retries using the HTTP response.
                    raise
                if attempt < max_retries and "429" in str(e):
                    retry_after = self._get_retry_delay(attempt)
                    logger.warning("Rate limited on %s, retrying in %ds (attempt %d/%d)", endpoint, retry_after, attempt + 1, max_retries)
                    time.sleep(retry_after)
                    continue
                logger.exception("Request to Slack API failed on %s", endpoint)
                raise ValueError(f"Failed to communicate with Slack: {e}") from e
        
        raise ValueError(f"Failed to communicate with Slack after {max_retries} retries: rate limited on {endpoint}")
    
    def send_message(self, channel: str, text: str, thread_ts: Optional[str] = None,
                     blocks: Optional[List[Dict]] = None, client_msg_id: Optional[str] = None,
                     metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Send a message to a Slack channel. `metadata` is Slack message metadata
        ({"event_type": ..., "event_payload": {...}}): hidden from readers, returned by
        get_thread_replies_since."""
        data = {"channel": channel, "text": text}
        if client_msg_id:
            data["client_msg_id"] = client_msg_id
        if metadata:
            data["metadata"] = metadata
        if thread_ts:
            data["thread_ts"] = thread_ts
        if blocks:
            data["blocks"] = blocks
        result = self._make_request("POST", "chat.postMessage", data)
        return result
    
    def update_message(self, channel: str, ts: str, text: str, blocks: Optional[List[Dict]] = None,
                       timeout: int = 30, max_retries: int = 3) -> Dict[str, Any]:
        """Update an existing message in a Slack channel. Pass blocks=[] to
        replace a Block Kit message with plain text (omitting blocks keeps the
        old ones). Best-effort callers can shrink timeout/max_retries."""
        data = {"channel": channel, "ts": ts, "text": text}
        if blocks is not None:
            data["blocks"] = blocks
        return self._make_request("POST", "chat.update", data, timeout=timeout, max_retries=max_retries)

    def delete_message(self, channel: str, ts: str) -> None:
        """Delete a message from a Slack channel. Raises ValueError on failure.
        Best-effort housekeeping for callers, so it gets a short budget."""
        self._make_request("POST", "chat.delete", {"channel": channel, "ts": ts}, timeout=10, max_retries=1)

    def get_message(self, channel: str, ts: str) -> Optional[Dict[str, Any]]:
        """The message `ts` in `channel` (via conversations.replies, so a thread
        parent carries `reply_count`), or None when Slack no longer has it —
        including the tombstone Slack leaves at the same ts for a deleted
        parent that had replies. Other failures raise ValueError. Short budget: callers treat a failed
        lookup as "still present" and move on."""
        try:
            result = self._make_request(
                "GET", "conversations.replies", {"channel": channel, "ts": ts, "limit": 1},
                timeout=10, max_retries=1,
            )
        except SlackAPIError as e:
            if e.error == "thread_not_found":
                return None
            raise
        messages = result.get('messages') or []
        message = messages[0] if messages and messages[0].get('ts') == ts else None
        if message is None or message.get('subtype') == 'tombstone':
            return None
        return message

    def get_thread_replies_since(self, channel: str, ts: str, oldest: float) -> List[Dict[str, Any]]:
        """The thread under `ts`: its parent, then every reply posted after the Unix
        time `oldest`, each with its full message metadata. Raises unless that was the
        whole answer, so a reply that is not in the result is not in the thread.

        Slack's handling of `oldest` here was checked against the live API:
        - with more than six decimals (str() of a float often has seven) it answers
          with the parent alone and leaves the replies out, so six are sent, as Slack
          writes a ts;
        - its cursor skips a reply at every page boundary, so a second page is not
          followed: more replies than one request returns is an error."""
        params = {"channel": channel, "ts": ts, "limit": 200, "include_all_metadata": "true",
                  "oldest": f"{oldest:.6f}"}
        page = self._make_request("GET", "conversations.replies", params, timeout=10, max_retries=1)
        if page.get("has_more"):
            raise ValueError("Incomplete Slack thread page")
        return page.get("messages") or []

    def get_channel_messages_since(self, channel: str, oldest: float) -> List[Dict[str, Any]]:
        """Top-level messages of `channel` posted after the Unix time `oldest`, each with
        its full message metadata, every page of them. Raises unless that was the whole
        answer. Six decimals, as Slack writes a ts (see get_thread_replies_since)."""
        params = {"channel": channel, "limit": 200, "include_all_metadata": "true",
                  "oldest": f"{oldest:.6f}"}
        messages: List[Dict[str, Any]] = []
        while True:
            page = self._make_request("GET", "conversations.history", params, timeout=10, max_retries=1)
            messages.extend(page.get("messages") or [])
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                if page.get("has_more"):
                    raise ValueError("Incomplete Slack history page")
                return messages
            params["cursor"] = cursor

    def pin_message(self, channel: str, ts: str) -> None:
        """Pin a message to its channel (pins:write). Best-effort for callers: short budget."""
        self._make_request("POST", "pins.add", {"channel": channel, "timestamp": ts}, timeout=10, max_retries=1)

    def unpin_message(self, channel: str, ts: str) -> None:
        """Take a message off its channel's pins (pins:write). Best-effort for callers: short budget."""
        self._make_request("POST", "pins.remove", {"channel": channel, "timestamp": ts}, timeout=10, max_retries=1)

    def set_channel_topic(self, channel: str, topic: str) -> Dict[str, Any]:
        """Set channel topic/description."""
        return self._make_request("POST", "conversations.setTopic", {"channel": channel, "topic": topic})

    def get_channel_info(self, channel: str) -> Optional[Dict[str, Any]]:
        """Fetch a channel's metadata (name, topic, purpose, membership) via
        conversations.info. Returns None on failure so callers can degrade."""
        try:
            result = self._make_request(
                "GET", "conversations.info", {"channel": channel}, timeout=15, max_retries=1
            )
            return result.get("channel")
        except Exception:
            logger.warning("Could not fetch channel info", exc_info=True)
            return None
    
    def list_bot_channels(self, types: str = "public_channel,private_channel") -> List[Dict[str, Any]]:
        """List channels the bot is a member of (much smaller set than all visible channels)."""
        all_channels = []
        cursor = None
        
        while True:
            data = {"types": types, "exclude_archived": True, "limit": 200}
            if cursor:
                data["cursor"] = cursor
            
            result = self._make_request("GET", "users.conversations", data)
            channels = result.get('channels', [])
            all_channels.extend(channels)
            
            cursor = result.get('response_metadata', {}).get('next_cursor')
            if not cursor:
                break
        return all_channels

    def list_all_channels(
        self,
        types: str = "public_channel,private_channel",
        max_channels: int = 2000,
    ) -> List[Dict[str, Any]]:
        """List every channel visible in the workspace via conversations.list.

        Unlike list_bot_channels (bot-membership only), this enumerates all
        channels so Aurora can be aware of the whole workspace. Paginated with a
        hard cap so a huge workspace can't run unbounded.
        """
        all_channels: List[Dict[str, Any]] = []
        cursor = None

        while True:
            data = {"types": types, "exclude_archived": True, "limit": 200}
            if cursor:
                data["cursor"] = cursor

            result = self._make_request("GET", "conversations.list", data)
            channels = result.get('channels', [])
            all_channels.extend(channels)

            if len(all_channels) >= max_channels:
                logger.warning("list_all_channels hit safety cap of %d channels", max_channels)
                return all_channels[:max_channels]

            cursor = result.get('response_metadata', {}).get('next_cursor')
            if not cursor:
                break
        return all_channels
    
    def create_channel(self, name: str, is_private: bool = False) -> Dict[str, Any]:
        """Create a new channel."""
        result = self._make_request("POST", "conversations.create", {"name": name, "is_private": is_private})
        channel = result.get('channel', {})
        return channel
    
    def invite_to_channel(self, channel: str, users: List[str]) -> Optional[Dict[str, Any]]:
        """Add users to a channel automatically (no acceptance required). Returns None on failure."""
        try:
            users_str = ",".join(users) if isinstance(users, list) else users
            return self._make_request("POST", "conversations.invite", {"channel": channel, "users": users_str})
        except Exception:
            logger.warning("Could not add users to channel", exc_info=True)
            return None
    
    def join_channel(self, channel: str) -> Optional[Dict[str, Any]]:
        """Join a public channel by ID. Returns channel info or None on failure."""
        try:
            result = self._make_request("POST", "conversations.join", {"channel": channel})
            return result.get('channel')
        except Exception:
            logger.warning("Could not join channel via conversations.join", exc_info=True)
            return None

    def leave_channel(self, channel: str) -> bool:
        """Leave a channel by ID. Returns True if Aurora is no longer in the
        channel afterward, False if the leave genuinely failed.

        Used when a user deactivates a channel: membership is Aurora's source of
        truth for "active", so deactivating must actually remove the bot from the
        channel in Slack (not just flip a local flag).

        A True result means "Aurora is out" — either the leave succeeded, or
        Slack reported a state that already means it's not a member
        (``channel_not_found``/``not_in_channel``/archived), which is safe to
        treat as left so the caller can prune its row. A False result means the
        bot is likely still in the channel (e.g. ``cant_leave_general`` for
        #general, or a transport error), so the caller must NOT prune — otherwise
        the next reconcile re-adds the row and the UI flaps."""
        try:
            self._make_request("POST", "conversations.leave", {"channel": channel})
            return True
        except SlackAPIError as e:
            # These all mean "Aurora isn't a member anymore" — treat as left.
            if e.error in ("channel_not_found", "not_in_channel", "is_archived", "already_left"):
                return True
            # Anything else (notably cant_leave_general) means we're still in it.
            logger.warning("Could not leave channel via conversations.leave: %s", e.error)
            return False
        except Exception:
            # Transport error — the request may or may not have landed, so assume
            # the bot is still a member and let the caller keep the row.
            logger.warning("Could not leave channel via conversations.leave", exc_info=True)
            return False
    


def _try_create_channel(client: SlackClient, name: str) -> Optional[Dict[str, Any]]:
    """Attempt to create a channel. Returns channel dict on success, None if name is taken."""
    try:
        return client.create_channel(name, is_private=False)
    except ValueError as e:
        if "name_taken" in str(e).lower():
            return None
        raise


def join_existing_incidents_channel(access_token: str, channel_id: str) -> Dict[str, Any]:
    """
    Rejoin a previously-stored incidents channel on reconnect.
    Returns ok=True with channel info if the bot can access the channel,
    or ok=False if the channel no longer exists or is inaccessible.
    """
    try:
        client = SlackClient(access_token)
        channel = client.join_channel(channel_id)
        if channel:
            channel_name = channel.get('name', 'unknown')
            logger.info("Rejoined existing incidents channel on reconnect")
            return {"ok": True, "channel_id": channel_id, "channel_name": channel_name, "created": False}

        logger.info("Could not rejoin stored channel, will create a new one")
        return {"ok": False}
    except Exception:
        logger.warning("Failed to rejoin stored incidents channel", exc_info=True)
        return {"ok": False}


def create_incidents_channel(access_token: str, team_name: str, installer_user_id: str) -> Dict[str, Any]:
    """
    Create an incidents channel for Aurora notifications.
    
    Tries channel names in order until one succeeds:
    1. 'incidents'
    2. 'aurora_incidents'
    3. 'aurora_incidents_<random_suffix>'
    """
    import secrets

    try:
        client = SlackClient(access_token)
        
        candidates = [
            "incidents",
            "aurora_incidents",
            f"aurora_incidents_{secrets.token_hex(4)}",
        ]
        
        channel = None
        channel_name = None
        for name in candidates:
            channel = _try_create_channel(client, name)
            if channel:
                channel_name = name
                break
        
        if not channel or not channel_name:
            logger.error("Failed to create any incidents channel variant")
            return {"ok": False, "error": "Could not create an incidents channel"}
        
        channel_id = channel['id']
        logger.info("Incidents channel created successfully")
        
        try:
            client.invite_to_channel(channel_id, [installer_user_id])
            client.set_channel_topic(channel_id, "Aurora incident alerts notifications")
            client.send_message(channel_id, (
                f"Welcome to #{channel_name}!\n\n"
                f"Aurora is now connected to {team_name}. This channel will be used for:\n\n"
                "• Real-time incident alerts and notifications\n"
                "• Automated root cause analysis updates\n\n"
                "Tag @Aurora in any channel to start a conversation!"
            ))
        except Exception:
            logger.warning("Non-critical error during channel setup", exc_info=True)
        
        return {
            "ok": True,
            "channel_id": channel_id,
            "channel_name": channel_name,
            "created": True,
            "message": f"Created channel #{channel_name}",
        }

    except Exception:
        logger.exception("Failed to create incidents channel")
        return {"ok": False, "error": "Could not create an incidents channel"}


def get_slack_client_for_user(user_id: str) -> Optional[SlackClient]:
    """
    Get authenticated Slack client for a user.
    Shared helper used by routes and notification services.
    """
    try:
        from utils.auth.stateless_auth import get_credentials_from_db
        
        slack_creds = get_credentials_from_db(user_id, "slack")
        if not slack_creds or not slack_creds.get("access_token"):
            logger.debug("No Slack credentials for user %s", user_id)
            return None
        
        return SlackClient(slack_creds["access_token"], slack_creds.get("team_id"))
    except Exception:
        logger.exception("Failed to get Slack client")
        return None
