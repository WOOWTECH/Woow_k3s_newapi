"""HTTP transport for the private LiteLLM bridge.

Deploy on the isolated network, behind the relay that overwrites
X-Token-Plan-Request-Id. The caller is identified by the namespace
NetworkPolicy, which admits only the relay pods by label, and by the channel
bearer. Pod addresses are not pinned: a recreated relay pod gets a new IP.

The listener cannot see the NetworkPolicy. It refuses, with 403 "peer", every
source that cannot be a pod: anything outside the cluster pod network and the
node addresses inside it. k3s NetworkPolicy admits traffic from the bridge's
own node (kubelet probes arrive from its cni0 gateway, x.y.N.1), so a
hostNetwork process on that node would otherwise face the bearer alone.

The dispatcher owns upstream deadlines, durable admission and replay
protection across listener restarts. The listener never retries dispatch and
retains request IDs for its own lifetime.
"""

import hmac
import json
import re
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from ipaddress import IPv4Address, IPv4Network
from socketserver import TCPServer

from token_plan_direct_contract import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    AdapterError,
    PreparedRequest,
    prepare_request,
)

PATH = "/v1/chat/completions"
REQUEST_ID_HEADER = "X-Token-Plan-Request-Id"
# k3s cluster-cidr: every pod address, never a Service or external one.
POD_NETWORK = "10.42.0.0/16"
# Each node owns a /24 of POD_NETWORK. Host-local IPAM never gives a pod the
# .0 (flannel.1 of that node: its host traffic to remote pods), the .1 (cni0
# gateway: its host traffic to local pods, kubelet probes, hostNetwork pods)
# or the .255 (broadcast) address. Those are node sources, never a relay pod.
_NODE_OCTETS = frozenset((0, 1, 255))
IO_TIMEOUT = 5
_HEADER_CAP = 8192
_REQUEST_LINE = re.compile(rb"[A-Z]+ [!-~]+ HTTP/1\.[01]\r\n")
_HEADER_LINE = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[\t -~]*\r\n")
_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9._~-]{24,256}")
_JSON_MEDIA = re.compile(
    r'application/json(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?',
    re.IGNORECASE | re.ASCII,
)


class _Rejected(Exception):
    pass


def pod_source(address: IPv4Address) -> bool:
    """True only for an address a pod can hold: inside the pod network and not
    a node's own .0, .1 or .255 address."""
    return (
        type(address) is IPv4Address
        and address in IPv4Network(POD_NETWORK)
        and address.packed[3] not in _NODE_OCTETS
    )


def verify_node_gateway(route_table: str) -> IPv4Address:
    """Fail closed unless this pod's one default gateway is a refused node source.

    route_table is /proc/net/route of the serving pod. Its default gateway is
    the cni0 address its node uses for local host traffic and probes; the
    listener must refuse it. Any other layout means the /24 assumption behind
    pod_source does not hold here, so nothing is served.
    """
    try:
        if type(route_table) is not str:
            raise ValueError
        lines = route_table.splitlines()
        if not lines or lines[0].split()[:3] != ["Iface", "Destination", "Gateway"]:
            raise ValueError
        defaults = []
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < 8:
                raise ValueError
            if fields[1] == "00000000" and fields[7] == "00000000":
                defaults.append(fields)
        if len(defaults) != 1:
            raise ValueError
        gateway = defaults[0][2]
        if not re.fullmatch(r"[0-9A-F]{8}", gateway):
            raise ValueError
        # /proc/net/route stores the address in host (little-endian) order.
        address = IPv4Address(bytes.fromhex(gateway)[::-1])
        if (
            address not in IPv4Network(POD_NETWORK)
            or address.packed[3] != 1
            or pod_source(address)
        ):
            raise ValueError
    except ValueError:
        raise ValueError("unverified node gateway") from None
    return address


class _StagingServer(HTTPServer):
    def server_bind(self):
        # Numeric bind without HTTPServer's reverse hostname lookup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass


