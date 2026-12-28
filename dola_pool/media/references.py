"""公网参考素材下载与安全校验（当前先支持图片）。"""
import asyncio
import base64
import ipaddress
import logging
import socket
import tempfile
import time
import uuid
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
from PIL import Image
from yarl import URL

import config

_ALLOWED_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
_DATA_URL_RE = "data:image/"
_DNS_RETRY_DELAYS = (0.2, 0.5)
_log = logging.getLogger(__name__)


def _image_size_error() -> ValueError:
    limit = config.REFERENCE_IMAGE_MAX_BYTES
    return ValueError(f"参考图片超过单文件大小限制：每张最多 {limit / (1024 * 1024):g} MiB（{limit:,} 字节）")


def _is_data_image(url: str) -> bool:
    return isinstance(url, str) and url.startswith(_DATA_URL_RE) and ";base64," in url


def _local_reference_path(path: str) -> Path | None:
    """本服务的参考图路径，包括已清理的文件；兼容 Windows 盘符。"""
    if not isinstance(path, str) or not path or "://" in path:
        return None
    try:
        resolved = Path(path).resolve()
        resolved.relative_to(Path(config.REFERENCE_FILE_DIR).resolve())
    except (OSError, ValueError):
        return None
    return resolved


def is_local_reference(path: str) -> bool:
    """本服务自己落盘的参考图——只认 REFERENCE_FILE_DIR 下的文件。"""
    resolved = _local_reference_path(path)
    return resolved is not None and resolved.is_file()


def materialize_data_urls(urls: list[str]) -> list[str]:
    """把 data: URL 参考图落盘，返回本地路径列表；其余 URL 原样返回。

    为什么必须落盘：客户端（画布）会把几 MB 的图片内联成 base64 传进来，如果直接塞进
    tasks.db 的 reference_images，库会被撑爆（实测 27 条任务 → 587MB，面板接口 MemoryError）。
    落盘后库里只存路径，出片走到 `download_reference_images` 时直接复用这些文件。
    """
    if not urls:
        return []
    root = Path(config.REFERENCE_FILE_DIR)
    root.mkdir(parents=True, exist_ok=True)
    out: list[str] = []
    total = 0
    for index, raw in enumerate(urls):
        if not _is_data_image(raw):
            out.append(raw)
            continue
        data, suffix = _decode_data_image(raw)
        total += len(data)
        if total > config.REFERENCE_TOTAL_MAX_BYTES:
            raise ValueError("参考图片总量超过限制")
        target = root / ("ref_%s_%d%s" % (uuid.uuid4().hex[:12], index, suffix))
        target.write_bytes(data)
        out.append(str(target))
    return out


def cleanup_local_references(paths: list[str]) -> None:
    """任务结束后删掉落盘的参考图（只删自己目录里的）。"""
    for raw in paths or []:
        if not is_local_reference(raw):
            continue
        try:
            Path(raw).unlink()
        except OSError:
            pass


def save_reference_thumbnails(paths: list[str], task_id: str) -> list[str]:
    """把参考图另存一份小缩略图，返回相对文件名列表（面板回看用）。

    为什么需要另存：任务终态会把原参考图清理掉（data: URL 落盘的文件 unlink、
    远程图所在临时目录 rmtree），但面板"参考图"要能回看历史任务，所以趁图还在时
    存一份缩略图到 THUMB_DIR，跟随任务保留期一起清。
    """
    count = config.REFERENCE_THUMB_COUNT
    if not paths or count <= 0:
        return []
    root = Path(config.THUMB_DIR)
    root.mkdir(parents=True, exist_ok=True)
    max_px = max(16, int(getattr(config, "REFERENCE_THUMB_MAX_PX", 160)))
    quality = min(95, max(30, int(getattr(config, "REFERENCE_THUMB_QUALITY", 80))))
    out: list[str] = []
    for index, raw in enumerate(paths[:count]):
        try:
            src = Path(str(raw))
            if not src.is_file():
                continue
            with Image.open(src) as img:
                thumb = img.convert("RGB")
                thumb.thumbnail((max_px, max_px))
                name = "%s_%d.jpg" % (task_id, index)
                thumb.save(root / name, "JPEG", quality=quality, optimize=True)
            out.append(name)
        except Exception:
            continue    # 缩略图失败不影响出片主流程
    return out


def thumb_file(name: str) -> Path | None:
    """把文件名解析到 THUMB_DIR 内（防目录穿越）；非法返回 None。"""
    if not name:
        return None
    root = Path(config.THUMB_DIR).resolve()
    candidate = (root / Path(str(name)).name).resolve()
    if candidate.parent != root:
        return None
    return candidate


