import asyncio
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
                         "This clip is too large to attach to Discord; open the archive links in this embed.")
        save_processed.assert_called_once_with(self.clip_url)


if __name__ == "__main__":
    unittest.main()