def make_server(
    sources: str,
    channel_token: str,
    dispatch: Callable[[str, PreparedRequest], dict],
    port: int = 8080,
) -> HTTPServer:
    """Bind the single-threaded staging listener. The caller serves and closes it.

    sources must be exactly the pod network. Any narrower range would pin pod
    addresses again; any wider one would admit external sources. Node
    addresses inside it are refused per request (pod_source).
    """
    try:
        if type(sources) is not str:
            raise ValueError
        network = IPv4Network(sources, strict=True)
        if network != IPv4Network(POD_NETWORK) or sources != POD_NETWORK:
            raise ValueError
    except ValueError:
        raise ValueError("invalid staging sources") from None
    if type(channel_token) is not str or not _TOKEN.fullmatch(channel_token):
        raise ValueError("invalid staging channel token")
    if not callable(dispatch) or type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("invalid staging listener configuration")

    expected_auth = "Bearer " + channel_token
    dispatched = set()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            self.request.settimeout(IO_TIMEOUT)
            super().setup()

        def log_message(self, *_args):
            pass

        def send_error(self, code, message=None, explain=None):
            if code == 501:
                self._reject(405, "method")
            else:
                self._reject(400, "headers")

        def handle_expect_100(self):
            self._reject(400, "headers")
            return False

        def parse_request(self):
            # Bound and validate the raw framing before the email-style parser,
            # which otherwise accepts folded headers and bare LF.
            self.command = None
            self.request_version = "HTTP/1.0"
            if not _REQUEST_LINE.fullmatch(self.raw_requestline):
                self._reject(400, "headers")
                return False
            stream = self.rfile
            remaining = _HEADER_CAP - len(self.raw_requestline)
            headers = bytearray()
            while remaining > 0:
                line = stream.readline(remaining + 1)
                if not line or len(line) > remaining:
                    break
                remaining -= len(line)
                headers.extend(line)
                if line == b"\r\n":
                    self.rfile = BytesIO(headers)
                    try:
                        return super().parse_request()
                    finally:
                        self.rfile = stream
                if not _HEADER_LINE.fullmatch(line):
                    break
            self._reject(400, "headers")
            return False

        def _response(self, status, payload):
            self.close_connection = True
            try:
                self.send_response_only(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                if status == 405:
                    self.send_header("Allow", "POST")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
            except OSError:
                pass

        def _reject(self, status, code):
            payload = json.dumps({"error": {"code": code}}, separators=(",", ":"))
            self._response(status, payload.encode("ascii"))

        def _one(self, header, status, reason):
            values = self.headers.get_all(header, [])
            if len(values) != 1:
                raise _Rejected(status, reason)
            return values[0]

        def _inputs(self):
            if self.raw_requestline.split(b" ")[1] != PATH.encode("ascii"):
                raise _Rejected(404, "route")
            try:
                if type(self.client_address[0]) is not str:
                    raise ValueError
                source = IPv4Address(self.client_address[0])
            except ValueError:
                raise _Rejected(403, "peer") from None
            if not pod_source(source):
                raise _Rejected(403, "peer")
            hosts = self.headers.get_all("Host", [])
            if (
                self.headers.defects
                or len(hosts) > 1
                or (self.request_version == "HTTP/1.1" and not hosts)
                or any(not re.fullmatch(r"[!-+\x2d-~]+", host) for host in hosts)
                or any(
                    name in self.headers
                    for name in ("Transfer-Encoding", "Trailer", "Expect")
                )
            ):
                raise _Rejected(400, "headers")
            auth = self._one("Authorization", 401, "authorization")
            if not hmac.compare_digest(auth, expected_auth):
                raise _Rejected(401, "authorization")
            request_id = self._one(REQUEST_ID_HEADER, 403, "request_id")
            if not _ID.fullmatch(request_id):
                raise _Rejected(403, "request_id")
            if self.headers.get_all("Content-Encoding", []) not in ([], ["identity"]):
                raise _Rejected(415, "content_type")
            media = self._one("Content-Type", 415, "content_type")
            if not _JSON_MEDIA.fullmatch(media):
                raise _Rejected(415, "content_type")
            length = self._one("Content-Length", 400, "headers")
            if not re.fullmatch(r"[1-9][0-9]*", length):
                raise _Rejected(400, "headers")
            if (
                len(length) > len(str(MAX_REQUEST_BYTES))
                or int(length) > MAX_REQUEST_BYTES
            ):
                raise _Rejected(413, "body_size")
            if request_id in dispatched:
                raise _Rejected(409, "duplicate")
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise _Rejected(400, "request")
            return request_id, prepare_request(raw)

        def do_POST(self):
            try:
                request_id, prepared = self._inputs()
            except _Rejected as error:
                self._reject(*error.args)
                return
            except TimeoutError:
                self._reject(408, "timeout")
                return
            except (OSError, AdapterError):
                self._reject(400, "request")
                return

            dispatched.add(request_id)
            try:
                reply = dispatch(request_id, prepared)
                if type(reply) is not dict:
                    raise ValueError
                payload = json.dumps(
                    reply, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
            except Exception:  # noqa: BLE001 - dispatcher errors may include protected data.
                self._reject(502, "dispatch_failed")
                return
            if len(payload) > MAX_RESPONSE_BYTES:
                self._reject(502, "dispatch_failed")
                return
            self._response(200, payload)

    return _StagingServer(("0.0.0.0", port), Handler)
