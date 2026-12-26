# WeChat Exporter · Voice Edition

[简体中文](README.md) · **English**

Filter chats by conversation and date, save voice messages as WAV or MP3 files, and transcribe Mandarin locally with faster-whisper. Audio export and transcription can be enabled independently.

**Before you start** — Exporting real conversations requires an existing, compatible key cache for the selected account at `~/.wechat_exporter/keys.json`. This edition does not extract keys or re-sign WeChat. Without a cache, you can preview fictional conversations in demo mode. Audio export requires locally available WeChat 4.x media. Image availability also depends on the existing cache.

## Credits and changes

This fork of [liangyeshier/wechat-exporter](https://github.com/liangyeshier/wechat-exporter) builds on [v0.2.2 · `2bcc3f7`](https://github.com/liangyeshier/wechat-exporter/tree/2bcc3f75325293d695b6d557000564c710894d87) and preserves the upstream commit history. [Compare the Voice Edition with v0.2.2](https://github.com/Shuhong-BNU/wechat-exporter/compare/2bcc3f75325293d695b6d557000564c710894d87...main).

The upstream project provides conversation filters, multi-format exports, SILK decoding, and optional local transcription. This edition adds standalone WAV and MP3 export, links each audio file to its message and transcript, and includes a macOS launcher that uses relative paths. All entry points use existing cached keys and load the transcription model offline at runtime.

## Install and preview

We recommend an Apple Silicon Mac with Python 3.12. Run these commands from the repository root. Installing dependencies requires internet access. Demo mode only previews fictional conversations.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-voice.txt
WECHAT_EXPORTER_DEMO=1 bash 启动语音版.command
```

- **WAV** export works without downloading a speech model.
- **MP3** export requires FFmpeg with libmp3lame. The app checks the default Homebrew locations, `/opt/homebrew/bin` and `/usr/local/bin`.
- **Mandarin transcription** requires a one-time download of the multilingual base model, about 141 MiB. Close the demo window and run the command below. Inference runs locally on the CPU using int8.

```bash
.venv/bin/python -c 'from faster_whisper.utils import download_model; download_model("base")'
```

## Launch and export

Double-click `启动语音版.command`. With Xcode Command Line Tools installed, you can also run `bash macos/build.sh` to build a locally signed launcher named `微信聊天导出（语音版）.app`. Keep it in the repository root and drag it to the Dock for quick access. Recreate the Python virtual environment if you move the project.

1. Select an account you have permission to access, choose a contact or group, and set the start and end dates.
2. Choose HTML, TXT, CSV, PDF, or A4 images. You can also select WAV, MP3, or both. For audio alone, clear the default HTML checkbox. To include transcripts, select **语音转文字(慢)**.
3. Click **预览 / 加载消息** to preview messages, exclude any you want to skip, then click **导出**. Transcription runs during export.

Files go to the Desktop by default. The `语音文件/` subfolder contains each clip, named by date, time, sender, message sequence, and local ID. A numeric suffix prevents audio filename collisions. The JSON manifest maps audio paths and transcripts to individual messages. Back up chat documents and manifests before exporting the same conversation and date range again.

## Privacy and testing

Selecting an account processes its contacts and message databases. The conversation and date filters control the final export. Plaintext database copies and cached transcripts may remain in `~/.wechat_exporter/voice-edition/`. Check whether your Desktop syncs to the cloud. Use only fictional data in bug reports. [Local data policy in Chinese](SECURITY.md)

Standalone audio export, offline Mandarin transcription, and message-to-file mapping were tested with synthetic data on one Apple Silicon Mac. The launcher also built successfully. Fresh installation on another Mac and compatibility with real accounts remain unverified.

## License

This project retains the upstream copyright notice and [MIT license](LICENSE). Third-party dependencies and models have their own licenses. This is an independent project unaffiliated with WeChat. Process only data you have permission to access and export. [Upstream disclaimer in Chinese](DISCLAIMER.md)