def delete_reference_thumbnails(names: list[str]) -> int:
    """删除指定缩略图文件，返回删除数量。"""
    removed = 0
    for name in names or []:
        path = thumb_file(name)
        if not path:
            continue
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def sweep_stale_references(max_age_seconds: float = 86400) -> int:
    """启动时清一次残留（进程崩在生成中途时会留下文件）。"""
    root = Path(config.REFERENCE_FILE_DIR)
    if not root.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for item in root.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _decode_data_image(url: str) -> tuple[bytes, str]:
    """解码 data:image/xxx;base64,... 参考图；返回 (字节, 扩展名)。"""
    head, _, b64 = url.partition(",")
    try:
        data = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ValueError("参考图片 data URL base64 无效") from exc
    if len(data) > config.REFERENCE_IMAGE_MAX_BYTES:
        raise _image_size_error()
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
            fmt = image.format
    except Exception as exc:
        raise ValueError("参考文件不是有效图片") from exc
    suffix = _ALLOWED_IMAGE_FORMATS.get(fmt)
    if not suffix:
        raise ValueError("参考图片仅支持 JPEG、PNG、WEBP")
    return data, suffix


def _parse_reference_url(url: str) -> tuple[str, str | None]:
    """每条 URL 单独校验，返回规范化的引用与需要解析的域名。"""
    if not isinstance(url, str):
        raise ValueError("参考图片 URL 无效")
    if _is_data_image(url):
        _decode_data_image(url)
        return url, None
    if is_local_reference(url):
        # 本服务落盘的参考图（data: URL 物化出来的），直接复用文件
        return str(Path(url).resolve()), None
    if _local_reference_path(url) is not None:
        raise ValueError(f"参考图文件已丢失（任务重排或被清理）：{url}")
    if url.startswith(("refs/", "/")) and Path(config.REFERENCE_FILE_DIR).name in url:
        # 形如 refs/xxx.png 但文件不在了：多半是任务被重排/清理过，
        # 原来会报「只支持 http/https 公网 URL」，让人以为是格式问题，这里说清楚
        raise ValueError(f"参考图文件已丢失（任务重排或被清理）：{url}")
    if len(url) > 4096:
        raise ValueError("参考图片 URL 无效")
    # 和 aiohttp 使用相同的主机名（包括国际化域名的 ASCII 形式）。
    parsed = URL(url)
    host = parsed.raw_host
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError("参考图片只支持 http/https 公网 URL")
    if parsed.raw_user is not None or parsed.raw_password is not None:
        raise ValueError("参考图片 URL 不允许携带用户名或密码")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url, host
    _require_public([address])
    return url, None


