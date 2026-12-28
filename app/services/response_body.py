"""Bounded raw-body reader for untrusted HTTP responses.

``response.aiter_bytes()`` decodes ``Content-Encoding`` through httpx
``MultiDecoder``, which calls ``zlib.decompress`` without a size limit. A
stacked-gzip response from a tenant-controlled target can therefore expand
without bound on the event loop. Read previews as raw bytes through this
helper instead, with a hard byte limit.
"""

import httpx

DEFAULT_RAW_SNIPPET_LIMIT = 4096


async def read_raw_limited(
    response: httpx.Response,
    limit: int = DEFAULT_RAW_SNIPPET_LIMIT,
) -> bytes:
    """Read at most ``limit`` raw bytes of ``response`` without decoding.

    Args:
        response: An httpx response, streamed or fully loaded.
        limit: Maximum number of raw bytes to return.

    Returns:
        The raw response bytes, truncated to ``limit``.
    """
    # A loaded response (for example a test double built with content=)
    # cannot be streamed again, so slice its buffered bytes.
    if hasattr(response, "_content"):
        return bytes((response.content or b"")[:limit])
    buffer = bytearray()
    async for chunk in response.aiter_raw():
        buffer.extend(chunk)
        if len(buffer) >= limit:
            break
    return bytes(buffer[:limit])
