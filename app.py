#!/usr/bin/env python3
"""Local macOS chat archive and voice exporter."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from werkzeug.serving import make_server

from core import constants, db_decryptor, db_reader, key_cache, locator, message_parser
from core.media import MediaResolver, silk_to_wav  # noqa: E402
from core.models import Contact, ExportBundle, Layout, Message  # noqa: E402
from export import pipeline

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"


# --------------------------------------------------------------------------- #
# Module globals: a per-account opened "session" so repeated requests do not
# re-decrypt. Keyed by account_id. Guarded by a lock (Flask is multi-threaded).
# --------------------------------------------------------------------------- #
_SESSIONS: Dict[str, "Session"] = {}
_SESSIONS_LOCK = threading.RLock()

# Resolved media (avatars/images/voice WAV) served to the preview, keyed by an
# opaque token -> absolute path on disk. Files live in a per-session temp dir.
_MEDIA_FILES: Dict[str, str] = {}
_MEDIA_LOCK = threading.RLock()

# Generated export files made downloadable, keyed by token -> abs path.
_EXPORT_FILES: Dict[str, str] = {}
_EXPORT_LOCK = threading.RLock()

# Default output directory.
DEFAULT_OUT_DIR = os.path.join(constants.HOME, "Desktop")
VOICE_TRANSCRIPTION_AVAILABLE = all(
    importlib.util.find_spec(name) is not None
    for name in ("faster_whisper", "numpy")
)
DEMO_MODE = os.environ.get("WECHAT_EXPORTER_DEMO", "").strip() == "1"

_DEMO_ACCOUNT = "wxid_demo_local_only"
_DEMO_CONTACTS = [
    {"username": "wxid_demo_alice", "display_name": "林小满（演示）",
     "wechat_id": "demo_alice", "is_group": False, "is_official": False,
     "message_count": 128},
    {"username": "wxid_demo_bob", "display_name": "陈知行（演示）",
     "wechat_id": "demo_bob", "is_group": False, "is_official": False,
     "message_count": 76},
    {"username": "design_lab@chatroom", "display_name": "产品设计讨论组（演示）",
     "wechat_id": "design_lab@chatroom", "is_group": True, "is_official": False,
     "message_count": 356},
    {"username": "weekend_hike@chatroom", "display_name": "周末徒步小队（演示）",
     "wechat_id": "weekend_hike@chatroom", "is_group": True, "is_official": False,
     "message_count": 94},
    {"username": "gh_demo_news", "display_name": "本地生活资讯（演示）",
     "wechat_id": "gh_demo_news", "is_group": False, "is_official": True,
     "message_count": 31},
]


def _demo_messages() -> List[Dict]:
    rows = [
        {"id": 1, "is_sender": False, "sender_name": "林小满", "text": "周六上午十点集合，可以吗？",
         "kind": "text", "kind_label": "文本", "voice_text": "", "voice_seconds": None,
         "time_str": "09:18:12", "date_key": "2026-08-08", "avatar_url": None,
         "image_url": None, "voice_url": None},
        {"id": 2, "is_sender": True, "sender_name": "我", "text": "可以，我把路线整理好发群里。",
         "kind": "text", "kind_label": "文本", "voice_text": "", "voice_seconds": None,
         "time_str": "09:19:03", "date_key": "2026-08-08", "avatar_url": None,
         "image_url": None, "voice_url": None},
        {"id": 3, "is_sender": False, "sender_name": "陈知行", "text": "记得带水，天气预报说会有点热。",
         "kind": "text", "kind_label": "文本", "voice_text": "", "voice_seconds": None,
         "time_str": "09:21:45", "date_key": "2026-08-08", "avatar_url": None,
         "image_url": None, "voice_url": None},
        {"id": 4, "is_sender": True, "sender_name": "我", "text": "收到，稍后见。",
         "kind": "text", "kind_label": "文本", "voice_text": "", "voice_seconds": None,
         "time_str": "09:22:10", "date_key": "2026-08-08", "avatar_url": None,
         "image_url": None, "voice_url": None},
    ]
    for row in rows:
        date_key = row["date_key"]
        time_str = row["time_str"]
        year, month, day = (int(part) for part in date_key.split("-"))
        row.update({
            "full_time_str": f"{year}年{month}月{day}日 {time_str}",
            "datetime_str": date_key + " " + time_str,
            "iso_time_str": date_key + "T" + time_str + "+08:00",
            "timezone_offset_str": "+08:00",
        })
    return rows

app = Flask(__name__)
app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]


@app.before_request
def check_origin():
    if request.method == "POST" and not request.is_json:
        abort(415)
    origin = request.headers.get("Origin")
    if origin and origin != request.host_url.rstrip("/"):
        abort(403)


# --------------------------------------------------------------------------- #
# Session: holds the decrypted map + layout + contacts + a shared MediaResolver.
# --------------------------------------------------------------------------- #
class Session:
    def __init__(self, layout: Layout, keys: Dict[str, str],
                 decrypted: Dict[str, str]) -> None:
        self.layout = layout
        self.keys = keys
        self.decrypted = decrypted
        self.contacts: Dict[str, Contact] = db_reader.read_contacts(decrypted, layout)
        self.table_index: Dict[str, str] = db_reader.build_table_index(
            [decrypted.get(db, db) for db in layout.message_dbs]
        )
        self.owner_wxid: str = (db_reader.resolve_owner_wxid(layout, decrypted)
                                if layout.is_v4 else "")
        # One MediaResolver per session (lazily decrypts aux DBs, reused).
        self.media = MediaResolver(layout, keys)
        # Per-session temp dir for resolved media we serve to the preview.
        self.media_tmp = tempfile.mkdtemp(prefix="wx_gui_media_")
        self._lock = threading.RLock()

    def decrypted_ok(self) -> bool:
        """Rebuild stale sessions if local copies have been removed."""
        try:
            return bool(self.decrypted) and all(
                os.path.exists(p) for p in self.decrypted.values())
        except Exception:
            return False

    def has_table(self, c: Contact) -> bool:
        return c.chat_table(self.layout.version).lower() in self.table_index

    def find_table(self, c: Contact) -> Optional[Tuple[str, str]]:
        return db_reader.find_chat_table(self.table_index, c, self.layout.version)

    def lock(self):
        return self._lock


def _get_session(account_id: str) -> Session:
    """Open the selected account only with previously cached credentials."""
    if not account_id:
        raise ValueError("请先选择账号。")
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(account_id)
        if sess is not None and sess.decrypted_ok():
            return sess
        if sess is not None:
            # Stale (decrypted copies were cleaned, e.g. by a CLI run) — re-decrypt.
            try:
                sess.media.close()
            except Exception:
                pass
        keys = key_cache.load_cached_keys()
        if not keys:
            raise key_cache.MissingCacheError("没有可用的本机密钥缓存。")
        layout = locator.select_account(account_id or None)
        decrypted = db_decryptor.decrypt_layout(layout, keys)
        sess = Session(layout, keys, decrypted)
        _SESSIONS[layout.account_id] = sess
        # Also alias under the requested id if it differed (e.g. empty -> real).
        if account_id and account_id != layout.account_id:
            _SESSIONS[account_id] = sess
        return sess


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _parse_date(s: Optional[str], end: bool = False) -> Optional[int]:
    """'YYYY-MM-DD' -> unix seconds (local). end=True => end of that day."""
    if not s:
        return None
    s = s.strip()
    if not s:
        return None
    dt = datetime.strptime(s, "%Y-%m-%d")
    if end:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


def _safe_name(name: str) -> str:
    bad = '/\\:*?"<>|'
    return "".join("_" if c in bad else c for c in name).strip() or "chat"


def _register_media(path: str) -> str:
    """Register an on-disk media file, returning a token used in /media/<token>."""
    token = hashlib.md5(os.path.abspath(path).encode()).hexdigest()[:20]
    with _MEDIA_LOCK:
        _MEDIA_FILES[token] = path
    return token


def _register_export(path: str) -> str:
    token = hashlib.md5((path + str(time.time())).encode()).hexdigest()[:20]
    with _EXPORT_LOCK:
        _EXPORT_FILES[token] = path
    return token


def _err(msg: str, code: int = 400):
    return jsonify({"ok": False, "error": msg}), code


def _account_info(layout: Layout) -> Dict:
    return {
        "account_id": layout.account_id,
        "version": layout.version,
        "message_dbs": len(layout.message_dbs),
    }


def _resolve_one_avatar(sess: Session, bundle: ExportBundle,
                        username: str, cache: Dict[str, Optional[str]]) -> Optional[str]:
    """Resolve a single avatar to a served-media token (or None). Cached per call."""
    if username in cache:
        return cache[username]
    token = None
    try:
        data = sess.media.avatar(username)
    except Exception:
        data = None
    if data:
        p = os.path.join(sess.media_tmp,
                         "av_" + hashlib.md5(username.encode()).hexdigest()[:12] + ".jpg")
        try:
            with open(p, "wb") as fh:
                fh.write(data)
            bundle.avatars[username] = p
            token = _register_media(p)
        except OSError:
            token = None
    cache[username] = token
    return token


def _build_preview_rows(sess: Session, bundle: ExportBundle,
                        load_images: bool, load_voice: bool) -> List[Dict]:
    """Resolve media for the preview and return one serializable dict per message.

    Avatars are always resolved (cheap). Images/voice WAVs are resolved when the
    flags are set, and exposed through /media/<token> URLs the page can render.
    """
    rows: List[Dict] = []
    avatar_cache: Dict[str, Optional[str]] = {}

    # Pre-resolve images in one batch (needs the offline-derived image key).
    image_tokens: Dict[int, str] = {}
    if load_images:
        image_msgs = [m for m in bundle.messages if m.kind in ("image", "sticker")]
        if image_msgs:
            try:
                sess.media.prepare_images(image_msgs, bundle.contact.username)
            except Exception:
                pass
            for m in image_msgs:
                try:
                    res = sess.media.image(m)
                except Exception:
                    res = None
                if res:
                    data, ext = res
                    p = os.path.join(sess.media_tmp, "img_%d.%s" % (m.local_id, ext or "jpg"))
                    try:
                        with open(p, "wb") as fh:
                            fh.write(data)
                        m.media_src = p
                        image_tokens[m.local_id] = _register_media(p)
                    except OSError:
                        pass

    for m in bundle.messages:
        sender_key = bundle.sender_key(m)
        avatar_token = _resolve_one_avatar(sess, bundle, sender_key, avatar_cache)

        voice_token = None
        voice_seconds = None
        vlen = (m.extra or {}).get("voicelength_ms")
        try:
            voice_seconds = max(1, int(round(int(vlen) / 1000))) if vlen else None
        except (TypeError, ValueError):
            voice_seconds = None
        if load_voice and m.needs_voice:
            try:
                silk = sess.media.voice_silk(m, bundle.contact.username)
            except Exception:
                silk = None
            if silk:
                m.extra["voice_blob"] = silk
                wav = silk_to_wav(silk)
                if wav:
                    p = os.path.join(sess.media_tmp, "voice_%d.wav" % m.local_id)
                    try:
                        with open(p, "wb") as fh:
                            fh.write(wav)
                        m.media_src = p
                        voice_token = _register_media(p)
                    except OSError:
                        pass

        rows.append({
            "id": m.local_id,
            "is_sender": bool(m.is_sender),
            "sender_name": bundle.sender_name(m),
            "time_str": m.time_str,
            "full_time_str": m.full_time_str,
            "datetime_str": m.datetime_str,
            "iso_time_str": m.iso_time_str,
            "timezone_offset_str": m.timezone_offset_str,
            "date_key": m.date_key,
            "kind": m.kind,
            "kind_label": m.kind_label,
            "text": m.display_text or "",
            "voice_text": m.voice_text or "",
            "voice_seconds": voice_seconds,
            "avatar_url": ("/media/" + avatar_token) if avatar_token else None,
            "image_url": ("/media/" + image_tokens[m.local_id]) if m.local_id in image_tokens else None,
            "voice_url": ("/media/" + voice_token) if voice_token else None,
        })
    return rows


def _load_messages(sess: Session, contact: Contact,
                   start_ts: Optional[int], end_ts: Optional[int]) -> Tuple[ExportBundle, List[Message]]:
    """Read + parse messages for a contact and build an ExportBundle."""
    hit = sess.find_table(contact)
    if not hit:
        raise RuntimeError("未找到该联系人的聊天记录表。")
    messages = db_reader.read_messages(
        hit[0], hit[1], sess.layout, contact, sess.owner_wxid, start_ts, end_ts
    )
    for m in messages:
        message_parser.parse(m, is_group=contact.is_group)

    owner = sess.contacts.get(sess.owner_wxid) if sess.owner_wxid else None
    if owner is None:
        owner = Contact(
            username=sess.owner_wxid or sess.layout.account_id or "me",
            nickname="我",
        )
    members = sess.contacts if contact.is_group else {}
    bundle = ExportBundle(
        contact=contact, owner=owner, messages=messages, layout=sess.layout,
        members=members, generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )
    return bundle, messages


def _find_contact(sess: Session, username: str) -> Optional[Contact]:
    c = sess.contacts.get(username)
    if c is not None:
        return c
    # Fall back to a synthetic contact (deleted/absent from contact table but the
    # chat table may still exist for a raw username).
    if username:
        synth = Contact(username=username)
        if sess.has_table(synth):
            return synth
    return None


# --------------------------------------------------------------------------- #
# API routes
# --------------------------------------------------------------------------- #
@app.route("/api/accounts")
def api_accounts():
    """Detected account(s): version + message-db count."""
    if DEMO_MODE:
        return jsonify({"ok": True, "accounts": [{
            "account_id": _DEMO_ACCOUNT, "version": "v4-demo", "message_dbs": 3,
        }]})
    try:
        accounts = locator.discover_accounts()
    except Exception as e:  # pragma: no cover
        return _err("扫描账号失败: %s" % e, 500)
    if not accounts:
        return _err("未发现可访问的本地账号。", 404)
    return jsonify({"ok": True, "accounts": [_account_info(a) for a in accounts]})


@app.route("/api/key-status")
def api_key_status():
    if DEMO_MODE:
        return jsonify({"ok": True, "has_keys": True, "state": "ready",
                        "message": "演示模式使用完全虚构的数据。"})
    has_keys = bool(key_cache.load_cached_keys())
    return jsonify({"ok": True, "has_keys": has_keys,
                    "state": "ready" if has_keys else "error",
                    "message": "请选择有权访问的账号。" if has_keys else "当前版本仅使用已有缓存。可用演示模式查看界面。"})


@app.route("/api/features")
def api_features():
    return jsonify({
        "ok": True,
        "voice_transcription": VOICE_TRANSCRIPTION_AVAILABLE,
        "demo_mode": DEMO_MODE,
    })


@app.route("/api/contacts")
def api_contacts():
    """List contacts (display name, wechat id, message count) for an account."""
    account_id = request.args.get("account_id", "").strip()
    keyword = request.args.get("q", "").strip().lower()
    kind = request.args.get("kind", "all").strip().lower()
    if DEMO_MODE:
        rows = [row for row in _DEMO_CONTACTS
                if (not keyword or keyword in (row["display_name"] + " " + row["wechat_id"]).lower())
                and (kind == "all"
                     or (kind == "groups" and row["is_group"])
                     or (kind == "friends" and not row["is_group"] and not row["is_official"])
                     or (kind == "official" and row["is_official"]))]
        rows.sort(key=lambda row: (-row["message_count"], row["display_name"]))
        return jsonify({"ok": True, "account": {"account_id": _DEMO_ACCOUNT,
                        "version": "v4-demo", "message_dbs": 3}, "contacts": rows,
                        "truncated": False, "total": len(rows)})
    try:
        sess = _get_session(account_id)
    except key_cache.MissingCacheError as e:
        return _err("获取密钥失败:\n" + str(e), 500)
    except (FileNotFoundError, ValueError) as e:
        return _err(str(e), 404)
    except Exception as e:  # pragma: no cover
        traceback.print_exc()
        return _err("打开账号失败: %s" % e, 500)

    try:
        version = sess.layout.version
        matched: List[Contact] = [
            c for c in sess.contacts.values()
            if (not keyword or keyword in c.search_blob())
            and (kind == "all"
                 or (kind == "groups" and c.is_group)
                 or (kind == "friends" and not c.is_group and not c.is_official)
                 or (kind == "official" and c.is_official))
            and sess.has_table(c)
        ]
        matched.sort(key=lambda c: c.display_name)

        limit = 200
        out = []
        for c in matched[:limit]:
            try:
                hit = sess.find_table(c)
                cnt = db_reader.count_messages(hit[0], hit[1], version=version) if hit else 0
            except Exception:
                cnt = 0
            c.message_count = cnt
            out.append({
                "username": c.username,
                "display_name": c.display_name,
                "wechat_id": c.alias or c.username,
                "is_group": c.is_group,
                "message_count": cnt,
            })
        out.sort(key=lambda r: (-r["message_count"], r["display_name"]))
        return jsonify({
            "ok": True,
            "account": _account_info(sess.layout),
            "contacts": out,
            "truncated": len(matched) > limit,
            "total": len(matched),
        })
    except Exception as e:  # never leak a 500 HTML page to the JSON client
        traceback.print_exc()
        return _err("加载联系人失败: %s" % e, 500)


@app.route("/api/preview")
def api_preview():
    """Load a conversation into the preview with resolved avatars/images/voice."""
    account_id = request.args.get("account_id", "").strip()
    username = request.args.get("username", "").strip()
    start = request.args.get("start", "").strip()
    end = request.args.get("end", "").strip()
    voice_flag = request.args.get("voice", "0") == "1"
    if not username:
        return _err("缺少 username。")
    if DEMO_MODE:
        contact = next((row for row in _DEMO_CONTACTS if row["username"] == username), None)
        if contact is None:
            return _err("找不到该演示联系人。", 404)
        rows = _demo_messages()
        return jsonify({"ok": True, "contact": {"username": username,
                        "display_name": contact["display_name"],
                        "is_group": contact["is_group"]}, "owner_name": "我",
                        "count": len(rows), "messages": rows})
    try:
        sess = _get_session(account_id)
        contact = _find_contact(sess, username)
        if contact is None:
            return _err("找不到该联系人。", 404)
        start_ts = _parse_date(start, end=False)
        end_ts = _parse_date(end, end=True)
    except ValueError:
        return _err("日期格式无效，请使用 YYYY-MM-DD（例如 2024-01-01）。")
    except (FileNotFoundError, key_cache.MissingCacheError) as e:
        return _err(str(e), 500)

    try:
        with sess.lock():
            bundle, messages = _load_messages(sess, contact, start_ts, end_ts)
            rows = _build_preview_rows(sess, bundle, load_images=True,
                                       load_voice=voice_flag)
    except Exception as e:
        traceback.print_exc()
        return _err("加载消息失败: %s" % e, 500)

    return jsonify({
        "ok": True,
        "contact": {
            "username": contact.username,
            "display_name": contact.display_name,
            "is_group": contact.is_group,
        },
        "owner_name": "我",
        "count": len(rows),
        "messages": rows,
    })


@app.route("/api/export", methods=["POST"])
def api_export():
    """Generate the selected formats and return download links."""
    data = request.get_json(silent=True) or {}
    if DEMO_MODE:
        return _err("演示模式不会写出文件，请在正常模式中导出本人数据。")
    account_id = (data.get("account_id") or "").strip()
    username = (data.get("username") or "").strip()
    start = (data.get("start") or "").strip()
    end = (data.get("end") or "").strip()
    formats = [fmt.lower() for fmt in data.get("formats") or []]
    audio_formats = [fmt for fmt in ("wav", "mp3") if fmt in formats]
    formats = [fmt for fmt in formats if fmt not in audio_formats]
    excluded = set(int(x) for x in (data.get("excluded") or []) if str(x).strip())
    voice_flag = bool(data.get("voice"))
    density = (data.get("density") or "normal").strip()
    out_dir = os.path.expanduser(data.get("out_dir") or DEFAULT_OUT_DIR)

    if not username:
        return _err("缺少 username。")
    if not formats and not audio_formats:
        return _err("请至少选择一种导出格式。")
    if voice_flag and not VOICE_TRANSCRIPTION_AVAILABLE:
        return _err("当前应用包未安装语音转文字引擎。语音播放不受影响；源码版可安装 requirements-voice.txt 启用。")

    try:
        sess = _get_session(account_id)
        contact = _find_contact(sess, username)
        if contact is None:
            return _err("找不到该联系人。", 404)
        start_ts = _parse_date(start, end=False)
        end_ts = _parse_date(end, end=True)
    except ValueError:
        return _err("日期格式无效，请使用 YYYY-MM-DD（例如 2024-01-01）。")
    except (FileNotFoundError, key_cache.MissingCacheError) as e:
        return _err(str(e), 500)

    targets: List[str] = []
    errors: List[str] = []
    audio_paths: List[str] = []
    media_obj = media_tmp = None
    try:
        with sess.lock():
            bundle, messages = _load_messages(sess, contact, start_ts, end_ts)
            # Filter out excluded message ids BEFORE resolving media + export.
            if excluded:
                bundle.messages = [m for m in bundle.messages if m.local_id not in excluded]
                messages = bundle.messages
            if not bundle.messages:
                return _err("筛选后没有可导出的消息。")
            bundle.start_date = start or None
            bundle.end_date = end or None
            voice_count = sum(msg.needs_voice for msg in bundle.messages)
            if audio_formats and not voice_count:
                if not formats:
                    return _err("筛选范围内没有语音消息。")
                errors.append("筛选范围内没有语音消息。")

            # Resolve media for the requested formats (avatars/images/video/voice
            # into a fresh temp dir, setting msg.media_src / bundle.avatars).
            try:
                if not formats:
                    media_tmp = tempfile.mkdtemp(prefix="wx_voice_out_")
                    pipeline._resolve_voices(bundle, sess.media, media_tmp)
                elif sess.layout.is_v4:
                    media_obj, media_tmp = pipeline._resolve_media(bundle, sess.layout, sess.keys)
            except Exception:
                traceback.print_exc()
            if audio_formats and voice_count:
                audio_paths = _export_voice_files(bundle, audio_formats, out_dir, errors)
                if not formats and not audio_paths:
                    return _err("语音文件导出失败。" + errors[0])
            if voice_flag:
                try:
                    _transcribe(bundle)
                except Exception as exc:
                    errors.append(f"语音转写失败。{exc}")

            # Export each requested format via the proven stage_export.
            fmt_map = {"html": "html", "txt": "txt", "csv": "csv",
                       "pdf": "pdf", "png": "a4", "a4": "a4"}
            for f in formats:
                try:
                    # HTML is exported SELF-CONTAINED (media inlined) so the single
                    # downloaded file works without a sibling assets folder.
                    targets += pipeline.stage_export(
                        bundle, fmt_map.get(f, f), out_dir,
                        a4_density=density, embed_media=True,
                        write_manifest=False,
                    )
                except Exception as e:
                    errors.append("%s 导出失败: %s" % (f, e))
            if targets or audio_paths:
                from export import archive_manifest
                rng = ""
                if bundle.start_date or bundle.end_date:
                    rng = "_%s-%s" % (bundle.start_date or "", bundle.end_date or "今天")
                base = "微信导出_%s%s" % (_safe_name(bundle.contact.display_name), rng)
                if not formats:
                    base += "_语音"
                targets += archive_manifest.write_archive_manifest(
                    bundle, targets + audio_paths, out_dir, base
                )
    except Exception as e:
        traceback.print_exc()
        return _err("导出失败: %s" % e, 500)
    finally:
        if media_obj is not None:
            try:
                media_obj.close()
            except Exception:
                pass
        if media_tmp:
            shutil.rmtree(media_tmp, ignore_errors=True)

    files = []
    for path in targets:
        token = _register_export(path)
        files.append({
            "name": os.path.basename(path),
            "path": path,
            "url": "/download/" + token,
        })
    return jsonify({"ok": True, "files": files, "errors": errors,
                    "audio_count": len(audio_paths), "audio_only": not formats,
                    "out_dir": out_dir, "count": len(bundle.messages)})


# --------------------------------------------------------------------------- #
# Export plumbing
# --------------------------------------------------------------------------- #
def _export_voice_files(bundle: ExportBundle, formats: List[str], out_dir: str,
                        errors: List[str]) -> List[str]:
    folder = os.path.join(out_dir, "语音文件")
    paths = []
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        errors.append(f"无法创建语音文件目录。{exc}")
        return paths

    ffmpeg = shutil.which("ffmpeg", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    if "mp3" in formats and not ffmpeg:
        errors.append("未找到本机 FFmpeg，已跳过 MP3。")
    for sequence, msg in enumerate(bundle.messages, 1):
        if not msg.needs_voice:
            continue
        relative_paths = []
        msg.extra["voice_files"] = relative_paths
        if not msg.media_src or not msg.extra.get("voice_blob"):
            errors.append(f"消息 #{sequence:06d} 缺少语音或解码失败。")
            continue
        sender = _safe_name(" ".join(bundle.sender_name(msg).split()))[:36]
        stem = f"{msg.dt:%Y-%m-%d_%H-%M-%S}_{sender}_{sequence:06d}_{msg.local_id}"
        for fmt in formats:
            if fmt == "mp3" and not ffmpeg:
                continue
            try:
                with tempfile.NamedTemporaryFile(dir=folder, prefix=".", suffix=".tmp") as output:
                    if fmt == "wav":
                        with open(msg.media_src, "rb") as wav:
                            shutil.copyfileobj(wav, output)
                    else:
                        subprocess.run(
                            [ffmpeg, "-nostdin", "-v", "error", "-i", msg.media_src,
                             "-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3", "pipe:1"],
                            stdout=output, stderr=subprocess.PIPE, check=True, timeout=60,
                        )
                    output.flush()
                    if not os.fstat(output.fileno()).st_size:
                        raise OSError("音频为空")
                    # Publish only complete files, without overwriting earlier exports.
                    suffix = ""
                    index = 1
                    while True:
                        filename = f"{stem}{suffix}.{fmt}"
                        path = os.path.join(folder, filename)
                        try:
                            os.link(output.name, path)
                            break
                        except FileExistsError:
                            index += 1
                            suffix = f"_{index}"
                paths.append(path)
                relative_paths.append(os.path.join("语音文件", filename))
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"消息 #{sequence:06d} 的 {fmt.upper()} 导出失败。{exc}")
    return paths


def _transcribe(bundle: ExportBundle) -> None:
    voice_msgs = [m for m in bundle.messages if m.needs_voice]
    if not any(msg.extra.get("voice_blob") for msg in voice_msgs):
        return
    try:
        from core import voice_converter
    except ImportError:
        return
    conv = voice_converter.VoiceConverter(engine="faster", model="base")
    try:
        voice_converter.transcribe_messages(voice_msgs, conv)
    finally:
        conv.close()


@app.route("/media/<token>")
def media(token: str):
    with _MEDIA_LOCK:
        path = _MEDIA_FILES.get(token)
    if not path or not os.path.isfile(path):
        abort(404)
    return send_file(path)


@app.route("/download/<token>")
def download(token: str):
    with _EXPORT_LOCK:
        path = _EXPORT_FILES.get(token)
    if not path or not os.path.isfile(path):
        abort(404)
    return send_from_directory(os.path.dirname(path), os.path.basename(path),
                               as_attachment=True)


@app.route("/api/quit", methods=["POST"])
def api_quit():
    """Stop the local packaged app after the response reaches the browser."""
    def stop() -> None:
        time.sleep(0.35)
        os._exit(0)
    threading.Thread(target=stop, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/")
def index():
    return PAGE


# --------------------------------------------------------------------------- #
# Single-page UI (inline HTML + CSS + JS; no external CDNs).
# --------------------------------------------------------------------------- #
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>微信聊天记录导出</title>
<style>
  :root {
    --accent:#0a9f55; --accent-strong:#087b43; --accent-soft:rgba(10,159,85,.10);
    --window:#e9edf1; --glass:rgba(255,255,255,.68); --glass-strong:rgba(255,255,255,.84);
    --surface:rgba(247,249,250,.72); --preview:#e5e8eb; --line:rgba(30,40,48,.12);
    --text:#1d242a; --muted:#6e7881; --faint:#9099a1; --danger:#c83f49;
    --bubble:#fff; --bubble-me:#95ec69; --shadow:0 12px 34px rgba(45,55,62,.09);
  }
  * { box-sizing:border-box; }
  html, body { width:100%; height:100%; overflow:hidden; }
  body {
    margin:0; color:var(--text); background:var(--window);
    font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Microsoft YaHei",sans-serif;
    font-size:13px; line-height:1.45; letter-spacing:0; -webkit-font-smoothing:antialiased;
  }
  button, input, select { font:inherit; letter-spacing:0; }
  button { cursor:pointer; }
  header {
    height:58px; padding:0 18px 0 20px; border-bottom:1px solid var(--line);
    background:rgba(250,251,252,.62); -webkit-backdrop-filter:blur(24px) saturate(1.35);
    backdrop-filter:blur(24px) saturate(1.35); display:flex; align-items:center;
    justify-content:space-between; gap:16px;
  }
  header > span { min-width:0; font-size:15px; font-weight:650; }
  header small { margin-left:10px; color:var(--muted); font-size:11px; font-weight:400; }
  header button {
    height:30px; padding:0 11px; border:1px solid var(--line); border-radius:7px;
    color:#424b52; background:rgba(255,255,255,.55); white-space:nowrap;
  }
  header button:hover { background:rgba(255,255,255,.92); }
  .wrap {
    height:calc(100% - 58px); display:grid; grid-template-columns:350px minmax(0,1fr);
    gap:12px; padding:12px;
  }
  .panel {
    min-width:0; min-height:0; border:1px solid rgba(255,255,255,.74); border-radius:8px;
    background:var(--glass); box-shadow:var(--shadow); -webkit-backdrop-filter:blur(28px) saturate(1.2);
    backdrop-filter:blur(28px) saturate(1.2);
  }
  .col-left { padding:14px; overflow:auto; }
  .col-right { display:flex; flex-direction:column; padding:14px; overflow:hidden; }
  h3 { margin:0 0 7px; color:#4d565e; font-size:11px; line-height:17px; font-weight:650; }
  .acct {
    margin-bottom:8px; padding:9px 10px; border:1px solid var(--line); border-radius:7px;
    color:#424b52; background:rgba(255,255,255,.46); font-size:12px;
  }
  .acct:hover { background:rgba(255,255,255,.78); }
  .acct.selected { border-color:rgba(10,159,85,.34); background:var(--accent-soft); }
  .acct .pill {
    display:inline-block; margin-right:6px; padding:1px 6px; border-radius:5px;
    color:#fff; background:var(--accent); font-size:10px; font-weight:650;
  }
  input[type=text], input[type=date], select {
    width:100%; height:34px; padding:0 9px; border:1px solid var(--line); border-radius:7px;
    outline:0; color:var(--text); background:rgba(255,255,255,.64);
  }
  input:focus, select:focus { border-color:rgba(10,159,85,.58); box-shadow:0 0 0 3px var(--accent-soft); }
  input[type=checkbox] { accent-color:var(--accent); }
  .search { margin-bottom:8px; }
  .seg {
    display:grid; grid-template-columns:repeat(4,1fr); gap:2px; margin-bottom:8px;
    padding:3px; border:1px solid rgba(40,50,58,.08); border-radius:7px; background:rgba(224,228,231,.65);
  }
  .seg button {
    height:28px; padding:0 4px; border:0; border-radius:5px; color:#626c74; background:transparent; font-size:11px;
  }
  .seg button.sel { color:#243129; background:rgba(255,255,255,.88); box-shadow:0 1px 4px rgba(25,35,42,.10); font-weight:650; }
  .contacts { height:154px; overflow:auto; border:1px solid var(--line); border-radius:7px; background:rgba(255,255,255,.42); }
  .contact {
    display:flex; justify-content:space-between; gap:8px; min-height:50px; padding:8px 10px;
    border-bottom:1px solid rgba(35,45,52,.07); cursor:pointer;
  }
  .contact:last-child { border-bottom:0; }
  .contact:hover { background:rgba(255,255,255,.64); }
  .contact.sel { background:var(--accent-soft); box-shadow:inset 3px 0 0 var(--accent); }
  .contact .nm { color:#30383e; font-size:12px; font-weight:600; }
  .contact .id { color:var(--faint); font-size:10px; }
  .contact .cnt { color:var(--accent-strong); font-size:11px; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .opts { margin-top:11px; color:#424b52; font-size:12px; }
  .opts > div:not(.row) { display:flex; flex-wrap:wrap; gap:1px 8px; }
  .opts label { display:inline-flex; align-items:center; gap:4px; margin:3px 7px 3px 0; }
  .row { display:flex; gap:8px; margin:5px 0; align-items:center; }
  .row label.cap { flex:0 0 46px; color:var(--muted); font-size:11px; }
  button {
    min-height:34px; padding:0 14px; border:1px solid transparent; border-radius:7px;
    color:#fff; background:var(--accent); font-weight:600;
  }
  button:hover { background:var(--accent-strong); }
  button.ghost { color:#374139; border-color:var(--line); background:rgba(255,255,255,.68); }
  button.ghost:hover { background:rgba(255,255,255,.96); }
  button:disabled { opacity:.42; cursor:default; }
  .btns { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px; }
  .preview {
    flex:1; min-height:0; overflow:auto; padding:16px; border:1px solid rgba(30,40,48,.08);
    border-radius:7px; background:var(--preview); box-shadow:inset 0 1px 3px rgba(35,45,52,.06);
  }
  .datebar { margin:11px 0; color:#7c858c; text-align:center; font-size:10px; }
  .msg { display:flex; align-items:flex-start; gap:9px; margin:10px 4px; }
  .msg.me { flex-direction:row-reverse; }
  .av {
    flex:0 0 36px; width:36px; height:36px; border-radius:6px; object-fit:cover;
    display:flex; align-items:center; justify-content:center; color:#fff; background:#7e8991; font-size:13px;
  }
  .body { max-width:min(74%,620px); }
  .timeline { display:flex; align-items:baseline; justify-content:space-between; gap:14px; margin:0 2px 3px; color:#7a848c; font-size:10px; line-height:15px; }
  .msg.me .timeline { flex-direction:row-reverse; }
  .timeline .who { min-width:0; overflow-wrap:anywhere; }
  .timeline time { flex:0 0 auto; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .bubble {
    position:relative; padding:8px 11px; border:1px solid rgba(20,30,36,.06); border-radius:6px;
    color:#22282d; background:var(--bubble); box-shadow:0 1px 2px rgba(30,40,46,.06);
    font-size:13px; line-height:1.5; white-space:pre-wrap; word-break:break-word;
  }
  .msg.me .bubble { background:var(--bubble-me); }
  .bubble img.pic { display:block; max-width:260px; max-height:320px; border-radius:5px; }
  .bubble .vt { margin-top:5px; padding-top:5px; border-top:1px solid rgba(30,40,45,.10); color:#5f696f; font-size:11px; }
  .bubble .tag { color:#69737a; font-size:11px; }
  .del {
    position:absolute; top:-9px; min-height:18px; padding:0 6px; border-radius:6px;
    color:#fff; background:var(--danger); cursor:pointer; font-size:10px; line-height:18px;
    opacity:0; transition:opacity .15s ease;
  }
  .msg:hover .del { opacity:.92; }
  .msg.me .del { left:-8px; } .msg:not(.me) .del { right:-8px; }
  .msg.excluded { opacity:.32; }
  .msg.excluded .bubble { text-decoration:line-through; }
  .status { min-height:17px; margin-top:7px; color:#59636b; font-size:11px; }
  .err { color:#b8343f; white-space:pre-wrap; }
  .files { margin-top:3px; font-size:11px; }
  .files a { display:block; margin:3px 0; color:var(--accent-strong); }
  audio { width:220px; height:32px; }
  .muted { color:var(--faint); font-size:11px; }
  .hint { margin-top:4px; color:var(--faint); font-size:10px; }
  .setup {
    display:flex; align-items:center; gap:9px; margin-bottom:12px; padding:9px 10px;
    border:1px solid var(--line); border-radius:7px; background:rgba(255,255,255,.45);
  }
  .setup.ready { border-color:rgba(10,159,85,.24); background:rgba(231,248,238,.55); }
  .setup.error { border-color:rgba(200,63,73,.24); background:rgba(255,238,239,.58); }
  .setup-copy { flex:1; min-width:0; color:#626c74; font-size:10px; line-height:1.4; }
  .setup-copy b { display:block; color:#30383e; font-size:11px; }
  @media (max-width:1050px) {
    .wrap { grid-template-columns:320px minmax(0,1fr); }
    header small { display:none; }
    .contacts { height:140px; }
  }
</style>
</head>
<body>
<header><span id="appTitle">微信聊天导出（语音版） <small>本地运行 · 原始库只读 · 仅用于导出你自己的聊天记录</small></span>
  <button id="quitBtn" type="button" title="停止本地服务并退出应用">退出工具</button>
</header>
<div class="wrap">
  <div class="panel col-left">
    <div id="keySetup" class="setup">
      <div class="setup-copy"><b>正在检查数据库密钥…</b><span>请稍候</span></div>
    </div>
    <h3>1 · 账号</h3>
    <div id="accounts" class="muted">正在检测账号…</div>

    <h3 style="margin-top:14px">2 · 联系人</h3>
    <input id="q" class="search" type="text" placeholder="搜索昵称 / 备注 / 微信号，回车搜索">
    <div class="seg" id="kindSeg">
      <button type="button" data-kind="all" class="sel">全部</button>
      <button type="button" data-kind="friends">好友</button>
      <button type="button" data-kind="groups">群聊</button>
      <button type="button" data-kind="official">公众号</button>
    </div>
    <div id="contacts" class="contacts"><div class="muted" style="padding:10px">请选择账号后加载…</div></div>
    <div id="contactHint" class="hint"></div>

    <div class="opts">
      <h3 style="margin-top:14px">3 · 范围与格式</h3>
      <div class="row"><label class="cap">开始</label><input id="start" type="date"></div>
      <div class="row"><label class="cap">结束</label><input id="end" type="date"></div>
      <div>
        <label><input type="checkbox" class="fmt" value="html" checked> HTML</label>
        <label><input type="checkbox" class="fmt" value="txt"> TXT</label>
        <label><input type="checkbox" class="fmt" value="csv"> CSV</label>
        <label><input type="checkbox" class="fmt" value="pdf"> PDF(A4)</label>
        <label><input type="checkbox" class="fmt" value="png"> A4图片(PNG)</label>
      </div>
      <div>
        <label><input type="checkbox" class="fmt" value="wav"> 导出语音文件（WAV）</label>
        <label><input type="checkbox" class="fmt" value="mp3"> 导出语音文件（MP3）</label>
      </div>
      <div class="row" style="margin-top:6px">
        <label><input type="checkbox" id="voice"> 语音转文字(慢)</label>
        <label class="cap" style="flex:0 0 auto;margin-left:10px">密度</label>
        <select id="density" style="width:auto">
          <option value="compact">紧凑</option>
          <option value="normal" selected>正常</option>
          <option value="large">宽松</option>
        </select>
      </div>
    </div>
    <div class="btns">
      <button id="loadBtn" class="ghost" disabled>预览 / 加载消息</button>
      <button id="exportBtn" disabled>导出</button>
    </div>
    <div id="status" class="status"></div>
    <div id="files" class="files"></div>
  </div>

  <div class="panel col-right">
    <h3>4 · 消息预览（悬停消息可排除）</h3>
    <div id="preview" class="preview"><div class="muted" style="padding:20px">选择联系人后点击「预览 / 加载消息」。</div></div>
  </div>
</div>

<script>
let ACCOUNT = null;       // selected account_id
let CONTACT = null;       // selected username
let CONTACT_NAME = "";
let MESSAGES = [];        // loaded preview rows
let CONTACT_KIND = "all";
const EXCLUDED = new Set();

function $(id){ return document.getElementById(id); }
function esc(s){ const d=document.createElement('div'); d.textContent=s==null?"":s; return d.innerHTML; }
function setStatus(t, isErr){ const s=$("status"); s.className="status"+(isErr?" err":""); s.textContent=t||""; }

async function getJSON(url){
  const r = await fetch(url);
  const j = await r.json().catch(()=>({ok:false,error:"服务器返回了非 JSON 响应"}));
  if(!r.ok || !j.ok) throw new Error(j.error || ("HTTP "+r.status));
  return j;
}
async function postJSON(url, body){
  const r = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  const j = await r.json().catch(()=>({ok:false,error:"服务器返回了非 JSON 响应"}));
  if(!r.ok || !j.ok) throw new Error(j.error || ("HTTP "+r.status));
  return j;
}

async function loadKeyStatus(){
  const box=$("keySetup");
  try{
    const j=await getJSON("/api/key-status");
    box.className="setup "+j.state;
    box.querySelector("b").textContent=j.has_keys?"本地模式":"未找到密钥缓存";
    box.querySelector("span").textContent=j.message;
    if(j.has_keys) await loadAccounts();
    else $("accounts").textContent="当前无法加载聊天。";
  }catch(e){ box.textContent=e.message; }
}

async function loadFeatures(){
  try{
    const j=await getJSON("/api/features"), voice=$("voice");
    if(j.demo_mode){
      const badge=document.createElement("span"); badge.textContent="演示数据";
      badge.style.cssText="font-size:10px;color:#087b43;background:rgba(10,159,85,.10);padding:2px 6px;margin-left:8px;border-radius:5px";
      $("appTitle").appendChild(badge);
    }
    if(!j.voice_transcription){
      voice.disabled=true;
      voice.parentElement.title="标准应用包支持语音播放；语音转文字需使用源码版安装可选依赖。";
      voice.parentElement.appendChild(document.createTextNode("（源码版可选）"));
    }
  }catch(_e){}
}

$("quitBtn").onclick=async()=>{
  if(!confirm("确定退出微信聊天记录导出工具吗？")) return;
  try{ await postJSON("/api/quit", {}); document.body.innerHTML="<p style='font:16px -apple-system;padding:40px'>工具已退出，可以关闭此页面。</p>"; }
  catch(e){ setStatus(e.message, true); }
};

async function loadAccounts(){
  try{
    const j = await getJSON("/api/accounts");
    const box = $("accounts"); box.innerHTML="";
    j.accounts.forEach((a,i)=>{
      const div=document.createElement("div"); div.className="acct";
      div.innerHTML = '<span class="pill">'+esc(a.version)+'</span><b>'+esc(a.account_id)+'</b>'+
                      ' · 消息库 '+a.message_dbs+' 个';
      div.style.cursor="pointer";
      div.onclick=()=>selectAccount(a.account_id, box, div);
      box.appendChild(div);
      if(i===0 && a.version==="v4-demo") selectAccount(a.account_id, box, div);
    });
  }catch(e){ $("accounts").innerHTML='<span class="err">'+esc(e.message)+'</span>'; }
}

function selectAccount(id, box, el){
  ACCOUNT=id;
  [...box.children].forEach(c=>c.classList.remove("selected"));
  if(el) el.classList.add("selected");
  loadContacts($("q").value || "");
}

async function loadContacts(q){
  if(!ACCOUNT) return;
  const box=$("contacts");
  CONTACT=null; CONTACT_NAME=""; $("loadBtn").disabled=true; $("exportBtn").disabled=true;
  box.innerHTML='<div class="muted" style="padding:10px">加载中（首次会解密数据库，请稍候）…</div>';
  try{
    const j = await getJSON("/api/contacts?account_id="+encodeURIComponent(ACCOUNT)+
                            "&kind="+encodeURIComponent(CONTACT_KIND)+
                            "&q="+encodeURIComponent(q||""));
    box.innerHTML="";
    if(!j.contacts.length){ box.innerHTML='<div class="muted" style="padding:10px">没有匹配的联系人。</div>'; }
    j.contacts.forEach(c=>{
      const div=document.createElement("div"); div.className="contact"; div.dataset.u=c.username;
      div.innerHTML = '<span><span class="nm">'+esc(c.display_name)+(c.is_group?' 👥':'')+
                      '</span><br><span class="id">'+esc(c.wechat_id)+'</span></span>'+
                      '<span class="cnt">'+c.message_count+'</span>';
      div.onclick=()=>{
        [...box.children].forEach(x=>x.classList.remove("sel"));
        div.classList.add("sel");
        CONTACT=c.username; CONTACT_NAME=c.display_name;
        $("loadBtn").disabled=false; $("exportBtn").disabled=true;
        setStatus("已选择: "+c.display_name+"（点击『预览 / 加载消息』）");
      };
      box.appendChild(div);
    });
    $("contactHint").textContent = j.truncated ? ("仅显示前 "+j.contacts.length+" / "+j.total+" 条，输入更精确的关键词缩小范围。") : "";
  }catch(e){
    const msg = e.message || "";
    box.textContent=msg;
  }
}

$("kindSeg").onclick = (ev)=>{
  const btn = ev.target.closest("button[data-kind]");
  if(!btn) return;
  CONTACT_KIND = btn.dataset.kind;
  [...$("kindSeg").children].forEach(x=>x.classList.remove("sel"));
  btn.classList.add("sel");
  if(ACCOUNT) loadContacts($("q").value || "");
};

function fmtsSelected(){ return [...document.querySelectorAll(".fmt:checked")].map(c=>c.value); }

function renderPreview(){
  const box=$("preview"); box.innerHTML="";
  if(!MESSAGES.length){ box.innerHTML='<div class="muted" style="padding:20px">（没有消息）</div>'; return; }
  let lastDate=null;
  MESSAGES.forEach(m=>{
    if(m.date_key!==lastDate){ lastDate=m.date_key;
      const d=document.createElement("div"); d.className="datebar"; d.textContent=m.date_key; box.appendChild(d); }
    const row=document.createElement("div");
    row.className="msg"+(m.is_sender?" me":"")+(EXCLUDED.has(m.id)?" excluded":"");
    // avatar
    let av;
    if(m.avatar_url){ av=document.createElement("img"); av.className="av"; av.src=m.avatar_url; }
    else { av=document.createElement("div"); av.className="av"; av.textContent=(m.sender_name||"?").slice(0,1); }
    // body
    const body=document.createElement("div"); body.className="body";
    const timeline=document.createElement("div"); timeline.className="timeline";
    const who=document.createElement("span"); who.className="who"; who.textContent=m.sender_name||"未知发送者";
    const tm=document.createElement("time"); tm.dateTime=m.iso_time_str||""; tm.textContent=m.full_time_str||(m.date_key+" "+m.time_str);
    timeline.appendChild(who); timeline.appendChild(tm); body.appendChild(timeline);
    const bub=document.createElement("div"); bub.className="bubble";
    const del=document.createElement("span"); del.className="del"; del.textContent="✕ 删除";
    del.onclick=(e)=>{ e.stopPropagation(); if(EXCLUDED.has(m.id))EXCLUDED.delete(m.id); else EXCLUDED.add(m.id); renderPreview(); };
    bub.appendChild(del);
    if(m.image_url){ const im=document.createElement("img"); im.className="pic"; im.src=m.image_url; bub.appendChild(im); }
    else if(m.voice_url){ const au=document.createElement("audio"); au.controls=true; au.src=m.voice_url; bub.appendChild(au);
      const lab=document.createElement("span"); lab.className="tag"; lab.textContent=" 🎤 语音"+(m.voice_seconds?(" "+m.voice_seconds+'″'):""); bub.appendChild(lab); }
    else if(m.kind==="text"){ const t=document.createElement("span"); t.textContent=m.text; bub.appendChild(t); }
    else { const t=document.createElement("span"); t.className="tag";
      t.textContent="["+m.kind_label+"]"+(m.text&&m.text!=="["+m.kind_label+"]"?(" "+m.text):""); bub.appendChild(t); }
    if(m.voice_text){ const v=document.createElement("div"); v.className="vt"; v.textContent="🗣 "+m.voice_text; bub.appendChild(v); }
    body.appendChild(bub);
    row.appendChild(av); row.appendChild(body); box.appendChild(row);
  });
}

$("q").addEventListener("keydown", e=>{ if(e.key==="Enter"){ if(ACCOUNT) loadContacts($("q").value); }});

$("loadBtn").onclick = async ()=>{
  if(!CONTACT) return;
  EXCLUDED.clear();
  setStatus("正在加载消息…（图片/语音也在解析，可能稍慢）");
  $("loadBtn").disabled=true; $("exportBtn").disabled=true; $("files").innerHTML="";
  const url="/api/preview?account_id="+encodeURIComponent(ACCOUNT)+"&username="+encodeURIComponent(CONTACT)+
            "&start="+encodeURIComponent($("start").value)+"&end="+encodeURIComponent($("end").value)+
            "&voice="+($("voice").checked?"1":"0");
  try{
    const j=await getJSON(url);
    MESSAGES=j.messages; renderPreview();
    setStatus("已加载 "+j.count+" 条消息。可勾选格式后点「导出」。");
    $("exportBtn").disabled=false;
  }catch(e){ setStatus(e.message, true); }
  $("loadBtn").disabled=false;
};

$("exportBtn").onclick = async ()=>{
  if(!CONTACT) return;
  const formats=fmtsSelected();
  if(!formats.length){ setStatus("请至少勾选一种格式。", true); return; }
  setStatus("正在导出"+($("voice").checked?"（含语音转写，较慢）":"")+"…");
  $("exportBtn").disabled=true;
  try{
    const j=await postJSON("/api/export", {
      account_id:ACCOUNT, username:CONTACT, start:$("start").value, end:$("end").value,
      formats:formats, excluded:[...EXCLUDED], voice:$("voice").checked, density:$("density").value
    });
    const f=$("files"); f.innerHTML="";
    const head=document.createElement("div");
    head.textContent=j.audio_only ? "导出目录 "+j.out_dir : "已导出 "+j.count+" 条到 "+j.out_dir;
    f.appendChild(head);
    if(j.audio_count){
      const audio=document.createElement("div");
      audio.textContent=j.audio_count+" 个音频文件已保存到「语音文件」子目录";
      f.appendChild(audio);
    }
    j.files.forEach(file=>{ const a=document.createElement("a"); a.href=file.url; a.textContent="⬇ "+file.name; a.setAttribute("download",""); f.appendChild(a); });
    if(j.errors&&j.errors.length){ const e=document.createElement("div"); e.className="err"; e.textContent=j.errors.join("\n"); f.appendChild(e); }
    setStatus(j.errors.length ? "导出完成，请查看提示。" : "导出完成。", j.errors.length>0);
  }catch(e){ setStatus(e.message, true); }
  $("exportBtn").disabled=false;
};

loadKeyStatus();
loadFeatures();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Server bootstrap
# --------------------------------------------------------------------------- #
def _pick_port(preferred: int = 8765) -> int:
    """Return ``preferred`` if free, otherwise an OS-assigned free port."""
    for port in (preferred,):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _LocalServer(threading.Thread):
    """Run Flask behind a controllable local-only Werkzeug server."""

    def __init__(self, port: int) -> None:
        super().__init__(name="wechat-exporter-local-server", daemon=True)
        self.server = make_server("127.0.0.1", port, app, threaded=True)

    def run(self) -> None:
        self.server.serve_forever()

    def stop(self) -> None:
        self.server.shutdown()


def _run_native_window(url: str) -> bool:
    """Open a Cocoa/WKWebView desktop window; return False if unavailable."""
    if sys.platform != "darwin":
        return False
    try:
        import webview
        window = webview.create_window(
            "微信聊天导出（语音版）",
            url=url,
            width=1280,
            height=820,
            min_size=(980, 680),
            resizable=True,
            background_color="#e9edf1",
            text_select=True,
            zoomable=False,
            vibrancy=True,
        )
        if window is None:
            return False
        webview.start(gui="cocoa", debug=False, private_mode=True,
                      icon=os.environ.get("WECHAT_EXPORTER_APP_ICON"))
        return True
    except Exception:
        traceback.print_exc()
        return False


def main() -> None:
    os.umask(0o077)
    port = _pick_port(8765)
    url = "http://127.0.0.1:%d" % port
    print("=" * 60)
    print(" 微信聊天记录导出 · 独立应用窗口")
    print(" 原始库只读 · 仅监听本机 · 仅用于导出你自己的聊天记录")
    print(" 按 Ctrl+C 退出")
    print("=" * 60)

    server = _LocalServer(port)
    server.start()
    try:
        if _run_native_window(url):
            return
        webbrowser.open(url)
        server.join()
    finally:
        server.stop()


if __name__ == "__main__":
    main()
