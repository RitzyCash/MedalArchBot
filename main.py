import discord
import html
import io
import json
import os
import re
import requests
import yt_dlp
from urllib.parse import urljoin, urlparse

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# Configuration. Keep credentials in the environment rather than in source control.
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
TARGET_CHANNEL_ID = int(os.getenv("DISCORD_TARGET_CHANNEL_ID", "1494836456982708425"))
DB_FILE = "processed_clips.json"

# Discord's current default upload limit is 20 MiB for bots and webhooks. The
# effective limit can vary by context, so allow an override. Set to 0 to always
# post external links instead of attaching video files to Discord.
DISCORD_MAX_UPLOAD_BYTES = int(os.getenv("DISCORD_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))

PONE_RS_UPLOAD_URL = "https://pone.rs/upload"
PONE_RS_ROOT_URL = "https://pone.rs/"
UPLOADBAY_UPLOAD_URL = "https://uploadbay.net/upload.php"
UPLOADBAY_ROOT_URL = "https://uploadbay.net/"
UPLOAD_TIMEOUT = (10, 300)
DOWNLOAD_TIMEOUT = (10, 180)

# Which archive copy plays in the message when a clip is too large to attach to
# Discord. Discord only renders its own video player for a direct file link
# placed in the message body, so the bot resolves one of these share links to a
# playable URL. "uploadbay" (default) plays the Uploadbay copy, "poners" plays
# the pone.rs copy, and "none" posts plain links with no player.
VIDEO_EMBED_SOURCE = os.getenv("DISCORD_VIDEO_EMBED_SOURCE", "uploadbay").strip().lower()
VIDEO_EMBED_INTRO = "📦 Too large to attach to Discord — the clip is archived externally and plays from the message above."
VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v")
VIDEO_PROBE_TIMEOUT = (10, 30)

# --- DATABASE HELPERS ---
def load_processed_clips():
    if not os.path.exists(DB_FILE):
        return set()
    try:
        with open(DB_FILE, "r") as f:
            return set(json.load(f))
    except Exception as e:
        print(f"[ERROR] Failed to load database: {e}")
        return set()


def save_processed_clip(medal_url):
    processed = load_processed_clips()
    processed.add(medal_url)
    try:
        with open(DB_FILE, "w") as f:
            json.dump(list(processed), f, indent=4)
    except Exception as e:
        print(f"[ERROR] Failed to save to database: {e}")


# --- EXTERNAL ARCHIVE UPLOADERS ---
def _normalize_poners_url(candidate):
    """Accept only share URLs hosted by pone.rs, not its upload form URL."""
    if not isinstance(candidate, str):
        return None

    candidate = html.unescape(candidate.strip()).rstrip(".,;)]}")
    if not candidate:
        return None

    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate.startswith("/"):
        candidate = urljoin(PONE_RS_ROOT_URL, candidate)
    elif re.match(r"^(?:[\w-]+\.)*pone\.rs(?:/|$)", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None
    if host != "pone.rs" and not host.endswith(".pone.rs"):
        return None
    if parsed.path.rstrip("/").lower() in ("", "/upload"):
        return None
    return candidate


def _extract_poners_url(response):
    """Extract the archive URL from pone.rs' JSON, plain-text, or redirect response."""
    try:
        response_data = response.json()
    except (ValueError, TypeError, AttributeError):
        response_data = None

    if isinstance(response_data, dict):
        # pone.rs reports failures with HTTP 200 and a success flag, so a
        # rejected upload must be surfaced instead of silently discarded.
        if response_data.get("success") is False:
            reason = (
                response_data.get("description")
                or response_data.get("error")
                or response_data.get("errorcode")
                or "unknown error"
            )
            print(f"[ERROR] pone.rs rejected the upload: {reason}")

    for candidate in _iter_upload_url_candidates(response_data):
        upload_url = _normalize_poners_url(candidate)
        if upload_url:
            return upload_url

    response_text = getattr(response, "text", "") or ""
    text_urls = re.findall(
        r'''https?://(?:[\w-]+\.)*pone\.rs[^\s<>"']*''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in text_urls:
        upload_url = _normalize_poners_url(candidate)
        if upload_url:
            return upload_url

    # Some upload handlers redirect to the share page after saving the file.
    upload_url = _normalize_poners_url(getattr(response, "url", "") or "")
    if upload_url:
        return upload_url
    return None


def upload_to_poners(video_bytes, filename="clip.mp4", content_type="video/mp4"):
    try:
        files = {"files[]": (filename, video_bytes, content_type)}
        res = requests.post(PONE_RS_UPLOAD_URL, files=files, timeout=UPLOAD_TIMEOUT)
        res.raise_for_status()
        upload_url = _extract_poners_url(res)
        if upload_url:
            return upload_url
        print("[ERROR] pone.rs accepted the request, but no archive URL was found in its response.")
    except Exception as e:
        print(f"[ERROR] pone.rs upload failed: {e}")
    return None


def _normalize_uploadbay_url(candidate):
    """Accept only share URLs hosted by Uploadbay, not its upload form URL."""
    if not isinstance(candidate, str):
        return None

    candidate = html.unescape(candidate.strip()).rstrip(".,;)]}")
    if not candidate:
        return None

    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate.startswith("/"):
        candidate = urljoin(UPLOADBAY_ROOT_URL, candidate)
    elif re.match(r"^(?:www\.)?uploadbay\.net(?:/|$)", candidate, re.IGNORECASE):
        candidate = "https://" + candidate

    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None
    if host != "uploadbay.net" and not host.endswith(".uploadbay.net"):
        return None
    if parsed.path.rstrip("/").lower() in ("", "/upload.php"):
        return None
    return candidate


def _iter_upload_url_candidates(value):
    """Walk common JSON response shapes and yield possible upload URLs."""
    if isinstance(value, dict):
        preferred_keys = ("url", "share_url", "download_url", "file_url", "link", "files", "data")
        seen_keys = set()
        for key in preferred_keys:
            if key in value:
                seen_keys.add(key)
                yield from _iter_upload_url_candidates(value[key])
        for key, nested_value in value.items():
            if key not in seen_keys:
                yield from _iter_upload_url_candidates(nested_value)
    elif isinstance(value, (list, tuple)):
        for nested_value in value:
            yield from _iter_upload_url_candidates(nested_value)
    elif isinstance(value, str):
        yield value


def _extract_uploadbay_url(response):
    """Extract the public share link from JSON, plain text, or HTML responses."""
    try:
        response_data = response.json()
    except (ValueError, TypeError, AttributeError):
        response_data = None

    for candidate in _iter_upload_url_candidates(response_data):
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    response_text = getattr(response, "text", "") or ""
    # PHP upload handlers commonly return a URL in plain text or an anchor.
    html_candidates = re.findall(
        r'''(?:href|data-url)\s*=\s*["']([^"']+)["']''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in html_candidates:
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    text_urls = re.findall(
        r'''https?://(?:[\w-]+\.)*uploadbay\.net[^\s<>"']*''',
        response_text,
        re.IGNORECASE,
    )
    for candidate in text_urls:
        upload_url = _normalize_uploadbay_url(candidate)
        if upload_url:
            return upload_url

    # Some upload handlers redirect to the share page after saving the file.
    upload_url = _normalize_uploadbay_url(getattr(response, "url", ""))
    if upload_url:
        return upload_url
    return None


def upload_to_uploadbay(video_bytes, filename="clip.mp4", content_type="video/mp4"):
    """Upload using Uploadbay's fileToUpload multipart field without a hard-coded browser cookie."""
    headers = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://uploadbay.net",
        "Referer": UPLOADBAY_ROOT_URL,
    }
    try:
        files = {"fileToUpload": (filename, io.BytesIO(video_bytes), content_type)}
        res = requests.post(
            UPLOADBAY_UPLOAD_URL,
            files=files,
            headers=headers,
            timeout=UPLOAD_TIMEOUT,
        )
        res.raise_for_status()
        upload_url = _extract_uploadbay_url(res)
        if upload_url:
            print(f"[SUCCESS] Uploadbay URL: {upload_url}")
            return upload_url
        print("[ERROR] Uploadbay accepted the request, but no share URL was found in its response.")
    except Exception as e:
        print(f"[ERROR] Uploadbay upload failed: {e}")
    return None


# --- VIDEO EMBED (DISCORD NATIVE PLAYER) ---
def _looks_like_video_url(url):
    return urlparse(url).path.lower().endswith(VIDEO_EXTENSIONS)


def _direct_video_candidates(share_url, filename=""):
    """Build the direct-file URLs that could hold the archived video.

    Discord's media proxy only plays a URL that points straight at a video
    file. Uploadbay hands out direct links of the form
    https://uploadbay.net/uploads/<id>.mp4, so the extension is normally
    already there; if the response ever drops it, it can be restored from
    the clip's own file name.
    """
    if not share_url:
        return []

    if _looks_like_video_url(share_url):
        return [share_url]

    parsed = urlparse(share_url)
    extension = os.path.splitext(filename or "")[1].lower()
    if extension and re.search(r"/uploads/[^/]+$", parsed.path, re.IGNORECASE):
        return [share_url + extension]
    return []


def _probe_video_url(url):
    """Check that a URL really serves a video, so Discord can play it."""
    try:
        res = requests.get(
            url,
            headers={"Range": "bytes=0-0", "Accept": "video/*"},
            timeout=VIDEO_PROBE_TIMEOUT,
            stream=True,
        )
    except requests.RequestException as e:
        print(f"[WARNING] Video embed probe failed for {url}: {e}")
        return False

    try:
        headers = getattr(res, "headers", None) or {}
        content_type = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
        status_code = getattr(res, "status_code", 0)
        playable = status_code in (200, 206) and content_type.startswith("video/")
        if not playable:
            print(
                f"[WARNING] {url} did not serve a video "
                f"(status {status_code}, type {content_type or 'unknown'})."
            )
        return playable
    except Exception as e:
        print(f"[WARNING] Video embed probe failed for {url}: {e}")
        return False
    finally:
        close = getattr(res, "close", None)
        if callable(close):
            close()


def resolve_video_embed_url(share_url, filename=""):
    """Return a direct, playable video URL for a share link, or None."""
    for candidate in _direct_video_candidates(share_url, filename):
        if _probe_video_url(candidate):
            return candidate
    return None


# --- DISCORD WEBHOOK HELPERS ---
def make_discord_payload(
    clip_data,
    medal_url,
    poners_url=None,
    uploadbay_url=None,
    external_only=False,
    archive_notes=None,
):
    title = str(clip_data.get("title") or "Untitled Clip")[:256]
    creator = str(clip_data.get("creator") or "Unknown User")[:1024]
    fields = [
        {"name": "Creator", "value": creator, "inline": True},
        {"name": "Uploaded On", "value": str(clip_data.get("upload_date") or "Unknown Date")[:1024], "inline": True},
        {"name": "Source Link", "value": f"[Original Clip]({medal_url})", "inline": True},
    ]
    # Both archive copies live inside the embed. A bare URL in the message body
    # makes Discord render an unfurl preview card, whereas a link inside an
    # embed field stays a clean, clickable link with no preview underneath.
    if poners_url:
        fields.append({"name": "pone.rs Archive", "value": f"[Open archived clip]({poners_url})", "inline": False})
    if uploadbay_url:
        fields.append({"name": "Uploadbay Archive", "value": f"[Open archived clip]({uploadbay_url})", "inline": False})
    for note in archive_notes or []:
        fields.append({"name": "Archive Notice", "value": str(note)[:1024], "inline": False})

    embed = {
        "title": title,
        "color": 16711680,
        "fields": fields,
    }
    if external_only:
        embed["description"] = "This clip is too large to attach to Discord; open the archive links in this embed."

    payload = {"embeds": [embed]}
    if uploadbay_url or external_only:
        # Plain text only, and deliberately no URL: Discord does not render its
        # own media embed for a message that already carries an embed, so the
        # video player is posted as a separate message (see post_video_to_discord).
        payload["content"] = VIDEO_EMBED_INTRO
    return payload


def post_video_to_discord(video_url):
    """Post the archived clip on its own message so Discord plays it.

    Discord only renders its own media embed for a message that contains
    nothing but the link. A message that already carries an embed gets the
    embed only, so the player has to be posted separately.
    """
    if not WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL is not configured.")
        return None

    try:
        return requests.post(WEBHOOK_URL, json={"content": video_url}, timeout=DOWNLOAD_TIMEOUT)
    except requests.RequestException as e:
        print(f"[ERROR] Discord video post failed: {e}")
        return None


def post_to_discord(payload, video_bytes=None, filename="clip.mp4", content_type="video/mp4"):
    if not WEBHOOK_URL:
        print("[ERROR] DISCORD_WEBHOOK_URL is not configured.")
        return None

    try:
        if video_bytes is None:
            return requests.post(WEBHOOK_URL, json=payload, timeout=DOWNLOAD_TIMEOUT)

        files = {"file": (filename, io.BytesIO(video_bytes), content_type)}
        data = {"payload_json": json.dumps(payload)}
        return requests.post(
            WEBHOOK_URL,
            data=data,
            files=files,
            timeout=UPLOAD_TIMEOUT,
        )
    except requests.RequestException as e:
        print(f"[ERROR] Discord webhook request failed: {e}")
        return None


def is_discord_upload_too_large(response):
    """Recognize Discord's standard 413/40005 errors and equivalent messages."""
    if response is None:
        return False
    if getattr(response, "status_code", None) == 413:
        return True

    try:
        error_data = response.json()
    except (ValueError, TypeError, AttributeError):
        error_data = {}

    if isinstance(error_data, dict) and str(error_data.get("code")) == "40005":
        return True

    error_text = " ".join(
        str(part)
        for part in (
            getattr(response, "text", ""),
            error_data.get("message", "") if isinstance(error_data, dict) else "",
            error_data.get("error", "") if isinstance(error_data, dict) else "",
        )
    ).lower()
    return bool(
        re.search(
            r"request entity too large|payload too large|file.{0,40}too large|"
            r"too large.{0,40}file|maximum.{0,40}(?:file|upload|size)|"
            r"exceeds?.{0,40}(?:limit|maximum|size)",
            error_text,
        )
    )


def discord_post_succeeded(response):
    return response is not None and getattr(response, "status_code", None) in (200, 204)


# --- MEDAL EXTRACTOR ---
def get_medal_clip_data(medal_url):
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "best",
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(medal_url, download=False)

            # Format the raw upload date string (YYYYMMDD -> YYYY-MM-DD)
            raw_date = info.get("upload_date")
            formatted_date = "Unknown Date"
            if raw_date and len(raw_date) == 8:
                formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"

            extension = re.sub(r"[^a-zA-Z0-9]", "", str(info.get("ext") or "mp4")).lower() or "mp4"
            content_type = {
                "mp4": "video/mp4",
                "mov": "video/quicktime",
                "qt": "video/quicktime",
                "webm": "video/webm",
            }.get(extension, "application/octet-stream")

            return {
                "title": info.get("title", "Untitled Clip"),
                "creator": info.get("uploader", "Unknown User"),
                "upload_date": formatted_date,
                "video_url": info.get("url"),
                "filename": f"clip.{extension}",
                "content_type": content_type,
            }
    except Exception as e:
        print(f"[ERROR] yt-dlp failed to extract clip: {e}")
        return None


# --- PROCESS AND UPLOAD ---
async def process_medal_url(medal_url):
    processed_clips = load_processed_clips()
    if medal_url in processed_clips:
        return False

    print(f"[INFO] Processing new clip: {medal_url}")
    clip_data = get_medal_clip_data(medal_url)

    if not clip_data or not clip_data.get("video_url"):
        print("[ERROR] Could not extract direct video URL.")
        return False

    print(f"[INFO] Extract successful! Downloading clip: {clip_data['title']}")
    try:
        video_res = requests.get(clip_data["video_url"], timeout=DOWNLOAD_TIMEOUT)
        video_res.raise_for_status()
    except requests.RequestException as e:
        print(f"[ERROR] Failed to download clip: {e}")
        return False

    video_bytes = video_res.content
    filename = clip_data.get("filename", "clip.mp4")
    content_type = clip_data.get("content_type", "video/mp4")

    print("[INFO] Uploading backup copy to pone.rs...")
    poners_url = upload_to_poners(video_bytes, filename, content_type)
    archive_notes = []
    if poners_url:
        print(f"[SUCCESS] pone.rs Backup URL: {poners_url}")
    else:
        print("[WARNING] pone.rs archive failed; falling back to Uploadbay for this clip.")
        archive_notes.append("The pone.rs archive failed for this clip; only the Uploadbay copy was stored.")

    exceeds_configured_limit = len(video_bytes) > DISCORD_MAX_UPLOAD_BYTES
    uploadbay_url = None
    if exceeds_configured_limit:
        print(
            f"[INFO] Clip is {len(video_bytes)} bytes, over the Discord attachment limit "
            f"({DISCORD_MAX_UPLOAD_BYTES} bytes); skipping the Discord file upload."
        )
    if exceeds_configured_limit or not poners_url:
        # Uploadbay is a second archive copy for oversized clips, and the
        # fallback archive whenever the pone.rs upload did not produce a link.
        if exceeds_configured_limit:
            print("[INFO] Uploading a second archive copy to Uploadbay...")
        else:
            print("[INFO] Uploading a fallback archive copy to Uploadbay...")
        uploadbay_url = upload_to_uploadbay(video_bytes, filename, content_type)

        if not poners_url and not uploadbay_url:
            print("[ERROR] No external archive upload succeeded; leaving the clip unprocessed for retry.")
            return False

    # Resolved lazily: only a clip that is not attached to Discord gets a video
    # player, and the source is probed at most once per clip.
    video_embed_url = None
    video_embed_resolved = False

    def resolve_video_embed():
        nonlocal video_embed_url, video_embed_resolved
        if video_embed_resolved:
            return video_embed_url
        video_embed_resolved = True

        source = VIDEO_EMBED_SOURCE
        if source not in ("uploadbay", "poners"):
            if source not in ("none", ""):
                print(f"[WARNING] Unknown DISCORD_VIDEO_EMBED_SOURCE '{source}'; posting links only.")
            return None

        share_url = uploadbay_url if source == "uploadbay" else poners_url
        if not share_url:
            print(f"[WARNING] No {source} archive link is available for the video player.")
            return None

        video_embed_url = resolve_video_embed_url(share_url, filename)
        if video_embed_url:
            print(f"[SUCCESS] Video player URL: {video_embed_url}")
        else:
            print("[WARNING] No playable direct video URL was found; posting archive links only.")
        return video_embed_url

    def post_video_message(video_url):
        """Post the clip on its own message so Discord renders a video player.

        This is a separate webhook call on purpose: Discord does not render
        its media embed for a message that already carries an embed. It is
        sent before the archive embed, so the clip plays above the details.
        """
        if not video_url:
            return
        print("[INFO] Posting the clip as a separate message so Discord plays it...")
        res = post_video_to_discord(video_url)
        if discord_post_succeeded(res):
            print("[SUCCESS] Posted the video message to Discord.")
        else:
            status = getattr(res, "status_code", None)
            print(
                f"[WARNING] The video message could not be posted (status {status}); "
                "the archive links in the embed below are unaffected."
            )

    payload = make_discord_payload(
        clip_data,
        medal_url,
        poners_url=poners_url,
        uploadbay_url=uploadbay_url,
        external_only=exceeds_configured_limit,
        archive_notes=archive_notes,
    )
    if exceeds_configured_limit:
        # The player goes out first so the clip plays above the archive embed.
        post_video_message(resolve_video_embed())
    post_res = post_to_discord(
        payload,
        video_bytes=None if exceeds_configured_limit else video_bytes,
        filename=filename,
        content_type=content_type,
    )

    if discord_post_succeeded(post_res):
        print("[SUCCESS] Posted clip archive to Discord successfully!")
        save_processed_clip(medal_url)
        return True

    # The actual webhook limit can be lower than the configured threshold. If
    # Discord rejects an attachment for its size, retry as a link-only embed.
    if not exceeds_configured_limit and is_discord_upload_too_large(post_res):
        print("[INFO] Discord rejected the attachment as too large; retrying with archive links only.")
        if not uploadbay_url:
            print("[INFO] Uploading an archive copy to Uploadbay for the link-only post...")
            uploadbay_url = upload_to_uploadbay(video_bytes, filename, content_type)
        if not poners_url and not uploadbay_url:
            print("[ERROR] No external archive upload succeeded; leaving the clip unprocessed for retry.")
            return False

        link_payload = make_discord_payload(
            clip_data,
            medal_url,
            poners_url=poners_url,
            uploadbay_url=uploadbay_url,
            external_only=True,
            archive_notes=archive_notes,
        )
        # The player goes out first so the clip plays above the archive embed.
        post_video_message(resolve_video_embed())
        link_post_res = post_to_discord(link_payload)
        if discord_post_succeeded(link_post_res):
            print("[SUCCESS] Posted link-only archive to Discord successfully!")
            save_processed_clip(medal_url)
            return True
        if link_post_res is not None:
            print(
                f"[ERROR] Link-only webhook post failed with status "
                f"{link_post_res.status_code}: {link_post_res.text}"
            )
        return False

    if post_res is not None:
        print(f"[ERROR] Webhook upload failed with status {post_res.status_code}: {post_res.text}")
    return False


# --- DISCORD BOT EVENTS ---
@client.event
async def on_ready():
    print(f"[READY] Logged in as {client.user} (ID: {client.user.id})")

    channel = client.get_channel(TARGET_CHANNEL_ID)
    if not channel:
        print("[ERROR] Target channel not found. Check DISCORD_TARGET_CHANNEL_ID.")
        return

    processed_clips = load_processed_clips()
    first_run = not os.path.exists(DB_FILE)

    if first_run:
        print("[INITIALIZATION] First run detected! Scanning channel history to log existing clips...")
    else:
        print("[CATCH-UP] Scanning channel history for missed clips while offline...")

    found_count = 0
    async for msg in channel.history(limit=200, oldest_first=True):
        if "medal.tv/" in msg.content and "/clips/" in msg.content:
            urls = re.findall(r"https?://[^\s]+", msg.content)
            medal_url = next((u for u in urls if "medal.tv" in u), None)

            if medal_url:
                if first_run:
                    save_processed_clip(medal_url)
                    found_count += 1
                elif medal_url not in processed_clips:
                    await process_medal_url(medal_url)

    if first_run:
        print(
            f"[INITIALIZATION COMPLETE] Marked {found_count} existing clips as archived. "
            "Future clips will now auto-upload."
        )
    else:
        print("[CATCH-UP COMPLETE] Finished catching up on offline messages.")


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    if message.channel.id != TARGET_CHANNEL_ID:
        return

    if "medal.tv/" in message.content and "/clips/" in message.content:
        urls = re.findall(r"https?://[^\s]+", message.content)
        medal_url = next((u for u in urls if "medal.tv" in u), None)

        if medal_url:
            await process_medal_url(medal_url)


def run_bot():
    if not DISCORD_BOT_TOKEN:
        raise RuntimeError("Set the DISCORD_BOT_TOKEN environment variable before starting the bot.")
    if not WEBHOOK_URL:
        raise RuntimeError("Set the DISCORD_WEBHOOK_URL environment variable before starting the bot.")
    if DISCORD_MAX_UPLOAD_BYTES < 0:
        raise RuntimeError("DISCORD_MAX_UPLOAD_BYTES must be zero or greater.")
    client.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    run_bot()
