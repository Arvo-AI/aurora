"""HTTPX transport for a connector bound to one configured origin."""
from utils.web.outbound import allowed_private_host, checked_address, environment_proxy, origin


def connector_http_client(base_url, **kwargs):
    import httpx
    from requests.exceptions import InvalidURL

    expected = origin(base_url)
    if environment_proxy(base_url):
        return httpx.Client(**kwargs)  # through the operator's proxy, as before

    class CheckedTransport(httpx.HTTPTransport):
        def handle_request(self, request):
            try:
                destination = origin(str(request.url))
                if destination != expected:
                    raise InvalidURL("Connector changed origin")
                _, host, port = destination
                allowed = allowed_private_host(host)
                address = checked_address(host, port, private=allowed, shared=allowed)
            except (InvalidURL, ValueError) as exc:
                raise httpx.ConnectError("Connector destination is unavailable", request=request) from exc
            pinned = httpx.Request(request.method, request.url.copy_with(host=address),
                                   headers=request.headers, stream=request.stream,
                                   extensions={**request.extensions, "sni_hostname": host})
            return super().handle_request(pinned)

    # The container's CA bundle applies as before; this direct connection is checked.
    transport = CheckedTransport(limits=httpx.Limits(max_keepalive_connections=0))
    return httpx.Client(transport=transport, **kwargs)
