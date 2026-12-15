"""Confluence API client and URL helpers."""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import requests
from utils.web.outbound import connector_request

logger = logging.getLogger(__name__)

# V1 API (deprecated for some endpoints with granular scopes)
DEFAULT_EXPAND = "body.storage,version,space,metadata.labels"
# Shared base for OAuth v1/v2 paths.
OAUTH_API_BASE = "https://api.atlassian.com/ex/confluence"


def is_confluence_cloud_url(base_url: str) -> bool:
    """Return True if the URL looks like a Confluence Cloud hostname."""
    if not base_url:
        return False
    normalized = base_url.strip()
    if "://" not in normalized:
        normalized = f"https://{normalized}"
    hostname = urlparse(normalized).netloc.lower()
    return hostname.endswith(".atlassian.net")


def normalize_confluence_base_url(base_url: str) -> str:
    """Normalize base URL and ensure Cloud URLs include /wiki."""
    if not base_url:
        raise ValueError("Confluence base URL is required")
    normalized = base_url.strip().rstrip("/")
    if "://" not in normalized:
        normalized = f"https://{normalized}"
    if is_confluence_cloud_url(normalized) and not normalized.endswith("/wiki"):
        normalized = f"{normalized}/wiki"
    return normalized


def build_confluence_api_base(base_url: str) -> str:
    """Build the REST API base URL for Cloud or Data Center."""
    normalized = normalize_confluence_base_url(base_url)
    return f"{normalized}/rest/api"


def build_confluence_oauth_api_base(cloud_id: str) -> str:
    """Build the REST API v1 base URL for OAuth requests using cloud ID."""
    return f"{OAUTH_API_BASE}/{cloud_id}/rest/api"


def build_confluence_oauth_api_v2_base(cloud_id: str) -> str:
    """Build the REST API v2 base URL for OAuth requests using cloud ID."""
    return f"{OAUTH_API_BASE}/{cloud_id}/wiki/api/v2"


def parse_confluence_page_id(page_url: str) -> Optional[str]:
    """Extract a Confluence page ID from common URL formats."""
    if not page_url:
        return None

    parsed = urlparse(page_url)
    query = parse_qs(parsed.query)
    if "pageId" in query and query["pageId"]:
        return query["pageId"][0]

    path_parts = [part for part in parsed.path.split("/") if part]
    if "pages" in path_parts:
        idx = path_parts.index("pages")
        if idx + 1 < len(path_parts):
            return path_parts[idx + 1]

    # Blog URLs are /blog/YYYY/MM/DD/<id>/title. A numeric title is not the id.
    if "blog" in path_parts:
        rest = path_parts[path_parts.index("blog") + 1:]
        if len(rest) >= 4 and all(part.isdigit() for part in rest[:3]) and rest[3].isdigit():
            return rest[3]
        return None

    return None




