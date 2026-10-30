import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import main


class UploadbayTests(unittest.TestCase):
    @patch("main.requests.post")
    def test_uploadbay_uses_file_to_upload_and_extracts_json_share_url(self, post):
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": True, "data": {"url": "https://uploadbay.net/file/abc123"}},
            text="",
            url=main.UPLOADBAY_UPLOAD_URL,
        )
        post.return_value = response

        result = main.upload_to_uploadbay(b"video bytes", "clip.mov", "video/quicktime")

        self.assertEqual(result, "https://uploadbay.net/file/abc123")
        args, kwargs = post.call_args
        self.assertEqual(args[0], main.UPLOADBAY_UPLOAD_URL)
        self.assertIn("fileToUpload", kwargs["files"])
        filename, body, content_type = kwargs["files"]["fileToUpload"]
        self.assertEqual(filename, "clip.mov")
        self.assertEqual(body.read(), b"video bytes")
        self.assertEqual(content_type, "video/quicktime")
        self.assertNotIn("Cookie", kwargs["headers"])

    def test_uploadbay_parser_accepts_html_relative_link(self):
        response = SimpleNamespace(
            json=lambda: (_ for _ in ()).throw(ValueError("not JSON")),
            text='<a href="/download/abc123">Download</a>',
            url=main.UPLOADBAY_UPLOAD_URL,
        )

        self.assertEqual(
            main._extract_uploadbay_url(response),
            "https://uploadbay.net/download/abc123",
        )


class PonersTests(unittest.TestCase):
    @patch("main.requests.post")
    def test_extracts_url_from_files_list_response(self, post):
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "success": True,
                "files": [{"name": "clip.mp4", "size": 11, "url": "https://u.pone.rs/abc123.mp4"}],
            },
            text="",
            url=main.PONE_RS_UPLOAD_URL,
        )
        post.return_value = response

        result = main.upload_to_poners(b"video bytes", "clip.mp4", "video/mp4")

        self.assertEqual(result, "https://u.pone.rs/abc123.mp4")
        args, kwargs = post.call_args
        self.assertEqual(args[0], main.PONE_RS_UPLOAD_URL)
        self.assertIn("files[]", kwargs["files"])

    @patch("main.requests.post")
    def test_extracts_url_from_nested_data_response(self, post):
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": True, "data": {"url": "https://u.pone.rs/nested.mp4"}},
            text="",
            url=main.PONE_RS_UPLOAD_URL,
        )
        post.return_value = response

        self.assertEqual(
            main.upload_to_poners(b"video bytes"),
            "https://u.pone.rs/nested.mp4",
        )

    @patch("main.requests.post")
    def test_rejected_upload_returns_none(self, post):
        """pone.rs reports failures with HTTP 200, so success:false must not be
        mistaken for a successful upload."""
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": False, "errorcode": 403, "description": "Rate limited"},
            text="",
            url=main.PONE_RS_UPLOAD_URL,
        )
        post.return_value = response

        self.assertIsNone(main.upload_to_poners(b"video bytes"))

    @patch("main.requests.post")
    def test_foreign_host_is_not_accepted_as_archive_url(self, post):
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"success": True, "files": [{"url": "https://evil.example.com/clip.mp4"}]},
            text="",
            url=main.PONE_RS_UPLOAD_URL,
        )
        post.return_value = response

        self.assertIsNone(main.upload_to_poners(b"video bytes"))


