"""Validate and pin outbound connections for user-supplied chat endpoints."""
import socket
from ipaddress import IPv6Address, ip_address, ip_network

import httpx

PUBLIC_IPV6 = ip_network("2000::/3")


def is_public(address):
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, IPv6Address):
        return address in PUBLIC_IPV6 and not (address.sixtofour or address.teredo or address.scope_id)
    return True


def normalize_endpoint(value):
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 or char in "?#\\" for char in value):
        raise ValueError("API 地址不能包含查询参数、片段或空白")
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("请输入有效的 HTTPS API 地址") from None
    if url.scheme != "https" or not url.host or url.userinfo or url.port not in (None, 443):
        raise ValueError("个人模型需要使用标准 HTTPS 端口的公网 API 地址")
    host = url.host.removesuffix(".")
    if host == "localhost" or host.endswith(".localhost") or ("." not in host and ":" not in host):
        raise ValueError("请填写公网 API 域名或地址")
    try:
        address = ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public(address):
            raise ValueError("个人模型的 API 地址必须是公网地址")
    if b"@" in url.netloc:
        raise ValueError("请在密钥字段填写 API 凭据")
    return str(url).rstrip("/").removesuffix("/chat/completions").rstrip("/")


def pin_endpoint(value, attempt):
    url = httpx.URL(value)
    host = url.raw_host.decode("ascii")
    addresses = list(dict.fromkeys(ip_address(item[4][0]) for item in
                                   socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))
    if not addresses or not all(is_public(address) for address in addresses):
        raise ValueError("个人模型只允许连接公网地址")
    address = addresses[attempt % len(addresses)]
    # The socket connects directly to the validated address. Preserve routing
    # and certificate verification against the user's original hostname.
    return url.copy_with(host=str(address)), url.netloc.decode("ascii"), host.removesuffix(".")
