# 微信聊天导出 · 语音增强版

**简体中文** · [English](README.en.md)

在 Mac 上按会话和日期筛选聊天记录，单独保存 WAV 或 MP3，并用 faster-whisper 在本机转写中文语音。音频和转写可分别勾选。

**先确认使用条件**　导出真实会话需要本机已有、与该账号匹配的密钥缓存 `~/.wechat_exporter/keys.json`。本版不提供密钥提取或微信重签功能。没有缓存时，可以用虚构会话体验预览。独立语音导出依赖微信 4.x 本地保存的媒体，图片能否显示也取决于已有缓存。

## 项目来源与改动

本项目是 [liangyeshier/wechat-exporter](https://github.com/liangyeshier/wechat-exporter) 的 Fork，基于 [v0.2.2 · `2bcc3f7`](https://github.com/liangyeshier/wechat-exporter/tree/2bcc3f75325293d695b6d557000564c710894d87) 开发，保留上游提交历史。[对比语音增强版与上游 v0.2.2 的改动](https://github.com/Shuhong-BNU/wechat-exporter/compare/2bcc3f75325293d695b6d557000564c710894d87...main)。

上游提供了会话筛选、多格式导出、SILK 解码和可选的本地语音转写。本版增加了独立 WAV / MP3 导出、音频与消息及转写的关联，以及使用相对路径的 macOS 启动器。各启动入口统一使用已有密钥缓存，运行时离线加载转写模型。

## 安装与演示

建议使用 Apple Silicon Mac 和 Python 3.12。在仓库根目录执行下列命令。安装依赖需要网络，演示模式只允许预览虚构数据。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-voice.txt
WECHAT_EXPORTER_DEMO=1 bash 启动语音版.command
```

- **WAV** 可直接导出，无需下载语音模型。
- **MP3** 需要带 libmp3lame 的 FFmpeg。支持 Homebrew 默认安装位置 `/opt/homebrew/bin` 和 `/usr/local/bin`。
- **中文转写** 需要先联网下载一次多语言 base 模型，缓存约 141 MiB。关闭演示窗口后执行下方命令。识别使用 CPU 和 int8，在本机完成。

```bash
.venv/bin/python -c 'from faster_whisper.utils import download_model; download_model("base")'
```

## 启动与导出

双击 `启动语音版.command`。如已安装 Xcode 命令行工具，也可执行 `bash macos/build.sh` 生成本地签名的 `微信聊天导出（语音版）.app`。将应用留在项目根目录，拖到 Dock 即可固定。移动项目后请重建 Python 虚拟环境。

1. 选择有权访问的账号，再选择联系人或群聊，设置起止日期。
2. 选择 HTML、TXT、CSV、PDF 或 A4 图片，可同时勾选 WAV 和 MP3。只导出音频时，取消默认勾选的 HTML。需要转写时另勾选“语音转文字(慢)”。
3. 点击“预览 / 加载消息”，排除不需要的消息，点击“导出”。转写在导出时执行。

默认输出到桌面。独立音频保存在 `语音文件/`，文件名包含日期、时间、发送者、消息序号和本地 ID。重名时会追加编号。归档校验 JSON 按消息记录音频路径和转写结果。重复导出同一会话和日期范围前，请先备份旧的聊天文档及清单。

## 隐私与验证范围

选择账号会处理该账号的联系人和消息数据库。会话与日期筛选限定最终导出的内容。明文副本和转写缓存可能保留在 `~/.wechat_exporter/voice-edition/`。请检查桌面是否开启云同步，反馈问题时仅使用虚构数据。[本地数据边界](SECURITY.md)

本版已在一台 Apple Silicon Mac 上用合成数据验证独立音频导出、离线中文转写和归档关联，并完成启动器构建。其他 Mac 的全新安装及真实账号兼容性尚未验证。

## 许可

保留上游版权声明和 [MIT 许可证](LICENSE)。第三方依赖及模型适用各自许可。本项目与微信官方无隶属关系。请仅处理有权访问和导出的数据，并阅读[上游免责声明](DISCLAIMER.md)。
