import httpx

from astrbot.api import logger


async def download_image(
    client: httpx.AsyncClient, url: str, max_bytes: int = 5 * 1024 * 1024
) -> bytes | None:
    """Stream a card image without taking ownership of the plugin client.

    Args:
        client: The SFM connection pool.
        url: The remote image URL.
        max_bytes: Upper bound on both advertised and decoded payload size.

    Returns:
        Image bytes, or None for an unavailable or rejected response.
    """
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                return None
            content_type = response.headers.get("content-type", "").lower()
            if content_type and not content_type.startswith("image/"):
                return None
            if int(response.headers.get("content-length") or 0) > max_bytes:
                return None
            data = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(data) + len(chunk) > max_bytes:
                    return None
                data.extend(chunk)
            return bytes(data) if data else None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.debug(f"[steam-monitor] image download failed: {type(exc).__name__}")
        return None
