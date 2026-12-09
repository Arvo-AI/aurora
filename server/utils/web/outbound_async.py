"""HTTPX transport for MCP and address-pinned public page fetches for the crawler."""
import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urljoin, urlsplit, urlunsplit

from utils.web.outbound import allow_private_targets, checked_address, environment_proxy, origin


def mcp_http_client(*, endpoint=None, **kwargs):
    import httpx
    from connectors.mcp_connector.net import allow_private_targets as mcp_private_targets

    if endpoint and environment_proxy(endpoint):
        return httpx.AsyncClient(**kwargs)  # through the operator's proxy, as before

    class PinnedTransport(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            url = str(request.url)
            _, host, port = origin(url)
            if endpoint and origin(endpoint) != origin(url):
                raise ValueError("MCP transport redirected outside its configured origin")
            allowed = mcp_private_targets()
            address = await asyncio.to_thread(checked_address, host, port, private=allowed, shared=allowed)
            pinned = httpx.Request(request.method, request.url.copy_with(host=address), headers=request.headers,
                                   stream=request.stream, extensions={**request.extensions, "sni_hostname": host})
            return await super().handle_async_request(pinned)

    # Keep TLS connections scoped to a single host even when multiple domains share an IP.
    transport = PinnedTransport(limits=httpx.Limits(max_keepalive_connections=0))
    return httpx.AsyncClient(transport=transport, **kwargs)


@asynccontextmanager
async def public_page(session, url, **kwargs):
    for _ in range(6):
        scheme, host, port = origin(url)
        allowed = allow_private_targets()
        address = await asyncio.to_thread(checked_address, host, port, private=allowed, shared=allowed)
        parsed = urlsplit(url)
        authority = f"[{address}]" if ":" in address else address
        pinned = urlunsplit((scheme, f"{authority}:{port}", parsed.path, parsed.query, ""))
        async with session.get(pinned, headers={"Host": parsed.netloc.rpartition("@")[2]}, server_hostname=host,
                               allow_redirects=False, **kwargs) as response:
            if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                url = urljoin(url, response.headers["Location"])
                continue
            yield response
            return
    raise ValueError("Too many page redirects")
