# Discord Stream Farmer

Lightweight, ultra-low resource headless Discord Go Live streamer for farming the Discord Streaming Badge.

Forked and stripped down to focus exclusively on background streaming with minimal CPU and 0% GPU usage.

## Features

- **Silence-Only Mode**: Sends only Opus silence frames (`OPUS_SILENCE = b"\xf8\xff\xfe"`) — no FFmpeg, no video decoding/encoding, 0% GPU, negligible CPU.
- **10-Hour Session Rollover**: Discord discards continuous Go Live sessions that run past ~10 hours. The farmer automatically streams for **9h 50m**, takes a **10m 15s** cooldown break, saves progress to `session.json`, and starts a fresh stream cycle so every hour counts.
- **Background Optimized**: Runs at below-normal process priority on Windows (`os.nice(10)` on Linux/macOS) so it stays out of the way while gaming.
- **Optional Alt Viewer (Option 3)**: Supports an alt account token that automatically joins the voice channel and watches the stream (`Opcode 20 STREAM_WATCH`), since Discord requires at least 1 viewer for hours to count.
- **Persistent Session (`session.json`)**: Saves your token, `cf_clearance` cookie, last voice channel, alt viewer token, and claimed hours locally.

## Requirements

- Python 3.10+
- `cryptography>=41.0.0`
- `dave.py>=1.1.0`

No FFmpeg or external media tools are required.

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

2. Run the script:
   ```bash
   python stream_farmer.py
   ```

3. On first launch, enter:
   - Your Discord account **token**
   - Your **`cf_clearance`** cookie header

4. (Recommended) Select **Option 3** in the menu to add an **alt account token** so an automated viewer joins and watches your stream. Alternatively, have a friend or second client sit in the voice channel.

5. Select **Option 1** (`Start Stream Farmer`) and enter a voice channel ID or link (or join a voice channel in Discord first for auto-detection).

## Requirements for Hours to Count

1. **At least 1 viewer** must be in the voice channel or watching your stream (solo streams with 0 viewers do not count).
2. In Discord: **User Settings → Data & Privacy → "Use data to personalize my Discord experience"** must be **ON**.
3. Badge progression typically syncs within 24–48 hours.

## Notes

- Using self-bots or automated user tokens is against Discord's Terms of Service. Use at your own risk.
- `session.json` contains your credentials — keep it private and never commit it.