class VideoEmbedTests(unittest.TestCase):
    def test_direct_url_with_video_extension_is_used_as_is(self):
        self.assertEqual(
            main._direct_video_candidates("https://u.pone.rs/abc123.mp4", "clip.mp4"),
            ["https://u.pone.rs/abc123.mp4"],
        )

    def test_uploadbay_direct_link_is_used_as_is(self):
        # Uploadbay hands out direct links such as
        # https://uploadbay.net/uploads/NfXEijADl.mp4
        self.assertEqual(
            main._direct_video_candidates(
                "https://uploadbay.net/uploads/NfXEijADl.mp4",
                "clip.mp4",
            ),
            ["https://uploadbay.net/uploads/NfXEijADl.mp4"],
        )

    def test_uploadbay_link_without_extension_gets_it_restored(self):
        self.assertEqual(
            main._direct_video_candidates(
                "https://uploadbay.net/uploads/NfXEijADl",
                "clip.mp4",
            ),
            ["https://uploadbay.net/uploads/NfXEijADl.mp4"],
        )

    def test_unusable_share_link_has_no_candidates(self):
        self.assertEqual(
            main._direct_video_candidates("https://uploadbay.net/file/abc123", "clip.mp4"),
            [],
        )

    @patch("main.requests.get")
    def test_probe_accepts_a_video_content_type(self, get):
        get.return_value = SimpleNamespace(
            status_code=206,
            headers={"Content-Type": "video/mp4"},
            close=lambda: None,
        )

        self.assertTrue(main._probe_video_url("https://uploadbay.net/uploads/NfXEijADl.mp4"))

    @patch("main.requests.get")
    def test_probe_rejects_an_html_landing_page(self, get):
        get.return_value = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/html; charset=UTF-8"},
            close=lambda: None,
        )

        self.assertFalse(main._probe_video_url("https://uploadbay.net/uploads/NfXEijADl.mp4"))

    @patch("main._probe_video_url", return_value=True)
    def test_resolve_returns_the_first_playable_candidate(self, probe):
        result = main.resolve_video_embed_url(
            "https://uploadbay.net/uploads/NfXEijADl.mp4",
            "clip.mp4",
        )
        self.assertEqual(result, "https://uploadbay.net/uploads/NfXEijADl.mp4")
        probe.assert_called_once_with("https://uploadbay.net/uploads/NfXEijADl.mp4")

    @patch("main._probe_video_url", return_value=False)
    def test_resolve_returns_none_when_nothing_is_playable(self, probe):
        self.assertIsNone(
            main.resolve_video_embed_url(
                "https://uploadbay.net/uploads/NfXEijADl.mp4",
                "clip.mp4",
            )
        )


