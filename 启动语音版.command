#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    echo "请先在项目目录按照 README.md 安装 Python 环境。"
    exit 1
fi
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
export WECHAT_EXPORTER_APP_ICON="$PWD/macos/Voice.icns"
exec .venv/bin/python app.py
