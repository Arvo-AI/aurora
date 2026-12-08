"""HTTPX transport for a connector bound to one configured origin."""
from utils.web.outbound import allowed_private_host, checked_address, origin


def connector_http_client(base_url, **kwargs):
    import httpx
    from requests.exceptions import InvalidURL

    expected = origin(base_url)

    class CheckedTransport(httpx.HTTPTransport):
        def handle_request(self, request):
            try:
                destination = origin(str(request.url))
                if destination != expected:
                    raise InvalidURL("Connector changed origin")
                _, host, port = destination
                address = checked_address(host, port, private=allowed_private_host(host))
            except (InvalidURL, ValueError) as exc:
                raise httpx.ConnectError("Connector destination is unavailable", request=request) from exc
            pinned = httpx.Request(request.method, request.url.copy_with(host=address),
                                   headers=request.headers, stream=request.stream,
                                   extensions={**request.extensions, "sni_hostname": host})
            return super().handle_request(pinned)

    transport = CheckedTransport(trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))
    return httpx.Client(transport=transport, trust_env=False, **kwargs)