class OversizedClipTests(unittest.TestCase):
    def setUp(self):
        self.clip_url = "https://medal.tv/clips/test-clip"
        self.clip_data = {
            "title": "Test clip",
            "creator": "Test creator",
            "upload_date": "2026-10-13",
            "video_url": "https://video.example/clip",
            "filename": "clip.mp4",
            "content_type": "video/mp4",
        }
        self.download_response = SimpleNamespace(
            content=b"video bytes",
            raise_for_status=lambda: None,
        )
        self.success_response = SimpleNamespace(status_code=204, text="")

    def _patch_common(self):
        return (
            patch.object(main, "load_processed_clips", return_value=set()),
            patch.object(main, "get_medal_clip_data", return_value=self.clip_data),
            patch.object(main.requests, "get", return_value=self.download_response),
            patch.object(main, "upload_to_poners", return_value="https://pone.rs/clip"),
            patch.object(main, "save_processed_clip"),
        )

    def test_large_clip_skips_discord_file_and_posts_both_archive_links(self):
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4] as save_processed, \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content) - 1), \
                patch.object(main, "upload_to_uploadbay", return_value="https://uploadbay.net/clip") as uploadbay, \
                patch.object(main, "resolve_video_embed_url", return_value=None), \
                patch.object(main, "post_to_discord", return_value=self.success_response) as post:
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        uploadbay.assert_called_once()
        post.assert_called_once()
        self.assertIsNone(post.call_args.kwargs["video_bytes"])
        payload = post.call_args.args[0]
        embed = payload["embeds"][0]
        field_names = [field["name"] for field in embed["fields"]]
        # Both archive links must live inside the embed, not in the message body.
        self.assertIn("pone.rs Archive", field_names)
        self.assertIn("Uploadbay Archive", field_names)
        self.assertNotIn("https://uploadbay.net/clip", payload.get("content", ""))
        self.assertNotIn("https://pone.rs/clip", payload.get("content", ""))
        save_processed.assert_called_once_with(self.clip_url)

    def test_oversized_clip_posts_the_video_as_a_separate_message(self):
        """Discord renders no player for a message that already has an embed."""
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4] as save_processed, \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content) - 1), \
                patch.object(main, "upload_to_uploadbay", return_value="https://uploadbay.net/uploads/NfXEijADl.mp4"), \
                patch.object(
                    main,
                    "resolve_video_embed_url",
                    return_value="https://uploadbay.net/uploads/NfXEijADl.mp4",
                ) as resolve, \
                patch.object(main, "post_to_discord", return_value=self.success_response) as post, \
                patch.object(
                    main,
                    "post_video_to_discord",
                    return_value=self.success_response,
                ) as video_post:
            order = []
            post.side_effect = lambda *a, **k: (order.append("embed"), self.success_response)[1]
            video_post.side_effect = lambda *a, **k: (order.append("video"), self.success_response)[1]
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        # The Uploadbay copy is the source of the player by default.
        resolve.assert_called_once_with("https://uploadbay.net/uploads/NfXEijADl.mp4", "clip.mp4")
        # The video is posted on its own, with the bare URL as the whole message.
        video_post.assert_called_once_with("https://uploadbay.net/uploads/NfXEijADl.mp4")
        # The player comes first, so the clip plays above the archive embed.
        self.assertEqual(order, ["video", "embed"])
        # The embed message must not carry a URL in its content, or Discord
        # would unfurl it into a competing preview instead of leaving it clean.
        payload = post.call_args.args[0]
        self.assertNotIn("uploadbay.net/uploads", payload.get("content", ""))
        # The link stays in the embed as a clickable field.
        embed = payload["embeds"][0]
        self.assertIn("Uploadbay Archive", [field["name"] for field in embed["fields"]])
        save_processed.assert_called_once_with(self.clip_url)

    def test_discord_size_rejection_posts_the_video_in_a_separate_message(self):
        too_large_response = SimpleNamespace(
            status_code=400,
            text='{"code":40005,"message":"Request entity too large"}',
            json=lambda: {"code": 40005, "message": "Request entity too large"},
        )
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4] as save_processed, \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content)), \
                patch.object(
                    main,
                    "upload_to_uploadbay",
                    return_value="https://uploadbay.net/uploads/NfXEijADl.mp4",
                ) as uploadbay, \
                patch.object(
                    main,
                    "resolve_video_embed_url",
                    return_value="https://uploadbay.net/uploads/NfXEijADl.mp4",
                ), \
                patch.object(
                    main,
                    "post_to_discord",
                ) as post, \
                patch.object(
                    main,
                    "post_video_to_discord",
                    return_value=self.success_response,
                ) as video_post:
            order = []
            responses = [too_large_response, self.success_response]

            def post_side_effect(*a, **k):
                order.append("embed")
                return responses.pop(0)

            post.side_effect = post_side_effect
            video_post.side_effect = lambda *a, **k: (order.append("video"), self.success_response)[1]
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        # Both archives are uploaded before the link-only retry is posted.
        uploadbay.assert_called_once()
        self.assertEqual(post.call_count, 2)
        retry_payload = post.call_args_list[1].args[0]
        self.assertNotIn("uploadbay.net/uploads", retry_payload.get("content", ""))
        # The player is a third, separate message, sent before the embed.
        video_post.assert_called_once_with("https://uploadbay.net/uploads/NfXEijADl.mp4")
        # The first entry is the rejected attachment attempt; the retry posts
        # the video first and the link-only embed after it.
        self.assertEqual(order, ["embed", "video", "embed"])
        save_processed.assert_called_once_with(self.clip_url)

    def test_video_embed_source_can_switch_to_poners(self):
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content) - 1), \
                patch.object(main, "upload_to_uploadbay", return_value="https://uploadbay.net/uploads/NfXEijADl.mp4"), \
                patch.object(main, "VIDEO_EMBED_SOURCE", "poners"), \
                patch.object(
                    main,
                    "resolve_video_embed_url",
                    return_value="https://u.pone.rs/abc123.mp4",
                ) as resolve, \
                patch.object(main, "post_to_discord", return_value=self.success_response), \
                patch.object(
                    main,
                    "post_video_to_discord",
                    return_value=self.success_response,
                ) as video_post:
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        resolve.assert_called_once_with("https://pone.rs/clip", "clip.mp4")
        video_post.assert_called_once_with("https://u.pone.rs/abc123.mp4")

    def test_video_embed_source_none_posts_links_only(self):
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content) - 1), \
                patch.object(main, "upload_to_uploadbay", return_value="https://uploadbay.net/uploads/NfXEijADl.mp4"), \
                patch.object(main, "VIDEO_EMBED_SOURCE", "none"), \
                patch.object(main, "resolve_video_embed_url") as resolve, \
                patch.object(main, "post_to_discord", return_value=self.success_response) as post, \
                patch.object(main, "post_video_to_discord") as video_post:
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        resolve.assert_not_called()
        video_post.assert_not_called()
        payload = post.call_args.args[0]
        self.assertNotIn("uploadbay.net/uploads", payload.get("content", ""))

    def test_poners_failure_falls_back_to_uploadbay(self):
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[4] as save_processed, \
                patch.object(main, "upload_to_poners", return_value=None), \
                patch.object(main, "upload_to_uploadbay", return_value="https://uploadbay.net/clip") as uploadbay, \
                patch.object(main, "post_to_discord", return_value=self.success_response) as post:
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        # A failed pone.rs upload must not leave the clip without any archive.
        uploadbay.assert_called_once()
        payload = post.call_args.args[0]
        embed = payload["embeds"][0]
        field_names = [field["name"] for field in embed["fields"]]
        self.assertIn("Uploadbay Archive", field_names)
        self.assertNotIn("pone.rs Archive", field_names)
        self.assertIn("Archive Notice", field_names)
        save_processed.assert_called_once_with(self.clip_url)

    def test_discord_size_rejection_retries_as_link_only_and_marks_archived(self):
        too_large_response = SimpleNamespace(
            status_code=400,
            text='{"code":40005,"message":"Request entity too large"}',
            json=lambda: {"code": 40005, "message": "Request entity too large"},
        )
        patches = self._patch_common()
        with patches[0], patches[1], patches[2], patches[3], patches[4] as save_processed, \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", len(self.download_response.content)), \
                patch.object(
                    main,
                    "upload_to_uploadbay",
                    return_value="https://uploadbay.net/clip",
                ) as uploadbay, \
                patch.object(
                    main,
                    "post_to_discord",
                    side_effect=[too_large_response, self.success_response],
                ) as post:
            result = asyncio.run(main.process_medal_url(self.clip_url))

        self.assertTrue(result)
        uploadbay.assert_called_once()
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["video_bytes"], self.download_response.content)
        self.assertEqual(post.call_args_list[1].args[0]["embeds"][0]["description"],
                         "This clip is too large to attach to Discord. It was uploaded outside of Discord.")
        save_processed.assert_called_once_with(self.clip_url)


