"""Access list: who may call the API.

The file (default /data/config/access.txt) has one entry per line; `#` starts
a comment:

    token  3f9c0d…           # TogetherTunes
    allow  192.168.1.0/24    # home LAN: no token needed
    allow  2001:db8::/32
    proxy  172.18.0.2        # reverse proxy: trust its X-Forwarded-For
    proxy  *                 # or: trust X-Forwarded-For from any peer

- A caller whose IP is inside an `allow` range needs no token.
- Everyone else must send one of the `token`s (or API_TOKEN from the env),
  as `Authorization: Bearer <token>` or `?token=<token>`.
- The caller's IP is the TCP peer address. X-Forwarded-For is only used when
  the peer is a listed `proxy`; then the rightmost address in it that is not
  itself a proxy is taken as the caller (so a client can't spoof it).
- `proxy *` trusts X-Forwarded-For from any peer. Only safe when nothing but
  your reverse proxy can reach the port, e.g. `-p 127.0.0.1:8080:8080`;
  otherwise anyone can claim an allowed IP.
- If no tokens and no allow ranges are configured at all, the API is open
  (the behaviour of an empty API_TOKEN before access lists existed).

The file is re-read automatically when it changes. Token values are never
logged.
"""

import hmac
import ipaddress
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("uvicorn.error")

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_ip(s: str) -> Address | None:
    try:
        ip = ipaddress.ip_address(s.strip().strip("[]"))
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


@dataclass
class Rules:
    tokens: list[str] = field(default_factory=list)
    allow: list[Network] = field(default_factory=list)
    proxies: list[Network] = field(default_factory=list)
    any_proxy: bool = False   # `proxy *`
    unreadable: bool = False  # the file exists but couldn't be read: fail closed

    @property
    def open(self) -> bool:
        return not self.tokens and not self.allow and not self.unreadable


def parse(text: str, source: str = "access list") -> Rules:
    rules = Rules()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        kind, args = parts[0].lower(), parts[1:]
        if len(args) != 1:
            log.warning("%s line %d: expected '<token|allow|proxy> <value>'; ignored", source, n)
            continue
        value = args[0]
        if kind == "token":
            rules.tokens.append(value)
        elif kind == "proxy" and value == "*":
            rules.any_proxy = True
        elif kind in ("allow", "proxy"):
            try:
                net = ipaddress.ip_network(value, strict=False)
            except ValueError:
                log.warning("%s line %d: %r is not an IP address or CIDR range; ignored",
                            source, n, value)
                continue
            (rules.allow if kind == "allow" else rules.proxies).append(net)
        else:
            log.warning("%s line %d: unknown entry type %r; ignored", source, n, parts[0])
    return rules


def _in(ip: Address | None, nets: list[Network]) -> bool:
    return ip is not None and any(ip.version == net.version and ip in net for net in nets)


class AccessList:
    def __init__(self, path: Path, env_token: str = ""):
        self.path = path
        self.env_token = env_token
        self._sig: tuple | None = None
        self._rules = Rules()
        self.reload(force=True)

    def reload(self, force: bool = False) -> Rules:
        try:
            st = self.path.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except FileNotFoundError:
            sig = None
        if force or sig != self._sig:
            self._sig = sig
            try:
                rules = parse(self.path.read_text(), str(self.path)) if sig else Rules()
            except (OSError, UnicodeDecodeError) as e:
                log.error("access: can't read %s (%s); only API_TOKEN is accepted until "
                          "it is fixed", self.path, type(e).__name__)
                rules = Rules(unreadable=True)
            if self.env_token:
                rules.tokens.append(self.env_token)
            self._rules = rules
            log.info("access: %d token(s), %d allowed range(s), %s%s",
                     len(rules.tokens), len(rules.allow),
                     "X-Forwarded-For trusted from any peer (proxy *)" if rules.any_proxy
                     else f"{len(rules.proxies)} trusted prox"
                          f"{'y' if len(rules.proxies) == 1 else 'ies'}",
                     " (no tokens or ranges configured: API is open)" if rules.open else "")
        return self._rules

    def client_ip(self, peer: str | None, forwarded_for: str | None) -> Address | None:
        rules = self.reload()
        ip = parse_ip(peer or "")
        if not forwarded_for or not (rules.any_proxy or _in(ip, rules.proxies)):
            return ip
        # Walk X-Forwarded-For from the right (closest hop first), skipping our
        # own proxies; the first address that isn't one is the client.
        for hop in reversed([h for h in forwarded_for.split(",") if h.strip()]):
            hop_ip = parse_ip(hop)
            if hop_ip is None:
                return ip  # malformed header: fall back to the proxy itself
            if not _in(hop_ip, rules.proxies):
                return hop_ip
        return ip

    def allows(self, ip: Address | None, token: str | None) -> bool:
        rules = self.reload()
        if rules.open or _in(ip, rules.allow):
            return True
        if not token:
            return False
        # Compare against every token so timing doesn't reveal which matched.
        ok = False
        for t in rules.tokens:
            ok |= hmac.compare_digest(t.encode(), token.encode())
        return ok


def from_env() -> AccessList:
    path = Path(os.environ.get("ACCESS_FILE")
                or Path(os.environ.get("DATA_DIR", "/data")) / "config" / "access.txt")
    return AccessList(path, os.environ.get("API_TOKEN", ""))
