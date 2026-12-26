"""Shared export and media resolution for the desktop interface."""
import os
from typing import List

from core.models import ExportBundle, Layout


def _safe_name(name: str) -> str:
    bad = '/\\:*?"<>|'
    return "".join("_" if c in bad else c for c in name).strip() or "chat"


def stage_export(bundle: ExportBundle, fmt: str, out_dir: str,
                 a4_density: str = "compact", embed_media: bool = False,
                 write_manifest: bool = True) -> List[str]:
    from export import archive_manifest, html_exporter, csv_exporter, txt_exporter

    out_dir = os.path.expanduser(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    rng = ""
    if bundle.start_date or bundle.end_date:
        rng = "_%s-%s" % (bundle.start_date or "", bundle.end_date or "今天")
    base = "微信导出_%s%s" % (_safe_name(bundle.contact.display_name), rng)

    targets = []
    fmts = ["html", "csv", "txt", "pdf"] if fmt == "all" else [fmt]
    for f in fmts:
        if f == "html":
            targets.append(html_exporter.export_html(
                bundle, os.path.join(out_dir, base + ".html"), embed_media=embed_media))
        elif f == "csv":
            targets.append(csv_exporter.export_csv(bundle, os.path.join(out_dir, base + ".csv")))
        elif f == "txt":
            targets.append(txt_exporter.export_txt(bundle, os.path.join(out_dir, base + ".txt")))
        elif f == "pdf":
            try:
                from export import image_exporter
                targets.append(image_exporter.export_pdf(
                    bundle, os.path.join(out_dir, base + ".pdf"), density=a4_density))
            except ImportError:
                raise RuntimeError("PDF 导出需要 pillow：pip install pillow")
        elif f in ("a4", "png", "image"):
            try:
                from export import image_exporter
                targets += image_exporter.export_a4_images(bundle, out_dir, base, density=a4_density)
            except ImportError:
                raise RuntimeError("A4 图片导出需要 pillow：pip install pillow")
    if targets and write_manifest:
        targets += archive_manifest.write_archive_manifest(
            bundle, targets, out_dir, base
        )
    return targets


def _resolve_voices(bundle: ExportBundle, media, tmp: str) -> int:
    """Keep SILK for transcription and a distinct playback WAV for each message."""
    from core.media import silk_to_wav

    count = 0
    for sequence, msg in enumerate(bundle.messages, 1):
        if not msg.needs_voice:
            continue
        try:
            silk = media.voice_silk(msg, bundle.contact.username)
        except Exception:
            continue
        if not silk:
            continue
        msg.extra["voice_blob"] = silk
        wav = silk_to_wav(silk)
        if wav:
            path = os.path.join(tmp, f"voice_{sequence}_{msg.local_id}.wav")
            with open(path, "wb") as fh:
                fh.write(wav)
            msg.media_src = path
            count += 1
    return count


def _resolve_media(bundle: ExportBundle, layout: Layout, keys):
    """Resolve real avatars + voice audio into temp files referenced by the bundle.

    Avatars (JPEG) come from head_image.db; voice (SILK) from media_*.db — both
    decrypted with the keys we already have. Returns ``(resolver, tmp_dir)`` for
    cleanup after export. Images use the existing local cache.
    """
    import hashlib
    import tempfile
    from core.media import MediaResolver

    media = MediaResolver(layout, keys)
    tmp = tempfile.mkdtemp(prefix="wx_media_out_")

    # avatars: one per distinct sender (self / partner / each group member)
    n_av = 0
    for uname in {bundle.sender_key(m) for m in bundle.messages}:
        if not uname:
            continue
        try:
            data = media.avatar(uname)
        except Exception:
            data = None
        if data:
            p = os.path.join(tmp, "av_" + hashlib.md5(uname.encode()).hexdigest()[:12] + ".jpg")
            with open(p, "wb") as fh:
                fh.write(data)
            bundle.avatars[uname] = p
            n_av += 1

    n_voice = _resolve_voices(bundle, media, tmp)

    # images: decode V2 .dat
    n_img = 0
    image_msgs = [m for m in bundle.messages if m.kind in ("image", "sticker")]
    if image_msgs:
        try:
            media.prepare_images(image_msgs, bundle.contact.username)
        except Exception:
            pass
        for m in image_msgs:
            try:
                res = media.image(m)
            except Exception:
                res = None
            if res:
                data, ext = res
                p = os.path.join(tmp, "img_%d.%s" % (m.local_id, ext or "jpg"))
                with open(p, "wb") as fh:
                    fh.write(data)
                m.media_src = p
                n_img += 1

    # videos: plaintext .mp4 + thumbnail (mapped via message_resource.db)
    n_vid = 0
    for m in bundle.messages:
        if m.kind != "video":
            continue
        try:
            mp4, thumb = media.video(m)
        except Exception:
            mp4, thumb = None, None
        if thumb and os.path.exists(thumb):
            m.media_src = thumb                 # poster / A4 thumbnail
        if mp4 and os.path.exists(mp4):
            m.extra["video_file"] = mp4         # playable file (copied by exporter)
            n_vid += 1

    if n_av or n_voice or n_img or n_vid:
        print(f"已解析真实媒体：头像 {n_av} 个、语音 {n_voice} 条、图片 {n_img} 张、视频 {n_vid} 个")
    return media, tmp
