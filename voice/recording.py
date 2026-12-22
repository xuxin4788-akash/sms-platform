"""Bounded same-origin relay for authorized Infinity recordings."""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import urllib3
from flask import Response, jsonify, request

LIMIT = 50 * 1024 * 1024
TYPES = {'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'ogg': 'audio/ogg',
         'm4a': 'audio/mp4', 'aac': 'audio/aac', 'webm': 'audio/webm'}
PRIVATE = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


def _connect(url):
    parts = urlsplit(url)
    host = parts.hostname
    if (parts.scheme not in ('http', 'https') or not host or parts.username is not None
            or '\\' in url or '%' in host or re.search(r'[\x00-\x20\x7f]', url)):
        raise ValueError
    secure = parts.scheme == 'https'
    port = parts.port or (443 if secure else 80)
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError
    for info in addresses:
        ip = ipaddress.ip_address(info[4][0])
        # Also exclude the Azure platform address and IPv6 transition ranges.
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or str(ip) == '168.63.129.16' or
                (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local))):
            raise ValueError
    # Pin the connection to the checked address, preserving TLS identity and Host.
    addr = addresses[0][4][0]
    if secure:
        pool = urllib3.HTTPSConnectionPool(addr, port, server_hostname=host,
                                          assert_hostname=host, cert_reqs='CERT_REQUIRED')
    else:
        pool = urllib3.HTTPConnectionPool(addr, port)
    return parts, pool


def _headers(upstream, path, partial):
    h = upstream.headers
    if h.get('Content-Encoding', 'identity').lower() != 'identity':
        raise ValueError
    mime = h.get('Content-Type', '').partition(';')[0].strip().lower()
    if mime in ('', 'application/octet-stream', 'binary/octet-stream'):
        mime = TYPES.get(path.rsplit('.', 1)[-1].lower(), 'audio/mpeg')
    if not re.fullmatch(r'audio/[a-z0-9.+_-]+', mime):
        raise ValueError
    out = dict(PRIVATE)
    out['Content-Type'] = mime
    length = h.get('Content-Length')
    if length is not None:
        if not length.isdecimal() or not 0 < int(length) <= LIMIT:
            raise ValueError
        out['Content-Length'] = length
    if upstream.status == 206:
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', h.get('Content-Range', ''))
        if not partial or not match:
            raise ValueError
        start, end, total = map(int, match.groups())
        if not start <= end < total <= LIMIT or (length and int(length) != end-start+1):
            raise ValueError
        out['Content-Range'] = match[0]
        out['Content-Length'] = str(end-start+1)
    elif upstream.status != 200:
        raise ValueError
    if upstream.status == 206 or h.get('Accept-Ranges') == 'bytes':
        out['Accept-Ranges'] = 'bytes'
    if request.args.get('download') == '1':
        ext = next((k for k, v in TYPES.items() if v == mime), 'wav' if 'wav' in mime else 'mp3')
        out['Content-Disposition'] = f'attachment; filename="recording.{ext}"'
    return out


def recording_response(resolve, cfg, record, **metadata):
    pool = upstream = None

    def close():
        nonlocal upstream, pool
        if upstream is not None:
            upstream.close()
            upstream = None
        if pool is not None:
            pool.close()
            pool = None

    try:
        url, error = resolve(cfg, record)
        if error or not url:
            raise ValueError
        if request.args.get('stream') != '1':
            return jsonify(url=url, **metadata), 200, PRIVATE
        partial = request.headers.get('Range')
        if partial and not re.fullmatch(r'bytes=(?:[0-9]+-[0-9]*|-[0-9]+)', partial):
            return jsonify(error='Rango no válido'), 416, PRIVATE
        parts, pool = _connect(url)
        headers = {'Host': parts.netloc, 'Accept-Encoding': 'identity'}
        if partial:
            headers['Range'] = partial
        path = (parts.path or '/') + ('?' + parts.query if parts.query else '')
        upstream = pool.urlopen('GET', path, headers=headers, redirect=False, retries=False,
                                preload_content=False, timeout=urllib3.Timeout(connect=4, read=12))
        out = _headers(upstream, parts.path, partial)
        chunks = upstream.stream(65536, decode_content=False)
        first = next(chunks)
        limit = int(out.get('Content-Length', LIMIT))
        if not first or len(first) > limit:
            raise ValueError

        def body():
            remaining = limit - len(first)
            try:
                yield first
                for chunk in chunks:
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError
                    yield chunk
                if remaining and 'Content-Length' in out:
                    raise ValueError
            except Exception:
                # Headers already sent. Abort without logging a signed URL.
                raise RuntimeError('Recording transfer interrupted') from None
            finally:
                close()

        response = Response(body(), status=upstream.status, headers=out)
        response.call_on_close(close)
        return response
    except Exception:
        close()
        return jsonify(error='No se pudo cargar la grabación'), 502, PRIVATE