def markdown_to_confluence_storage(markdown_text: str) -> str:
    """Convert basic markdown to Confluence storage format (XHTML).

    Simple regex-based converter for headings, bold, italic, inline code,
    lists (with checkboxes), and paragraphs.  Not a full markdown parser.
    """
    if not markdown_text:
        return ""

    lines = markdown_text.split("\n")
    html_parts: List[str] = []
    i = 0

    while i < len(lines):
        line = lines[i]

        # Fenced code blocks (```)
        if re.match(r'^```', line):
            lang_match = re.match(r'^```(\w+)?', line)
            lang = lang_match.group(1) if lang_match and lang_match.group(1) else ""
            i += 1
            raw_code_lines: List[str] = []
            while i < len(lines) and not re.match(r'^```\s*$', lines[i]):
                raw_code_lines.append(lines[i])
                i += 1
            i += 1  # skip closing ```
            if lang:
                raw_body = "\n".join(raw_code_lines)
                html_parts.append(
                    f'<ac:structured-macro ac:name="code">'
                    f'<ac:parameter ac:name="language">{html.escape(lang)}</ac:parameter>'
                    f'<ac:plain-text-body><![CDATA[{raw_body}]]></ac:plain-text-body>'
                    f'</ac:structured-macro>'
                )
            else:
                escaped_body = "\n".join(html.escape(l) for l in raw_code_lines)
                html_parts.append(f"<pre><code>{escaped_body}</code></pre>")
            continue

        # Headings
        heading_match = re.match(r'^(#{1,6})\s+(.+)$', line)
        if heading_match:
            level = len(heading_match.group(1))
            text = heading_match.group(2).strip()
            html_parts.append(f"<h{level}>{_inline_format(text)}</h{level}>")
            i += 1
            continue

        # Fenced code blocks
        fence_match = re.match(r'^```(\w*)$', line.strip())
        if fence_match:
            language = fence_match.group(1)
            i += 1
            code_lines: List[str] = []
            while i < len(lines) and not re.match(r'^```$', lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            i += 1  # skip closing ```
            code_body = "\n".join(code_lines)
            lang_param = (
                f'<ac:parameter ac:name="language">{language}</ac:parameter>'
                if language
                else ""
            )
            html_parts.append(
                f'<ac:structured-macro ac:name="code">'
                f"{lang_param}"
                f"<ac:plain-text-body><![CDATA[{code_body}]]></ac:plain-text-body>"
                f"</ac:structured-macro>"
            )
            continue

        # List items (group consecutive)
        if re.match(r'^[-*]\s+', line):
            items: List[str] = []
            while i < len(lines) and re.match(r'^[-*]\s+', lines[i]):
                item_line = lines[i]
                checkbox_done = re.match(r'^[-*]\s+\[x\]\s+(.+)$', item_line, re.IGNORECASE)
                checkbox_open = re.match(r'^[-*]\s+\[\s?\]\s+(.+)$', item_line)
                if checkbox_done:
                    items.append(f"<li>\u2611 {_inline_format(checkbox_done.group(1))}</li>")
                elif checkbox_open:
                    items.append(f"<li>\u2610 {_inline_format(checkbox_open.group(1))}</li>")
                else:
                    item_text = re.sub(r'^[-*]\s+', '', item_line)
                    items.append(f"<li>{_inline_format(item_text)}</li>")
                i += 1
            html_parts.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Blank lines \u2014 skip
        if not line.strip():
            i += 1
            continue

        # Regular text \u2192 paragraph
        html_parts.append(f"<p>{_inline_format(line)}</p>")
        i += 1

    return "\n".join(html_parts)


def _inline_format(text: str) -> str:
    """Apply inline markdown formatting (bold, italic, code)."""
    text = html.escape(text, quote=False)
    # Bold must come before italic to handle ** vs *
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
    text = re.sub(r'`(.+?)`', r'<code>\1</code>', text)
    return text

class ConfluenceClient:
    """Minimal Confluence API client for user validation and page retrieval."""

    def __init__(
        self,
        base_url: str,
        access_token: str,
        auth_type: str = "oauth",
        timeout: int = 30,
        cloud_id: Optional[str] = None,
    ):
        self.base_url = normalize_confluence_base_url(base_url)
        self.cloud_id = cloud_id
        self.auth_type = auth_type
        # V1 API base (for Data Center/Server or classic scopes)
        self.api_base = (
            build_confluence_oauth_api_base(cloud_id)
            if auth_type == "oauth" and cloud_id
            else build_confluence_api_base(self.base_url)
        )
        # V2 API base (for granular OAuth scopes)
        self.api_v2_base = (
            build_confluence_oauth_api_v2_base(cloud_id)
            if auth_type == "oauth" and cloud_id
            else None
        )
        self.access_token = access_token
        self.timeout = timeout
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        if auth_type not in {"oauth", "pat"}:
            logger.warning(
                "Unknown Confluence auth_type=%s; defaulting to Bearer token.",
                auth_type,
            )

    def _request(
        self, method: str, path: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        url = f"{self.api_base}{path}"
        try:
            response = connector_request(
                method,
                url,
                headers=self.headers,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            logger.error("Confluence API request failed: %s %s (%s)", method, path, type(exc).__name__)
            raise

    def _request_v2(
        self, method: str, path: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Make a request to the v2 API (for granular OAuth scopes)."""
        if not self.api_v2_base:
            raise ValueError("V2 API requires OAuth with cloud_id")
        url = f"{self.api_v2_base}{path}"
        try:
            response = connector_request(
                method,
                url,
                headers=self.headers,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            logger.error(
                "Confluence v2 API request failed: %s %s (%s)", method, path, type(exc).__name__
            )
            raise

    def _request_post(
        self, path: str, json_body: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Make a POST request with JSON body to the v1 API."""
        url = f"{self.api_base}{path}"
        headers = {**self.headers, "Content-Type": "application/json"}
        try:
            response = connector_request("POST",
                url,
                headers=headers,
                json=json_body,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            logger.error("Confluence API POST failed at path %s: %s", path, type(exc).__name__)
            raise

    def get_current_user(self) -> Dict[str, Any]:
        """Validate credentials by checking access to the API.

        With granular scopes, we validate by listing spaces (read:space:confluence)
        since the Confluence /users/current endpoint requires different permissions.
        """
        if self.api_v2_base:
            # Use spaces endpoint for validation - we have read:space:confluence
            spaces_result = self.list_spaces(limit=1)
            return {
                "type": "oauth_validated",
                "displayName": "Confluence User",
                "spaces_accessible": len(spaces_result.get("results", [])) > 0,
            }
        # Fall back to v1 for Data Center/Server or classic scopes
        return self._request("GET", "/user/current")

    def get_page(self, page_id: str, expand: str = DEFAULT_EXPAND) -> Dict[str, Any]:
        """Fetch a page. A URL is reduced to its id. A pages 404 tries blog posts."""
        resolved = parse_confluence_page_id(page_id) or str(page_id or "").strip()
        if not resolved:
            raise ValueError("Confluence page id is required")
        params = {"expand": expand} if expand else None
        if self.api_v2_base:
            try:
                return self._request_v2(
                    "GET", f"/pages/{resolved}", params={"body-format": "storage"}
                )
            except requests.HTTPError as exc:
                # v2 /pages is pages only. Blog posts are /blogposts, inside the OAuth scopes.
                status = exc.response.status_code if exc.response is not None else None
                if status != 404:
                    raise
            return self._request_v2(
                "GET", f"/blogposts/{resolved}", params={"body-format": "storage"}
            )
        return self._request("GET", f"/content/{resolved}", params=params)

    def search_content(
        self,
        cql: str,
        limit: int = 25,
        expand: str = "version,space,metadata.labels",
        excerpt: bool = True,
    ) -> Dict[str, Any]:
        """Search Confluence content using CQL (v1 API only — no v2 equivalent).

        Args:
            cql: Confluence Query Language expression.
            limit: Maximum results to return (max 25 when expanding body).
            expand: Comma-separated v1 expand fields.
            excerpt: If True, include ``excerpt`` in the expansion.

        Returns:
            Raw JSON response with ``results``, ``start``, ``limit``, ``size``,
            and ``_links`` keys.
        """
        params: Dict[str, Any] = {"cql": cql, "limit": limit}
        if expand:
            full_expand = f"{expand},excerpt" if excerpt else expand
            params["expand"] = full_expand
        return self._request("GET", "/content/search", params=params)

    def list_spaces(self, limit: int = 10) -> Dict[str, Any]:
        """List Confluence spaces."""
        if self.api_v2_base:
            return self._request_v2("GET", "/spaces", params={"limit": limit})
        return self._request("GET", "/space", params={"limit": limit})

    def create_page(
        self,
        space_key: str,
        title: str,
        content_html: str,
        parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a Confluence page using the v1 REST API.

        Uses ``/rest/api/content`` (v1) which works for both Cloud and
        Data Center, regardless of OAuth or PAT auth type.

        Args:
            space_key: The Confluence space key (e.g. ``ENG``).
            title: Page title.
            content_html: Page body in Confluence storage format (XHTML).
            parent_id: Optional parent page ID to nest under.

        Returns:
            Dict with ``id`` and ``url`` keys for the created page,
            plus ``_raw`` containing the full API response.
        """
        body: Dict[str, Any] = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {
                "storage": {
                    "value": content_html,
                    "representation": "storage",
                }
            },
        }
        if parent_id:
            body["ancestors"] = [{"id": parent_id}]

        result = self._request_post("/content", body)

        # Extract page URL from response
        page_id = result.get("id", "")
        web_link = ""
        links = result.get("_links", {})
        if "webui" in links:
            base = links.get("base", self.base_url)
            web_link = f"{base}{links['webui']}"

        logger.info("Created Confluence page")
        return {"id": page_id, "url": web_link, "_raw": result}
