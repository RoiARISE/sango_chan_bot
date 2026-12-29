import asyncio
import base64
from dataclasses import dataclass
import io
import ipaddress
import logging
import socket
from time import monotonic

import httpx
from PIL import Image, ImageChops, ImageOps

logger = logging.getLogger(__name__)

MAX_IMAGES_COUNT = 3
URL_VALIDATION_TIMEOUT_SECONDS = 20.0
HOST_VALIDATION_CACHE_TTL_SECONDS = 60.0
EMOJI_DOWNLOAD_TIMEOUT_SECONDS = 10.0
EMOJI_MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
EMOJI_MAX_REDIRECTS = 3
EMOJI_CONTACT_SHEET_FRAMES = 4
EMOJI_CONTACT_SHEET_TILE_SIZE = 128
EMOJI_CONTACT_SHEET_DIVIDER_PX = 2
EMOJI_MAX_DECODE_FRAMES = 300
_CONTACT_SHEET_BG = (216, 216, 216)
_CONTACT_SHEET_DIVIDER = (120, 120, 120)
_FAST_LOOP_THRESHOLD_MS = 400


@dataclass(frozen=True)
class PreparedEmojiImage:
    """LLM へ渡すカスタム絵文字画像（静止画は URL 直渡し、アニメーションは4コマ合成 data URI）。"""

    image_url: str
    is_animated: bool = False
    frame_count: int = 1
    total_duration_ms: int = 0
    sampled_frames: int = 1
    animation_note: str = ""


def _public_address(value: str) -> bool:
    address = ipaddress.ip_address(value)
    # IPv4を埋め込むトンネルやスコープ付きIPv6も許可しない。
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and "%" not in value
        and not (isinstance(address, ipaddress.IPv6Address) and (
            address.ipv4_mapped or address.sixtofour or address.teredo
        ))
    )


async def validate_image_url(
    url: str,
    *,
    host_cache: dict[str, float] | None = None,
) -> str | None:
    """公開HTTPSの画像URLか検証し、そのままAPIに渡せるURLを返す。

    ``host_cache`` を渡すと、公開IPと確認済みのホストを短時間（最大60秒）再利用し、
    同一ホストへの連続DNS解決（スキャン時など）を抑える。失敗結果はキャッシュしない。
    """
    try:
        async with asyncio.timeout(URL_VALIDATION_TIMEOUT_SECONDS):
            original = httpx.URL(url)
            if (original.scheme != "https" or not original.host or original.userinfo
                    or original.port not in (None, 443)):
                raise ValueError("HTTPS media URL on port 443 required")
            host = original.host
            now = monotonic()
            if (
                host_cache is not None
                and (expires_at := host_cache.get(host)) is not None
                and now < expires_at
            ):
                return str(original.copy_with(fragment=None))
            try:
                ipaddress.ip_address(host)
                addresses = [host]
            except ValueError:
                records = await asyncio.get_running_loop().getaddrinfo(
                    host, 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                )
                addresses = [record[4][0] for record in records]
            if not addresses or not all(_public_address(addr) for addr in addresses):
                raise ValueError("Non-public media destination")
            if host_cache is not None:
                host_cache[host] = now + HOST_VALIDATION_CACHE_TTL_SECONDS
            return str(original.copy_with(fragment=None))
    except Exception as error:
        # URLのクエリや内部応答、認証情報をログに残さない。
        logger.warning("画像URLの検証を中止しました (%s)", type(error).__name__)
        return None


async def validate_image_urls(
    urls: list[str], max_count: int = MAX_IMAGES_COUNT
) -> list[str]:
    target_urls = urls[:max(0, min(max_count, MAX_IMAGES_COUNT))]
    results = await asyncio.gather(*(validate_image_url(url) for url in target_urls))
    return [result for result in results if result is not None]


