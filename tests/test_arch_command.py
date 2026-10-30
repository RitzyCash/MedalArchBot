import asyncio
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main


class ArchiveCommandTests(unittest.TestCase):
    url = "https://medal.tv/games/valorant/clips/abc123?invite=example"

    def make_message(self, content, channel_id=None, *, bot=False, author_id=42):
        if channel_id is None:
            channel_id = main.ARCH_COMMAND_CHANNEL_ID
        return main.client._build_message({
            "id": "987654321",
            "channel_id": str(channel_id),
            "content": content,
            "author": {"id": str(author_id), "username": "user", "bot": bot},
        })

    def test_archives_and_deletes_only_after_success(self):
        self.assertEqual(main.ARCH_COMMAND_CHANNEL_ID, 1544744961281491014)
        message = self.make_message(f"!arch {self.url}")
        events = []

        async def archive(url, *, force=False):
            self.assertEqual(url, self.url)
            self.assertTrue(force)
            events.append("archive finished")
            return True

        def delete(channel_id, message_id):
            events.append("command deleted")
            self.assertEqual((channel_id, message_id), (main.ARCH_COMMAND_CHANNEL_ID, message.id))

        with patch.object(main, "process_medal_url", side_effect=archive) as process, \
                patch.object(main.client, "_api_delete_message", side_effect=delete):
            asyncio.run(main.on_message(message))

        process.assert_awaited_once_with(self.url, force=True)
        self.assertEqual(events, ["archive finished", "command deleted"])

    def test_gateway_dispatch_runs_the_command_handler(self):
        message = self.make_message(f"!arch {self.url}")
        with patch.object(main, "process_medal_url", return_value=True) as process, \
                patch.object(main.client, "_api_delete_message") as delete:
            main.client._dispatch("on_message", message)
        process.assert_awaited_once_with(self.url, force=True)
        delete.assert_called_once_with(main.ARCH_COMMAND_CHANNEL_ID, message.id)

    def test_gateway_message_create_dispatches_and_deletes_command(self):
        class FakeWebSocket:
            def __init__(self):
                self.packets = iter([
                    {"op": 10, "d": {"heartbeat_interval": 600000}},
                    {"op": 0, "t": "READY", "s": 1, "d": {
                        "user": {"id": "1", "username": "bot", "bot": True},
                        "session_id": "session",
                        "resume_gateway_url": "wss://gateway.discord.gg",
                    }},
                    {"op": 0, "t": "MESSAGE_CREATE", "s": 2, "d": {
                        "id": "987654321",
                        "channel_id": str(main.ARCH_COMMAND_CHANNEL_ID),
                        "author": {"id": "42", "username": "user"},
                        "content": f"!arch {ArchiveCommandTests.url}",
                    }},
                ])
                self.sent = []
                self.closed = False

            def recv_text(self):
                try:
                    return json.dumps(next(self.packets))
                except StopIteration:
                    raise KeyboardInterrupt

            def send_json(self, payload):
                self.sent.append(payload)

            def close(self):
                self.closed = True

        async def ready():
            pass

        bot = main._DiscordClient(intents=main.intents)
        bot._events.update({"on_ready": ready, "on_message": main.on_message})
        ws = FakeWebSocket()
        with patch.object(main, "client", bot), \
                patch.object(bot, "_api_get", return_value={"url": "wss://gateway.discord.gg"}), \
                patch.object(main._MinimalWebSocket, "connect", return_value=ws), \
                patch.object(main, "process_medal_url", return_value=True) as process, \
                patch.object(bot, "_api_delete_message") as delete:
            bot.run("test-token")
        self.assertEqual(ws.sent[0]["op"], 2)  # Gateway IDENTIFY
        process.assert_awaited_once_with(self.url, force=True)
        delete.assert_called_once_with(main.ARCH_COMMAND_CHANNEL_ID, 987654321)
        self.assertTrue(ws.closed)

    def test_full_archive_flow_rearchives_previously_processed_clip(self):
        # First-run history can mark old links as processed without an archive;
        # a deliberate command must still upload one before deleting the message.
        message = self.make_message(f"!arch {self.url}")
        clip_data = {
            "title": "Clip",
            "creator": "Creator",
            "upload_date": "2026-10-30",
            "video_url": "https://video.example/clip.mp4",
            "filename": "clip.mp4",
            "content_type": "video/mp4",
        }
        download = SimpleNamespace(content=b"video bytes", raise_for_status=lambda: None)
        success = SimpleNamespace(status_code=204, text="")
        events = []

        def post(*args, **kwargs):
            events.append("webhook accepted")
            return success

        with patch.object(main, "load_processed_clips", return_value={self.url}), \
                patch.object(main, "get_medal_clip_data", return_value=clip_data) as extract, \
                patch.object(main.requests, "get", return_value=download), \
                patch.object(main, "upload_to_poners", return_value="https://u.pone.rs/clip.mp4"), \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", 1024), \
                patch.object(main, "post_to_discord", side_effect=post), \
                patch.object(main, "save_processed_clip", side_effect=lambda url: events.append("saved")), \
                patch.object(main.client, "_api_delete_message", side_effect=lambda *_: events.append("deleted")):
            asyncio.run(main.on_message(message))

        extract.assert_called_once_with(self.url)
        self.assertEqual(events, ["webhook accepted", "saved", "deleted"])

    def test_normal_automatic_archiving_still_skips_processed_clips(self):
        with patch.object(main, "load_processed_clips", return_value={self.url}), \
                patch.object(main, "get_medal_clip_data") as extract:
            self.assertFalse(asyncio.run(main.process_medal_url(self.url)))
        extract.assert_not_called()

    def test_failed_or_exceptional_archive_does_not_delete_message(self):
        message = self.make_message(f"!arch {self.url}")
        for failure in (False, RuntimeError("archive failed")):
            with self.subTest(failure=failure):
                kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(main, "process_medal_url", **kwargs) as process, \
                        patch.object(main.client, "_api_delete_message") as delete:
                    asyncio.run(main.on_message(message))
                process.assert_awaited_once_with(self.url, force=True)
                delete.assert_not_called()

    def test_actual_webhook_failure_keeps_message_and_does_not_mark_processed(self):
        message = self.make_message(f"!arch {self.url}")
        clip_data = {
            "title": "Clip",
            "creator": "Creator",
            "upload_date": "2026-10-30",
            "video_url": "https://video.example/clip.mp4",
        }
        download = SimpleNamespace(content=b"video bytes", raise_for_status=lambda: None)
        failed_post = SimpleNamespace(status_code=500, text="server error", json=lambda: {})
        with patch.object(main, "get_medal_clip_data", return_value=clip_data), \
                patch.object(main.requests, "get", return_value=download), \
                patch.object(main, "upload_to_poners", return_value="https://u.pone.rs/clip.mp4"), \
                patch.object(main, "DISCORD_MAX_UPLOAD_BYTES", 1024), \
                patch.object(main, "post_to_discord", return_value=failed_post), \
                patch.object(main, "save_processed_clip") as save, \
                patch.object(main.client, "_api_delete_message") as delete:
            asyncio.run(main.on_message(message))
        save.assert_not_called()
        delete.assert_not_called()

    def test_delete_failure_is_reported_without_rearchiving(self):
        message = self.make_message(f"!arch {self.url}")
        with patch.object(main, "process_medal_url", return_value=True) as process, \
                patch.object(main.client, "_api_delete_message", side_effect=RuntimeError("HTTP 403")) as delete, \
                patch("builtins.print") as output:
            asyncio.run(main.on_message(message))
        process.assert_awaited_once_with(self.url, force=True)
        delete.assert_called_once_with(main.ARCH_COMMAND_CHANNEL_ID, message.id)
        self.assertIn("Manage Messages", str(output.call_args))
        self.assertIn("Clip was archived", str(output.call_args))

    def test_command_is_ignored_in_every_other_channel_including_the_watched_channel(self):
        with patch.object(main, "TARGET_CHANNEL_ID", 111), \
                patch.object(main, "process_medal_url") as process, \
                patch.object(main.client, "_api_delete_message") as delete:
            for channel_id in (111, 222):
                asyncio.run(main.on_message(self.make_message(f"!arch {self.url}", channel_id)))
        process.assert_not_awaited()
        delete.assert_not_called()

    def test_regular_links_in_command_channel_are_not_commands(self):
        with patch.object(main, "TARGET_CHANNEL_ID", 111), \
                patch.object(main, "process_medal_url") as process:
            asyncio.run(main.on_message(self.make_message(self.url)))
            asyncio.run(main.on_message(self.make_message(f"!archive {self.url}")))
        process.assert_not_awaited()

    def test_automatic_memes_channel_still_archives_regular_links(self):
        with patch.object(main, "TARGET_CHANNEL_ID", 111), \
                patch.object(main, "process_medal_url", return_value=True) as process, \
                patch.object(main.client, "_api_delete_message") as delete:
            asyncio.run(main.on_message(self.make_message(f"Look at this {self.url}", 111)))
        process.assert_awaited_once_with(self.url)
        delete.assert_not_called()

    def test_bot_messages_cannot_invoke_command(self):
        message = self.make_message(f"!arch {self.url}", bot=True)
        with patch.object(main, "process_medal_url") as process, \
                patch.object(main.client, "_api_delete_message") as delete:
            asyncio.run(main.on_message(message))
        process.assert_not_awaited()
        delete.assert_not_called()

    def test_accepts_case_whitespace_angle_brackets_and_schemeless_links(self):
        for command, expected_url in (
            (f"  !ARCH\n<{self.url}>  ", self.url),
            ("!arch medal.tv/clips/abc123", "https://medal.tv/clips/abc123"),
            ("!arch https://www.medal.tv/clip/abc123", "https://www.medal.tv/clip/abc123"),
        ):
            with self.subTest(command=command):
                self.assertEqual(main._arch_command_url(command), expected_url)
                message = self.make_message(command)
                with patch.object(main, "process_medal_url", return_value=True) as process, \
                        patch.object(main.client, "_api_delete_message") as delete:
                    asyncio.run(main.on_message(message))
                process.assert_awaited_once_with(expected_url, force=True)
                delete.assert_called_once()

    def test_invalid_commands_are_left_in_place_and_not_archived(self):
        invalid = (
            "!arch",
            "!arch not-a-link",
            "!arch https://example.com/clips/abc",
            "!arch https://medal.tv.example.com/clips/abc",
            "!arch https://example.com/?next=https://medal.tv/clips/abc",
            "!arch https://example.com@medal.tv/clips/abc",
            "!arch ftp://medal.tv/clips/abc",
            "!arch https://medal.tv/games/valorant",
            "!arch <https://medal.tv/clips/>",
            f"!arch {self.url} another-argument",
        )
        with patch.object(main, "process_medal_url") as process, \
                patch.object(main.client, "_api_delete_message") as delete:
            for command in invalid:
                with self.subTest(command=command):
                    self.assertIsNone(main._arch_command_url(command))
                    asyncio.run(main.on_message(self.make_message(command)))
        process.assert_not_awaited()
        delete.assert_not_called()

    def test_history_catch_up_does_not_run_or_mark_arch_commands(self):
        messages = [self.make_message(f"!arch {self.url}", 111),
                    self.make_message(self.url, 111)]

        async def history():
            for message in messages:
                yield message

        channel = SimpleNamespace(history=lambda **kwargs: history())
        for first_run in (True, False):
            with self.subTest(first_run=first_run):
                with patch.object(main.client, "user", main._DiscordUser(1, "bot", bot=True)), \
                        patch.object(main.client, "get_channel", return_value=channel), \
                        patch.object(main.os.path, "exists", return_value=not first_run), \
                        patch.object(main, "load_processed_clips", return_value=set()), \
                        patch.object(main, "save_processed_clip") as save, \
                        patch.object(main, "process_medal_url", return_value=True) as process:
                    asyncio.run(main.on_ready())
                if first_run:
                    save.assert_called_once_with(self.url)
                    process.assert_not_awaited()
                else:
                    save.assert_not_called()
                    process.assert_awaited_once_with(self.url)