class MemoryOptimizationTests(unittest.TestCase):
    def test_streaming_download_uses_disk_buffer_and_closes_after_processing(self):
        chunks = [b"a" * 65536, b"b" * 65536, b"tail"]
        expected_bytes = b"".join(chunks)

        class StreamingDownloadResponse:
            status_code = 200
            closed = False

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size=65536):
                yield from chunks

            def close(self):
                self.closed = True

        download_res = StreamingDownloadResponse()
        clip_data = {
            "title": "Streamed clip",
            "creator": "Streamer",
            "upload_date": "2026-10-25",
            "video_url": "https://video.example/stream.mp4",
            "filename": "clip.mp4",
            "content_type": "video/mp4",
        }
        observed_buffers = []

        def fake_poners(video_bytes, filename="clip.mp4", content_type="video/mp4"):
            observed_buffers.append(video_bytes)
            stream = main._as_binary_stream(video_bytes)
            self.assertEqual(stream.read(), expected_bytes)
            return "https://u.pone.rs/stream.mp4"

        def fake_post_to_discord(payload, video_bytes=None, filename="clip.mp4", content_type="video/mp4"):
            stream = main._as_binary_stream(video_bytes)
            self.assertEqual(stream.read(), expected_bytes)
            return SimpleNamespace(status_code=204, text="")

        with patch.object(main, "load_processed_clips", return_value=set()), \
                patch.object(main, "get_medal_clip_data", return_value=clip_data), \
                patch.object(main.requests, "get", return_value=download_res), \
                patch.object(main, "upload_to_poners", side_effect=fake_poners), \
                patch.object(main, "post_to_discord", side_effect=fake_post_to_discord), \
                patch.object(main, "save_processed_clip") as save_processed:
            result = asyncio.run(main.process_medal_url("https://medal.tv/clips/stream-test"))

        self.assertTrue(result)
        self.assertTrue(download_res.closed)
        self.assertEqual(len(observed_buffers), 1)
        self.assertIsInstance(observed_buffers[0], main._TempVideoBuffer)
        self.assertTrue(observed_buffers[0]._closed)
        save_processed.assert_called_once_with("https://medal.tv/clips/stream-test")

    def test_multipart_plan_streams_without_reading_file_into_memory_upfront(self):
        with main._TempVideoBuffer() as buf:
            buf.write(b"0123456789abcdef" * 1024)
            buf.seek(0)
            ct_header, total_len, segments = main._prepare_multipart_plan(
                {"payload_json": '{"embeds":[]}'},
                {"file": ("clip.mp4", buf, "video/mp4")},
            )
            self.assertTrue(ct_header.startswith("multipart/form-data; boundary="))
            self.assertGreater(total_len, len(buf))
            # File position stays at 0 until the socket sender streams chunks.
            self.assertEqual(buf.tell(), 0)

    def test_extract_medal_via_api_parses_metadata_without_importing_yt_dlp(self):
        api_response = SimpleNamespace(
            status_code=200,
            json=lambda: {
                "contentTitle": "Clutch clip",
                "created": 1651628243000,
                "contentUrl": "https://cdn.medal.tv/source/clip123.mp4",
                "poster": {"displayName": "Aciel"},
            },
            close=lambda: None,
        )
        with patch.object(main._RequestsShim, "get", return_value=api_response):
            data = main.get_medal_clip_data("https://medal.tv/games/valorant/clips/jTBFnLKdLy15K")

        self.assertEqual(
            data,
            {
                "title": "Clutch clip",
                "creator": "Aciel",
                "upload_date": "2022-05-04",
                "video_url": "https://cdn.medal.tv/source/clip123.mp4",
                "filename": "clip.mp4",
                "content_type": "video/mp4",
            },
        )

    def test_discord_intents_omit_guilds_cache_by_default(self):
        intents = main.discord.Intents.default()
        intents.message_content = True
        self.assertFalse(intents.guilds)
        self.assertTrue(intents.guild_messages)
        self.assertTrue(intents.message_content)
        self.assertEqual(intents.value & (1 << 0), 0)

    def test_channel_history_iterator_yields_oldest_first_across_batches(self):
        batches = [
            # Discord returns newest-first within each batch even with ?after=
            [
                {"id": "102", "content": "second", "author": {"id": "1", "username": "u"}},
                {"id": "101", "content": "first", "author": {"id": "1", "username": "u"}},
            ]
        ]
        fake_client = main.discord.Client()
        with patch.object(fake_client, "_api_get", side_effect=batches) as api_get:
            channel = main._DiscordChannel(999, fake_client)

            async def collect():
                return [m.content async for m in channel.history(limit=200, oldest_first=True)]

            messages = main._run_coroutine(collect())

        self.assertEqual(messages, ["first", "second"])
        api_get.assert_called_once_with("/channels/999/messages?limit=100&after=0")


if __name__ == "__main__":
    unittest.main()