def _require_public(addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> None:
    if not addresses or any(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
        for ip in addresses
    ):
        raise ValueError("参考图片 URL 指向内网或保留地址")


def awaitable_getaddrinfo(host: str) -> list[str]:
    """同步 DNS 解析封装；调用方在下载协程中通过 to_thread 调用。"""
    return [item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def _lookup_public_addresses(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    # 异步入口把整个查询（含短暂退避）放在工作线程。只重试解析，不重试安全校验。
    for attempt, delay in enumerate((0, *_DNS_RETRY_DELAYS), 1):
        if delay:
            time.sleep(delay)
        try:
            resolved = awaitable_getaddrinfo(host)
            if not resolved:
                raise socket.gaierror(socket.EAI_AGAIN, "empty DNS response")
            addresses = [ipaddress.ip_address(ip) for ip in dict.fromkeys(resolved)]
            break
        except OSError as exc:
            _log.warning("参考图 DNS 解析失败 host=%r attempt=%d error=%s errno=%s",
                         host, attempt, type(exc).__name__, exc.errno)
            if attempt > len(_DNS_RETRY_DELAYS):
                raise ValueError(f"无法解析参考图片域名: {host}") from exc
        except ValueError as exc:
            raise ValueError(f"无法解析参考图片域名: {host}") from exc
    _require_public(addresses)
    return addresses


def validate_public_url(url: str) -> str:
    url, host = _parse_reference_url(url)
    if host:
        _lookup_public_addresses(host)
    return url


class _ReferenceResolver(aiohttp.ThreadedResolver):
    """一次校验或下载独享。直连只使用本批已经检查过的地址，保留原 Host 和 TLS 域名。"""

    def __init__(self):
        super().__init__()
        self._addresses = {}

    async def check(self, host: str):
        if host not in self._addresses:
            self._addresses[host] = await asyncio.to_thread(_lookup_public_addresses, host)
        return self._addresses[host]

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        # 代理是本地配置的独立连接目标，允许由系统解析其内网地址。
        if host not in self._addresses and config.PROXY and host == URL(config.PROXY).raw_host:
            return await super().resolve(host, port, family)
        results = []
        for ip in await self.check(host):
            af = socket.AF_INET if ip.version == 4 else socket.AF_INET6
            if family in (socket.AF_UNSPEC, af):
                results.append(dict(hostname=host, host=str(ip), port=port, family=af,
                                    proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST))
        return results


async def _validate_url_async(url: str, resolver: _ReferenceResolver | None = None) -> str:
    url, host = _parse_reference_url(url)
    if host:
        await (resolver or _ReferenceResolver()).check(host)
    return url


async def validate_reference_urls(urls: list[str], *, resolver: _ReferenceResolver | None = None) -> list[str]:
    if len(urls) > config.REFERENCE_IMAGE_MAX_COUNT:
        raise ValueError(f"参考图片最多 {config.REFERENCE_IMAGE_MAX_COUNT} 张")
    resolver = resolver or _ReferenceResolver()
    normalized = []
    seen = set()
    for raw in urls:
        url = await _validate_url_async(raw, resolver)
        if url not in seen:
            normalized.append(url)
            seen.add(url)
    return normalized


async def _read_response_image(resp: aiohttp.ClientResponse) -> tuple[bytes, str]:
    content_length = resp.headers.get("Content-Length")
    if content_length and int(content_length) > config.REFERENCE_IMAGE_MAX_BYTES:
        raise _image_size_error()
    chunks = []
    total = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > config.REFERENCE_IMAGE_MAX_BYTES:
            raise _image_size_error()
        chunks.append(chunk)
    data = b"".join(chunks)
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
            fmt = image.format
    except Exception as exc:
        raise ValueError("参考文件不是有效图片") from exc
    if fmt not in _ALLOWED_IMAGE_FORMATS:
        raise ValueError("参考图片仅支持 JPEG、PNG、WEBP")
    return data, _ALLOWED_IMAGE_FORMATS[fmt]


async def download_one_image(session: aiohttp.ClientSession, url: str, dest: Path,
                             *, resolver: _ReferenceResolver | None = None) -> Path:
    resolver = resolver or _ReferenceResolver()
    url = await _validate_url_async(url, resolver)
    # 公网素材优先尝试代理；部分 CDN/图片站拒绝代理出口，再直连回退。
    proxies = []
    if config.PROXY:
        proxies.append(config.PROXY)
    proxies.append(None)
    last_error = None
    for proxy in proxies:
        current = url
        for _ in range(5):
            try:
                async with session.get(
                    current,
                    allow_redirects=False,
                    proxy=proxy,
                    timeout=aiohttp.ClientTimeout(total=config.REFERENCE_DOWNLOAD_TIMEOUT),
                    headers={"User-Agent": "dola-pool-reference-fetch/1.0"},
                ) as resp:
                    if 300 <= resp.status < 400 and resp.headers.get("Location"):
                        redirect = urljoin(current, resp.headers["Location"])
                    else:
                        if resp.status != 200:
                            raise ValueError(f"参考图片下载失败 HTTP {resp.status}")
                        data, suffix = await _read_response_image(resp)
                        path = dest.with_suffix(suffix)
                        path.write_bytes(data)
                        return path
            except Exception as exc:
                last_error = exc
                break
            # 校验失败不能靠切换代理绕过，也不能重新开始整轮 DNS 重试。
            current = await _validate_url_async(redirect, resolver)
    raise ValueError(str(last_error) if last_error else "参考图片下载失败")


async def download_reference_images(urls: list[str], task_id: str) -> tuple[Path | None, list[str]]:
    """下载图片到临时目录，返回 (目录, 本地路径列表)。调用方负责 cleanup。"""
    resolver = _ReferenceResolver()
    urls = await validate_reference_urls(urls, resolver=resolver)
    if not urls:
        return None, []
    if all(is_local_reference(u) for u in urls):
        # 全是本地落盘的参考图：不动它们（生命周期由 server 侧任务结束时的清理负责）
        return None, list(urls)
    root = Path(tempfile.mkdtemp(prefix=f"dola_ref_{task_id}_"))
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=resolver)) as session:
            paths = []
            for index, url in enumerate(urls):
                if is_local_reference(url):
                    paths.append(url)
                    continue
                if _is_data_image(url):
                    data, suffix = _decode_data_image(url)
                    path = root / f"image_{index}{suffix}"
                    path.write_bytes(data)
                    paths.append(str(path))
                else:
                    path = await download_one_image(session, url, root / f"image_{index}", resolver=resolver)
                    paths.append(str(path))
        return root, paths
    except Exception:
        for child in root.glob("*"):
            child.unlink(missing_ok=True)
        root.rmdir()
        raise
