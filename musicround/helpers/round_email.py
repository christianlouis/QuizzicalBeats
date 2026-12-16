"""Prepare the same round files for interactive and scheduled delivery."""

from flask import current_app, has_request_context, url_for

from musicround.helpers import mp3_variants
from musicround.helpers.email_helper import mail_attachment_budget, split_attachments_for_size

DEFAULT_ROUND_EMAIL_BODY = "Here are the files for your quiz round."


def _download_url(kind: str, round_id: int) -> str | None:
    """Build an authenticated link, using PUBLIC_BASE_URL for background jobs."""
    try:
        if has_request_context():
            return url_for(f"rounds.download_{kind}", round_id=round_id, _external=True)
        base = (current_app.config.get("PUBLIC_BASE_URL") or "").rstrip("/")
        if base:
            return f"{base}/rounds/download/{kind}/round_{round_id}"
    except Exception:
        current_app.logger.warning("Could not link round %s %s", round_id, kind, exc_info=True)
    return None


def round_email_bundle(
    round_id: int, pdf: bytes, master: bytes, body: str = DEFAULT_ROUND_EMAIL_BODY
) -> tuple[str, list[dict]]:
    """Reserve the existing PDF and MP3 first, then offer the same mix as M4A."""
    budget = mail_attachment_budget()
    kbps, mp3 = mp3_variants.best_for_budget(round_id, budget - len(pdf), master=master)
    name = f"round_{round_id}"
    mp3_name = name if kbps == mp3_variants.MASTER_KBPS else f"{name}_{kbps}k"
    attachments = [
        {
            "data": pdf,
            "filename": f"{name}.pdf",
            "mimetype": "application/pdf",
            "url": _download_url("pdf", round_id),
        },
        {
            "data": mp3,
            "filename": f"{mp3_name}.mp3",
            "mimetype": "audio/mpeg",
            "url": _download_url("mp3", round_id),
        },
    ]
    # A linked MP3 takes no attachment space. A smaller M4A must never displace
    # an MP3 that would otherwise be attached by the mailer's size ordering.
    attached, _, missing = split_attachments_for_size(attachments, budget)
    if missing:
        return body, attachments
    remaining = budget - sum(len(item["data"]) for item in attached)
    m4a = None
    if remaining:
        # Estimate duration from the CBR copy for a single encode. Allow 2 kbps
        # above 128 for the container, then enforce the actual byte limit.
        bitrate = 128 if len(mp3) * 130 <= remaining * kbps else 96
        try:
            m4a = mp3_variants.m4a_bytes(master, bitrate)
        except Exception:
            current_app.logger.warning("Could not encode M4A for round %s", round_id, exc_info=True)
            return body, attachments

    url = _download_url("m4a", round_id)
    if m4a and len(m4a) <= remaining:
        attachments.append({
            "data": m4a,
            "filename": f"{name}.m4a",
            "mimetype": "audio/mp4",
            "url": url,
        })
    elif url:
        body += f"\n\nDownload {name}.m4a (login required): {url}"
    else:
        return body, attachments

    body += (
        "\n\nFor iPad, AirDrop just the .m4a file. It contains the entire round. "
        "Open it in Files and tap Play. If another app opens, touch and hold "
        "the file in Files and choose Quick Look if available."
    )
    return body, attachments
