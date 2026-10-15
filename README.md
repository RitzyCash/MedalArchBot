# MedalArchBot

The bot watches the configured Discord channel for Medal clip links, downloads each new clip, and archives it.

## Configuration

Install the dependencies in `requirements.txt`, then set these environment variables before running `python main.py`:

- `DISCORD_BOT_TOKEN` — bot token.
- `DISCORD_WEBHOOK_URL` — webhook used to post the archive embed.
- `DISCORD_TARGET_CHANNEL_ID` — channel to watch (defaults to the ID currently configured by the project).
- `DISCORD_MAX_UPLOAD_BYTES` — maximum size to attach directly to Discord. Defaults to 20 MiB, Discord's current default for bots and webhooks; the effective limit can vary by context, so set this to the actual webhook limit if it differs. Set it to `0` to always post external archive links instead of attaching files.
- `DISCORD_VIDEO_EMBED_SOURCE` — which archive copy plays in the message when a clip is too large to attach. `uploadbay` (default) plays the Uploadbay copy, `poners` plays the pone.rs copy, and `none` posts plain links with no player.

For clips over the configured limit, the bot skips the Discord attachment, uploads the clip to both pone.rs and Uploadbay, and posts the available archive links. Every archive link is rendered as a field inside the Discord embed ("pone.rs Archive" and "Uploadbay Archive"), so nothing is left stranded in the message body.

When a clip is not attached to Discord, the bot posts **two** messages: the archive embed first, then the clip itself on its own message. The second message contains nothing but the bare video URL, which is what makes Discord render its own video player.

The split is required by Discord: it does not render its media embed for a message that already carries an embed, and it never unfurls a link that sits inside an embed field. Putting the URL in the same message as the embed therefore produces the embed only, with no player. The order (embed, then video) matches the small-clip case, where the embed is followed by the attached file.

Uploadbay hands out direct file links such as `https://uploadbay.net/uploads/NfXEijADl.mp4`, so the share link is already the file itself. The URL is verified before use — the bot makes a ranged request and checks that the response is a `video/*` content type, because a landing page would only produce a generic link preview. If nothing playable is found, the bot posts the archive embed on its own.

If the video message cannot be posted, the bot logs a warning and still treats the clip as processed, because the archive links in the embed are already live.

Note that UploadBay's terms of use forbid using it "as a source for videos that are streamed on sites other than UploadBay.net directly", which a Discord player arguably is. Set `DISCORD_VIDEO_EMBED_SOURCE=poners` to stream the pone.rs copy instead; pone.rs serves its files from `u.pone.rs`-style direct links and does not restrict hotlinking.

If the pone.rs upload fails, the bot falls back to Uploadbay so the clip is never posted without an archive link, and the embed gets an "Archive Notice" field explaining that only the Uploadbay copy was stored. pone.rs reports failures with an HTTP 200 and a `success: false` body, so the bot checks that flag and logs the service's error description rather than treating the response as a successful upload.

If Discord rejects an attachment below the configured limit with a recognized file-size error, the bot uploads the missing Uploadbay copy, then retries with a link-only post that includes the video player and the archive links it already collected. A clip is marked processed only after Discord accepts the archive post.

pone.rs is sent as a multipart request to `https://pone.rs/upload` using the `files[]` field. The bot extracts the archive URL from a JSON, plain-text, or redirect response and only accepts URLs hosted on pone.rs.

Uploadbay is sent as a multipart request to `https://uploadbay.net/upload.php` using its `fileToUpload` field. The bot extracts the share URL from a JSON, plain-text, HTML, or redirect response. It does not store or send a browser `cf_clearance` cookie; that cookie is temporary and tied to a browser/session. If Uploadbay's Cloudflare challenge blocks server-side requests, use an official upload API or have the service allow the bot's server rather than embedding a captured browser cookie.

## Credentials

Do not commit bot tokens or webhook URLs. If credentials have already appeared in Git history, rotate/revoke them in Discord and use the replacements as environment variables; removing them from the current source file does not remove them from previous commits.

## Tests

Run the unit tests with:

```sh
python -m unittest discover -s tests
```