def _select_animation_frame_indices(
    frame_count: int,
    peak_index: int | None = None,
    max_frames: int = EMOJI_CONTACT_SHEET_FRAMES,
) -> list[int]:
    """アニメーションから均等＋最大変化フレーム（ピーク）を含む代表インデックスを昇順で選ぶ。"""
    if frame_count <= max_frames:
        return list(range(frame_count))

    # ループ終端(1.0)は0フレーム目と同一になりやすいため 0%, 30%, 60%, 85% を基準にする
    ratios = (0.0, 0.30, 0.60, 0.85) if max_frames == 4 else tuple(
        i / max_frames for i in range(max_frames)
    )
    chosen: list[int] = []
    for ratio in ratios[:max_frames]:
        idx = min(frame_count - 1, max(0, round(ratio * (frame_count - 1))))
        if idx not in chosen:
            chosen.append(idx)

    # 欠番があれば未選択インデックスで補完
    for idx in range(frame_count):
        if len(chosen) >= max_frames:
            break
        if idx not in chosen:
            chosen.append(idx)

    # 最大変化フレーム（変身・ミミック展開など）が未選択なら、0番以外の最も近い枠と差し替える
    if (
        peak_index is not None
        and 0 < peak_index < frame_count
        and peak_index not in chosen
        and len(chosen) > 1
    ):
        replace_pos = min(
            range(1, len(chosen)),
            key=lambda pos: abs(chosen[pos] - peak_index),
        )
        chosen[replace_pos] = peak_index

    return sorted(chosen)


def _format_animation_note(
    sampled_frames: int,
    total_frames: int,
    total_duration_ms: int,
) -> str:
    """アニメーション絵文字のコマ送り・再生時間メタ情報テキストを組み立てる。"""
    parts = [f"左→右に時間経過、全{total_frames}フレーム"]
    if total_duration_ms > 0:
        seconds = total_duration_ms / 1000.0
        sec_str = f"{seconds:.2f}秒" if seconds < 1.0 else f"{seconds:.1f}秒"
        if total_duration_ms <= _FAST_LOOP_THRESHOLD_MS:
            parts.append(f"1ループ約{sec_str}・高速ループ")
        else:
            parts.append(f"1ループ約{sec_str}")
    return f"アニメーション絵文字の{sampled_frames}コマ展開（{'・'.join(parts)}）"


