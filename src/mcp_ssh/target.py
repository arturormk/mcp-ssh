"""Parsing of the one SSH account a session is bound to."""

import ipaddress
import re
from dataclasses import dataclass

_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")


class TargetError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    user: str
    ip: str
    port: int = 22

    def __str__(self) -> str:
        host = f"[{self.ip}]" if ":" in self.ip else self.ip
        return f"{self.user}@{host}:{self.port}"


def parse_target(text: str, port: int = 22) -> Target:
    """Parse USER@IPV4 or USER@[IPV6]. Host names are refused: they can be re-pointed."""
    user, at, host = text.partition("@")
    if not at:
        raise TargetError("target must have the form USER@IP")
    if not _USER.fullmatch(user):
        raise TargetError("invalid user name")
    if user.lower() == "root":
        raise TargetError("logging in as root is not supported; use an ordinary account")

    bracketed = host.startswith("[") and host.endswith("]")
    try:
        ip = ipaddress.IPv6Address(host[1:-1]) if bracketed else ipaddress.IPv4Address(host)
    except ValueError:
        raise TargetError(
            "host must be a literal IPv4 address or a bracketed IPv6 address "
            "(no host names; use --port for the port)"
        ) from None
    if getattr(ip, "scope_id", None):
        raise TargetError("IPv6 zone identifiers are not supported")
    if ip.is_unspecified or ip.is_multicast:
        raise TargetError("host must be a single machine's address")
    if not 1 <= port <= 65535:
        raise TargetError("SSH port must be between 1 and 65535")
    return Target(user, str(ip), port)
