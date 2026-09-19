import discord
import requests
import re
import io
import json
import os
import yt_dlp
from datetime import datetime

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# Configuration
DISCORD_BOT_TOKEN = "MTU0NDM0NDg1MDc1MTU1MzYwNg.G-GGp5.l7qj6BqW9Repqp7uGoR1ewXMeWWTYsHCcXzvI8"
WEBHOOK_URL = "https://discord.com/api/webhooks/1544746716065042613/8SwF-5kfvzRAnGnppAgzbxwD63KCpalLh6JZzX5cr_o-jXbfIBx6mI1QegPGTLravy-r"
TARGET_CHANNEL_ID = 1494836456982708425  # Replace with your numeric Channel ID
DB_FILE = "processed_clips.json"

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

# --- PONE.RS UPLOADER ---
def upload_to_poners(video_bytes, filename="clip.mp4"):
    try:
        files = {'files[]': (filename, video_bytes, 'video/mp4')}
        res = requests.post("https://pone.rs/upload", files=files)
        
        if res.status_code == 200:
            data = res.json()
            if isinstance(data, list) and len(data) > 0:
                return data[0].get("url")
            elif isinstance(data, dict):
                return data.get("url") or data.get("files", [{}])[0].get("url")
    except Exception as e:
        print(f"[ERROR] pone.rs upload failed: {e}")
    return None

# --- MEDAL EXTRACTOR ---
def get_medal_clip_data(medal_url):
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'format': 'best',
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(medal_url, download=False)
            
            # Format the raw upload date string (YYYYMMDD -> YYYY-MM-DD)
            raw_date = info.get("upload_date")
            formatted_date = "Unknown Date"
            if raw_date and len(raw_date) == 8:
                formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"

            return {
                "title": info.get("title", "Untitled Clip"),
                "creator": info.get("uploader", "Unknown User"),
                "upload_date": formatted_date,
                "video_url": info.get("url")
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
    
    if clip_data and clip_data["video_url"]:
        print(f"[INFO] Extract successful! Downloading clip: {clip_data['title']}")
        video_res = requests.get(clip_data["video_url"])
        
        if video_res.status_code == 200:
            video_bytes = video_res.content
            
            print("[INFO] Uploading backup copy to pone.rs...")
            poners_url = upload_to_poners(video_bytes)
            if poners_url:
                print(f"[SUCCESS] pone.rs Backup URL: {poners_url}")

            # Build Embed Fields with Creator, Date, Source, and pone.rs Mirror
            fields = [
                {"name": "Creator", "value": clip_data["creator"], "inline": True},
                {"name": "Uploaded On", "value": clip_data["upload_date"], "inline": True},
                {"name": "Source Link", "value": f"[Original Clip]({medal_url})", "inline": True}
            ]
            if poners_url:
                fields.append({"name": "Backup Mirror", "value": f"[pone.rs Permanent Link]({poners_url})", "inline": False})

            payload = {
                "embeds": [{
                    "title": clip_data["title"],
                    "color": 16711680,
                    "fields": fields
                }]
            }
            
            video_file = io.BytesIO(video_bytes)
            files = {
                'file': ('clip.mp4', video_file, 'video/mp4'),
                'payload_json': (None, json.dumps(payload), 'application/json')
            }
            
            post_res = requests.post(WEBHOOK_URL, files=files)
            if post_res.status_code in [200, 204]:
                print("[SUCCESS] Posted video to Discord Webhook successfully!")
                save_processed_clip(medal_url)
                return True
            else:
                print(f"[ERROR] Webhook upload failed with status {post_res.status_code}: {post_res.text}")
    else:
        print("[ERROR] Could not extract direct video URL.")
    return False

# --- DISCORD BOT EVENTS ---
@client.event
async def on_ready():
    print(f"[READY] Logged in as {client.user} (ID: {client.user.id})")
    
    channel = client.get_channel(TARGET_CHANNEL_ID)
    if not channel:
        print("[ERROR] Target channel not found. Check TARGET_CHANNEL_ID.")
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
            urls = re.findall(r'https?://[^\s]+', msg.content)
            medal_url = next((u for u in urls if "medal.tv" in u), None)
            
            if medal_url:
                if first_run:
                    save_processed_clip(medal_url)
                    found_count += 1
                else:
                    if medal_url not in processed_clips:
                        await process_medal_url(medal_url)

    if first_run:
        print(f"[INITIALIZATION COMPLETE] Marked {found_count} existing clips as archived. Future clips will now auto-upload.")
    else:
        print("[CATCH-UP COMPLETE] Finished catching up on offline messages.")

@client.event
async def on_message(message):
    if message.author == client.user:
        return

    if message.channel.id != TARGET_CHANNEL_ID:
        return

    if "medal.tv/" in message.content and "/clips/" in message.content:
        urls = re.findall(r'https?://[^\s]+', message.content)
        medal_url = next((u for u in urls if "medal.tv" in u), None)
        
        if medal_url:
            await process_medal_url(medal_url)

client.run(DISCORD_BOT_TOKEN)
