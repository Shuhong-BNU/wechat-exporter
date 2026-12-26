#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
name="微信聊天导出（语音版）.app"
if [ -e "$name" ] || [ -L "$name" ]; then
    echo "已存在 $name，已保留原文件。"
    exit 1
fi
stage=$(mktemp -d "${TMPDIR:-/tmp}/voice-build.XXXXXXXX")
bundle="$stage/$name"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources"
/usr/bin/clang -fobjc-arc -framework AppKit macos/launcher.m -o "$bundle/Contents/MacOS/VoiceLauncher"
cp macos/Voice.icns "$bundle/Contents/Resources/"
cp macos/Info.plist "$bundle/Contents/"
/usr/bin/codesign --sign - --force "$bundle"
/usr/bin/codesign --verify --strict "$bundle"
mv -n "$bundle" .
rmdir "$stage"
echo "已创建 $PWD/$name"