def _build_animated_contact_sheet_from_bytes(
    raw_bytes: bytes,
) -> PreparedEmojiImage | None:
    """バイト列がアニメーション画像なら横並び4コマ合成 PNG の data URI を返す。静止画なら None。"""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            is_animated = bool(getattr(img, "is_animated", False))
            total_frames = int(getattr(img, "n_frames", 1) or 1)
            if not is_animated or total_frames <= 1:
                return None

            decode_limit = min(total_frames, EMOJI_MAX_DECODE_FRAMES)
            frames: list[Image.Image] = []
            total_duration_ms = 0

            for idx in range(decode_limit):
                img.seek(idx)
                dur = img.info.get("duration")
                if isinstance(dur, (int, float)) and dur > 0:
                    total_duration_ms += int(dur)
                else:
                    total_duration_ms += 100
                frames.append(img.convert("RGBA"))

            if len(frames) <= 1:
                return None

            # 先頭フレームとの差が最大のフレーム（ピーク）を検出
            base_thumb = frames[0].resize((32, 32))
            peak_index: int | None = None
            peak_score = -1
            for idx in range(1, len(frames)):
                diff = ImageChops.difference(base_thumb, frames[idx].resize((32, 32)))
                hist = diff.histogram()
                # 全チャネルの非ゼロ画素数で変化量を簡易評価
                score = sum(v for bin_idx, v in enumerate(hist) if bin_idx % 256 != 0)
                if score > peak_score:
                    peak_score = score
                    peak_index = idx

            selected_indices = _select_animation_frame_indices(
                len(frames),
                peak_index=peak_index,
                max_frames=EMOJI_CONTACT_SHEET_FRAMES,
            )
            tile = EMOJI_CONTACT_SHEET_TILE_SIZE
            div = EMOJI_CONTACT_SHEET_DIVIDER_PX
            count = len(selected_indices)
            sheet_width = tile * count + div * (count - 1)
            sheet = Image.new("RGB", (sheet_width, tile), _CONTACT_SHEET_BG)

            for pos, frame_idx in enumerate(selected_indices):
                frame = frames[frame_idx]
                fitted = ImageOps.contain(frame, (tile, tile), Image.Resampling.LANCZOS)
                tile_bg = Image.new("RGBA", (tile, tile), (*_CONTACT_SHEET_BG, 255))
                offset_x = (tile - fitted.width) // 2
                offset_y = (tile - fitted.height) // 2
                tile_bg.alpha_composite(fitted, (offset_x, offset_y))
                paste_x = pos * (tile + div)
                sheet.paste(tile_bg.convert("RGB"), (paste_x, 0))
                if pos < count - 1:
                    for dx in range(div):
                        for dy in range(tile):
                            sheet.putpixel((paste_x + tile + dx, dy), _CONTACT_SHEET_DIVIDER)

            buf = io.BytesIO()
            sheet.save(buf, format="PNG", optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            note = _format_animation_note(count, total_frames, total_duration_ms)
            return PreparedEmojiImage(
                image_url=f"data:image/png;base64,{encoded}",
                is_animated=True,
                frame_count=total_frames,
                total_duration_ms=total_duration_ms,
                sampled_frames=count,
                animation_note=note,
            )
    except Exception as error:
        logger.debug("アニメーション絵文字の解析をスキップしました (%s)", type(error).__name__)
        return None


def create_emoji_http_client() -> httpx.AsyncClient:
    """絵文字画像の連続取得で Keep-Alive 接続を再利用するための HTTP クライアントを返す。"""
    return httpx.AsyncClient(follow_redirects=False)


async def _download_emoji_bytes(
    validated_url: str,
    *,
    client: httpx.AsyncClient | None = None,
    host_cache: dict[str, float] | None = None,
) -> bytes | None:
    """検証済みHTTPS URLからサイズ上限付き・リダイレクト毎SSRF検証付きで画像バイト列を取得する。"""
    async def _fetch_with(active_client: httpx.AsyncClient) -> bytes | None:
        current_url = validated_url
        for _ in range(EMOJI_MAX_REDIRECTS + 1):
            try:
                async with active_client.stream(
                    "GET",
                    current_url,
                    timeout=EMOJI_DOWNLOAD_TIMEOUT_SECONDS,
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            return None
                        next_url = str(httpx.URL(current_url).join(location))
                        validated_next = await validate_image_url(
                            next_url, host_cache=host_cache
                        )
                        if not validated_next:
                            return None
                        current_url = validated_next
                        continue

                    if not response.is_success:
                        return None

                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit():
                        if int(content_length) > EMOJI_MAX_DOWNLOAD_BYTES:
                            return None

                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > EMOJI_MAX_DOWNLOAD_BYTES:
                            return None
                    return bytes(chunks)
            except Exception as error:
                logger.debug("絵文字画像の取得に失敗しました (%s)", type(error).__name__)
                return None
        return None

    if client is not None:
        return await _fetch_with(client)
    async with create_emoji_http_client() as own_client:
        return await _fetch_with(own_client)


async def prepare_emoji_image(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    host_cache: dict[str, float] | None = None,
) -> PreparedEmojiImage | None:
    """カスタム絵文字URLを検証し、アニメーション画像なら4コマ合成 data URI に変換して返す。"""
    validated_url = await validate_image_url(url, host_cache=host_cache)
    if not validated_url:
        return None

    raw_bytes = await _download_emoji_bytes(
        validated_url, client=client, host_cache=host_cache
    )
    if raw_bytes:
        animated = await asyncio.to_thread(
            _build_animated_contact_sheet_from_bytes, raw_bytes
        )
        if animated is not None:
            return animated

    return PreparedEmojiImage(image_url=validated_url, is_animated=False)


async def prepare_emoji_images(
    urls: list[str], max_count: int = MAX_IMAGES_COUNT
) -> list[PreparedEmojiImage]:
    """複数のカスタム絵文字URLを並列で検証・アニメーション変換して返す。"""
    target_urls = urls[:max(0, min(max_count, MAX_IMAGES_COUNT))]
    results = await asyncio.gather(*(prepare_emoji_image(url) for url in target_urls))
    return [result for result in results if result is not None]