class DiscordMessageDeletionTests(unittest.TestCase):
    def setUp(self):
        self.bot = main._DiscordClient()
        self.bot._token = "test-token"

    def test_delete_sends_authenticated_discord_rest_request(self):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_DELETE(self):
                requests_seen.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        try:
            channel = main._DiscordChannel(main.ARCH_COMMAND_CHANNEL_ID, self.bot)
            message = main._DiscordMessage(12345, "!arch ...", main._DiscordUser(42), channel)
            with patch.object(main, "DISCORD_API_BASE", f"http://127.0.0.1:{server.server_port}/api/v10"):
                asyncio.run(message.delete())
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        self.assertEqual(requests_seen, [
            ("DELETE", f"/api/v10/channels/{main.ARCH_COMMAND_CHANNEL_ID}/messages/12345", "Bot test-token")
        ])

    def test_rate_limited_deletion_retries_after_discord_delay(self):
        rate_limited = Mock(status_code=429)
        rate_limited.json.return_value = {"retry_after": 0.25}
        success = Mock(status_code=204)
        with patch.object(main._RequestsShim, "request", side_effect=[rate_limited, success]) as request, \
                patch.object(main.time, "sleep") as sleep:
            self.bot._api_delete_message(123, 456)
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(0.25)
        rate_limited.close.assert_called_once()
        success.close.assert_called_once()

    def test_rejected_delete_raises_and_closes_response(self):
        rejected = Mock(status_code=403, text='{"message":"Missing Permissions"}')
        with patch.object(main._RequestsShim, "request", return_value=rejected):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                self.bot._api_delete_message(123, 456)
        rejected.close.assert_called_once()

    def test_already_deleted_message_is_not_an_error(self):
        not_found = Mock(status_code=404)
        not_found.json.return_value = {"code": 10008, "message": "Unknown Message"}
        with patch.object(main._RequestsShim, "request", return_value=not_found):
            self.bot._api_delete_message(123, 456)
        not_found.close.assert_called_once()

    def test_deletion_without_bot_token_does_not_send_request(self):
        self.bot._token = None
        with patch.object(main._RequestsShim, "request") as request:
            with self.assertRaisesRegex(RuntimeError, "not logged in"):
                self.bot._api_delete_message(123, 456)
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
