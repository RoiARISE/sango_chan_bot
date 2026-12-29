import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, patch

from src.services import image_utils as images


class ImageUrlValidationTests(unittest.IsolatedAsyncioTestCase):
    async def validate(self, url):
        return await images.validate_image_url(url)

    async def test_public_https_url_is_passed_through(self):
        self.assertEqual(
            await self.validate("https://8.8.8.8/image?token=dummy#fragment"),
            "https://8.8.8.8/image?token=dummy",
        )

    async def test_dns_is_resolved_and_public_hosts_are_accepted(self):
        resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                           ("8.8.8.8", 443))])
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", resolver):
            self.assertEqual(
                await self.validate("https://media.example/image"),
                "https://media.example/image",
            )
        resolver.assert_awaited_once()

    async def test_unsafe_urls_are_rejected(self):
        for url in ["http://8.8.8.8/a", "file:///etc/passwd", "https://127.0.0.1/a",
                    "https://10.0.0.1/a", "https://169.254.169.254/a", "https://100.64.0.1/a",
                    "https://[::1]/a", "https://[fc00::1]/a", "https://[fe80::1%25eth0]/a",
                    "https://[::ffff:8.8.8.8]/a", "https://224.0.0.1/a",
                    "https://user:pass@8.8.8.8/a", "https://8.8.8.8:8443/a",
                    "not a url"]:
            with self.subTest(url=url):
                self.assertIsNone(await self.validate(url))

    async def test_mixed_public_and_private_dns_is_rejected(self):
        resolver = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                                           for ip in ["8.8.8.8", "127.0.0.1"]])
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", resolver):
            self.assertIsNone(await self.validate("https://media.example/a"))

    async def test_total_timeout_includes_dns(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)
        with patch.object(images, "URL_VALIDATION_TIMEOUT_SECONDS", 0.01):
            with patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=slow):
                self.assertIsNone(await self.validate("https://media.example/a"))

    async def test_max_count_cannot_increase_hard_limit(self):
        validated = AsyncMock(return_value="https://8.8.8.8/a")
        with patch.object(images, "validate_image_url", validated):
            self.assertEqual(
                await images.validate_image_urls(["a"] * 10, 100),
                ["https://8.8.8.8/a"] * 3,
            )
            self.assertEqual(validated.await_count, 3)
            self.assertEqual(await images.validate_image_urls(["a"], -1), [])

    async def test_invalid_urls_are_dropped_from_the_list(self):
        async def validate(url):
            return None if "bad" in url else url
        with patch.object(images, "validate_image_url", side_effect=validate):
            self.assertEqual(
                await images.validate_image_urls(["https://a.example", "https://bad.example",
                                                  "https://b.example"]),
                ["https://a.example", "https://b.example"],
            )

    async def test_failures_do_not_log_url_secrets(self):
        with self.assertLogs(images.logger, level="WARNING") as logs:
            self.assertIsNone(await self.validate("https://user:SECRET@127.0.0.1/a?token=SECRET"))
        self.assertNotIn("SECRET", "".join(logs.output))

    def test_select_animation_frame_indices_includes_peak_frame(self):
        # 27フレーム中16フレーム目がピーク（ミミック展開など）のとき、0と16を必ず含み昇順になる
        indices = images._select_animation_frame_indices(27, peak_index=16, max_frames=4)
        self.assertEqual(len(indices), 4)
        self.assertEqual(indices, sorted(indices))
        self.assertIn(0, indices)
        self.assertIn(16, indices)
        # 3フレーム以下のアニメは全フレームを採用
        self.assertEqual(images._select_animation_frame_indices(3, peak_index=2, max_frames=4), [0, 1, 2])

    def test_animated_gif_builds_4_panel_png_contact_sheet_and_fast_loop_note(self):
        import base64
        import io
        from PIL import Image

        frames = []
        for i in range(10):
            color = (220, 30, 30) if i == 5 else (255, 255 - i * 10, i * 15)
            frames.append(Image.new("RGB", (64, 64), color))
        buf = io.BytesIO()
        frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=30,
            loop=0,
        )

        prepared = images._build_animated_contact_sheet_from_bytes(buf.getvalue())
        self.assertIsNotNone(prepared)
        self.assertTrue(prepared.is_animated)
        self.assertEqual(prepared.frame_count, 10)
        self.assertEqual(prepared.sampled_frames, 4)
        self.assertEqual(prepared.total_duration_ms, 300)
        self.assertIn("4コマ展開", prepared.animation_note)
        self.assertIn("高速ループ", prepared.animation_note)
        self.assertTrue(prepared.image_url.startswith("data:image/png;base64,"))

        png_bytes = base64.b64decode(prepared.image_url.split(",", 1)[1])
        with Image.open(io.BytesIO(png_bytes)) as sheet:
            self.assertEqual(sheet.format, "PNG")
            expected_width = 128 * 4 + 2 * 3
            self.assertEqual(sheet.size, (expected_width, 128))

    async def test_prepare_emoji_image_keeps_static_url_and_handles_download_failure(self):
        import io
        from PIL import Image

        static_buf = io.BytesIO()
        Image.new("RGBA", (32, 32), (10, 20, 30, 255)).save(static_buf, format="PNG")

        with patch.object(images, "validate_image_url", AsyncMock(return_value="https://cdn.example/s.png")), \
             patch.object(images, "_download_emoji_bytes", AsyncMock(return_value=static_buf.getvalue())):
            prepared = await images.prepare_emoji_image("https://cdn.example/s.png")
        self.assertIsNotNone(prepared)
        self.assertFalse(prepared.is_animated)
        self.assertEqual(prepared.image_url, "https://cdn.example/s.png")

        with patch.object(images, "validate_image_url", AsyncMock(return_value="https://cdn.example/s.png")), \
             patch.object(images, "_download_emoji_bytes", AsyncMock(return_value=None)):
            fallback = await images.prepare_emoji_image("https://cdn.example/s.png")
        self.assertIsNotNone(fallback)
        self.assertFalse(fallback.is_animated)
        self.assertEqual(fallback.image_url, "https://cdn.example/s.png")

    async def test_validate_image_url_reuses_host_cache_for_same_host_only_on_success(self):
        resolver = AsyncMock(
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        )
        host_cache: dict[str, float] = {}
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", resolver):
            r1 = await images.validate_image_url("https://media.example/1.png", host_cache=host_cache)
            r2 = await images.validate_image_url("https://media.example/2.png", host_cache=host_cache)
        self.assertEqual(r1, "https://media.example/1.png")
        self.assertEqual(r2, "https://media.example/2.png")
        # 2回目は host_cache にヒットし DNS 解決は1回のみ
        resolver.assert_awaited_once()

        # 失敗結果はキャッシュされない
        failing_resolver = AsyncMock(side_effect=socket.gaierror("temp fail"))
        fail_cache: dict[str, float] = {}
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", failing_resolver):
            self.assertIsNone(
                await images.validate_image_url("https://flaky.example/1.png", host_cache=fail_cache)
            )
        self.assertNotIn("flaky.example", fail_cache)


if __name__ == "__main__":
    unittest.main()
