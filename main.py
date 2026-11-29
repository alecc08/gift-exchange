"""Configurable family gift exchange (Secret Santa) server.

FastAPI + SQLite, single-file backend:
  * admin API (config, roster, draw execution) guarded by ADMIN_PASSWORD or a
    short-lived signed session token
  * public per-participant API guarded only by a UUID token
  * a randomized slot-allocation + backtracking matching engine
  * one SPA document, served twice: the family's page at `/` (and at any mistyped address) and the
    organizer console at `ORGANIZER_PATH`. The document is stamped with one boolean so it knows which
    screen to open — see `spa_shell()` and `route_tag()`.

The organizer is deliberately kept blind: no admin endpoint returns a pairing, and the only thing
read from the `assignments` table is one COUNT of same-group pairs — enough to admit that a draw had
to relax, never enough to name one.

Security posture (see PLAN.md "Security hardening"): per-IP rate limits, a request
size cap, security headers with a CDN-pinning CSP, HMAC session tokens, constant-time
comparisons, input length caps, serialised draw/reset, and an audit trail.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.requests import ClientDisconnect

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
VERSION_FILE = BASE_DIR / "VERSION"
__version__ = VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.exists() else "0.0.0"

# Starlette picks content types from `mimetypes`, and the stdlib map does not know every
# extension this app ships. A manifest served as application/octet-stream is a silently broken
# "add to home screen" on Android, so both are pinned rather than guessed.
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("image/svg+xml", ".svg")

MAX_ATTEMPTS = 20000
MAX_DRAW_QUOTA = 10

# Field length caps: mirrored by the frontend so nobody hits a 422 blind.
MAX_NAME = 80
MAX_FAMILY_GROUP = 60
MAX_GROUP_KEY = 60
# 1000 was too small in practice: relatives write real lists — several lines, bullets, a link per
# idea — and the box silently stopped them mid-sentence.
MAX_WISHLIST = 2000
# A coordination note between gift givers ("je prends le jeu de société"), not an essay: the shorter
# the cap, the more likely a relative actually reads all of them.
MAX_NOTE = 300
# Photos attached to a wishlist: what the person actually means by "un pull bleu". Ten is the product
# limit (a gift giver scrolls, they do not browse an album). The byte and pixel ceilings live with the
# other request limits further down, next to MAX_BODY_BYTES, because they are read with env_int().
MAX_IMAGES = 10
MAX_EVENT_TITLE = 120
MAX_BUDGET_NOTE = 500
MAX_EMAIL = 320

# Deliberately permissive on the local part (unicode allowed) and strict on the shape: the typos a
# family roster actually produces are a missing @, a stray space and a domain with no dot. Real
# deliverability is answered by Resend's send response and by bounces, not by a stronger regex.
EMAIL_RE = re.compile(
    r"^[^@\s]{1,120}@[A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$",
    re.UNICODE,
)

EMPTY_TARGET_GROUP = "Cannot assign gifts to an empty target group"
UNSOLVABLE = (
    "The draw counts cannot be satisfied with this roster: somebody has more "
    "gifts to give than there are people allowed to receive them."
)
LOCKED_MSG = "The draw is locked. Reset it before making changes."
ALREADY_LOCKED = "The draw is already locked. Reset it before drawing again."
NO_PARTICIPANTS = "Cannot run a draw with no participants"
DRAW_NOT_FOUND = "This draw does not exist"
DRAW_ID_REQUIRED = "No draw selected"
DRAW_NONE = "There is no draw yet"
# Coordination notes exist inside a result: nobody can say what they are buying for a person until
# the draw has named that person as their pick.
NOTE_TOO_EARLY = "Notes open once the draw has been run"
NOTE_NOT_A_PICK = "That note handle is not one of your picks"
TOO_LARGE = "Request body too large"
# Wishlist photos. Each one names the ceiling that was hit, because the fix is different for each:
# a phone set to huge photos needs a smaller export, an album needs fewer pictures, and a file that
# is not a picture at all is not a size problem.
IMAGE_TOO_LARGE = "That image is too large"
IMAGE_TOO_LARGE_PIXELS = "That image has too many pixels"
IMAGE_TOO_MANY = "There are too many images for this wishlist"
IMAGE_NOT_SUPPORTED = "That file is not a supported image (PNG, JPEG, GIF or WebP)"
# Not "this image is not yours". One message for both answers is what stops the id space from being a
# way to ask "does this photo exist, and who does it belong to".
IMAGE_NOT_FOUND = "Image not found"
# The upload stopped on the way in — a phone on bad WiFi, a tab closed mid-send. Named, because the
# alternative is a half-read body surfacing as a 500 and a traceback in the log about somebody's
# ordinary, unremarkable connection drop.
UPLOAD_INTERRUPTED = "The upload was interrupted"
EMAIL_NOT_CONFIGURED = "Email sending is not configured on this server"
EMAIL_NO_ADDRESS = "This participant has no email address"
# The reminder's own "nothing to do": EMAIL_NO_ADDRESS would send the organizer off looking for a
# missing address when what actually happened is that the whole roster already wrote their ideas.
NO_MISSING_IDEAS = "Everyone has written their gift ideas"
EMAIL_SEND_FAILED = "The email provider refused the send"
# A mail whose links point at 127.0.0.1 is worse than no mail: it looks delivered, and every link in
# it is dead for the person holding it. Seen for real — an admin call made from inside the container
# carries `Host: 127.0.0.1:8000`, and that is what `public_base_url()` echoes into the links.
EMAIL_BAD_BASE_URL = ("This server cannot name its own public address, so the links it would send "
                      "are not reachable: set PUBLIC_BASE_URL")

DEFAULT_ADMIN_PASSWORD = "admin"

# --------------------------------------------------------------------------- #
# Security configuration
# --------------------------------------------------------------------------- #


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def admin_password() -> str:
    """The organizer password.

    Unset falls back to the spec default (and is flagged everywhere as such). A **blank**
    value is not a password: it returns "" so nothing can authenticate. That case is not
    hypothetical — a compose file expanding `${MAYBE_UNSET_SECRET}` hands the process an
    empty string, and `compare_digest("", "")` would otherwise hand anyone the console.
    """
    raw = os.environ.get("ADMIN_PASSWORD")
    if raw is None:
        return DEFAULT_ADMIN_PASSWORD
    return "" if raw.strip() == "" else raw


def using_default_password() -> bool:
    """True when the organizer console is not properly configured (default or blank)."""
    return admin_password() in (DEFAULT_ADMIN_PASSWORD, "")


def trust_proxy() -> bool:
    return os.environ.get("TRUST_PROXY", "").lower() in {"1", "true", "yes", "on"}


LOGIN_LIMIT = env_int("LOGIN_RATE_LIMIT", 10)        # login attempts / minute / client
LOGIN_LOCKOUT_THRESHOLD = env_int("LOGIN_LOCKOUT_THRESHOLD", 5)
LOGIN_LOCKOUT_SECONDS = env_int("LOGIN_LOCKOUT_SECONDS", 300)
DRAW_LIMIT = env_int("DRAW_RATE_LIMIT", 120)         # participant lookups / minute / client
API_LIMIT = env_int("API_RATE_LIMIT", 300)           # everything else / minute / client
MAX_BODY_BYTES = env_int("MAX_BODY_BYTES", 16_384)
# A wishlist photo is the one body this server accepts at megabyte scale, so it gets its own ceiling
# rather than a raised MAX_BODY_BYTES: every other endpoint stays exactly as tight as it was. On the
# photo route the ceiling is enforced while the bytes arrive — by Content-Length when the client
# bothers to send one, and by `read_body_capped` in every case — rather than by measuring a body that
# has already been paid for. Base64 costs 4 characters per 3 bytes, so the wire budget is the decoded
# budget inflated, plus room for the JSON and the data-URL prefix.
# The decoded size of one accepted photo. 8 MB is above anything a family would actually upload — a
# 12 MP phone photo is ~1 MB as WebP and ~4 MB as JPEG — so this is a wall for an attacker rather than
# a size a relative runs into, which is what "not too restrictive" has to mean next to "safe".
MAX_IMAGE_BYTES = env_int("MAX_IMAGE_BYTES", 8_000_000)
MAX_IMAGE_BODY_BYTES = env_int("MAX_IMAGE_BODY_BYTES", 12_000_000)
# Decompression-bomb guard. An <img> costs width × height × 4 bytes in the *reader's* browser, and a
# 1 MiB file can declare 40 000 × 40 000 pixels. These two ceilings sit far above any camera in a
# family today (a 108 MP phone is ~14 700 px on a side), so a real photo never reaches them, while a
# hostile file cannot make a relative's phone tab exhaust its memory.
MAX_IMAGE_PIXELS = env_int("MAX_IMAGE_PIXELS", 40_000_000)
MAX_IMAGE_SIDE = env_int("MAX_IMAGE_SIDE", 30_000)
SESSION_TTL_SECONDS = env_int("SESSION_TTL_SECONDS", 12 * 3600)

# --------------------------------------------------------------------------- #
# Email delivery (Resend)
# --------------------------------------------------------------------------- #
#
# Credentials and endpoints are read per call, like db_path(), so tests (and a container restart with
# new env) are honest. The throttle sizes below are the exception: they are read once at import, so
# changing one means a restart — deliberate, because they are tuning knobs nobody flips at runtime.
# A blank RESEND_API_KEY means the feature is OFF: every send fails closed with a clear message,
# the same shape as a blank ADMIN_PASSWORD closing the console. The key is read here and in
# send_email only — it never reaches a log line, an API response or a git-managed file.

def resend_api_key() -> str:
    return os.environ.get("RESEND_API_KEY", "").strip()


def email_enabled() -> bool:
    """Can this server mail anybody?

    Both halves are required. A key with no verified sender address is a deployment that will refuse
    every send, and the organizer should be told that up front: the panel says "not configured on this
    server" (the fix is `RESEND_FROM`) instead of lighting up buttons whose every row comes back as
    "the provider refused the send", which reads like somebody else's problem.
    """
    return bool(resend_api_key() and resend_from())


def resend_from() -> str:
    return os.environ.get("RESEND_FROM", "").strip()


def resend_base_url() -> str:
    """Resend's API root. RESEND_BASE_URL exists so tests can point sends at a local stub
    instead of the internet; the default is the real API."""
    return os.environ.get("RESEND_BASE_URL", "https://api.resend.com").rstrip("/")


EMAIL_TIMEOUT = env_int("RESEND_TIMEOUT", 15)
EMAIL_SEND_LIMIT = env_int("EMAIL_RATE_LIMIT", 60)   # sends / minute / organizer client


def email_send_interval_ms() -> int:
    """Spacing between ANY two sends. Resend's free tier answers 429 above ~1 req/s."""
    return env_int("EMAIL_SEND_INTERVAL_MS", 1200)


def email_same_address_gap_s() -> int:
    """Minimum spacing between two sends to the SAME mailbox. A family shares addresses — four
    kids' links land at one parent — and four emails in one inbox inside two seconds reads like
    abuse to the receiver's spam filter even when the sender is fully authenticated."""
    return env_int("EMAIL_SAME_ADDRESS_GAP_S", 4)


def email_retry_after_s() -> int:
    """Sleep after a Resend 429, then retry once."""
    return env_int("EMAIL_RETRY_AFTER_S", 3)


# The two waiting rules every automatic mail obeys, and they answer two different problems.
#
# The debounce is about the writer: a note box and a wishlist are both filled in sittings — somebody
# types, goes to check a drawer, comes back and rewords — and both fields save themselves on every
# pause. Three mails about one thought are worse than none, so the mail waits; a change inside the
# window simply moves the pending mail's text, and the sentence that goes out is the one the relative
# settled on.
#
# The cooldown is about the readers: once a change has been mailed, the same change cannot mail the
# family again before this much time has passed, however often it is rewritten. A household that edits
# "je prends le jeu" four times in an afternoon gets one mail; the floor also means the *last* version
# is still eventually told rather than silently dropped.
def mail_debounce_s() -> int:
    """How long a change waits before its mail goes out (0 mails immediately)."""
    return env_int("MAIL_DEBOUNCE_S", 20 * 60)


def mail_cooldown_s() -> int:
    """Minimum gap between two mails about the same change."""
    return env_int("MAIL_COOLDOWN_S", 2 * 60 * 60)


def mail_tick_s() -> int:
    """How often the worker looks for due mails. This bounds the delivery lag, not the debounce."""
    return env_int("MAIL_TICK_S", 45)


# The two automatic mails. Everything about them is keyed by this string: the pending row, the
# participant's switch, the unsubscribe token, and the two lines of the page that link opens.
MAIL_KINDS = ("note", "wishlist")


_email_gate = threading.Lock()          # one send at a time across the whole process
_email_gate_at = {"global": 0.0, "by_address": {}}
# How long an address stays remembered, and how many are kept. A gift exchange has dozens of
# addresses; the numbers only matter for a long-lived process, which is why they are a ceiling
# rather than a config knob.
ADDRESS_MEMORY_SECONDS = 3600
ADDRESS_MEMORY_MAX = 512


def _throttle_before_send(address: str) -> None:
    """Block until this address is allowed to receive its next mail. Held across the lock so two
    overlapping bulk actions cannot jointly outrun either spacing."""
    with _email_gate:
        now = time.monotonic()
        wait = email_send_interval_ms() / 1000.0 - (now - _email_gate_at["global"])
        last = _email_gate_at["by_address"].get(address)
        if last is not None:
            wait = max(wait, email_same_address_gap_s() - (now - last))
        if wait > 0:
            time.sleep(wait)
        sent_at = time.monotonic()
        _email_gate_at["global"] = sent_at
        by_address = _email_gate_at["by_address"]
        if len(by_address) >= ADDRESS_MEMORY_MAX:
            # Addresses are never deleted from the roster (the same family comes back next year), so
            # the map would grow forever. Forget only the ones too old to space anything: an hour-old
            # gap is no gap, and the addresses that just received a mail keep their spacing.
            stale = [key for key, when in by_address.items() if now - when > ADDRESS_MEMORY_SECONDS]
            for key in stale:
                del by_address[key]
        by_address[address] = sent_at


# Resend sits behind the DNS provider, and that edge answers `403 / error code: 1010` to Python's
# default `Python-urllib/3.x` agent — measured, not folklore. The fix is the boring one: send the
# same ordinary agent string any browser sends. Still overridable with `RESEND_USER_AGENT` in case
# a future edge decides a browser UA is itself suspicious.
EMAIL_USER_AGENT = os.environ.get(
    "RESEND_USER_AGENT", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


def _group_by_address(people: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Participants bundled by the address they gave, in first-seen roster order.

    One mailbox, one email. At a family event the kids' links all go to one parent, and four
    near-identical mails landing in one inbox inside a minute read as abuse — to the receiver's spam
    filter and to the parent. Bundling lives here, in one place, so that *every* send path (bulk,
    per-row, auto-on-draw) obeys the same rule instead of each remembering to.

    A blank or unsendable address stays a group of one: the report still has to name the person who
    was skipped, and a skipped uncle must not be hidden inside his neighbour's row.
    """
    groups: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for person in people:
        address = (person.get("email") or "").strip()
        key = address.lower() if address and _sendable_email(address) else f"@skip:{person['id']}"
        if key not in groups:
            groups[key] = {"address": address, "people": []}
            order.append(key)
        groups[key]["people"].append(person)
    return [groups[key] for key in order]


def _skip_rows(people: list[dict[str, Any]], reason: str) -> list[dict[str, Any]]:
    """One report row per skipped person — never one error that hides who was skipped."""
    return [{"id": person["id"], "name": person["name"], "ok": False, "reason": reason,
             "message_id": None} for person in people]


def deliver_household_email(conn: sqlite3.Connection, group: dict[str, Any], event_title: str,
                            language: str, base_url: str, state: str) -> list[dict[str, Any]]:
    """Send one email covering everyone at one address, and stamp every one of them.

    Returns a row per participant, because that is how the roster is read: a household of three is
    three rows, and the caller counts `messages` to know that only one mail left.

    `state` (pending / ready / reminder) chooses the copy; it is an argument, not a re-read of a
    settings row: with several draws on one server there is no single row to read, and the caller
    knows which draw it is mailing.

    Never raises: a batch of twelve must not die on the fourth address.
    """
    people = group["people"]
    address = group["address"]
    if not email_enabled():
        return _skip_rows(people, EMAIL_NOT_CONFIGURED)
    if not base_url:
        # A mail whose links are relative or point at the server's own machine is a mail nobody can
        # open, so it is not sent at all. The organizer sees why in the report.
        return _skip_rows(people, EMAIL_BAD_BASE_URL)
    if not address or not _sendable_email(address):
        return _skip_rows(people, EMAIL_NO_ADDRESS)

    # Spacing happens right before the wire: the organizer may fire a single "Envoyer" in the
    # middle of a bulk run, and one shared process gate keeps both honest.
    _throttle_before_send(address.lower())
    links = [{"name": person["name"], "link": participant_link(base_url, person["token"])}
             for person in people]
    content = build_links_email(links, event_title, language, state, assets_base=base_url)
    ids = [person["id"] for person in people]
    try:
        message_id = send_email(to=address, subject=content["subject"], html_body=content["html"],
                                text_body=content["text"],
                                ref_id="+".join(f"gift-exchange-{person_id}" for person_id in ids))
    except EmailSendError as error:
        audit("email_send_failed", participant_ids=",".join(map(str, ids)), status=error.status,
              error=error.message[:120])
        return _skip_rows(people, EMAIL_SEND_FAILED)

    stamp = utc_now()
    for person in people:
        conn.execute("UPDATE participants SET email_sent_at = ? WHERE id = ?", (stamp, person["id"]))
    # The address itself stays out of the log: participant ids + the provider's message id are
    # enough to trace a send through Resend's own event feed.
    audit("email_sent", participant_ids=",".join(map(str, ids)), people=len(people),
          message_id=message_id or None)
    return [{"id": person["id"], "name": person["name"], "ok": True, "reason": None,
             "message_id": message_id or None}
            for person in people]


def _clean_email_value(value: str) -> str:
    """Normalize one address: trim, lowercase, cap the length. Blank stays blank — the field is
    opt-out. No format rejection: the organizer asked for free-text, a weird address is not a
    reason to 422 a parent mid-typing. It stays weird in the cell and the UI flags it softly;
    deliver_household_email only refuses to spend an API call on it at send time.
    (Lowercasing is still worth it: no provider people actually use honors case, and
    "same person, two spellings" is how a relative gets two invites.)"""
    return value.strip().lower()[:MAX_EMAIL]


def _sendable_email(value: str) -> bool:
    """Does this look like it can carry mail? Checked only at send time — see _clean_email_value."""
    return bool(EMAIL_RE.match(value or ""))


# --------------------------------------------------------------------------- #
# Wishlist photos: what may be stored, and how it is recognised
# --------------------------------------------------------------------------- #
#
# The format is decided by the bytes themselves — never by the uploaded filename and never by the
# Content-Type the client declared. Those two belong to whoever is uploading; this one has to belong
# to us. The consequence that matters: SVG and HTML are unreachable, because they are not on the
# accept list at all, and an SVG's `<script>` only runs when bytes are *parsed as a document*, which
# the content type served back (one of these four, picked by this same sniff) prevents.
#
# The byte ceiling and the pixel ceiling are two separate checks because they protect two different
# things: the organizer's disk, and the memory of a relative's phone — see MAX_IMAGE_PIXELS.

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
GIF_MAGICS = (b"GIF87a", b"GIF89a")
WEBP_MAGICS = (b"VP8 ", b"VP8L", b"VP8X")      # lossy, lossless, extended (animated included)
JPEG_APP_MAGICS = (b"\xff\xe0", b"\xff\xe1")   # JFIF / EXIF: what cameras and phones actually write
# Start-Of-Frame markers that carry a frame size: SOF0-3 are baseline/extended/differential/
# progressive, SOF5-7 and SOF9-11 their arithmetic-coded twins. SOF4 (DHT) and SOF8 (JPG) are not
# frames and carry no size, so skipping them is what stops a hostile marker sequence reporting the
# dimensions of something that is not the picture.
SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                         0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _sniff_image(data: bytes) -> str | None:
    """The one content type these bytes may be stored and served as, or None for anything else."""
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(GIF_MAGICS):
        return "image/gif"
    if len(data) >= 16 and data[:4] == b"RIFF" and data[8:12] == b"WEBP" and data[12:16] in WEBP_MAGICS:
        return "image/webp"
    # Testing the second marker and not just \xFF\xD8 is what stops a JPEG *stream* carved out of the
    # middle of another file from passing as a JPEG.
    if data[:2] == b"\xff\xd8" and data[2:4] in JPEG_APP_MAGICS:
        return "image/jpeg"
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """The frame size, read out of the JPEG markers without decoding a single pixel.

    The walk is bounded by the segment lengths the file itself declares: a malformed or hostile file
    ends the scan with None (which is refused) instead of reading past the buffer or spending a minute
    on one upload. That is the whole reason this exists rather than a permissive scan.
    """
    position, end = 2, len(data)
    while position + 1 < end:
        if data[position] != 0xFF:                  # stray byte: desynchronised, stop
            return None
        while position < end and data[position] == 0xFF:
            position += 1
        marker = data[position]
        position += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker in (0x01, 0x02):
            continue                                # markers with no length field
        if marker == 0xDA:
            return None                             # start of scan reached without a frame
        if position + 1 >= end:
            return None
        length = int.from_bytes(data[position:position + 2], "big")
        # `length` counts its own two bytes, so the segment ends at position + length.
        if length < 2 or position + length > end:
            return None                             # declared length outside the file
        if marker in SOF_MARKERS:
            if length < 9:
                return None                         # a frame header shorter than a frame header
            height = int.from_bytes(data[position + 3:position + 5], "big")
            width = int.from_bytes(data[position + 5:position + 7], "big")
            return (width, height) if width and height else None
        position += length
    return None

def _gif_dimensions(data: bytes) -> tuple[int, int] | None:
    """The logical screen size, from the six bytes that follow the GIF header."""
    if len(data) < 13:
        return None
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    return (width, height) if width and height else None


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    """IHDR width and height. The chunk layout is fixed in the format, so it is read literally."""
    if len(data) < 24 or data[12:16] != b"IHDR":
        return None
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return (width, height) if width and height else None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    """Canvas size from the first VP8/VP8L/VP8X chunk of a RIFF container.

    The chunk's own length field is honoured (the payload starts at offset 20, after the 4-byte tag and
    the 4-byte size) because the offsets differ per variant and a file whose declared length runs past
    its end is refused instead of read beyond the buffer. VP8X — the extended container, which is what
    animated and alpha WebP use — stores the canvas one less than its real size in 24-bit fields, so a
    hostile file can name 16 777 215 per side. That number is exactly why the ceilings exist.
    """
    if len(data) < 20:
        return None
    tag = data[12:16]
    declared = int.from_bytes(data[16:20], "little")
    body = data[20:20 + declared]
    if tag == b"VP8 " and len(body) >= 10:
        # The VP8 bitstream's fixed-frame header: 3 flag bytes, a 3-byte sync code, then 14-bit
        # width and height. Checking the sync code is what makes this a frame header and not noise.
        if body[3:6] != b"\x9d\x01\x2a":
            return None
        width = int.from_bytes(body[6:8], "little") & 0x3FFF
        height = int.from_bytes(body[8:10], "little") & 0x3FFF
        return (width, height) if width and height else None
    if tag == b"VP8L" and len(body) >= 5:
        if body[:1] != b"\x2f":
            return None
        bits = int.from_bytes(body[1:5], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if tag == b"VP8X" and len(body) >= 10:
        width = int.from_bytes(body[4:7], "little") + 1
        height = int.from_bytes(body[7:10], "little") + 1
        return (width, height)
    return None


DIMENSION_READERS = {
    "image/png": _png_dimensions,
    "image/jpeg": _jpeg_dimensions,
    "image/gif": _gif_dimensions,
    "image/webp": _webp_dimensions,
}


def _image_bytes_or_422(encoded: str) -> tuple[bytes, str]:
    """Decode one uploaded image and return it with the content type it may be stored as.

    The order of the four checks is the order of what each one protects, cheapest first:

    1. the encoded length, before any decoding — otherwise a 500 MB base64 string is decoded into a
       375 MB bytes object before anything decides it is too big;
    2. the sniff, which is what refuses SVG, HTML, executables and renamed anything;
    3. the decoded size;
    4. the declared pixel count, read out of the headers without decoding.

    Anything the sniff rejects gets the same message whatever it was: the caller does not need to
    learn which of a hundred forbidden formats it almost matched, and neither does anybody reading a
    log. Base64 is validated strictly (`validate=True`), so URL-safe alphabets, whitespace and junk
    after the padding all fail here rather than reaching the database as corrupt bytes.
    """
    payload = encoded.strip()
    if payload.startswith("data:") and "," in payload[:128]:
        # A data: URL is what `FileReader.readAsDataURL` produces, so accepting one is convenience;
        # what it declares is ignored, because the sniff below re-decides the type from the bytes.
        payload = payload.split(",", 1)[1]
    if len(payload) > (MAX_IMAGE_BYTES + 2) // 3 * 4 + 64:
        raise HTTPException(status_code=413, detail=IMAGE_TOO_LARGE)
    try:
        data = base64.b64decode(payload, validate=True)
    except Exception:
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    content_type = _sniff_image(data)
    if content_type is None:
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=IMAGE_TOO_LARGE)
    dimensions = DIMENSION_READERS[content_type](data)
    if dimensions is None:
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    width, height = dimensions
    if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS:
        raise HTTPException(status_code=413, detail=IMAGE_TOO_LARGE_PIXELS)
    return data, content_type

# The origin this deployment is known by, for the two places a *request* cannot supply one: the
# CSP's img-src (the console's mail preview loads the art by absolute URL from a srcdoc iframe,
# which is a different origin as far as CSP is concerned) and the sample links in a preview.
# `PUBLIC_BASE_URL` wins when set, so a deployment that moves host moves one value, not two — the
# day the CSP and the mail disagreed is the day the preview's art goes blank for no visible reason.
KNOWN_PUBLIC_ORIGIN = (os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
                       or "https://tirage.example.org")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' https://cdn.tailwindcss.com https://cdn.jsdelivr.net 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        f"img-src 'self' data: {KNOWN_PUBLIC_ORIGIN}; "
        "connect-src 'self'; "
        "base-uri 'self'; form-action 'none'; frame-ancestors 'none'; object-src 'none'"
    ),
}

LOGGER = logging.getLogger("gift-exchange")


def _configure_logging() -> None:
    """Make the audit trail actually reach the container log.

    `logging.basicConfig` only runs in the `__main__` branch below, so under
    `uvicorn main:app` (the image's CMD) this logger had no handler: every INFO line —
    the startup warning, the auth failures, the draw/reset audit — was silently dropped
    by the root logger's last-resort WARNING handler.
    """
    if not LOGGER.handlers:
        handler = logging.StreamHandler()              # stderr, like uvicorn's own lines
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False                           # no duplicates if a root handler exists


_configure_logging()

SCHEMA = """
CREATE TABLE IF NOT EXISTS draws (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL DEFAULT 'Christmas Gift Exchange',
    adult_draws_adult INTEGER NOT NULL DEFAULT 1,
    adult_draws_child INTEGER NOT NULL DEFAULT 2,
    child_draws_adult INTEGER NOT NULL DEFAULT 0,
    child_draws_child INTEGER NOT NULL DEFAULT 0,
    budget_note TEXT NOT NULL DEFAULT '',
    avoid_same_group INTEGER NOT NULL DEFAULT 1,
    email_language TEXT NOT NULL DEFAULT 'fr',
    auto_email_on_draw INTEGER NOT NULL DEFAULT 0,
    is_locked INTEGER NOT NULL DEFAULT 0,
    mail_secret TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    drawn_at TEXT DEFAULT NULL
);

-- The first draw of a fresh install is seeded after the migrations (see _ensure_default_draw), not
-- here: on an upgraded database these columns may not exist yet when this script runs.

CREATE TABLE IF NOT EXISTS participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draw_id INTEGER NOT NULL DEFAULT 1 REFERENCES draws(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('ADULT', 'CHILD')),
    family_group TEXT NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    wishlist TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    -- The two automatic mails, as inbox preferences of the person who receives them: 1 = the mail goes
    -- out to this person, 0 = silence. They are per person and not per household because the switch is
    -- reached through a person's own link, and a household is only mailed while at least one of its
    -- people still wants the mail. Neither switch can hide anything a person is owed: a note is still
    -- on the card, a list is still on the assignment.
    note_mail INTEGER NOT NULL DEFAULT 1,
    wishlist_mail INTEGER NOT NULL DEFAULT 1,
    token TEXT UNIQUE NOT NULL,
    viewed_at TEXT DEFAULT NULL,
    email_sent_at TEXT DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    giver_id INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    -- Which pick a note was written about, without handing a participant a participant id. It is a
    -- lookup handle, not a credential: it only resolves through *your own* assignment row (see
    -- save_note), so a note key leaked to a cousin buys them nothing. Minted per draw with the
    -- pairings, which is what makes it expire: re-draw, new keys, old notes gone.
    note_key TEXT,
    FOREIGN KEY (giver_id) REFERENCES participants(id) ON DELETE CASCADE,
    FOREIGN KEY (receiver_id) REFERENCES participants(id) ON DELETE CASCADE,
    UNIQUE(giver_id, receiver_id)
);

-- One coordination note per giver per receiver, anonymous to whoever reads it.
--
-- The note hangs off the two people, not off the pairing row, because the reason it exists is that
-- several givers can land on the same person: ten adults each drawing two children, ten children,
-- means a child gets gift money from three households who have no way of talking to each other
-- except through the draw. "Je prends le livre de cuisine" written once has to reach the other two.
-- So the row is (author, receiver), and `author_id` is stored for exactly two jobs: the one-note
-- uniqueness, and letting the author overwrite their own line. No read path names the author.
--
-- `mail_pending` holds this note's two clocks (see below): the mail is scheduled, not sent on save.
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id INTEGER NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    receiver_id INTEGER NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(author_id, receiver_id)
);

-- The two clocks of every automatic mail, one row per (kind, author, subject) instead of a pair of
-- columns per feature. An automatic mail is not sent when the change happens: it is held back
-- (`notify_at`) so a relative who writes in three sittings produces one mail carrying the final
-- sentence, and nothing about the same change is mailed twice inside the cooldown (`notified_at`).
--
-- One table rather than two columns on `notes` and two on `participants`, because the waiting rules are
-- identical for every kind of update and both features would need them; and a row rather than a
-- `threading.Timer`, because the container restarts. A pending mail that only lived in memory is a
-- family that never learns what is taken.
CREATE TABLE IF NOT EXISTS mail_pending (
    kind TEXT NOT NULL CHECK (kind IN ('note', 'wishlist')),
    author_id INTEGER NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    -- The person the change is about: the receiver for a note, the author themselves for a wishlist,
    -- so both kinds fit one primary key.
    subject_id INTEGER NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    notify_at TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, author_id, subject_id)
);

-- Photos attached to one person's wishlist, so "the blue one" can be shown instead of described.
--
-- One row per image, not a JSON column on `participants`, for the reason that decides everything else
-- about this table: an image is only ever read on its own (an <img> tag per picture), so storing it
-- next to the text would make every roster read drag megabytes along. `data` is raw bytes, not base64:
-- base64 is the *wire* format the browser uploads in and the format the <img> src is built in, but on
-- disk it costs a third more, and an SQLite page full of padding is a slower database for the 99% of
-- rows that are not images.
--
-- `participant_id` is the only access control this row has, and the only reason it is needed: an image
-- is readable through the token routes, which never carry a participant id. The FK is written on the
-- child so the cascade fires on a database that predates `participants.draw_id` (see delete_draw).
CREATE TABLE IF NOT EXISTS wishlist_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id INTEGER NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    content_type TEXT NOT NULL,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT ''
);
"""

# Columns added after the first release. A fresh database gets them from SCHEMA above; an existing
# one gets them here, and `group_key` inherits what `family_group` used to mean so a roster built
# before this existed keeps drawing exactly as it did. See "Grouping" in PLAN.md for why the two
# fields are separate now: a surname is not a household.
# The rules that belong to one draw. Named once because four places have to agree on the list: the
# table in SCHEMA, the rebuild that turns the old single-event `config` table into `draws`, the
# column migrations below, and the API payload (_config_dict). Anything the console may write is
# derived from this list rather than written out a fifth time.
DRAW_RULE_COLUMNS = (
    "event_title", "adult_draws_adult", "adult_draws_child", "child_draws_adult",
    "child_draws_child", "budget_note", "avoid_same_group", "email_language",
    "auto_email_on_draw", "is_locked",
)

# The rules an organizer is allowed to change. Derived from the rule columns instead of written out
# again, so a new column cannot quietly become writable — or stay unwritable because somebody forgot
# to add it here. `is_locked` is the one exception: it is the server's answer to a draw having run,
# never a field a client sets.
EDITABLE_CONFIG_FIELDS = tuple(column for column in DRAW_RULE_COLUMNS if column != "is_locked")
# Fields that do not affect pairings and can still be adjusted after a draw is locked.
LOCKED_EDITABLE_CONFIG_FIELDS = frozenset({"event_title", "budget_note", "email_language"})

MIGRATIONS = (
    ("participants", "group_key", "ALTER TABLE participants ADD COLUMN group_key TEXT NOT NULL DEFAULT ''",
     "UPDATE participants SET group_key = family_group WHERE group_key = ''"),
    ("draws", "avoid_same_group",
     "ALTER TABLE draws ADD COLUMN avoid_same_group INTEGER NOT NULL DEFAULT 1", None),
    # The email round: an address and a delivery stamp per participant, a language and an
    # auto-send switch per draw. No backfill for `email` on purpose — an address nobody typed
    # is nobody's address, and guessing one is how family feuds start.
    ("participants", "email", "ALTER TABLE participants ADD COLUMN email TEXT NOT NULL DEFAULT ''", None),
    ("participants", "email_sent_at",
     "ALTER TABLE participants ADD COLUMN email_sent_at TEXT DEFAULT NULL", None),
    ("draws", "email_language",
     "ALTER TABLE draws ADD COLUMN email_language TEXT NOT NULL DEFAULT 'fr'", None),
    ("draws", "auto_email_on_draw",
     "ALTER TABLE draws ADD COLUMN auto_email_on_draw INTEGER NOT NULL DEFAULT 0", None),
    # The multi-draw round. `draw_id` carries DEFAULT 1, so every participant that already exists
    # lands on the draw it was always part of; there is nothing to guess.
    ("participants", "draw_id", "ALTER TABLE participants ADD COLUMN draw_id INTEGER NOT NULL DEFAULT 1", None),
    ("draws", "created_at", "ALTER TABLE draws ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
     "UPDATE draws SET created_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now') WHERE created_at = ''"),
    # NULL on a draw that was already locked before this column existed: the console then says
    # "verrouillé" without inventing a date it never recorded.
    ("draws", "drawn_at", "ALTER TABLE draws ADD COLUMN drawn_at TEXT DEFAULT NULL", None),
    # The handle a coordination note is written against (see the `notes` table). Pairings that already
    # exist on a live database get a key here, so a family mid-draw gets the feature without a
    # re-draw — their links, results and "already opened" stamps all stay exactly as they were.
    # SQLite cannot attach UNIQUE in an ALTER, so the uniqueness is an index in _ensure_indexes,
    # which runs after the backfill. The backfilled shape is plain hex rather than a uuid because
    # `randomblob` is what SQLite has on hand and nothing in the app parses this field's shape —
    # new pairings mint uuid4s like every other token in the system.
    ("assignments", "note_key", "ALTER TABLE assignments ADD COLUMN note_key TEXT",
     "UPDATE assignments SET note_key = lower(hex(randomblob(16))) WHERE note_key IS NULL"),
    # The two automatic mails a person can receive (a co-giver note, a wishlist update) are inbox
    # preferences, and default to on: a family that never thinks about the feature still hears what is
    # taken. Silence is something each relative chooses for themselves, through the link in the mail.
    ("participants", "note_mail",
     "ALTER TABLE participants ADD COLUMN note_mail INTEGER NOT NULL DEFAULT 1", None),
    ("participants", "wishlist_mail",
     "ALTER TABLE participants ADD COLUMN wishlist_mail INTEGER NOT NULL DEFAULT 1", None),
    # Signing key for the unsubscribe links those mails carry. Empty means "not minted yet"; the first
    # mail that needs one mints it (see `mail_secret`), because a value generated by a migration on a
    # database nobody has mailed from yet is a secret nobody needed.
    ("draws", "mail_secret", "ALTER TABLE draws ADD COLUMN mail_secret TEXT NOT NULL DEFAULT ''", None),
)


def migrate_draws_table(conn: sqlite3.Connection) -> list[str]:
    """`config` (one row, one event) becomes `draws` (one row per event).

    A rebuild, not an `ALTER TABLE ... RENAME`, and the reason is a constraint nobody would think to
    look for: the original table was `id INTEGER PRIMARY KEY CHECK (id = 1)`. Renamed, that CHECK
    comes along for the ride, and creating a second draw — the entire point of this change — would
    fail with a constraint error on a live database. Rebuilding also lets any vintage of legacy
    table be copied column by column (`avoid_same_group` may not exist yet), and leaves the two
    newest columns to apply_migrations below, which is where their backfill lives.

    Ids survive, so `participants.draw_id = 1` is true by construction for a live deployment and a
    family whose links are already in their inbox notices nothing except a new screen.
    """
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "config" not in tables or "draws" in tables:
        return []

    legacy = _columns(conn, "config")
    keep = [column for column in DRAW_RULE_COLUMNS if column in legacy]
    conn.execute(
        """
        CREATE TABLE draws_new (
            id INTEGER PRIMARY KEY,
            event_title TEXT NOT NULL DEFAULT 'Christmas Gift Exchange',
            adult_draws_adult INTEGER NOT NULL DEFAULT 1,
            adult_draws_child INTEGER NOT NULL DEFAULT 2,
            child_draws_adult INTEGER NOT NULL DEFAULT 0,
            child_draws_child INTEGER NOT NULL DEFAULT 0,
            budget_note TEXT NOT NULL DEFAULT '',
            avoid_same_group INTEGER NOT NULL DEFAULT 1,
            email_language TEXT NOT NULL DEFAULT 'fr',
            auto_email_on_draw INTEGER NOT NULL DEFAULT 0,
            is_locked INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(
        f"INSERT INTO draws_new (id, {', '.join(keep)}) "
        f"SELECT id, {', '.join(keep)} FROM config"
    )
    conn.execute("DROP TABLE config")
    conn.execute("ALTER TABLE draws_new RENAME TO draws")
    return ["config -> draws"]


def _ensure_default_draw(conn: sqlite3.Connection) -> None:
    """The first draw of a fresh install, after the migrations have given the table its columns.

    The timestamp is bound from utc_now() rather than strftime() in SQL, so a seeded draw and a
    draw created by the API carry the same format — the list screen sorts and prints these.
    """
    conn.execute("INSERT OR IGNORE INTO draws (id, created_at) VALUES (1, ?)", (utc_now(),))


def _ensure_indexes(conn: sqlite3.Connection) -> None:
    """Indexes that depend on migrated columns have to be created after the migrations."""
    conn.execute("CREATE INDEX IF NOT EXISTS participants_draw_id ON participants(draw_id)")
    # Photos are read per person (the participant payload) and per photo (the bytes route). The primary
    # key covers the second; this covers the first, and it is an index rather than a constraint because
    # the same rule about ALTER applies to every table this database may already have.
    conn.execute("CREATE INDEX IF NOT EXISTS wishlist_images_participant "
                 "ON wishlist_images(participant_id)")
    # The note handle is a lookup key on a write path, so it has to be unique: two picks answering the
    # same handle would make "which pick did this cousin mean" a coin flip. Has to be an index rather
    # than a column constraint, because SQLite will not add a UNIQUE column by ALTER.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS assignments_note_key ON assignments(note_key)")
    # The worker asks "which automatic mails are due" every tick, on a table where almost every row is
    # already done. An index on the one column that query filters is what keeps the tick cheap as the
    # family's note and wishlist counts grow.
    conn.execute("CREATE INDEX IF NOT EXISTS mail_pending_notify_at ON mail_pending(notify_at)")


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Idempotent column additions. Returns the names of what was actually added."""
    applied: list[str] = []
    for table, column, ddl, backfill in MIGRATIONS:
        if column in _columns(conn, table):
            continue
        conn.execute(ddl)
        if backfill:
            conn.execute(backfill)
        applied.append(f"{table}.{column}")
    return applied


def db_path() -> Path:
    """Database location, resolved per call so DB_PATH can be changed in tests."""
    return Path(os.environ.get("DB_PATH", str(BASE_DIR / "data" / "exchange.db")))


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None -> autocommit; multi-statement writes use explicit BEGIN.
    #
    # `check_same_thread=False` is not a licence to share a connection: this app's only rule is that a
    # connection belongs to one request (`get_db` opens it, closes it in the same dependency) and to the
    # startup thread (`init_db`). It is needed because FastAPI solves a synchronous dependency on one
    # worker thread and then runs the endpoint on another, so the object that opened the database is not
    # the one reading it. Consecutive single requests hid that; a page that asks for six wishlist photos
    # at once does not, and the answer was a 500 on the thumbnails.
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        renamed = migrate_draws_table(conn)
        conn.executescript(SCHEMA)
        applied = apply_migrations(conn)
        _ensure_default_draw(conn)
        _ensure_indexes(conn)
    finally:
        conn.close()
    if renamed:
        audit("schema_migrated", tables=renamed)
    if applied:
        audit("schema_migrated", columns=applied)


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def audit(event: str, **fields: Any) -> None:
    """One line per security-relevant event. Never logs passwords or tokens."""
    details = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
    LOGGER.info("%s %s", event, details)


# A participant's URL is the only credential they have: whoever holds it holds the draw.
TOKEN_SEGMENT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def redacted_path(request: Request) -> str:
    """Path for the audit trail, with any participant token replaced by `<token>`.

    `GET /api/draw/<uuid>` is the one route whose *path* is a secret. Logging it verbatim wrote
    every family member's private link into the container log — which on a real host means the
    journal, next to the same permissions that can already read the database. Redacting keeps the
    useful part (which route, which status, how slow) and drops the credential.
    """
    return "/".join("<token>" if TOKEN_SEGMENT.match(part) else part
                    for part in request.url.path.split("/"))


def _loopback_host(host: str) -> bool:
    """A host only the machine itself can open: localhost, 127.x, ::1, 0.0.0.0.

    The port comes off first (`127.0.0.1:8000`, `[::1]:8000`), and only when what follows the last
    colon is a port — an IPv6 address has more than one colon and no port at all.
    """
    name = host
    if ":" in name:
        head, _, tail = name.rpartition(":")
        if tail.isdigit():
            name = head
    name = name.strip("[]").lower()
    return name in {"localhost", "0.0.0.0", "::1", "::"} or name.startswith("127.")


def mail_base_url(request: Request) -> str:
    """The origin to build *mailed* links from, or "" when nothing reachable is known.

    The Host header is a shakier answer than it looks: an admin call made from inside the container,
    a health check, or a port-forward carries a host nobody outside can open — `Host:
    127.0.0.1:8000` mailed the family an invitation to visit the server's own machine, which is what
    happened to the first test sends here (and blank art in Gmail was the visible symptom of it, on
    top of the SVG problem). `PUBLIC_BASE_URL` states the truth once, in one place; without it a
    loopback host is refused rather than mailed, because a mail whose every link is dead on arrival is
    worse than an error on the organizer's screen.
    """
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    base_url = public_base_url(request)
    if not base_url:
        return ""
    if _loopback_host(base_url.partition("://")[2]):
        audit("mail_base_url_refused", host=base_url[:80])
        return ""
    return base_url


def participant_link(base_url: str, token: str) -> str:
    """The participant's own URL, built in one place because it is a credential *and* a route.

    The SPA reads its token from the query string (`/?t=<uuid>`), so the link works from any path the
    shell is served at. The first real send instead reused the API's path shape (`/draw/<uuid>`) and
    twelve inboxes got a link that answered nothing useful; this function is the seam that keeps the
    console, the mail template and the sample preview saying one URL, because a mailed URL cannot be
    taken back.
    """
    return f"{base_url}/?t={token}"


def client_ip(request: Request) -> str:
    """Client address. X-Forwarded-For is only honoured behind a trusted proxy."""
    if trust_proxy():
        header = request.headers.get("x-forwarded-for", "")
        if header:
            return header.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """Fixed-window per-client counters, keyed by scope so one endpoint cannot
    exhaust another's budget."""

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], tuple[int, int, int]] = {}
        self._lock = threading.Lock()

    def hit(self, scope: str, key: str, limit: int, window: int = 60) -> tuple[bool, int]:
        now = int(time.time())
        bucket = now // window
        identity = (scope, key)
        with self._lock:
            seen_bucket, count, blocked_until = self._hits.get(identity, (bucket, 0, 0))
            if seen_bucket != bucket:
                seen_bucket, count, blocked_until = bucket, 0, 0
            if blocked_until > now:
                return False, blocked_until - now
            count += 1
            self._hits[identity] = (seen_bucket, count, blocked_until)
            if len(self._hits) > 4096:      # one public page, many client addresses
                self._prune_locked()
            if limit > 0 and count > limit:
                return False, (seen_bucket + 1) * window - now
        return True, 0

    def count(self, scope: str, key: str, window: int = 60) -> int:
        now = int(time.time())
        with self._lock:
            seen_bucket, count, _blocked = self._hits.get((scope, key), (now // window, 0, 0))
            return count if seen_bucket == now // window else 0

    def block(self, scope: str, key: str, seconds: int) -> None:
        with self._lock:
            bucket, count, _ = self._hits.get((scope, key), (int(time.time()) // 60, 0, 0))
            self._hits[(scope, key)] = (bucket, count, int(time.time()) + seconds)

    def reset(self, scope: str, key: str) -> None:
        with self._lock:
            self._hits.pop((scope, key), None)

    def reset_prefix(self, scope: str, prefix: str) -> int:
        """Drop every bucket in `scope` whose key starts with `prefix`; returns how many went.

        Sends are billed to identities this server invents (`note:<participant id>`), so a caller that
        wants a clean slate for a family of them cannot name them one by one. The suite uses it for
        exactly that reason: participant ids repeat from test to test, and a budget spent in one test
        would otherwise make another test's send fail for the wrong reason.
        """
        with self._lock:
            keys = [identity for identity in self._hits if identity[0] == scope
                    and identity[1].startswith(prefix)]
            for identity in keys:
                del self._hits[identity]
            return len(keys)

    def _prune_locked(self) -> None:
        """Drop windows that have expired and are not holding a lockout. Caller holds the lock."""
        cutoff = int(time.time()) - 300
        for identity, (bucket, _count, blocked) in list(self._hits.items()):
            if bucket * 60 < cutoff and blocked < int(time.time()):
                self._hits.pop(identity, None)

    def prune(self) -> None:
        with self._lock:
            self._prune_locked()


LIMITER = RateLimiter()
_draw_lock = threading.Lock()


def _too_many(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Too many requests. Please wait before trying again.",
        headers={"Retry-After": str(max(1, retry_after))},
    )


# Sent with a size refusal. Answering "too large" and staying open for keep-alive leaves the server
# reading the rest of an upload it has already refused into its own request buffer, which turns the
# ceiling back into an estimate: 41 MB of RSS for a 40 MB upload, measured, against 13 MB when the
# answer hangs up. The client is told either way, and every client already handles a closed connection
# on a 413.
CLOSE_CONNECTION = {"Connection": "close"}


def json_error(content: dict, status_code: int, extra: Optional[dict] = None) -> JSONResponse:
    """Plain JSON error outside the routing path (middleware), with security headers."""
    return JSONResponse(content, status_code=status_code,
                        headers={**SECURITY_HEADERS, **(extra or {})})


async def read_body_capped(request: Request, ceiling: int) -> bytes:
    """A request body, refusing ever to hold more than `ceiling` bytes of it.

    The size of an uploaded photo is the one thing about this app that a stranger chooses, so the
    ceiling on it has to be enforced **while the bytes arrive**. Reading a whole body and comparing it
    afterwards costs the memory of whatever was sent, in a process that has not decided whether it
    likes this request yet: streaming costs the ceiling plus one chunk, and it decodes nothing and
    looks nobody up on the way.

    `ClientDisconnect` is an ordinary ending on a phone with two bars, so it is an answer with a
    reason, not a traceback.
    """
    collected: list[bytes] = []
    seen = 0
    try:
        async for chunk in request.stream():
            seen += len(chunk)
            if seen > ceiling:
                raise HTTPException(status_code=413, detail=TOO_LARGE, headers=CLOSE_CONNECTION)
            collected.append(chunk)
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail=UPLOAD_INTERRUPTED)
    return b"".join(collected)


def enforce_api_limit(request: Request) -> None:
    allowed, retry = LIMITER.hit("api", client_ip(request), API_LIMIT)
    if not allowed:
        raise _too_many(retry)


def enforce_draw_limit(request: Request) -> None:
    allowed, retry = LIMITER.hit("draw", client_ip(request), DRAW_LIMIT)
    if not allowed:
        raise _too_many(retry)


# --- signed, revocable session tokens -------------------------------------- #


def _session_secret() -> bytes:
    explicit = os.environ.get("SESSION_SECRET")
    if explicit:
        return explicit.encode()
    salt = os.environ.get("DB_PATH", str(db_path())).encode()
    return hashlib.pbkdf2_hmac("sha256", admin_password().encode(), salt, 50_000)


_sessions: dict[str, int] = {}          # token -> expiry (epoch seconds)
_sessions_lock = threading.Lock()


def issue_session() -> tuple[str, int]:
    payload = {"i": secrets.token_urlsafe(12), "e": int(time.time()) + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    signature = hmac.new(_session_secret(), body.encode(), hashlib.sha256).hexdigest()
    token = f"{body}.{signature}"
    with _sessions_lock:
        _sessions[token] = payload["e"]
    return token, SESSION_TTL_SECONDS


def valid_session(token: str) -> bool:
    body, _, signature = token.partition(".")
    if not body or not signature:
        return False
    expected = hmac.new(_session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode()).decode())
        expires = int(payload["e"])
    except Exception:
        return False
    if expires < int(time.time()):
        with _sessions_lock:
            _sessions.pop(token, None)
        return False
    with _sessions_lock:
        stored = _sessions.get(token)          # revoked by logout / cleared by restart
        if stored is None or stored < int(time.time()):
            _sessions.pop(token, None)
            return False
        _sessions[token] = expires
    return True


def revoke_session(token: str) -> bool:
    with _sessions_lock:
        return _sessions.pop(token, None) is not None


def require_admin(
    request: Request,
    x_admin_password: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    """Accepts the spec's X-Admin-Password header, or a bearer session token."""
    password = admin_password()
    if not password:
        # Nothing is configured to authenticate against. Fail closed: no header and no
        # bearer token, because with a blank password the signing key is derivable from
        # public defaults (PBKDF2 over "" with the DB path as salt).
        audit("admin_auth_refused_unconfigured", ip=client_ip(request))
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD is not configured on the server")
    supplied_password = x_admin_password is not None and hmac.compare_digest(
        str(x_admin_password), password
    )
    bearer = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
    if supplied_password or (bearer and valid_session(bearer)):
        return
    audit("admin_auth_denied", ip=client_ip(request))
    raise HTTPException(status_code=401, detail="Unauthorized")


def current_bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


# --------------------------------------------------------------------------- #
# Matching engine
# --------------------------------------------------------------------------- #


def norm_group(value: str) -> str:
    """Case/whitespace-insensitive key for a grouping label."""
    return (value or "").strip().lower()


def group_key_of(participant: dict[str, Any], respect_groups: bool) -> str:
    """The key the matching engine treats as "same household".

    Deliberately **not** the family name: two households can carry the same surname, and a surname is
    then useless as the unit of the rule. `group_key` is what the rule works on; `family_group` is
    only ever a label for the organizer.

    An empty `group_key` means "in no group", and with `respect_groups` off everyone gets a private
    key. Both cases make the exclusion a no-op without a second code path — and the private key is
    also what stops a participant being dealt to themselves once group exclusion is switched off.
    """
    key = norm_group(participant.get("group_key", "")) if respect_groups else ""
    return key or f"#solo:{participant['id']}"


def _balanced_pool(
    members: list[dict[str, Any]], total_slots: int, rng: random.Random
) -> list[int]:
    """Give the first `rem` members one extra incoming slot, then flatten.

    Mirrors section 4.1 "Balanced Receiver Pool Construction" exactly.
    """
    if total_slots <= 0 or not members:
        return []
    base, remainder = divmod(total_slots, len(members))
    order = list(members)
    rng.shuffle(order)
    pool: list[int] = []
    for index, member in enumerate(order):
        pool.extend([int(member["id"])] * (base + (1 if index < remainder else 0)))
    return pool


class _Slots:
    """Receiver slots still to be handed out: pid -> how many gifts it still owes."""

    def __init__(
        self,
        adult_slots: list[int],
        child_slots: list[int],
        group_of: dict[int, str],
        role_of: dict[int, str],
    ):
        self.count: dict[int, int] = {}
        self.group_of = group_of
        self.role_of = role_of
        self.by_group: dict[tuple[str, str], list[int]] = {}
        for pid in list(adult_slots) + list(child_slots):
            self.count[pid] = self.count.get(pid, 0) + 1
        for pid in self.count:
            self._list(pid).append(pid)

    def _list(self, pid: int) -> list[int]:
        return self.by_group.setdefault((self.role_of[pid], self.group_of[pid]), [])

    def available(self, pid: int) -> bool:
        return self.count.get(pid, 0) > 0

    def eligible(self, role: str, group: str, allow_same: bool = False) -> list[int]:
        """Slots a giver in `group` may take — outsiders first, always.

        `allow_same` only appends the giver's own group *after* every outside option, so a relaxed
        draw stays as relaxed as the budget allows instead of scattering crossings through it.
        """
        outside: list[int] = []
        inside: list[int] = []
        for (slot_role, slot_group), pids in self.by_group.items():
            if slot_role != role or not pids:
                continue
            (inside if slot_group == group else outside).extend(pids)
        return outside + inside if allow_same else outside

    def dec(self, pid: int) -> None:
        self.count[pid] -= 1
        if self.count[pid] == 0:
            self._list(pid).remove(pid)

    def inc(self, pid: int) -> None:
        if self.count[pid] == 0:
            self._list(pid).append(pid)
        self.count[pid] += 1

    def total(self) -> int:
        return sum(self.count.values())


def _feasible(
    givers: list[dict[str, Any]],
    quota: dict[str, tuple[int, int]],
    adults: list[dict[str, Any]],
    children: list[dict[str, Any]],
) -> bool:
    """Cheap necessary conditions on the **hard** constraints only.

    False means "stop now"; True does not prove a solution exists. Same-group exclusions are not part
    of this on purpose: they are a soft constraint, so a giver boxed in by them is not unsolvable —
    it only costs a crossing. What stays here is the arithmetic that cannot be negotiated: a giver
    needs that many distinct receivers, and nobody can receive their own gift.
    """
    for giver in givers:
        need_adult, need_child = quota[giver["role"]]
        available_adults = len(adults) - (1 if giver["role"] == "ADULT" else 0)
        available_children = len(children) - (1 if giver["role"] == "CHILD" else 0)
        if need_adult > available_adults or need_child > available_children:
            return False
    return True


def _min_crossings(
    givers: list[dict[str, Any]],
    quota: dict[str, tuple[int, int]],
    adults: list[dict[str, Any]],
    children: list[dict[str, Any]],
    group_of: dict[int, str],
    t_adult: int,
    t_child: int,
) -> int:
    """Lower bound on how many gifts must cross a group.

    Receivers of one role are owed `base` or `base+1` gifts each, so at least `base * size` of the
    slots for that role sit inside any group of `size`, and those can only be filled by givers
    outside it. Symmetrically, givers inside that group want `demand_inside` gifts and at most
    `total - base * size` of them can come from outside. Whichever side comes up short, the
    difference has to be paid with a same-group gift.

    Only a bound, and a loose one. The search starts here so a roster that provably needs k crossings
    does not spend its whole attempt budget trying k-1 impossible configurations.
    """
    total = 0
    for members, index, slots_total in ((adults, 0, t_adult), (children, 1, t_child)):
        if slots_total <= 0 or not members:
            continue
        base, _remainder = divmod(slots_total, len(members))
        sizes: dict[str, int] = {}
        for member in members:
            key = group_of[int(member["id"])]
            sizes[key] = sizes.get(key, 0) + 1
        demand: dict[str, int] = {}
        demand_total = 0
        for giver in givers:
            key = group_of[int(giver["id"])]
            demand[key] = demand.get(key, 0) + quota[giver["role"]][index]
            demand_total += quota[giver["role"]][index]
        for key, size in sizes.items():
            inside_slots = base * size
            want_inside = demand.get(key, 0)
            receivers_short = max(0, want_inside - (slots_total - inside_slots))
            givers_short = max(0, inside_slots - (demand_total - want_inside))
            total += max(receivers_short, givers_short)
    return total


def _solve_attempt(
    order: list[dict[str, Any]],
    quota: dict[str, tuple[int, int]],
    slots: _Slots,
    rng: random.Random,
    max_nodes: int = 50000,
    same_budget: int = 0,
) -> Optional[list[tuple[int, int]]]:
    """Depth-first deal of every giver's slots, backtracking when boxed in.

    `same_budget` is how many gifts may land inside the giver's own group; 0 is the strict rule.
    Returns the assignment pairs, or None when this attempt (including its backtracking budget)
    failed.
    """
    pairs: list[tuple[int, int]] = []
    nodes = {"used": 0}
    same_used = {"n": 0}
    allow_same = same_budget > 0

    def assign(index: int) -> bool:
        """Deal for every giver from `index` on; leaves `slots` intact on failure."""
        nodes["used"] += 1
        if nodes["used"] > max_nodes:
            return False
        if index == len(order):
            return True

        giver = order[index]
        giver_id = int(giver["id"])
        need_adult, need_child = quota[giver["role"]]
        group = slots.group_of[giver_id]
        chosen: list[int] = []
        used: set[int] = set()

        def take(remaining: int, role: str, then) -> bool:
            """Give this giver `remaining` receivers of `role`, then continue with `then`."""
            if nodes["used"] > max_nodes:
                return False
            if remaining == 0:
                return then()
            candidates = slots.eligible(role, group, allow_same)
            rng.shuffle(candidates)
            for pid in candidates:
                if not slots.available(pid) or pid in used or pid == giver_id:
                    continue
                crosses = slots.group_of[pid] == group
                if crosses and same_used["n"] >= same_budget:
                    continue
                used.add(pid)
                slots.dec(pid)
                if crosses:
                    same_used["n"] += 1
                chosen.append(pid)
                nodes["used"] += 1
                if take(remaining - 1, role, then):
                    return True
                chosen.pop()
                if crosses:
                    same_used["n"] -= 1
                slots.inc(pid)
                used.discard(pid)
            return False

        def place() -> bool:
            start = len(pairs)
            pairs.extend((giver_id, pid) for pid in chosen)
            if assign(index + 1):
                return True
            del pairs[start:]
            return False

        def take_child() -> bool:
            """Zero-arg on purpose: `then` callbacks are always called with no arguments."""
            return take(need_child, "CHILD", place)

        return take(need_adult, "ADULT", take_child)

    if assign(0) and slots.total() == 0:
        return pairs
    return None


def generate_draw(
    config: dict[str, Any],
    participants: list[dict[str, Any]],
    max_attempts: int = MAX_ATTEMPTS,
    seed: Optional[int] = None,
) -> tuple[list[tuple[int, int]], int]:
    """Produce ((giver_id, receiver_id) pairs, same-group pairs used).

    `avoid_same_group` is a preference, not an axiom: the solver spends its budget on a draw with no
    crossings, and only when none exists does it allow crossings — starting at a proven lower bound
    and going up one at a time, so the relaxation is as small as it can be. With the preference off,
    groups are not consulted at all.

    Raises HTTPException(400) for an empty target group and HTTPException(422) when the draw counts
    themselves cannot be satisfied at all.
    """
    adult_draws_adult = int(config["adult_draws_adult"])
    adult_draws_child = int(config["adult_draws_child"])
    child_draws_adult = int(config["child_draws_adult"])
    child_draws_child = int(config["child_draws_child"])
    respect_groups = bool(int(config.get("avoid_same_group", 1)))

    adults = [p for p in participants if p["role"] == "ADULT"]
    children = [p for p in participants if p["role"] == "CHILD"]
    num_adults, num_children = len(adults), len(children)

    t_adult = num_adults * adult_draws_adult + num_children * child_draws_adult
    t_child = num_adults * adult_draws_child + num_children * child_draws_child

    if (t_adult > 0 and num_adults == 0) or (t_child > 0 and num_children == 0):
        raise HTTPException(status_code=400, detail=EMPTY_TARGET_GROUP)

    rng = random.Random(seed)

    adult_pool = _balanced_pool(adults, t_adult, rng)
    child_pool = _balanced_pool(children, t_child, rng)
    if not adult_pool and not child_pool:
        return [], 0

    group_of = {int(p["id"]): group_key_of(p, respect_groups) for p in participants}
    role_of = {int(p["id"]): p["role"] for p in participants}

    quota = {
        "ADULT": (adult_draws_adult, adult_draws_child),
        "CHILD": (child_draws_adult, child_draws_child),
    }
    givers = [p for p in participants if sum(quota[p["role"]]) > 0]

    if not _feasible(givers, quota, adults, children):
        raise HTTPException(status_code=422, detail=UNSOLVABLE)

    def tightness(giver: dict[str, Any]) -> int:
        """Lower = fewer options, so it is dealt first."""
        group = group_of[int(giver["id"])]
        available_adults = sum(1 for p in adults if group_of[int(p["id"])] != group)
        available_children = sum(1 for p in children if group_of[int(p["id"])] != group)
        need_adult, need_child = quota[giver["role"]]
        return min(need_adult + need_child, available_adults + available_children)

    total_slots = len(adult_pool) + len(child_pool)
    if respect_groups:
        lower = _min_crossings(givers, quota, adults, children, group_of, t_adult, t_child)
        budgets = list(range(lower, total_slots + 1))
    else:
        budgets = [0]

    for budget in budgets:
        # A boxed-in roster is worth more attempts than a wide-open one, but the budget ladder must
        # not multiply the worst case: the strict pass keeps the full budget, a relaxation a slice.
        attempts = max(1, max_attempts) if budget == 0 else max(8, max_attempts // 10)
        for _ in range(attempts):
            # most-constrained givers first; ties re-shuffled so attempts differ
            order = sorted(givers, key=lambda g: (tightness(g), rng.random()))
            slots = _Slots(adult_pool, child_pool, group_of, role_of)
            pairs = _solve_attempt(order, quota, slots, rng, same_budget=budget)
            if pairs is not None:
                # Counted from the deal, not from the budget: what the console reports is what the
                # draw actually did, so the number always agrees with the assignments on disk.
                crossed = sum(1 for giver, receiver in pairs if group_of[giver] == group_of[receiver])
                return pairs, crossed

    raise HTTPException(status_code=422, detail=UNSOLVABLE)

# --------------------------------------------------------------------------- #
# Email delivery: transport (Resend) + themed FR/EN templates
# --------------------------------------------------------------------------- #


class EmailSendError(Exception):
    """One failed send. `status` is Resend's HTTP code; 0 means network failure or the feature
    being unconfigured, which the caller must not paper over with a generic 500."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def send_email(*, to: str, subject: str, html_body: str, text_body: str, ref_id: str) -> str:
    """POST /emails on Resend; returns the message id ("" when the response carried none).

    Stdlib urllib on purpose: the image ships fastapi+uvicorn only, and a send is one POST.
    The API key goes into a header and nowhere else — not into a log line, not into an error
    message, not into a response.
    """
    key, sender = resend_api_key(), resend_from()
    if not key or not sender:
        raise EmailSendError(0, EMAIL_NOT_CONFIGURED)

    payload = {
        "from": sender,
        "to": [to],
        "subject": subject,
        "html": html_body,
        "text": text_body,
        # Lets the receiver's mail client thread repeats of the same link together; keyed by
        # participant id, so a resend after a reset stays recognizably the same thread.
        "headers": {"X-Entity-Ref-ID": ref_id},
    }
    body: dict = {}
    attempt = 0
    while True:
        attempt += 1
        request = urllib.request.Request(
            resend_base_url() + "/emails",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
                # See EMAIL_USER_AGENT: the DNS provider 403/1010s the default Python-urllib agent.
                "User-Agent": EMAIL_USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=EMAIL_TIMEOUT) as response:
                body = json.loads(response.read() or b"{}")
            break
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:400]
            try:
                detail = json.loads(detail).get("message") or detail
            except (ValueError, AttributeError):
                pass
            # One polite retry on 429 — the bulk throttle should make this rare, but a manual
            # "Envoyer" pressed twice can still brush the provider's ceiling.
            if error.code == 429 and attempt == 1:
                audit("email_provider_throttled", retry_in=email_retry_after_s())
                time.sleep(email_retry_after_s())
                continue
            raise EmailSendError(error.code, detail or error.reason) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = getattr(error, "reason", None) or error.__class__.__name__
            raise EmailSendError(0, str(reason)) from None
    return str(body.get("id") or "")


# The mail follows the site: pine header, ivory card, gold rules, Fraunces/Inter with the same
# serif/sans fallbacks the CSS uses (mail clients rarely have the webfonts, the fallbacks are the
# plan, not the excuse). Inline styles only — that is the only CSS email clients agree on.
# Copy rule: plain Quebec French, the words the interface already uses ("liste d'idées",
# "qui gâtes", "jamais dans la même famille"), never the caricature version.
EMAIL_STRINGS = {
    "fr": {
        "kicker": "Tirage de Noël · Père Noël secret",
        "title_ready": "Ton lien secret est prêt",
        "title_pending": "Ton lien pour le tirage de Noël",
        "hello": "Salut {name},",
        "body_ready": ("Le tirage est fait. Ouvre ton lien pour voir qui tu gâtes. "
                       "Personne d’autre ne le voit, pas même l’organisateur."),
        "body_pending": ("Le tirage n’a pas encore été fait. Ton lien fonctionne déjà : ajoute ta "
                         "liste d’idées, et tu verras qui tu gâtes dès que le tirage sera lancé."),
        "button": "Ouvrir mon lien",
        "link_note": "Si le bouton ne s’affiche pas, copie ce lien dans ton navigateur :",
        "privacy": "Garde ton lien pour toi : celui qui le tient voit ton tirage.",
        # Grammar pieces, so a list of names reads as a sentence instead of a comma pile.
        "and": "et",
        "and_more": "et {n} autre(s)",
        "footer": "❄ Échange de cadeaux · tirage automatique, jamais dans la même famille",
        "subject_ready": "{name} — ton lien secret · {event}",
        "subject_pending": "{name} — ton lien pour l’échange de cadeaux · {event}",
        # One mail per mailbox, not per person: at a family event the kids’ links all go to one
        # parent, and six near-identical mails arriving in one inbox reads like abuse. So the plural
        # set exists — the singular copy (“Salut X”, “ton lien”) cannot be stretched to three people
        # without reading like a bug.
        "hello_many": "Salut {names},",
        "title_many_ready": "Vos liens secrets sont prêts",
        "title_many_pending": "Vos liens pour le tirage de Noël",
        "body_many_ready": ("Vous êtes {n} à recevoir ce courriel, et chacun a son propre lien. "
                            "Chaque lien ne montre que le tirage de la personne qu’il nomme — "
                            "personne d’autre ne peut le voir, pas même l’organisateur."),
        "body_many_pending": ("Le tirage n’a pas encore été fait. Chacun ici a déjà son lien : "
                              "ajoutez vos listes d’idées, et vous verrez qui vous gâtez dès que "
                              "le tirage sera lancé."),
        "links_note": "Un lien par personne — chaque bouton ouvre celle qui est écrite dessus :",
        "link_button": "Voir le lien de {name}",
        "link_label": "Lien de {name} :",
        "privacy_many": "Gardez ces liens dans la famille : celui qui les tient voit les tirages "
                        "des personnes qu’ils nomment.",
        "subject_many": "{names} — vos liens · {event}",
        "subject_many_pending": "{names} — vos liens pour l’échange de cadeaux · {event}",
        # The reminder: same link, same layout, one different question — "you have written nothing
        # about yourself". There is no before/after-draw pair here on purpose: the ask is the same in
        # both states, and one more mail in a parent's inbox has to be worth the write.
        "title_reminder": "Ta liste d’idées est vide",
        "body_reminder": ("Tu n’as encore rien écrit dans ta liste d’idées. Ouvre ton lien et ajoute "
                          "deux ou trois mots — un livre, un jeu, une sortie. Ça ne prend pas une "
                          "minute, et la personne qui te gâte sera bien contente de les lire."),
        "subject_reminder": "{name} — ta liste d’idées · {event}",
        "title_many_reminder": "Des listes d’idées sont vides",
        "body_many_reminder": ("Vous êtes {n} ici à n’avoir encore rien écrit dans votre liste "
                               "d’idées. Ouvrez vos liens et ajoutez deux ou trois mots chacun : les "
                               "personnes qui vous gâtent seront bien contentes de les lire."),
        "subject_many_reminder": "{names} — vos listes d’idées · {event}",
        # The note notification: the only mail the app sends by itself, to the other households that
        # drew the same person. It carries the sentence itself, because the whole point is that they
        # learn what is taken without opening the site at the magasinage. Nothing here may name who
        # wrote it — the same anonymity the card keeps.
        "subject_note": "{receiver} — une note vient d’être ajoutée · {event}",
        "heading_note": "Une note pour {receiver}",
        "body_note": ("Une autre personne gâte {receiver} elle aussi, et elle vient d’écrire ce "
                      "qu’elle prend. Pas besoin d’ouvrir ton lien : la note est écrite juste en "
                      "dessous."),
        "body_note_many": ("Une autre personne gâte {receiver} elle aussi, et elle vient d’écrire "
                           "ce qu’elle prend. Pas besoin d’ouvrir vos liens : la note est écrite "
                           "juste en dessous."),
        "note_by": "Anonyme",
        # The plain-text part has to carry the same "anonymous" label the HTML block shows, with the
        # spacing French typography asks for — so the line is copy, not a concatenation.
        "note_quote": "Anonyme : « {note} »",
        "note_hint": ("Tu prends la même chose ? Écris ta note à ton tour : les autres familles la "
                      "verront, sans jamais savoir qui l’a écrite."),
        "note_hint_many": ("Vous êtes plusieurs ici à gâter cette personne : si l’un de vous prend "
                           "la même chose, qu’il écrive sa note à son tour. Les autres familles la "
                           "verront, sans jamais savoir qui l’a écrite."),
        "privacy_note": ("Les notes s’adressent aux familles qui gâtent la même personne. Elles "
                         "restent anonymes, et la personne concernée ne les voit jamais."),
        # The wishlist-update notification, the second mail the app sends by itself. It goes to the
        # households that drew this person — the only people for whom a changed list is news, and the
        # only ones already allowed to read it. The list is quoted here because a giver standing in a
        # store is not going to reload a page, and its links stay dead text for the same reason the
        # note's do: the list is somebody else's words, and a typed URL becoming a clickable link in a
        # relative's inbox is a promise nobody made.
        "subject_wishlist": "{receiver} — sa liste d’idées vient de changer · {event}",
        # The name leads, like the note mail's subject: "La liste de Prénom" would have to elide
        # before a vowel (la liste d’Élina) and the template cannot know whether to.
        "heading_wishlist": "{receiver} vient de changer sa liste",
        "body_wishlist": ("{receiver} vient de modifier la liste de ce qu’il ou elle aimerait "
                          "recevoir. Pas besoin d’ouvrir ton lien : la liste est écrite juste en "
                          "dessous, telle qu’elle est maintenant."),
        "body_wishlist_many": ("{receiver} vient de modifier la liste de ce qu’il ou elle aimerait "
                               "recevoir. Pas besoin d’ouvrir vos liens : la liste est écrite juste "
                               "en dessous, telle qu’elle est maintenant."),
        "wishlist_by": "Sa liste d’idées",
        "wishlist_quote": "Sa liste d’idées :",
        "wishlist_hint": ("Tu gâtes {receiver} : garde cette liste sous les yeux au magasinage, et "
                          "écris une note si vous êtes plusieurs à gâter cette personne."),
        "wishlist_hint_many": ("Vous êtes plusieurs ici à gâter {receiver} : gardez cette liste sous "
                               "les yeux au magasinage, et écrivez une note si l’un de vous prend la "
                               "même chose que les autres."),
        "privacy_wishlist": ("Cette liste ne part qu’aux familles qui gâtent cette personne, et les "
                             "adresses qu’elle contient restent du texte ordinaire."),
        # One line at the bottom of every automatic mail. The switch belongs to the household that
        # receives it: nobody should have to hunt through a family app to stop a mail they never asked
        # for, and a mail nobody can silence is a mail that gets marked as spam along with the rest.
        "opt_out_note": ("Trop de notes dans votre boîte ? Un seul clic éteint ce courriel pour les "
                         "gens de cette adresse :"),
        "opt_out_wishlist": ("Trop de listes modifiées dans votre boîte ? Un seul clic éteint ce "
                             "courriel pour les gens de cette adresse :"),
        "opt_out_link_note": "Ne plus recevoir les notes",
        "opt_out_link_wishlist": "Ne plus recevoir les listes modifiées",
        # The hero art is not decoration for a screen reader: it is the whole idea of the mail
        # (le résultat est dans la boîte, et toi seul peux l’ouvrir), so it gets described.
        "gift_alt": "Un cadeau bien fermé : le couvercle a sauté et quelqu’un à l’intérieur "
                    "pousse pour sortir.",
    },
    "en": {
        "kicker": "Secret Santa draw · Family gift exchange",
        "title_ready": "Your secret link is ready",
        "title_pending": "Your link for the gift exchange",
        "hello": "Hi {name},",
        "body_ready": ("The draw is done. Open your link to see who you are shopping for. "
                       "Nobody else can see it — not even the organizer."),
        "body_pending": ("The draw has not happened yet. Your link already works: add your "
                         "wishlist, and you will see who you are shopping for as soon as the "
                         "organizer runs the draw."),
        "button": "Open my link",
        "link_note": "If the button does not show up, copy this link into your browser:",
        "privacy": "Keep your link to yourself: whoever holds it sees your draw.",
        "and": "and",
        "and_more": "and {n} other(s)",
        "footer": "❄ Gift exchange · automatic draw, never within the same household",
        "subject_ready": "{name} — your secret link · {event}",
        "subject_pending": "{name} — your link for the gift exchange · {event}",
        "hello_many": "Hi {names},",
        "title_many_ready": "Your secret links are ready",
        "title_many_pending": "Your links for the gift exchange",
        "body_many_ready": ("There are {n} of you at this address, and each person has their own "
                            "link. Each link shows only the draw of the person named on it — "
                            "nobody else can see it, not even the organizer."),
        "body_many_pending": ("The draw has not happened yet. Everyone here already has their own "
                              "link: add your wishlists, and you will see who you are shopping for "
                              "as soon as the organizer runs the draw."),
        "links_note": "One link per person — each button opens the person written on it:",
        "link_button": "Open {name}’s link",
        "link_label": "{name}’s link:",
        "privacy_many": "Keep these links inside the family: whoever holds them sees the draws of "
                        "the people named on them.",
        "subject_many": "{names} — your links · {event}",
        "subject_many_pending": "{names} — your links for the gift exchange · {event}",
        "title_reminder": "Your wishlist is empty",
        "body_reminder": ("You have not written anything on your wishlist yet. Open your link and add "
                          "two or three words — a book, a game, an outing. It takes a minute, and "
                          "whoever is shopping for you will be glad to read them."),
        "subject_reminder": "{name} — your wishlist · {event}",
        "title_many_reminder": "Some wishlists are empty",
        "body_many_reminder": ("There are {n} of you at this address with nothing written on their "
                               "wishlist yet. Open your links and add two or three words each — the "
                               "people shopping for you will be glad to read them."),
        "subject_many_reminder": "{names} — your wishlists · {event}",
        # The note notification, in English: same shape, same anonymity, and the note itself in the
        # mail so a co-giver learns what is taken from the notification alone.
        "subject_note": "{receiver} — a note was just added · {event}",
        "heading_note": "A note about {receiver}",
        "body_note": ("Someone else is shopping for {receiver} too, and they just wrote down what "
                      "they are getting. No need to open your link: the note is right below."),
        "body_note_many": ("Someone else is shopping for {receiver} too, and they just wrote down "
                           "what they are getting. No need to open your links: the note is right "
                           "below."),
        "note_by": "Anonymous",
        "note_quote": "Anonymous: “{note}”",
        "note_hint": ("Planning the same thing? Write your note too: the other households will see "
                      "it without ever knowing who wrote it."),
        "note_hint_many": ("Several people at this address are shopping for this person: if one of "
                           "you is taking the same thing, write a note as well. The other households "
                           "will see it without ever knowing who wrote it."),
        "privacy_note": ("Notes go to the households shopping for the same person. They stay "
                         "anonymous, and the person they are about never sees them."),
        # The wishlist-update notification, mirrored in English: the list itself is in the mail,
        # because the family reading it is standing in a store, and the addresses typed inside somebody
        # else's list stay plain text rather than links to follow.
        "subject_wishlist": "{receiver} — their gift list just changed · {event}",
        "heading_wishlist": "{receiver} changed their list",
        "body_wishlist": ("{receiver} just changed the list of what they would like to get. No need "
                          "to open your link: the list is written below, exactly as it stands now."),
        "body_wishlist_many": ("{receiver} just changed the list of what they would like to get. No "
                               "need to open your links: the list is written below, exactly as it "
                               "stands now."),
        "wishlist_by": "Their list",
        "wishlist_quote": "Their list:",
        "wishlist_hint": ("You are shopping for {receiver}: keep this list in front of you at the "
                          "store, and write a note if several households picked them."),
        "wishlist_hint_many": ("Several of you at this address are shopping for {receiver}: keep this "
                               "list in front of you at the store, and write a note if one of you is "
                               "taking the same thing as the others."),
        "privacy_wishlist": ("This list only goes to the households shopping for that person, and the "
                             "addresses typed inside it stay plain text."),
        "opt_out_note": ("Too many notes in your inbox? One click switches this mail off for everyone "
                         "at this address:"),
        "opt_out_wishlist": ("Too many changed lists in your inbox? One click switches this mail off "
                             "for everyone at this address:"),
        "opt_out_link_note": "Stop the note emails",
        "opt_out_link_wishlist": "Stop the changed-list emails",
        "gift_alt": "A tightly closed gift: the lid has popped off and somebody inside is "
                    "pushing to get out.",
    },
}

# Which strings each kind of mail reads. The three states are the three things this app can put in an
# envelope: an invite before the draw, the same invite after it (different promise — the gift is there
# now), and a reminder that the person's own ideas are missing. Keys rather than `if ready else`
# chains, because the household copy has its own set and a ternary per field stops being readable at
# six of them.
EMAIL_KEYS = {
    "pending": {
        "subject": "subject_pending", "heading": "title_pending", "body": "body_pending",
        "many_subject": "subject_many_pending", "many_heading": "title_many_pending",
        "many_body": "body_many_pending",
    },
    "ready": {
        "subject": "subject_ready", "heading": "title_ready", "body": "body_ready",
        "many_subject": "subject_many", "many_heading": "title_many_ready",
        "many_body": "body_many_ready",
    },
    "reminder": {
        "subject": "subject_reminder", "heading": "title_reminder", "body": "body_reminder",
        "many_subject": "subject_many_reminder", "many_heading": "title_many_reminder",
        "many_body": "body_many_reminder",
    },
    # The note mail is not a state of the draw — it is a different question ("another household just
    # said what they are buying"), and it has no plural subject of its own: one note about one person
    # reads the same whoever is holding the mailbox. Only its closing line changes with the number of
    # readers at that address, and `build_note_email` picks between `note_hint` and `note_hint_many`.
    "note": {
        "subject": "subject_note", "heading": "heading_note", "body": "body_note",
        "many_body": "body_note_many",
    },
    # Same shape as the note mail: not a draw state, and one subject per change, because a changed
    # list reads the same whoever holds the mailbox.
    "wishlist": {
        "subject": "subject_wishlist", "heading": "heading_wishlist", "body": "body_wishlist",
        "many_body": "body_wishlist_many",
    },
}

# Site palette, repeated here because inline email styles cannot read the SPA's Tailwind config.
_PINE_DARK, _PINE, _PINE_SOFT, _GOLD, _GOLD_SOFT, _IVORY = (
    "#143c2e", "#2f6b52", "#b3d0c2", "#d4af62", "#e6c98a", "#faf7f2")
# Sample names for the preview: never a real participant, and enough of them to show the household
# template with its links labelled.
PREVIEW_NAMES = ("Aline", "Gabrielle", "Hugo")
# Sample note for the note-notification preview, in the event's language when the event is French. It
# is the sentence the interface already suggests in the note box, so the organizer sees the template
# holding a plausible line rather than lorem ipsum.
PREVIEW_NOTE = "je prends le livre de cuisine"
PREVIEW_NOTE_EN = "I’m taking the cookbook"
# Sample wishlist for the list-change preview: two lines and a bullet, because the template has to be
# judged on whether it keeps a relative's own formatting — which is the part that breaks quietly.
PREVIEW_WISHLIST = "- un jeu de société pour deux\n- des feutres, la boîte de 24\n- un livre de recettes"
PREVIEW_WISHLIST_EN = ("- a board game for two\n- markers, the box of 24\n- a cookbook")

_EMAIL_SANS = "Inter,'Segoe UI',Helvetica,Arial,sans-serif"
_EMAIL_SERIF = "Fraunces,Georgia,'Times New Roman',serif"
# One button style, because the singular and the household template must not drift apart — a mail
# whose second link looks disabled is read as "this one is broken".
_BUTTON = (f"display:inline-block;background:{_PINE_DARK};color:#ffffff;text-decoration:none;"
           "padding:12px 22px;border-radius:999px;font-weight:600;font-size:15px")

# Names a subject line is allowed to carry before it stops doing its job: a phone's list view cuts
# around 70 characters, and the point of the subject is to be scanned, not read.
MAX_SUBJECT_NAMES = 3


def _email_copy(language: str) -> dict[str, str]:
    """The FR/EN string table, French for anything unrecognized."""
    return EMAIL_STRINGS.get((language or "fr").strip().lower(), EMAIL_STRINGS["fr"])


def _join_names(names: list[str], copy: dict[str, str]) -> str:
    """"Alec, Gabrielle et Hugo" — and a cut for a big household, because the subject is what a
    family scans on a phone and an unbounded list pushes the words "vos liens" off the screen."""
    if len(names) == 1:
        return names[0]
    if len(names) > MAX_SUBJECT_NAMES:
        rest = len(names) - MAX_SUBJECT_NAMES
        return ", ".join(names[:MAX_SUBJECT_NAMES]) + " " + copy["and_more"].format(n=rest)
    return ", ".join(names[:-1]) + f" {copy['and']} " + names[-1]


def _email_assets(assets_base: str, copy: dict[str, str]) -> dict[str, str]:
    """The three `<img>` references, or three empty strings when there is no absolute base.

    **PNG, not SVG, and that is not a preference.** The mail fetched its art from `/static` as SVG,
    the files served fine (`200`, `image/svg+xml`), and Gmail showed nothing at all: Google's image
    proxy does not serve SVG, which it has said publicly it has no plans to change. Measured in a
    real inbox on 2026-11-13, after a README that confidently claimed the opposite. The SVGs stay
    the source art and the site's own vectors; `tools/build_email_art.py` rasterizes the copies the
    mail loads, at 2x the displayed size so a phone shows them sharp.

    Inline `<svg>` is stripped by Gmail, so the art is `<img>`-referenced, never inline. A relative
    src in an email is a broken image with extra steps, so no base means no art. Static on purpose:
    Outlook ignores `@keyframes` and Gmail strips them, so art that freezes in half the family's
    inboxes is worse than no art.
    """
    base = assets_base.rstrip("/")
    if not base:
        return {"flake": "", "gift": "", "strip": ""}
    flake_url = html.escape(f"{base}/static/email-flake.png", quote=True)
    gift_url = html.escape(f"{base}/static/email-gift.png", quote=True)
    strip_url = html.escape(f"{base}/static/email-gift-strip.png", quote=True)
    alt = html.escape(copy["gift_alt"], quote=True)
    gift = (f'<div style="padding:26px 28px 2px;text-align:center"><img src="{gift_url}" width="330" '
            f'height="190" alt="{alt}" style="display:block;width:100%;max-width:330px;margin:0 auto">'
            f'</div>')
    strip = (f'<div style="padding:4px 28px 20px"><img src="{strip_url}" width="504" height="36" alt="" '
             f'style="display:block;width:100%;max-width:504px"></div>')
    flake = f'<img src="{flake_url}" width="56" height="56" alt="" style="display:block">'
    return {"flake": flake, "gift": gift, "strip": strip}


def _email_shell(*, copy: dict[str, str], title: str, heading: str, subject: str,
                 assets_base: str, privacy: str, content_html: str,
                 text_lines: list[str]) -> dict[str, str]:
    """The chrome both email templates share: pine header, hero gift, ivory card, strip, footer.

    Shared so that a change to the art, the header or the privacy line lands in both the single-link
    and the household mail at once — two templates that drift are two templates where one of them
    quietly stops saying "your link is secret".
    """
    art = _email_assets(assets_base, copy)
    header_text = f"""\
<div style="font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:{_GOLD}">\
{html.escape(copy['kicker'])}</div>
      <div style="font-family:{_EMAIL_SERIF};font-size:26px;line-height:1.25;margin-top:8px">\
{html.escape(heading)}</div>
      <div style="font-size:13px;color:{_PINE_SOFT};margin-top:6px">{html.escape(title)}</div>"""

    html_body = f"""\
<div style="background:#eef5f1;padding:28px 16px;font-family:{_EMAIL_SANS}">
  <div style="max-width:560px;margin:0 auto;background:{_IVORY};border:1px solid #d7e7de;\
border-radius:20px;overflow:hidden">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" \
style="background:{_PINE_DARK}">
      <tr>
        <td style="padding:24px 12px 24px 28px;color:#ffffff">{header_text}</td>
        <td width="84" align="right" valign="top" style="padding:20px 22px 0 0">{art['flake']}</td>
      </tr>
    </table>
    {art['gift']}
    <div style="padding:28px;color:#1f5340;font-size:15px;line-height:1.65">
{content_html}
    </div>
    {art['strip']}
    <div style="padding:16px 28px;border-top:1px solid {_GOLD_SOFT};color:{_PINE};\
font-size:12px;line-height:1.7">{html.escape(privacy)}<br>{html.escape(copy['footer'])}</div>
  </div>
</div>"""

    text_body = (f"{copy['kicker']}\n\n{heading}\n{title}\n\n"
                 + "\n\n".join(text_lines)
                 + f"\n\n{privacy}\n{copy['footer']}\n")
    return {"subject": subject, "html": html_body, "text": text_body}


def build_email(name: str, event_title: str, link: str, language: str, state: str,
                assets_base: str = "") -> dict[str, str]:
    """Render the single-link email: one person, one link, one "ton lien".

    The household case (several participants sharing one mailbox) is `build_links_email`, and it has
    its own copy on purpose: "Salut Alec," and "ton lien" cannot be stretched over three people
    without reading like a bug.

    `state` picks the strings — see EMAIL_KEYS. It is an argument rather than a re-read of a settings
    row because with several draws on one server there is no single row to read, and the caller knows
    which draw it is mailing.
    """
    copy = _email_copy(language)
    keys = EMAIL_KEYS[state]
    title = event_title or copy["kicker"]
    # The name comes first, deliberately: a family shares one inbox, and six mails from the same
    # sender with one subject are impossible to tell apart in a phone's list view — which is where
    # the truncation happens anyway. Subject order is the only thing the mailbox sorts by.
    subject = copy[keys["subject"]].format(event=title, name=name)
    heading = copy[keys["heading"]]
    hello = copy["hello"].format(name=name)
    body = copy[keys["body"]]
    link_note = copy["link_note"]
    safe_link = html.escape(link, quote=True)

    content = f"""\
      <p style="margin:0 0 14px">{html.escape(hello)}</p>
      <p style="margin:0 0 24px">{html.escape(body)}</p>
      <p style="margin:0 0 24px">
        <a href="{safe_link}" style="{_BUTTON}">{html.escape(copy['button'])}</a>
      </p>
      <p style="margin:0 0 6px;color:{_PINE};font-size:13px">{html.escape(link_note)}</p>
      <p style="margin:0;font-size:13px;word-break:break-all;color:{_PINE}">\
<a href="{safe_link}" style="color:{_PINE}">{html.escape(link)}</a></p>"""
    return _email_shell(copy=copy, title=title, heading=heading, subject=subject,
                        assets_base=assets_base, privacy=copy["privacy"], content_html=content,
                        text_lines=[hello, body, f"{copy['button']}: {link}",
                                    f"{link_note}\n{link}"])


def build_links_email(people: list[dict[str, str]], event_title: str, language: str, state: str,
                      assets_base: str = "") -> dict[str, str]:
    """One email covering several people at one address: each person's link, each one labelled.

    `people` is `[{"name": …, "link": …}, …]` in roster order, so a parent reading it aloud can tell
    which link belongs to which child. One mail instead of N matters twice: the family's mailbox is
    one inbox, and a burst of near-identical mails from one sender is what a spam filter — and a
    tired parent — reads as abuse.

    With a single person this defers to `build_email`, so the address that happens to hold one
    participant still gets the singular, friendlier copy.
    """
    if len(people) == 1:
        only = people[0]
        return build_email(only["name"], event_title, only["link"], language, state, assets_base)

    copy = _email_copy(language)
    keys = EMAIL_KEYS[state]
    title = event_title or copy["kicker"]
    names = [person["name"] for person in people]
    joined = _join_names(names, copy)
    subject = copy[keys["many_subject"]].format(event=title, names=joined)
    heading = copy[keys["many_heading"]]
    hello = copy["hello_many"].format(names=joined)
    body = copy[keys["many_body"]].format(n=len(people))

    blocks, text_lines = [], [hello, body, copy["links_note"]]
    for person in people:
        safe_link = html.escape(person["link"], quote=True)
        blocks.append(f"""\
      <div style="margin:0 0 18px">
        <p style="margin:0 0 6px;font-size:14px;font-weight:600;color:{_PINE_DARK}">\
{html.escape(person['name'])}</p>
        <p style="margin:0 0 6px">
          <a href="{safe_link}" style="{_BUTTON}">\
{html.escape(copy['link_button'].format(name=person['name']))}</a>
        </p>
        <p style="margin:0;font-size:12px;word-break:break-all;color:{_PINE}">\
<a href="{safe_link}" style="color:{_PINE}">{html.escape(person['link'])}</a></p>
      </div>""")
        text_lines.append(f"{copy['link_label'].format(name=person['name'])}\n{person['link']}")

    content = (f'      <p style="margin:0 0 14px">{html.escape(hello)}</p>\n'
               f'      <p style="margin:0 0 22px">{html.escape(body)}</p>\n'
               f'      <p style="margin:0 0 16px;color:{_PINE};font-size:13px">'
               f'{html.escape(copy["links_note"])}</p>\n' + "\n".join(blocks))
    return _email_shell(copy=copy, title=title, heading=heading, subject=subject,
                        assets_base=assets_base, privacy=copy["privacy_many"],
                        content_html=content, text_lines=text_lines)


def build_update_mail(kind: str, receiver: str, text: str, people: list[dict[str, str]],
                      event_title: str, language: str, assets_base: str = "",
                      opt_out: str = "") -> dict[str, str]:
    """One of the two automatic mails: a note about `receiver`, or `receiver`'s own list.

    Both exist for the same reader — a giver standing in a store with two wishlists open on a phone and
    no reason to reload a page — so both carry the content itself rather than a pointer to it, and the
    template is shared. What differs is only the framing: a note is quoted and signed *Anonymous*, a
    list is quoted under its owner's name, because a list is the one thing in this app its owner wrote
    on purpose.

    Two rules the template is never allowed to lose:

    * nothing may identify who wrote a note — no name, no id, no timestamp. The timestamp in particular
      would undo the card's anonymity: with two co-givers, arrival order *is* the pairing;
    * the quoted text is escaped and never linkified. It is somebody else's words, and a typed URL
      becoming a clickable link in a relative's inbox is a promise nobody made. The text keeps its own
      line breaks, which is what `white-space:pre-wrap` is doing in the quote block.

    `people` is the readers at one mailbox — never the author, who already sees their own note or list
    on their own card — and never empty: an update with nobody left to tell is not mailed at all.
    `opt_out` is the signed silence link for this mailbox; empty means the footer is left out entirely
    rather than printed as a link that does not work.
    """
    copy = _email_copy(language)
    keys = EMAIL_KEYS[kind]
    title = event_title or copy["kicker"]
    subject = copy[keys["subject"]].format(event=title, receiver=receiver)
    heading = copy[keys["heading"]].format(receiver=receiver)
    many = len(people) > 1
    body = copy[keys["many_body"] if many else keys["body"]].format(receiver=receiver)
    hint = (copy[f"{kind}_hint_many"] if many else copy[f"{kind}_hint"]).format(receiver=receiver)
    hello = (copy["hello_many"].format(names=_join_names([p["name"] for p in people], copy))
             if many else copy["hello"].format(name=people[0]["name"]))

    safe_text = html.escape(text, quote=True)
    label = copy["note_by"] if kind == "note" else copy["wishlist_by"].format(receiver=receiver)
    quote = (f'      <div style="margin:0 0 22px;padding:14px 18px;background:#eef5f1;\n'
             f'border-left:3px solid {_GOLD};border-radius:0 14px 14px 0">\n'
             f'        <p style="margin:0 0 6px;font-size:11px;letter-spacing:.18em;\n'
             f'text-transform:uppercase;color:{_PINE}">{html.escape(label)}</p>\n'
             f'        <p style="margin:0;font-size:16px;line-height:1.6;color:{_PINE_DARK};\n'
             f'white-space:pre-wrap">{safe_text}</p>\n'
             f'      </div>')

    text_lines = [hello, body]
    text_lines.append(copy["note_quote"].format(note=text) if kind == "note"
                      else f'{copy["wishlist_quote"].format(receiver=receiver)}\n{text}')
    text_lines.append(hint)

    links, blocks = [], []
    for person in people:
        safe_link = html.escape(person["link"], quote=True)
        link_label = copy["button"] if not many else copy["link_button"].format(name=person["name"])
        blocks.append(f'      <p style="margin:0 0 4px">\n'
                      f'        <a href="{safe_link}" style="{_BUTTON}">{html.escape(link_label)}</a>'
                      f'\n      </p>\n'
                      f'      <p style="margin:0 0 14px;font-size:12px;word-break:break-all;'
                      f'color:{_PINE}">\n'
                      f'        <a href="{safe_link}" style="color:{_PINE}">'
                      f'{html.escape(person["link"])}</a>\n      </p>')
        text_lines.append(f"{copy['link_label'].format(name=person['name'])}\n{person['link']}")

    content = (f'      <p style="margin:0 0 14px">{html.escape(hello)}</p>\n'
               f'      <p style="margin:0 0 22px">{html.escape(body)}</p>\n'
               + quote
               + f'      <p style="margin:0 0 22px;color:{_PINE};font-size:13px">'
                 f'{html.escape(hint)}</p>\n'
               + "\n".join(blocks))
    if opt_out:
        content += _opt_out_html(copy, kind, opt_out)
        text_lines.append(f'{copy[f"opt_out_{kind}"]}\n{opt_out}')
    return _email_shell(copy=copy, title=title, heading=heading, subject=subject,
                        assets_base=assets_base, privacy=copy[f"privacy_{kind}"],
                        content_html=content, text_lines=text_lines)


def _opt_out_html(copy: dict[str, str], kind: str, opt_out: str) -> str:
    """The footer that lets a household silence these mails, in the mail's own language.

    Small and last on purpose: it must be findable without being the subject of a mail that exists to
    tell a family something good. The URL is repeated as text under the button for the same reason the
    participant links are — plain-text clients and stubborn forwarders.
    """
    safe = html.escape(opt_out, quote=True)
    return (f'\n      <p style="margin:22px 0 4px;padding-top:14px;border-top:1px solid #e6ece8;'
            f'font-size:12px;color:{_PINE}">{html.escape(copy[f"opt_out_{kind}"])}\n'
            f'        <a href="{safe}" style="color:{_PINE_DARK};font-weight:600">'
            f'{html.escape(copy[f"opt_out_link_{kind}"])}</a></p>\n'
            f'      <p style="margin:0;font-size:11px;word-break:break-all;color:{_PINE}">\n'
            f'        <a href="{safe}" style="color:{_PINE}">{html.escape(opt_out)}</a></p>')


def build_note_email(receiver: str, note: str, people: list[dict[str, str]], event_title: str,
                     language: str, assets_base: str = "", opt_out: str = "") -> dict[str, str]:
    """The co-giver notification: the note quoted in the mail, signed Anonymous."""
    return build_update_mail("note", receiver, note, people, event_title, language,
                             assets_base=assets_base, opt_out=opt_out)


def build_wishlist_email(receiver: str, wishlist: str, people: list[dict[str, str]],
                         event_title: str, language: str, assets_base: str = "",
                         opt_out: str = "") -> dict[str, str]:
    """The list-change notification: the wishlist quoted in the mail, under its owner's name."""
    return build_update_mail("wishlist", receiver, wishlist, people, event_title, language,
                             assets_base=assets_base, opt_out=opt_out)


def _all_participants(conn: sqlite3.Connection, draw_id: int | None = None) -> list[dict[str, Any]]:
    target = select_draw_id(conn, draw_id)
    return [
        _participant_dict(row)
        for row in conn.execute(
            f"SELECT {PARTICIPANT_COLUMNS} FROM participants WHERE draw_id = ? ORDER BY id",
            (target,),
        )
    ]


def send_link_emails(conn: sqlite3.Connection, participants: list[dict[str, Any]],
                     config_row: sqlite3.Row, base_url: str,
                     state: str | None = None) -> dict[str, Any]:
    """Mail a set of participants: at most one email per address, all links inside it.

    The report stays one row per participant — that is how the roster is read, including the people
    with no address, so the console can show who was skipped instead of silently omitting an uncle —
    and it adds `messages`, the number of sends that actually went out. Twelve people at five
    mailboxes is five sends, and the console should say so rather than imply twelve.

    `state` defaults to the draw's own (locked → the gift is waiting, unlocked → the link is an
    invite); a reminder passes its own state because the ask, not the draw, is the subject.
    """
    chosen = state or ("ready" if config_row["is_locked"] else "pending")
    results, messages = [], 0
    for group in _group_by_address(participants):
        rows = deliver_household_email(conn, group, config_row["event_title"],
                                       config_row["email_language"], base_url, chosen)
        if any(row["ok"] for row in rows):
            messages += 1
        results += rows
    return {
        "sent": sum(1 for row in results if row["ok"]),
        "failed": sum(1 for row in results if not row["ok"]),
        "messages": messages,
        "results": results,
    }


# --------------------------------------------------------------------------- #
# The two automatic mails: the app mailing households by itself
# --------------------------------------------------------------------------- #
#
# A note on a card only helps a household that opens the card. The family that is already in the store
# with the same child's wishlist open on their phone is exactly the one that will not, so the sentence
# has to arrive on its own — and so does a gift list that just changed, which is the same news seen
# from the other end of the pairing. Everything about this path is deliberately narrower than the
# sends above: it is not organizer-triggered, it has no report to show anybody, and each mail's whole
# audience is one person's other givers.

def note_recipients(conn: sqlite3.Connection, receiver_id: int,
                    author_ids: set[int]) -> list[dict[str, Any]]:
    """The mailboxes a new note about this person has to reach, bundled one per address.

    Three exclusions, each needed on its own: the authors' rows are dropped in SQL, the authors'
    *addresses* are dropped after grouping (two households at one mailbox is a normal family fact, and
    mailing a household a sentence it can already read on its own screen is the noise that makes
    families stop reading the other mails), and a relative who switched these mails off is not asked
    again — the `note_mail` flag is theirs, set from the link at the bottom of one of these mails.

    The author ids come as a set because a wishlist mail has more than one person to exclude: it is
    sent by the person, and the person is never a recipient of mail about their own list.
    """
    if not author_ids:
        return []
    marks = ", ".join("?" * len(author_ids))
    people = [
        {"id": row["id"], "name": row["name"], "token": row["token"], "email": row["email"] or ""}
        for row in conn.execute(
            f"SELECT p.id, p.name, p.token, p.email FROM assignments a "
            f"JOIN participants p ON p.id = a.giver_id "
            f"WHERE a.receiver_id = ? AND a.giver_id NOT IN ({marks}) AND p.note_mail = 1 "
            "ORDER BY p.id",
            (receiver_id, *author_ids),
        )
    ]
    groups = _group_by_address(people)
    author_emails = {
        (row["email"] or "").strip().lower()
        for row in conn.execute(f"SELECT email FROM participants WHERE id IN ({marks})",
                                tuple(author_ids))
    }
    author_emails.discard("")
    return [group for group in groups if group["address"].strip().lower() not in author_emails]


def wishlist_recipients(conn: sqlite3.Connection, owner_id: int) -> list[dict[str, Any]]:
    """The mailboxes that have to hear that this person's ideas changed.

    Exactly the givers currently holding that person, which is the set that can *use* the news: the
    whole reason the wishlist is on the card is so the giver can shop, and a list that moved while
    nobody was looking is a gift that misses. Nobody else gets it — the other givers of a child are
    told about notes, not about the child's own list, and a person is never mailed about their own.

    The same `wishlist_mail` switch silences this mail per person, and the owner's own address is
    dropped: a couple where one partner edits the list must not receive the edit at home.
    """
    people = [
        {"id": row["id"], "name": row["name"], "token": row["token"], "email": row["email"] or ""}
        for row in conn.execute(
            "SELECT p.id, p.name, p.token, p.email FROM assignments a "
            "JOIN participants p ON p.id = a.giver_id "
            "WHERE a.receiver_id = ? AND a.giver_id <> ? AND p.wishlist_mail = 1 ORDER BY p.id",
            (owner_id, owner_id),
        )
    ]
    groups = _group_by_address(people)
    owner_email = (conn.execute("SELECT email FROM participants WHERE id = ?",
                                (owner_id,)).fetchone()["email"] or "").strip().lower()
    if owner_email:
        groups = [group for group in groups
                  if group["address"].strip().lower() != owner_email]
    return groups


def deliver_note_email(group: dict[str, Any], receiver_id: int, receiver_name: str,
                       note_text: str, event_title: str, language: str, base_url: str,
                       opt_out: str = "") -> bool:
    """Send one note notification to one mailbox. True when the mail left.

    Mirrors `deliver_household_email` on everything that protects the family's inbox — one mail per
    mailbox, the shared send spacing, a refusal to mail unreachable links — and differs on two things:
    it takes no connection, and it never touches `email_sent_at`. That column is the roster's "has this
    person been invited yet", and a coordination note is not an invitation; a parent who gets three
    note mails must not turn the console's send-all into a no-op.

    Never raises. A note that was saved is a note that was saved, and the family's mail server is not
    allowed to make the participant's page show an error for a write that worked.
    """
    people, address = group["people"], group["address"]
    if not address or not _sendable_email(address):
        return False
    links = [{"name": person["name"], "link": participant_link(base_url, person["token"])}
             for person in people]
    content = build_note_email(receiver_name, note_text, links, event_title, language,
                               assets_base=base_url, opt_out=opt_out)
    ids = [person["id"] for person in people]
    _throttle_before_send(address.lower())
    try:
        message_id = send_email(to=address, subject=content["subject"], html_body=content["html"],
                                text_body=content["text"],
                                ref_id="+".join(f"gift-exchange-note-{person_id}"
                                                for person_id in ids))
    except EmailSendError as error:
        audit("note_email_failed", participant_ids=",".join(map(str, ids)),
              receiver_id=receiver_id, status=error.status, error=error.message[:120])
        return False
    audit("note_email_sent", participant_ids=",".join(map(str, ids)),
          receiver_id=receiver_id, people=len(people), message_id=message_id or None)
    return True


def mail_payload(conn: sqlite3.Connection, kind: str, author_id: int,
                 subject_id: int) -> Optional[dict[str, Any]]:
    """What the mail says, read at the moment its window closes rather than at the write.

    Twenty minutes is long enough for the roster, the console's language or the pairing itself to move,
    so nothing here is remembered from the save. `None` means there is nothing to tell: the note was
    cleared in the meantime, the wishlist was emptied, or the person is gone from the draw. Silence is
    the right answer in every one of those cases — a deleted sentence tells nobody anything, and "the
    note is gone" is not something a relative can act on in a store aisle.
    """
    if kind == "note":
        row = conn.execute(
            "SELECT n.text, r.name AS subject_name, g.draw_id FROM notes n "
            "JOIN participants g ON g.id = n.author_id "
            "JOIN participants r ON r.id = n.receiver_id "
            "WHERE n.author_id = ? AND n.receiver_id = ?", (author_id, subject_id)).fetchone()
    else:
        row = conn.execute("SELECT wishlist AS text, name AS subject_name, draw_id FROM participants "
                           "WHERE id = ?", (author_id,)).fetchone()
    if row is None or not row["text"].strip():
        return None
    return {"kind": kind, "draw_id": row["draw_id"], "subject_name": row["subject_name"],
            "text": row["text"], "author_id": author_id, "subject_id": subject_id}


def mail_recipients(conn: sqlite3.Connection, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Who the mail goes to, read at send time like everything else about it."""
    if payload["kind"] == "note":
        return note_recipients(conn, payload["subject_id"], {payload["author_id"]})
    return wishlist_recipients(conn, payload["author_id"])


def deliver_wishlist_email(group: dict[str, Any], owner_name: str, wishlist: str, event_title: str,
                           language: str, base_url: str, opt_out: str) -> bool:
    """Send one wishlist-update mail to one mailbox. True when the mail left.

    Same shape and same rules as `deliver_note_email`: never raises (a saved list is a saved list,
    whatever the family's mail server does next), never touches `email_sent_at` (an update mail is not
    an invitation, and a grandparent who gets three of them must not turn the console's "send the
    links" into a silent no-op), and one mail per mailbox with the shared spacing.
    """
    people, address = group["people"], group["address"]
    if not address or not _sendable_email(address):
        return False
    links = [{"name": person["name"], "link": participant_link(base_url, person["token"])}
             for person in people]
    content = build_wishlist_email(owner_name, wishlist, links, event_title, language,
                                   assets_base=base_url, opt_out=opt_out)
    ids = [person["id"] for person in people]
    _throttle_before_send(address.lower())
    try:
        message_id = send_email(to=address, subject=content["subject"], html_body=content["html"],
                                text_body=content["text"],
                                ref_id="+".join(f"gift-exchange-list-{person_id}"
                                                for person_id in ids))
    except EmailSendError as error:
        audit("wishlist_email_failed", participant_ids=",".join(map(str, ids)),
              owner_name=owner_name, status=error.status, error=error.message[:120])
        return False
    audit("wishlist_email_sent", participant_ids=",".join(map(str, ids)), people=len(people),
          message_id=message_id or None)
    return True


def send_update_mail(conn: sqlite3.Connection, payload: dict[str, Any],
                     groups: list[dict[str, Any]]) -> int:
    """Mail one update to the mailboxes named for it. Returns the mails that left.

    Quiet by design: `deliver_household_email` answers an organizer with skip rows the console can
    show; this send has nobody watching it, so every refusal is a log line and nothing else.
    """
    base_url = mail_origin()
    if not base_url:
        # Same rule as every other send: a mail whose links point at a host this server cannot name
        # would be an invitation to a 404.
        audit("update_mail_no_base_url", kind=payload["kind"], draw_id=payload["draw_id"])
        return 0
    config_row = _load_config(conn, payload["draw_id"])
    kind, draw_id = payload["kind"], payload["draw_id"]
    sent = 0
    for group in groups:
        # Built per mailbox, because the link silences the mails for the people standing at that
        # mailbox, and that set differs from one household to the next.
        link = unsubscribe_link(conn, draw_id, base_url, [p["id"] for p in group["people"]], kind)
        if kind == "note":
            ok = deliver_note_email(group, payload["subject_id"], payload["subject_name"],
                                    payload["text"], config_row["event_title"],
                                    config_row["email_language"], base_url, link)
        else:
            ok = deliver_wishlist_email(group, payload["subject_name"], payload["text"],
                                        config_row["event_title"], config_row["email_language"],
                                        base_url, link)
        if ok:
            sent += 1
    return sent


def mail_origin() -> str:
    """The origin a mailed link is built from when no request is asking — the worker's problem.

    `mail_base_url` reads a request and refuses a loopback Host, because a participant's browser is what
    normally names the server. A background tick has no Host at all, so the answer is the one the
    deployment states in `PUBLIC_BASE_URL`, falling back to the origin this deployment is known by (the
    same fallback the CSP and the template preview use, so the mail and the art cannot disagree).
    """
    return os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/") or KNOWN_PUBLIC_ORIGIN


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _parse_iso(value: str) -> Optional[datetime]:
    """A timestamp this code wrote, or None. A value that cannot be read is treated as "no clock yet",
    the same fallback `updated_at` gets: a mail sent too early is a nuisance, a worker that dies on one
    family's bad row is a bug."""
    try:
        moment = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def schedule_update_mail(conn: sqlite3.Connection, kind: str, author_id: int,
                         subject_id: int) -> str:
    """Decide when this change's mail goes out, and remember the time. Returns the due time.

    Three rules, one expression:

    * the window opens at `now + debounce` — the writer gets that long to finish the thought, and the
      mail that leaves carries whatever the sentence says when the window closes;
    * a change *inside* an already-open window does not push the window back. A relative editing six
      times still produces one mail inside the first twenty minutes, and a client that saves forever
      still delivers rather than starving;
    * the cooldown is a floor, not a veto: nothing about the same change is mailed again before
      `notified_at + cooldown`, and a pending send moves *to* that floor instead of being dropped, so
      the final wording still gets told — it is just not told twice.

    The due time lives in `mail_pending` rather than in a timer, so a container that restarts
    mid-window still mails. Empty ids or an unknown kind return "" rather than raising: this runs after
    a write that must not fail because of a mail.
    """
    if kind not in MAIL_KINDS:
        return ""
    row = conn.execute("SELECT notify_at, notified_at FROM mail_pending "
                       "WHERE kind = ? AND author_id = ? AND subject_id = ?",
                       (kind, author_id, subject_id)).fetchone()
    now = datetime.now(timezone.utc)
    due = _parse_iso(row["notify_at"]) if row and row["notify_at"] else None
    if due is None:
        due = now + timedelta(seconds=mail_debounce_s())
    if row and row["notified_at"]:
        last = _parse_iso(row["notified_at"])
        if last is not None:
            due = max(due, last + timedelta(seconds=mail_cooldown_s()))
    due_at = _iso(due)
    conn.execute(
        "INSERT INTO mail_pending (kind, author_id, subject_id, notify_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(kind, author_id, subject_id) DO UPDATE SET notify_at = excluded.notify_at",
        (kind, author_id, subject_id, due_at),
    )
    return due_at


def _claim_due_mail(conn: sqlite3.Connection, kind: str, author_id: int, subject_id: int,
                    when: str) -> bool:
    """Claim one due mail for this tick: True when this connection is the one that sends it.

    A compare-and-set rather than a read-then-write, because the row is the only lock available here:
    `notify_at` is cleared only if it still holds a pending time. A background tick and a manual flush
    then produce exactly one sender, and the other sees 0 rows. SQLite gives no transaction-level
    guarantee in autocommit WAL mode, so this is the honest version of a lock — and it is what makes
    the container's single-worker assumption an optimisation rather than a correctness requirement.
    """
    return conn.execute(
        "UPDATE mail_pending SET notify_at = '', notified_at = ? "
        "WHERE kind = ? AND author_id = ? AND subject_id = ? AND notify_at <> ''",
        (when, kind, author_id, subject_id)).rowcount > 0


def flush_due_update_mails(conn: sqlite3.Connection) -> int:
    """Mail every change whose waiting window has closed. Returns the number of mails that left.

    Three outcomes per due row, and each treats its own clock differently:

    * nothing to tell — the note was cleared, the list emptied, or nobody is left who should hear: the
      pending flag is cleared and nothing is mailed;
    * the send budget is full: the row stays pending and tries again on the next tick. A refusal from
      our own limiter is a delay, not a delivery failure, and a mail that arrives an hour late is
      still a mail that arrives;
    * a real attempt: the row is claimed **before** sending, which makes the path at-most-once. A
      provider that refuses loses that one mail instead of re-mailing the family every tick until
      Resend recovers — the relative can always save again to get it back, and a coordination mail
      that repeats itself 45 seconds apart is worse than one that is missing.
    """
    if not email_enabled():
        return 0
    mark = _iso(datetime.now(timezone.utc))
    due = conn.execute(
        "SELECT kind, author_id, subject_id FROM mail_pending "
        "WHERE notify_at <> '' AND notify_at <= ? ORDER BY notify_at", (mark,)).fetchall()
    sent = 0
    for row in due:
        kind, author_id, subject_id = row["kind"], row["author_id"], row["subject_id"]
        payload = mail_payload(conn, kind, author_id, subject_id)
        groups = mail_recipients(conn, payload) if payload else []
        if not payload or not groups:
            conn.execute("UPDATE mail_pending SET notify_at = '' "
                         "WHERE kind = ? AND author_id = ? AND subject_id = ?",
                         (kind, author_id, subject_id))
            audit("update_mail_no_recipients", kind=kind, author_id=author_id,
                  subject_id=subject_id)
            continue
        # One budget for every mail this server sends, billed to the person whose change started it:
        # the family's spam filter and Resend's free tier are sized for the total, and one relative
        # editing their list forty times can only burn their own share of it.
        if _email_budget_charge(f"{kind}:{author_id}", len(groups)):
            audit("update_mail_budget_full", kind=kind, author_id=author_id, mailboxes=len(groups))
            continue
        if not _claim_due_mail(conn, kind, author_id, subject_id, mark):
            continue
        sent += send_update_mail(conn, payload, groups)
    return sent


_mail_stop = threading.Event()
_mail_thread: Optional[threading.Thread] = None


def _mail_worker_loop() -> None:
    """The tick. `Event.wait` is the sleep, so a stop is immediate rather than up to one tick late."""
    while not _mail_stop.wait(max(1.0, mail_tick_s())):
        try:
            conn = connect()
            try:
                sent = flush_due_update_mails(conn)
            finally:
                conn.close()
            if sent:
                audit("update_mails_flushed", mails=sent)
        except Exception as error:
            # A worker that dies quietly is worse than one that says so: the family's mail would simply
            # stop, and the only symptom would be relatives never hearing what the others took.
            audit("update_mail_worker_failed", error=type(error).__name__)


def start_update_mail_worker() -> None:
    """One daemon thread per process. Idempotent, because startup runs both at import (the test
    client) and in the lifespan, and two threads would mail the same change twice.

    The container runs `--workers 1`, which is what makes the claim above sufficient rather than merely
    useful; with two processes on one SQLite file both would pick up the same pending row. The
    Dockerfile's `--workers 1` comment is where that assumption is stated for the deployment.
    """
    global _mail_thread
    if _mail_thread is not None:
        return
    _mail_stop.clear()
    _mail_thread = threading.Thread(target=_mail_worker_loop, name="update-mails", daemon=True)
    _mail_thread.start()


def stop_update_mail_worker() -> None:
    global _mail_thread
    if _mail_thread is None:
        return
    _mail_stop.set()
    _mail_thread.join(timeout=5)
    _mail_thread = None


# --- the unsubscribe link in those mails ---------------------------------------- #
#
# Both automatic mails can be silenced by the person who receives them, and the way to do that has to
# work for a relative standing in a store: one link in the mail, one button, no login. It cannot carry
# the participant's own token either — that string is the credential for their whole page (their list,
# their pick, their photos), and a footer link whose only job is to quiet an inbox has no business
# travelling in a mail that forwards easily. So the link carries a signature of its own, minted from a
# per-draw secret, naming the people, the kind of mail, and nothing else.

UNSUBSCRIBE_PATH = "/notifications"
UNSUBSCRIBE_TOKEN_TTL_S = 400 * 24 * 3600      # one family's season, with room to spare


def mail_secret(conn: sqlite3.Connection, draw_id: int) -> str:
    """The draw's signing key for unsubscribe links, minted the first time one is needed.

    Per draw and stored, not derived from the session secret: rotating the admin password or restarting
    the container must not strand a link already sitting in a relative's inbox, and a link from last
    season must not be able to silence this one.
    """
    row = conn.execute("SELECT mail_secret FROM draws WHERE id = ?", (draw_id,)).fetchone()
    if row is None:
        return ""
    if row["mail_secret"]:
        return row["mail_secret"]
    secret = secrets.token_hex(32)
    conn.execute("UPDATE draws SET mail_secret = ? WHERE id = ?", (secret, draw_id))
    return secret


def unsubscribe_token(conn: sqlite3.Connection, draw_id: int, participant_ids: list[int],
                      kind: str) -> str:
    """A signed link token for one mailbox: the people at it, the kind of mail, an expiry.

    The payload shape is the session token's (base64 body, HMAC signature) because the app already owns
    that pattern and the properties needed here are the same: unguessable, verifiable without a session,
    and dead once its secret or its season is gone. It is not a capability to *see* anything — the only
    thing it can do is flip one's own mail flag.
    """
    secret = mail_secret(conn, draw_id)
    if not secret:
        return ""
    body = base64.urlsafe_b64encode(json.dumps(
        {"p": sorted(participant_ids), "k": kind, "d": draw_id,
         "e": int(time.time()) + UNSUBSCRIBE_TOKEN_TTL_S},
        separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{signature}"


def read_unsubscribe_token(conn: sqlite3.Connection, token: str) -> Optional[dict[str, Any]]:
    """The people and the kind behind a link token, or None if it is not one of ours.

    The signature is compared before the payload is believed, and the draw is loaded from the payload's
    own id so the secret that signed it is the secret that is checked — a token from a deleted draw
    simply stops working, which is the right answer for a link whose family is gone.
    """
    body, _, signature = token.partition(".")
    if not body or not signature:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "==").decode())
        draw_id = int(payload["d"])
        kind = str(payload["k"])
        participant_ids = [int(person) for person in payload["p"]]
        expires = int(payload["e"])
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if kind not in MAIL_KINDS or not participant_ids or expires < int(time.time()):
        return None
    row = conn.execute("SELECT mail_secret FROM draws WHERE id = ?", (draw_id,)).fetchone()
    if row is None or not row["mail_secret"]:
        return None
    expected = hmac.new(row["mail_secret"].encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(signature, expected):
        return None
    return {"draw_id": draw_id, "kind": kind, "participant_ids": participant_ids}


def unsubscribe_link(conn: sqlite3.Connection, draw_id: int, base_url: str,
                     participant_ids: list[int], kind: str) -> str:
    """The footer URL of one mail, or "" when this deployment cannot sign one.

    Empty is not a cosmetic failure: `build_note_email` and `build_wishlist_email` drop the footer
    entirely rather than print a link that 404s, so a mail whose opt-out cannot be honoured does not
    promise one.
    """
    token = unsubscribe_token(conn, draw_id, participant_ids, kind)
    return f"{base_url}{UNSUBSCRIBE_PATH}/{token}" if token else ""



# --------------------------------------------------------------------------- #
# The link at the bottom of an automatic mail
# --------------------------------------------------------------------------- #
#
# One page, one button, no login. It exists because a mail a family cannot silence is a mail that
# trains the family to stop reading the others, and because the person who receives it is standing in
# a store, not at a desk with their secret link. The token is not a participant token: it names the
# people at one mailbox, the kind of mail, and an expiry, signed with the draw's own key. It can do
# exactly one thing, and it cannot read anything.

UNSUBSCRIBE_STRINGS = {
    "fr": {
        "title": "Les courriels automatiques du tirage",
        "lead": ("Ce lien règle seulement les deux courriels automatiques de ce tirage. Il ne donne "
                 "accès à rien d’autre."),
        "kind_note": "Notes des autres familles",
        "kind_wishlist": "Listes d’idées modifiées",
        "on": "Allumés",
        "off": "Éteints",
        "turn_on": "Rallumer ce courriel",
        "turn_off": "Éteindre ce courriel",
        "note": ("Éteint pour les personnes de cette adresse seulement. Rien ne change ailleurs : la "
                 "note et la liste restent sur votre carte."),
        "foot": ("Gardez ce lien : il fonctionne encore après un redémarrage du site. Pour tout "
                 "raviver, ouvrez votre lien de tirage et cochez les deux cases."),
        "bad_link": ("Ce lien n’est plus valide — il a expiré ou il vient d’un autre tirage. Rien "
                     "n’a été changé."),
    },
    "en": {
        "title": "This draw’s automatic emails",
        "lead": "This link only sets the two automatic emails of this draw. It opens nothing else.",
        "kind_note": "Notes from the other households",
        "kind_wishlist": "Changed gift lists",
        "on": "On",
        "off": "Off",
        "turn_on": "Turn this email back on",
        "turn_off": "Switch this email off",
        "note": ("Switched off for the people at this address only. Nothing else changes: the note and "
                 "the list stay on your card."),
        "foot": ("Keep this link: it still works after the site restarts. To turn everything back on, "
                 "open your draw link and tick both boxes."),
        "bad_link": "This link no longer works — it expired or it belongs to another draw. Nothing "
                    "was changed.",
    },
}


def _mail_flags(conn: sqlite3.Connection, participant_ids: list[int]) -> dict[str, bool]:
    """Do these people currently receive each kind of automatic mail? True when any of them does.

    A household, not a person: the mail goes to one address, so it is worth sending while anybody at
    that address still wants it, and switching it off there means switching it off for the mailbox.
    """
    if not participant_ids:
        return {"note": False, "wishlist": False}
    marks = ", ".join("?" * len(participant_ids))
    row = conn.execute(
        f"SELECT MAX(note_mail) AS note, MAX(wishlist_mail) AS wishlist FROM participants "
        f"WHERE id IN ({marks})", tuple(participant_ids)).fetchone()
    return {"note": bool(row["note"]), "wishlist": bool(row["wishlist"])}


def unsubscribe_page(token: str, state: dict[str, bool] | None, language: str,
                     note: str = "") -> str:
    """The one page those mail links open: a sentence and two buttons, in the event's language.

    `state=None` is the dead-link page: no link, nothing to switch. Rendering the two rows anyway — as
    an earlier revision did, with an empty token — shows a relative "Notes des autres familles — Activé"
    for a link that can change nothing, and points its buttons at `/notifications/?enable=0`, a route
    that does not exist. The message is the whole page in that case.

    Server-rendered rather than a route inside the single-page app on purpose. The app's page needs a
    participant token to show anything, and this visitor arrived with a different, far weaker
    credential — a link that may only quiet an inbox. Standing them in the same page would mean either
    teaching that page a second kind of visitor, or handing the weaker credential a view of what only
    the stronger one can see.

    No image, no font, no script: the page has to survive a mail client's web preview and a phone on
    hotel WiFi, and the CSP this server sends would refuse the rest of it anyway.
    """
    copy = UNSUBSCRIBE_STRINGS[language if language in UNSUBSCRIBE_STRINGS else "fr"]
    rows = []
    if state is not None:
        for kind in MAIL_KINDS:
            on = state.get(kind, True)
            action = f"{UNSUBSCRIBE_PATH}/{html.escape(token)}?enable={0 if on else 1}"
            rows.append(
                f'<li><span>{html.escape(copy[f"kind_{kind}"])} — '
                f'{html.escape(copy["on"] if on else copy["off"])}</span>'
                f'<form method="post" action="{action}">'
                f'<button type="submit">{html.escape(copy["turn_off"] if on else copy["turn_on"])}</button>'
                f'</form></li>')
    switches = f'<ul>{"".join(rows)}</ul>' if rows else ""
    return f"""<!doctype html>
<html lang="{language}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(copy["title"])}</title>
<style>
 body{{margin:0;padding:32px 20px;background:#faf7f2;color:#143c2e;
      font:16px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif}}
 main{{max-width:34rem;margin:0 auto;background:#fff;border:1px solid #b3d0c2;border-radius:18px;
      padding:26px}}
 h1{{font-size:21px;margin:0 0 10px}}
 p{{margin:0 0 18px;color:#2f6b52}}
 ul{{list-style:none;margin:0;padding:0}}
 li{{display:flex;gap:14px;align-items:center;justify-content:space-between;
     border-top:1px solid #e6ece8;padding:14px 0;flex-wrap:wrap}}
 button{{border:0;border-radius:999px;padding:10px 16px;background:#143c2e;color:#fff;
         font:inherit;cursor:pointer}}
 .note{{background:#eef5f1;border-left:3px solid #d4af62;border-radius:0 10px 10px 0;
        padding:12px 14px;margin:0 0 18px;font-size:15px}}
 .foot{{font-size:13px;color:#2f6b52}}
</style></head><body><main>
<h1>{html.escape(copy["title"])}</h1>
<p>{html.escape(copy["lead"])}</p>
{f'<div class="note">{html.escape(note)}</div>' if note else ''}
{switches}
<p class="foot">{html.escape(copy["foot"])}</p>
</main></body></html>"""


def _unsubscribe_target(conn: sqlite3.Connection, token: str):
    """The people, the draw and the language behind a mail link, or None if the link is not ours.

    Participants that no longer exist are dropped rather than fatal: a relative removed from the roster
    after the mail was sent simply stops being part of the switch. An empty list is treated like a bad
    link, because there is nothing left to change.
    """
    claim = read_unsubscribe_token(conn, token)
    if claim is None:
        return None
    marks = ", ".join("?" * len(claim["participant_ids"]))
    rows = conn.execute(f"SELECT id, name FROM participants WHERE id IN ({marks}) ORDER BY id",
                        tuple(claim["participant_ids"])).fetchall()
    if not rows:
        return None
    config_row = _load_config(conn, claim["draw_id"])
    return {"claim": claim, "people": rows, "language": config_row["email_language"]}


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #


class LoginRequest(BaseModel):
    password: str = Field(max_length=256)


class ConfigUpdate(BaseModel):
    event_title: Optional[str] = Field(default=None, max_length=MAX_EVENT_TITLE)
    budget_note: Optional[str] = Field(default=None, max_length=MAX_BUDGET_NOTE)
    adult_draws_adult: Optional[int] = Field(default=None, le=MAX_DRAW_QUOTA)
    adult_draws_child: Optional[int] = Field(default=None, le=MAX_DRAW_QUOTA)
    child_draws_adult: Optional[int] = Field(default=None, le=MAX_DRAW_QUOTA)
    child_draws_child: Optional[int] = Field(default=None, le=MAX_DRAW_QUOTA)
    # Preference, not an axiom: when on, the solver avoids same-group picks and only uses them if no
    # draw exists otherwise. When off, groups are not consulted at all.
    avoid_same_group: Optional[bool] = None
    # One language for the whole event, not per participant: at a family event the organizer picks
    # once. The Literal means the console cannot send a value the template lookup has never seen,
    # which is why there is no guard against a missing language downstream.
    email_language: Optional[Literal["fr", "en"]] = None
    # Off by default: an accidental click should not mail the whole family.
    auto_email_on_draw: Optional[bool] = None

    @field_validator("adult_draws_adult", "adult_draws_child", "child_draws_adult", "child_draws_child")
    @classmethod
    def _quota_in_range(cls, value: Optional[int]) -> Optional[int]:
        # The lower bound is checked explicitly: a bare `ge` is dropped on Optional[int].
        if value is not None and not 0 <= value <= MAX_DRAW_QUOTA:
            raise ValueError(f"must be between 0 and {MAX_DRAW_QUOTA}")
        return value


class DrawCreate(BaseModel):
    """A new draw. Rules come from the defaults and are edited on the console afterwards; what
    has to be said here is the name, because that is what the list screen is sorted and scanned by."""
    event_title: str = Field(max_length=MAX_EVENT_TITLE)
    budget_note: str = Field(default="", max_length=MAX_BUDGET_NOTE)
    # Same people, next event: the family roster is re-typed by hand otherwise. The copy takes the
    # people, never their history — fresh tokens, no viewed_at, no email_sent_at.
    copy_participants_from: Optional[int] = None

    @field_validator("event_title")
    @classmethod
    def _titled(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class ParticipantCreate(BaseModel):
    name: str = Field(max_length=MAX_NAME)
    role: Literal["ADULT", "CHILD"]
    family_group: str = Field(max_length=MAX_FAMILY_GROUP)
    group_key: str = Field(default="", max_length=MAX_GROUP_KEY)
    wishlist: str = Field(default="", max_length=MAX_WISHLIST)
    # Optional: plenty of relatives get their link the old way, on the kitchen table.
    email: str = Field(default="", max_length=MAX_EMAIL)

    @field_validator("name", "family_group")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("group_key")
    @classmethod
    def _strip_group(cls, value: str) -> str:
        # Blank on purpose: a participant with no group is in no group, so the same-group preference
        # never binds for them. This one is deliberately NOT _not_blank.
        return value.strip()

    @field_validator("email")
    @classmethod
    def _clean_email(cls, value: str) -> str:
        return _clean_email_value(value)


class ParticipantUpdate(BaseModel):
    """Edit a roster row. Every field is optional; omitted fields keep their value.

    While the draw is locked only `email` is accepted — see update_participant.
    """
    name: Optional[str] = Field(default=None, max_length=MAX_NAME)
    role: Optional[Literal["ADULT", "CHILD"]] = None
    family_group: Optional[str] = Field(default=None, max_length=MAX_FAMILY_GROUP)
    group_key: Optional[str] = Field(default=None, max_length=MAX_GROUP_KEY)
    email: Optional[str] = Field(default=None, max_length=MAX_EMAIL)

    @field_validator("name", "family_group")
    @classmethod
    def _not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("group_key")
    @classmethod
    def _strip_group(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else value.strip()

    @field_validator("email")
    @classmethod
    def _clean_email(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _clean_email_value(value)


class WishlistUpdate(BaseModel):
    wishlist: str = Field(max_length=MAX_WISHLIST)


class NoteUpdate(BaseModel):
    """One gift giver's note about one of their picks.

    `to` is the note handle the participant payload carried on that pick — never a participant id,
    because the participant API has never handed out ids and there is no reason to start. Its shape is
    not validated on purpose: it is used only as a bound parameter in a lookup that also names the
    caller, so a wrong or borrowed handle answers 404 the same way a typo would, and inventing a
    pattern for it would mean legacy backfilled handles (plain hex, see MIGRATIONS) failing their own
    feature after an upgrade.

    Empty `text` is not "a blank note": it clears the note, which is what a relative pressing
    "Effacer" means. It has no default on purpose — a client that forgets the field must not be able
    to erase somebody's note by accident, so "clear" has to be said out loud.
    """
    to: str = Field(min_length=1, max_length=64)
    text: str = Field(max_length=MAX_NOTE)

    @field_validator("to", "text")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        return value.strip()


class EmailPreviewRequest(BaseModel):
    """Sample-render the template. There is deliberately no participant field: the preview is
    meant to be screenshot-able, and real names should not end up in one. `links` picks the
    template — one link, or the household mail that carries several people's links in one mail."""
    language: Optional[Literal["fr", "en"]] = None
    # `note` is not a state of the draw: it is the fourth mail this app can put in an envelope, the one
    # it sends by itself when a co-giver writes a note. It is previewable for the same reason the
    # others are — the organizer should see what lands in a relative's inbox before a relative does.
    state: Literal["pending", "ready", "reminder", "note", "wishlist"] = "ready"
    links: int = Field(default=1, ge=1, le=len(PREVIEW_NAMES))


# --------------------------------------------------------------------------- #
# App, middleware, auth plumbing
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    start_update_mail_worker()
    if using_default_password():
        audit("warning", message="ADMIN_PASSWORD is unset, blank, or the default 'admin'. Set a real "
                                 "password before sharing links; while it is blank the organizer "
                                 "console refuses every login")
    yield
    stop_update_mail_worker()


# No docs UI and no schema route: `/docs`, `/redoc` and `/openapi.json` are all unanswered, so the
# API surface is not something a visitor can enumerate. Nothing in this repository reads the schema —
# the SPA calls the endpoints by hand and the tests call the functions directly.
app = FastAPI(title="Family Gift Exchange", version=__version__, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    response = await call_next(request)
    headers = SECURITY_HEADERS
    if request.url.path.startswith("/static/"):
        # `/static` is the only thing on this server another origin has to be able to load: an email
        # client fetching the art (Apple Mail and friends fetch it directly; Gmail re-serves it from
        # its own proxy), and the social-image crawler that reads /static/og-image.png. With
        # `same-origin` those loads are blocked in the browser (`ERR_BLOCKED_BY_RESPONSE.
        # NotSameOrigin`) and the mail shows a broken-image icon. Nothing personal lives in /static —
        # the participant's data only ever comes from the API — so the art is explicitly shareable.
        # No Cache-Control here on purpose: StaticFiles' ETag/Last-Modified already give the right
        # revalidation window, and a max-age would pin stale art across a redeploy.
        headers = {**SECURITY_HEADERS, "Cross-Origin-Resource-Policy": "cross-origin"}
    for header, value in headers.items():
        response.headers.setdefault(header, value)
    return response


# The one route whose body is a photo rather than a form field. It is skipped here, not raised out of
# MAX_BODY_BYTES: every other endpoint keeps its 16 kB ceiling, and this one gets its own
# (MAX_IMAGE_BODY_BYTES), enforced while the bytes arrive — see `read_body_capped`.
WISHLIST_IMAGE_ROUTE_RE = re.compile(r"^/api/draw/[^/]+/images$")


@app.middleware("http")
async def size_middleware(request: Request, call_next):
    uploads_image = (request.method == "POST"
                     and WISHLIST_IMAGE_ROUTE_RE.match(request.url.path) is not None)
    ceiling = MAX_IMAGE_BODY_BYTES if uploads_image else MAX_BODY_BYTES
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > ceiling:
        return json_error({"detail": TOO_LARGE}, 413, CLOSE_CONNECTION)
    # A photo upload is deliberately **not** read here. `request.body()` buffers the whole thing before
    # anything compares its length, which is exactly the cost the ceiling exists to avoid: measured on
    # this code, one 40 MB chunked POST to that route took the process from 47 MB to 89 MB of RSS before
    # it answered 413, and the allocator kept the memory. That route streams its own body and stops at
    # the ceiling (see `image_upload_body`, and the ordering test that keeps the route's rate limiter in
    # front of it); every other route's body is small enough that buffering 16 kB is the simple, honest
    # thing to do.
    if not uploads_image and request.method in {"POST", "PUT", "PATCH"}:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return json_error({"detail": TOO_LARGE}, 413, CLOSE_CONNECTION)
    return await call_next(request)


@app.middleware("http")
async def access_log_middleware(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    if request.url.path.startswith("/api"):
        audit(
            "request",
            ip=client_ip(request),
            method=request.method,
            path=redacted_path(request),
            status=response.status_code,
            ms=round((time.perf_counter() - started) * 1000, 1),
        )
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    audit("server_error", ip=client_ip(request), path=redacted_path(request), error=type(exc).__name__)
    return json_error({"detail": "Internal server error"}, 500)


def _config_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "event_title": row["event_title"],
        "adult_draws_adult": row["adult_draws_adult"],
        "adult_draws_child": row["adult_draws_child"],
        "child_draws_adult": row["child_draws_adult"],
        "child_draws_child": row["child_draws_child"],
        "budget_note": row["budget_note"],
        "avoid_same_group": row["avoid_same_group"],
        "email_language": row["email_language"],
        "auto_email_on_draw": row["auto_email_on_draw"],
        "is_locked": row["is_locked"],
        # When this draw was opened and when it was drawn. The console shows both, and the list
        # screen sorts by them; `drawn_at` is NULL for a draw that was locked before the column
        # existed, which the UI renders as "verrouillé" with no date rather than an invented one.
        "created_at": row["created_at"],
        "drawn_at": row["drawn_at"],
    }


# One projection for every admin-facing participant read (state, create, update). Three copies of
# the column list is how group_key nearly drifted when it was added.
#
# `image_count` is a scalar subquery rather than a second round trip: the console shows it as a chip,
# and the roster is read on every poll of the console screen. It counts, and never names or serves, a
# photo — that stays on the token routes, so the organizer's blindness about pairings is untouched.
PARTICIPANT_COLUMNS = ("id, name, role, family_group, group_key, wishlist, email, token, "
                       "viewed_at, email_sent_at, "
                       "(SELECT COUNT(*) FROM wishlist_images wi WHERE wi.participant_id = "
                       "participants.id) AS image_count")


def _participant_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "role": row["role"],
        "family_group": row["family_group"],
        "group_key": row["group_key"],
        "wishlist": row["wishlist"],
        "email": row["email"],
        "token": row["token"],
        "viewed_at": row["viewed_at"],
        "email_sent_at": row["email_sent_at"],
        "image_count": row["image_count"],
    }


def _draw_row(conn: sqlite3.Connection, draw_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM draws WHERE id = ?", (draw_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=DRAW_NOT_FOUND)
    return row


def select_draw_id(conn: sqlite3.Connection, requested: int | None) -> int:
    """Which draw an admin call acts on.

    An omitted `draw_id` means "the only draw there is" — the shape every deployment had before
    there was more than one, so an old client and the whole existing test suite keep working.
    Once a second draw exists, asking stops being optional: guessing which family event a click
    referred to is exactly the ambiguity that ends with relatives mailed from the wrong draw.
    """
    if requested is not None:
        _draw_row(conn, requested)
        return requested
    rows = conn.execute("SELECT id FROM draws ORDER BY id").fetchall()
    if len(rows) == 1:
        return rows[0]["id"]
    raise HTTPException(status_code=400, detail=DRAW_NONE if not rows else DRAW_ID_REQUIRED)


def _load_config(conn: sqlite3.Connection, draw_id: int | None = None) -> sqlite3.Row:
    """The rules of one draw. `draw_id=None` follows select_draw_id's single-draw rule."""
    return _draw_row(conn, select_draw_id(conn, draw_id))


def _reject_if_locked(row: sqlite3.Row) -> None:
    if row["is_locked"]:
        raise HTTPException(status_code=400, detail=LOCKED_MSG)


def _participant_row(conn: sqlite3.Connection, participant_id: int,
                     draw_id: int | None) -> sqlite3.Row:
    """A participant, but only if it belongs to the draw being acted on.

    Participant ids are global, so without this a console pointed at one draw could edit, mail or
    delete a person from another one by id. The roster already reads through a `draw_id` filter;
    this closes the same hole on the write paths.
    """
    row = conn.execute(
        f"SELECT {PARTICIPANT_COLUMNS} FROM participants WHERE id = ? AND draw_id = ?",
        (participant_id, select_draw_id(conn, draw_id)),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Participant not found")
    return row


@contextmanager
def draw_transaction(conn: sqlite3.Connection):
    """One serialised write against the draw tables.

    `_draw_lock` stops two organizers interleaving a re-draw and a reset, and BEGIN IMMEDIATE takes
    the SQLite write lock up front so the statements inside cannot read each other's half-written
    roster. The rollback on the way out is what lets the three call sites read as straight-line code
    instead of each carrying its own try/except.
    """
    with _draw_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _clear_draw_results(conn: sqlite3.Connection, draw_id: int) -> int:
    """Delete one draw's pairings, and the coordination notes written about them.

    `assignments` has no draw_id column — a pairing hangs off two participant ids — so the scope is a
    subquery, and it is not cosmetic: re-drawing the office exchange must not erase the family's
    results, and a reset on one draw must not clear another one's delivery stamps.

    The notes go with the pairings on purpose, and it is a privacy call rather than tidy-ups: every
    note is "here is what I am buying for this person", and the only people it was ever written for
    are the co-givers of a draw that no longer exists. Keeping them through a reset would also break
    the handle — the new pairings carry fresh note keys, so the old notes would be attached to nobody.

    No transaction of its own: all three callers already hold one, and a nested BEGIN in SQLite is an
    error, not a no-op.
    """
    conn.execute(
        "DELETE FROM notes WHERE author_id IN (SELECT id FROM participants WHERE draw_id = ?) "
        "OR receiver_id IN (SELECT id FROM participants WHERE draw_id = ?)",
        (draw_id, draw_id),
    )
    return conn.execute(
        "DELETE FROM assignments WHERE giver_id IN "
        "(SELECT id FROM participants WHERE draw_id = ?) "
        "OR receiver_id IN (SELECT id FROM participants WHERE draw_id = ?)",
        (draw_id, draw_id),
    ).rowcount


def _update_columns(conn: sqlite3.Connection, table: str, row_id: int, values: dict[str, Any],
                    *, draw_id: int | None = None) -> None:
    """`UPDATE <table> SET col = ? … WHERE id = ?` for a caller-vetted set of columns.

    Column names go into the SQL text, never the values, so the safety of the f-string lives entirely
    in the caller's whitelist — which is why both admin writers pass a dict built from a constant
    list rather than from whatever keys the payload happened to carry. `draw_id` restates the scope
    the caller already checked: participant ids are global, and a write that names the draw it belongs
    to cannot be talked into touching another one.
    """
    clauses = ", ".join(f"{column} = ?" for column in values)
    where, params = "id = ?", [*values.values(), row_id]
    if draw_id is not None:
        where += " AND draw_id = ?"
        params.append(draw_id)
    conn.execute(f"UPDATE {table} SET {clauses} WHERE {where}", params)


# --------------------------------------------------------------------------- #
# Admin endpoints
# --------------------------------------------------------------------------- #


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/limits", dependencies=[Depends(enforce_api_limit)])
def limits() -> dict[str, Any]:
    """Server-side limits the frontend mirrors, so validation can't drift apart."""
    return {
        "name": MAX_NAME,
        "family_group": MAX_FAMILY_GROUP,
        "group_key": MAX_GROUP_KEY,
        "wishlist": MAX_WISHLIST,
        "note": MAX_NOTE,
        # The photo limits the upload widget needs: how many, how big, and which formats. The pixel
        # ceilings are deliberately not here — they are a wall for hostile files, not a number a
        # relative can meaningfully act on, and the upload's own error message names it when hit.
        "max_images": MAX_IMAGES,
        "max_image_bytes": MAX_IMAGE_BYTES,
        "max_pixels": MAX_IMAGE_PIXELS,
        "max_side": MAX_IMAGE_SIDE,
        "image_types": sorted(DIMENSION_READERS),
        "email": MAX_EMAIL,
        "event_title": MAX_EVENT_TITLE,
        "budget_note": MAX_BUDGET_NOTE,
        "max_quota": MAX_DRAW_QUOTA,
        "default_password": using_default_password(),
    }


@app.post("/api/admin/login", dependencies=[Depends(enforce_api_limit)])
def login(payload: LoginRequest, request: Request) -> dict[str, Any]:
    ip = client_ip(request)
    allowed, retry = LIMITER.hit("login", ip, LOGIN_LIMIT)
    if not allowed:
        audit("login_rate_limited", ip=ip)
        raise _too_many(retry)

    password = admin_password()
    if not password:
        audit("login_refused_unconfigured", ip=ip)
        raise HTTPException(status_code=503, detail="ADMIN_PASSWORD is not configured on the server")

    if not hmac.compare_digest(payload.password, password):
        attempts = LIMITER.count("login", ip)
        if LOGIN_LOCKOUT_THRESHOLD > 0 and attempts >= LOGIN_LOCKOUT_THRESHOLD:
            LIMITER.block("login", ip, LOGIN_LOCKOUT_SECONDS)
            audit("login_lockout", ip=ip, seconds=LOGIN_LOCKOUT_SECONDS)
            raise _too_many(LOGIN_LOCKOUT_SECONDS)
        audit("login_failed", ip=ip)
        raise HTTPException(status_code=401, detail="Unauthorized")

    LIMITER.reset("login", ip)
    token, ttl = issue_session()
    audit("login_ok", ip=ip, session_ttl=ttl)
    return {"status": "OK", "token": token, "expires_in": ttl}


@app.post("/api/admin/logout", dependencies=[Depends(enforce_api_limit)])
def logout(request: Request, _: None = Depends(require_admin)) -> dict[str, str]:
    revoke_session(current_bearer(request))
    audit("logout", ip=client_ip(request))
    return {"status": "OK"}


@app.get("/api/admin/state", dependencies=[Depends(enforce_api_limit)])
def admin_state(
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """One draw: its rules + its roster.

    The organizer stays blind: this reads no pairing. The one contact with the `assignments` table is
    a single COUNT of same-group pairs, which says "N gifts crossed a group" and cannot name a single
    one of them. That number is what lets the console admit a relaxed draw instead of hiding it.
    """
    target = select_draw_id(conn, draw_id)
    participants = _all_participants(conn, target)
    # A COUNT, never a pairing — and only while the preference is on. The number answers "how far did
    # the rule have to bend", which has no meaning when the rule was switched off on purpose: counting
    # same-group pairs then would report a relaxation that was never forced. Scoped to this draw, so
    # a second family's pairings cannot tint this one's numbers.
    config = _config_dict(_load_config(conn, target))
    crossed = 0
    if config["avoid_same_group"]:
        crossed = conn.execute(
            "SELECT COUNT(*) FROM assignments a "
            "JOIN participants g ON g.id = a.giver_id "
            "JOIN participants r ON r.id = a.receiver_id "
            "WHERE g.draw_id = ? AND r.draw_id = ? "
            "AND g.group_key <> '' AND lower(trim(g.group_key)) = lower(trim(r.group_key))",
            (target, target),
        ).fetchone()[0]
    config["same_group_crossings"] = crossed
    # The console needs to know whether emailing is even possible before offering the buttons —
    # a deployment without RESEND_API_KEY shows a clear "not configured" note instead of twelve
    # buttons that all fail.
    return {"config": config, "participants": participants, "email_enabled": email_enabled()}


@app.get("/api/admin/draws", dependencies=[Depends(enforce_api_limit)])
def list_draws(
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Every draw with the counts the list screen needs — never a pairing.

    The status line is what an organizer scans: has this one been drawn, how many people are in it,
    how many have opened their link, how many have been mailed. No pairing is read here at all — the
    locked flag is what answers "is there a result yet".
    """
    rows = conn.execute(
        "SELECT id, event_title, is_locked, created_at, drawn_at FROM draws ORDER BY id"
    ).fetchall()
    counts = {
        row["draw_id"]: row
        for row in conn.execute(
            "SELECT draw_id, COUNT(*) AS people, "
            "SUM(CASE WHEN viewed_at IS NOT NULL THEN 1 ELSE 0 END) AS opened, "
            "SUM(CASE WHEN email_sent_at IS NOT NULL THEN 1 ELSE 0 END) AS mailed "
            "FROM participants GROUP BY draw_id"
        )
    }
    draws = []
    for draw in rows:
        tally = counts.get(draw["id"])
        draws.append({
            "id": draw["id"],
            "event_title": draw["event_title"],
            "is_locked": draw["is_locked"],
            "created_at": draw["created_at"],
            "drawn_at": draw["drawn_at"],
            "participants": tally["people"] if tally else 0,
            "opened": tally["opened"] if tally else 0,
            "mailed": tally["mailed"] if tally else 0,
        })
    return {"draws": draws, "email_enabled": email_enabled()}


@app.post("/api/admin/draws", status_code=201, dependencies=[Depends(enforce_api_limit)])
def create_draw(
    payload: DrawCreate,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Open a new draw. Existing draws are untouched — that is the whole point of the screen.

    `copy_participants_from` re-seeds the roster for the next event. It copies the *people*: the new
    rows get brand new tokens and no `viewed_at` / `email_sent_at`, because a link that already went
    out to last year's pairing must not silently become this year's credential. Two draws sharing a
    token would also break the one property the participant URL relies on: whoever holds a token
    holds exactly one draw. The same reasoning keeps the coordination notes out of the copy: they are
    new rows with new ids, so nothing points at them, and last year's "le livre de cuisine est pris"
    is not this year's conversation. That is a consequence of how the rows are written, so
    tests/test_notes.py pins it rather than trusting it.
    """
    created = conn.execute(
        "INSERT INTO draws (event_title, budget_note, created_at) VALUES (?, ?, ?)",
        (payload.event_title.strip(), payload.budget_note, utc_now()),
    )
    new_id = created.lastrowid
    copied = 0
    if payload.copy_participants_from is not None:
        source = _draw_row(conn, payload.copy_participants_from)
        # The person comes along; their photos deliberately do not. A wishlist of text is a list that
        # is still true next December, while a photo is of a specific thing in a specific year, and
        # copying megabytes per event would double the database every time the organizer presses the
        # button. The text they re-use is here; the pictures are re-added by whoever still wants them.
        people = conn.execute(
            "SELECT name, role, family_group, group_key, wishlist, email FROM participants "
            "WHERE draw_id = ? ORDER BY id",
            (source["id"],),
        ).fetchall()
        conn.executemany(
            "INSERT INTO participants (draw_id, name, role, family_group, group_key, wishlist, "
            "email, token) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(new_id, person["name"], person["role"], person["family_group"], person["group_key"],
              person["wishlist"], person["email"], str(uuid.uuid4())) for person in people],
        )
        copied = len(people)
    audit("draw_created", ip=client_ip(request), draw_id=new_id, copied_participants=copied)
    return {"status": "OK", "draw": _config_dict(_draw_row(conn, new_id)),
            "copied_participants": copied}


@app.delete("/api/admin/draws/{draw_id}", dependencies=[Depends(enforce_api_limit)])
def delete_draw(
    draw_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Delete a draw, its roster and its pairings. Locked draws are refused, not forced.

    A locked draw is a result: relatives hold links that reveal it. Deleting it should not be one
    mis-click away from unlinking them, so the sequence is reset (which clears the pairings and the
    delivery stamps and says so out loud) and then delete. The cascade is written out rather than
    left to the FK because a database migrated from the single-draw schema has no FK on
    `participants.draw_id` — SQLite cannot add one to an existing table.
    """
    row = _draw_row(conn, draw_id)
    _reject_if_locked(row)
    with draw_transaction(conn):
        _clear_draw_results(conn, draw_id)
        # The photos go with the people. Like the pairings and the notes, they were written for this
        # event and nobody else can read them; unlike those two, they are also the bulk of what this
        # database stores, so leaving them behind would be a slow leak of bytes with no rows to find.
        conn.execute("DELETE FROM wishlist_images WHERE participant_id IN "
                     "(SELECT id FROM participants WHERE draw_id = ?)", (draw_id,))
        gone = conn.execute("DELETE FROM participants WHERE draw_id = ?", (draw_id,)).rowcount
        conn.execute("DELETE FROM draws WHERE id = ?", (draw_id,))
    audit("draw_deleted", ip=client_ip(request), draw_id=draw_id, participants_removed=gone)
    return {"status": "OK", "deleted": draw_id, "participants_removed": gone}


@app.put("/api/admin/config", dependencies=[Depends(enforce_api_limit)])
def update_config(
    payload: ConfigUpdate,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    target = select_draw_id(conn, draw_id)
    config_row = _load_config(conn, target)
    updates = {key: value for key, value in payload.model_dump(exclude_unset=True).items()
               if key in EDITABLE_CONFIG_FIELDS and value is not None}
    if config_row["is_locked"] and set(updates) - LOCKED_EDITABLE_CONFIG_FIELDS:
        raise HTTPException(status_code=400, detail=LOCKED_MSG)
    if updates:
        _update_columns(conn, "draws", target, updates)
    audit("config_updated", ip=client_ip(request), draw_id=target, fields=sorted(updates))
    return {"status": "OK", "config": _config_dict(_load_config(conn, target))}


@app.post("/api/admin/participants", status_code=201, dependencies=[Depends(enforce_api_limit)])
def add_participant(
    payload: ParticipantCreate,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    target = select_draw_id(conn, draw_id)
    _reject_if_locked(_load_config(conn, target))
    cursor = conn.execute(
        "INSERT INTO participants (draw_id, name, role, family_group, group_key, wishlist, email, "
        "token) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            target,
            payload.name,
            payload.role,
            payload.family_group,
            payload.group_key,
            payload.wishlist,
            payload.email,
            str(uuid.uuid4()),
        ),
    )
    row = conn.execute(
        f"SELECT {PARTICIPANT_COLUMNS} FROM participants WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return {"status": "OK", "participant": _participant_dict(row)}


@app.put("/api/admin/participants/{participant_id}", dependencies=[Depends(enforce_api_limit)])
def update_participant(
    participant_id: int,
    payload: ParticipantUpdate,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Fix a roster row without delete-and-recreate — which would burn the participant's token.

    The locked case is the one this endpoint exists for: the draw has run, an email comes back
    wrong, and the address is the only thing that can still be fixed. Changing name/role/group
    while locked would rewrite what an existing pairing means, so those stay locked too, with
    LOCKED_MSG the UI already explains. Editing an email clears email_sent_at: a correction means
    the old send went somewhere else.
    """
    target = select_draw_id(conn, draw_id)
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    # `group_key` may be cleared deliberately; name/role/family_group cannot, see ParticipantUpdate.
    if _load_config(conn, target)["is_locked"] and set(updates) - {"email"}:
        raise HTTPException(status_code=400, detail=LOCKED_MSG)
    if not updates:
        raise HTTPException(status_code=422, detail="No fields to update")

    existed = _participant_row(conn, participant_id, target)
    if "email" in updates and updates["email"] != (existed["email"] or ""):
        updates["email_sent_at"] = None      # a correction means the old send went elsewhere
    _update_columns(conn, "participants", participant_id, updates, draw_id=target)
    audit("participant_updated", ip=client_ip(request), participant_id=participant_id,
          draw_id=target, fields=sorted(updates))
    row = _participant_row(conn, participant_id, target)
    return {"status": "OK", "participant": _participant_dict(row)}


@app.delete("/api/admin/participants/{participant_id}", dependencies=[Depends(enforce_api_limit)])
def delete_participant(
    participant_id: int,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    target = select_draw_id(conn, draw_id)
    _reject_if_locked(_load_config(conn, target))
    _participant_row(conn, participant_id, target)
    # Written out rather than left to the FK, for the same reason delete_draw writes its cascade out:
    # a photo is the heaviest thing that can hang off a person, and "the row is gone but the megabytes
    # are not" is the one leak an admin delete must not have.
    conn.execute("DELETE FROM wishlist_images WHERE participant_id = ?", (participant_id,))
    cursor = conn.execute("DELETE FROM participants WHERE id = ? AND draw_id = ?",
                          (participant_id, target))
    audit("participant_deleted", ip=client_ip(request), participant_id=participant_id,
          draw_id=target)
    return {"status": "OK", "deleted": participant_id}


@app.post("/api/admin/draw", dependencies=[Depends(enforce_api_limit)])
def run_draw(
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    target = select_draw_id(conn, draw_id)
    config_row = _load_config(conn, target)
    if config_row["is_locked"]:
        raise HTTPException(status_code=409, detail=ALREADY_LOCKED)
    participants = [
        {"id": row["id"], "role": row["role"], "group_key": row["group_key"]}
        for row in conn.execute(
            "SELECT id, role, group_key FROM participants WHERE draw_id = ? ORDER BY id", (target,))
    ]
    if not participants:
        raise HTTPException(status_code=400, detail=NO_PARTICIPANTS)

    # Matching runs before any write, so a rejected draw cannot corrupt state.
    pairs, crossed = generate_draw(_config_dict(config_row), participants)

    with draw_transaction(conn):
        _clear_draw_results(conn, target)
        # A note handle per pairing: uuid4 like every other token here, so a note key is redacted by
        # `redacted_path` if it ever shows up in a path, and it cannot be guessed.
        conn.executemany(
            "INSERT INTO assignments (giver_id, receiver_id, note_key) VALUES (?, ?, ?)",
            [(giver, receiver, str(uuid.uuid4())) for giver, receiver in pairs],
        )
        conn.execute("UPDATE draws SET is_locked = 1, drawn_at = ? WHERE id = ?", (utc_now(), target))
    audit("draw_locked", ip=client_ip(request), draw_id=target, assignments=len(pairs),
          same_group_crossings=crossed)

    # Opt-in auto-delivery (the config checkbox). It runs strictly after the lock committed: a
    # slow or dead Resend can never leave a half-drawn event, and a failed send never undoes the
    # draw. Only the people who gave an address are mailed; the report names the ones the send
    # refused, and the rest are the organizer's to hand out in person.
    emailed = None
    if config_row["auto_email_on_draw"]:
        # Re-read the row. The mail's copy is chosen by `send_link_emails`'s default state, read from
        # `config_row["is_locked"]`, and the row in hand was read at the top of this endpoint, *before*
        # the lock above — so it still says 0, and every link mailed by "draw and send" introduced
        # itself as "Le tirage n'a pas encore été fait" while its own link opened straight onto the
        # reveal. The object looks freshly named and every other column in it is still current, which
        # is what makes the trap. The manual send paths never had it: they call `_load_config` at
        # send time.
        config_row = _load_config(conn, target)
        base_url = mail_base_url(request)
        with_email = [p for p in _all_participants(conn, target) if p["email"]]
        emailed = send_link_emails(conn, with_email, config_row, base_url)
        audit("auto_email_on_draw", ip=client_ip(request), draw_id=target, sent=emailed["sent"],
              failed=emailed["failed"])

    response = {"status": "OK", "draw_id": target, "assignments_created": len(pairs),
                "same_group_crossings": crossed, "is_locked": 1}
    if emailed is not None:
        response["emails"] = emailed
    return response


@app.post("/api/admin/reset", dependencies=[Depends(enforce_api_limit)])
def reset_draw(
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    target = select_draw_id(conn, draw_id)
    with draw_transaction(conn):
        _clear_draw_results(conn, target)
        # Both stamps describe the current draw, not the person: a re-draw means the links reveal
        # something new AND the old mail quotes an obsolete draw. The addresses themselves survive —
        # only the "this draw went out" stamps reset.
        conn.execute("UPDATE participants SET viewed_at = NULL, email_sent_at = NULL "
                     "WHERE draw_id = ?", (target,))
        conn.execute("UPDATE draws SET is_locked = 0, drawn_at = NULL WHERE id = ?", (target,))
    audit("draw_reset", ip=client_ip(request), draw_id=target)
    return {"status": "OK"}


# --------------------------------------------------------------------------- #
# Email endpoints (admin) — send one, send all, preview the template
# --------------------------------------------------------------------------- #


def _email_budget_charge(identity: str, attempts: int) -> int:
    """Charge `attempts` sends against one limiter bucket. Returns 0, or the seconds to wait.

    One counter for every mail this server sends — the console's bulk send, the reminders, the note
    notifications — because the family's spam filter and Resend's free tier are sized for the total,
    not per feature. What differs is *who is billed*: the organizer's client IP for a send they clicked,
    the participant who wrote a note for a mail that goes to other people's mailboxes.
    """
    for _ in range(attempts):
        allowed, retry = LIMITER.hit("email", identity, EMAIL_SEND_LIMIT)
        if not allowed:
            audit("email_rate_limited", bucket=identity)
            return retry
    return 0


def _email_rate_check(request: Request, attempts: int, bucket: Optional[str] = None) -> None:
    """Sends are the one admin action with a blast radius (twelve relatives, one mis-click),
    so they get their own budget on top of the general API limit.

    `bucket` overrides who is charged — see `_email_budget_charge`.
    """
    identity = bucket if bucket is not None else client_ip(request)
    retry = _email_budget_charge(identity, attempts)
    if retry:
        raise _too_many(retry)


def _send_rows_or_422(request: Request, conn: sqlite3.Connection, people: list[dict[str, Any]],
                      config_row: sqlite3.Row, state: str | None = None,
                      nothing: str = EMAIL_NO_ADDRESS) -> dict[str, Any]:
    # The limit counts *sends*, not people: twelve relatives at five mailboxes cost five provider
    # calls, and billing the organizer for twelve would throttle the wrong thing.
    _email_rate_check(request, max(1, len(_group_by_address(people))))
    if not people:
        # `nothing` names the real reason. The bulk send has no people because nobody has an address;
        # the reminder has no people because everybody already wrote their ideas, and sending the
        # organizer off to look for a missing address would be a wrong diagnosis.
        raise HTTPException(status_code=422, detail=nothing)
    if not email_enabled():
        raise HTTPException(status_code=503, detail=EMAIL_NOT_CONFIGURED)
    base_url = mail_base_url(request)
    if not base_url:
        raise HTTPException(status_code=503, detail=EMAIL_BAD_BASE_URL)
    return send_link_emails(conn, people, config_row, base_url, state)


def _missing_ideas(participants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The people who have written nothing about themselves.

    Whitespace counts as nothing — a stray space left in the box is not something a gift giver can
    buy. This is the rule the console's roster shows and counts, so the reminder button's number and
    the mail it sends can only agree while both use it.
    """
    return [person for person in participants if not (person["wishlist"] or "").strip()]


@app.post("/api/admin/participants/{participant_id}/email", dependencies=[Depends(enforce_api_limit)])
def email_participant_link(
    participant_id: int,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Send this person's link — as one mail per mailbox, like every other send.

    Clicking "Envoyer" on one row of a family of three at one address used to mean three mails in
    one inbox, and clicking it three times meant six. So the row sends the *household*: one mail
    carrying every link at that address in this draw, and the response names the others so the
    console can say what actually went out.

    Works locked or unlocked: before the draw the mail says "the draw has not happened yet, here is
    your link to add ideas" — the token is already theirs to keep.
    """
    target = select_draw_id(conn, draw_id)
    row = _participant_row(conn, participant_id, target)
    address = (row["email"] or "").strip().lower()
    if not address:
        raise HTTPException(status_code=422, detail=EMAIL_NO_ADDRESS)
    household = [person for person in _all_participants(conn, target)
                 if (person["email"] or "").strip().lower() == address]
    report = _send_rows_or_422(request, conn, household, _load_config(conn, target))
    outcome = next(item for item in report["results"] if item["id"] == participant_id)
    if not outcome["ok"]:
        server_side = outcome["reason"] in (EMAIL_NOT_CONFIGURED, EMAIL_BAD_BASE_URL)
        raise HTTPException(status_code=503 if server_side else 422, detail=outcome["reason"])
    return {"status": "OK", "sent": outcome, "messages": report["messages"],
            "with": [person["name"] for person in household if person["id"] != participant_id]}


@app.post("/api/admin/emails", dependencies=[Depends(enforce_api_limit)])
def email_all_links(
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Send every participant of this draw who has an address. Participants with no address are
    skipped and listed, not failed: the point is a per-row report the console can show, not one
    error that hides who got mail. Scoped by draw — "send the links" must never mean "mail every
    relative in every event this server has ever held".
    """
    target = select_draw_id(conn, draw_id)
    report = _send_rows_or_422(request, conn, _all_participants(conn, target),
                               _load_config(conn, target))
    audit("emails_bulk", ip=client_ip(request), draw_id=target, sent=report["sent"],
          failed=report["failed"])
    return {"status": "OK", **report}


@app.post("/api/admin/emails/reminder", dependencies=[Depends(enforce_api_limit)])
def email_reminders(
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Ask the people who have written no gift ideas for themselves to write some.

    A separate call rather than a filter on the bulk send because the two asks carry different words:
    "here is your link" and "nobody knows what to buy you" are different emails, and the second one is
    answered by reading the roster. Everything else is deliberately the same machinery — one mail per
    mailbox, and each mail carries the links of only the people it names, so nudging one parent never
    shows another household their link.

    What the reminder can say is small by construction: the reader's own empty wishlist and their own
    link. It names nobody else's gifts, no pairing, and no other family.
    """
    target = select_draw_id(conn, draw_id)
    missing = _missing_ideas(_all_participants(conn, target))
    report = _send_rows_or_422(request, conn, missing, _load_config(conn, target),
                               state="reminder", nothing=NO_MISSING_IDEAS)
    audit("email_reminders", ip=client_ip(request), draw_id=target, asked=len(missing),
          sent=report["sent"], failed=report["failed"])
    return {"status": "OK", "asked": len(missing), **report}


@app.post("/api/admin/emails/preview", dependencies=[Depends(enforce_api_limit)])
def email_preview(
    payload: EmailPreviewRequest,
    request: Request,
    draw_id: int | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: None = Depends(require_admin),
) -> dict[str, Any]:
    """Render the template with sample names and sample links. No participant data goes into the
    response, so the preview is safe to screenshot and cannot leak a roster. `links` chooses which
    of the two templates to show: one link, or the household mail that carries several.
    """
    config_row = _load_config(conn, draw_id)
    language = payload.language or config_row["email_language"]
    # The preview shows what a real send would contain, so it resolves its origin exactly the way a
    # send does — `PUBLIC_BASE_URL` first. Otherwise the modal shows a caller-dependent URL (a Host of
    # 127.0.0.1 while the mail itself carries the real hostname), and the preview stops being proof.
    base_url = mail_base_url(request) or KNOWN_PUBLIC_ORIGIN
    sample = "00000000-0000-0000-0000-000000000000"
    automatic = payload.state in ("note", "wishlist")
    # Both automatic mails are read by somebody else, so their sample reader is deliberately not the
    # person the mail is about: a preview that looked like the gift's own recipient reading their
    # surprise would teach the wrong lesson about who receives what.
    names = (PREVIEW_NAMES[1:1 + max(1, payload.links)] if automatic
             else PREVIEW_NAMES[:max(1, payload.links)])
    people = [{"name": name, "link": participant_link(base_url, sample)} for name in names]
    if automatic:
        french = language == "fr"
        # The footer link is signed for participant 0, a person this database has never heard of. That
        # is on purpose: the preview has no participants, and a sample link that opens the real page
        # and reports "this link is no longer valid" is the truth about a sample link — showing no
        # footer at all would hide the one part of these mails a family may need to find.
        opt_out = unsubscribe_link(conn, config_row["id"], base_url, [0], payload.state)
        text = (PREVIEW_NOTE if french else PREVIEW_NOTE_EN) if payload.state == "note" \
            else (PREVIEW_WISHLIST if french else PREVIEW_WISHLIST_EN)
        content = (build_note_email(PREVIEW_NAMES[0], text, people, config_row["event_title"],
                                    language, assets_base=base_url, opt_out=opt_out)
                   if payload.state == "note" else
                   build_wishlist_email(PREVIEW_NAMES[0], text, people, config_row["event_title"],
                                        language, assets_base=base_url, opt_out=opt_out))
    else:
        content = build_links_email(people, config_row["event_title"], language, payload.state,
                                    assets_base=base_url)
    audit("email_previewed", ip=client_ip(request), language=language, state=payload.state,
          links=len(people))
    return {"status": "OK", "language": language, "state": payload.state,
            "links": len(people), "email_enabled": email_enabled(), **content}


# --------------------------------------------------------------------------- #
# Participant (public, token-scoped) endpoints
# --------------------------------------------------------------------------- #


@app.get(UNSUBSCRIBE_PATH + "/{token}", dependencies=[Depends(enforce_api_limit)])
def unsubscribe_form(request: Request, token: str,
                     conn: sqlite3.Connection = Depends(get_db)) -> HTMLResponse:
    """The page a mail link opens: what these mails currently do for this mailbox, and how to change it.

    It only asks. Every state change lives behind the POST on this same URL, because a mail client's
    link prefetcher or a security scanner following the URL must not be able to change a family's
    settings — the one rule a token in a URL can never relax by itself.
    """
    target = _unsubscribe_target(conn, token)
    if target is None:
        return HTMLResponse(unsubscribe_page("", None, "fr", UNSUBSCRIBE_STRINGS["fr"]["bad_link"]),
                            status_code=200)
    flags = _mail_flags(conn, [person["id"] for person in target["people"]])
    return HTMLResponse(unsubscribe_page(token, flags, target["language"]))


@app.post(UNSUBSCRIBE_PATH + "/{token}", dependencies=[Depends(enforce_api_limit)])
def unsubscribe_set(request: Request, token: str, enable: int = 0,
                      conn: sqlite3.Connection = Depends(get_db)) -> HTMLResponse:
    """Switch one kind of automatic mail on or off for the mailbox that asked.

    `enable` comes from the button that was pressed, and the token says which people and which kind —
    so the page cannot be pointed at somebody else's settings, and one kind cannot be switched while the
    other is being discussed.
    """
    target = _unsubscribe_target(conn, token)
    if target is None:
        return HTMLResponse(unsubscribe_page("", None, "fr", UNSUBSCRIBE_STRINGS["fr"]["bad_link"]),
                            status_code=200)
    claim = target["claim"]
    column = "note_mail" if claim["kind"] == "note" else "wishlist_mail"
    marks = ", ".join("?" * len(claim["participant_ids"]))
    conn.execute(
        f"UPDATE participants SET {column} = ? WHERE id IN ({marks})",
        (1 if enable else 0, *claim["participant_ids"]))
    audit("update_mail_opt_out", kind=claim["kind"], draw_id=claim["draw_id"],
          participant_ids=",".join(map(str, claim["participant_ids"])), enabled=bool(enable),
          ip=client_ip(request))
    flags = _mail_flags(conn, [person["id"] for person in target["people"]])
    return HTMLResponse(unsubscribe_page(token, flags, target["language"],
                                         UNSUBSCRIBE_STRINGS[target["language"]
                                                              if target["language"]
                                                              in UNSUBSCRIBE_STRINGS
                                                              else "fr"]["note"]))


def _participant_by_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row:
    # Only what the two token routes read. `token` itself is not selected: the row was found by it,
    # and a projection that carries a credential is one leak away from being logged or serialized.
    # The two mail switches are selected because the participant's own page is where they are read and
    # set — they say nothing about anybody else's draw, which is why they are safe to carry.
    row = conn.execute(
        "SELECT id, draw_id, name, role, wishlist, viewed_at, note_mail, wishlist_mail "
        "FROM participants WHERE token = ?",
        (token,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Invalid link")
    return row


def _notes_map(conn: sqlite3.Connection, receiver_ids: list[int],
               reader_id: int) -> dict[int, list[dict[str, Any]]]:
    """Every note about these people, as a participant may see them.

    One query, keyed by receiver, so a giver with three picks pays one read instead of three. What
    comes out is deliberately two fields: the text and whether the reader wrote it. Not the author's
    name, not their id, not a timestamp — the point of the note is that a household can say "the
    gift card is mine" without that being traceable to a household, and a timestamp would let two
    co-givers work out who is who from the order the notes arrived in.
    """
    if not receiver_ids:
        return {}
    marks = ", ".join("?" * len(receiver_ids))
    grouped: dict[int, list[dict[str, Any]]] = {}
    for note in conn.execute(
            f"SELECT receiver_id, author_id, text FROM notes WHERE receiver_id IN ({marks}) "
            "ORDER BY id", receiver_ids):
        grouped.setdefault(note["receiver_id"], []).append(
            {"text": note["text"], "mine": note["author_id"] == reader_id}
        )
    return grouped


def _giver_counts(conn: sqlite3.Connection, receiver_ids: list[int]) -> dict[int, int]:
    """How many people each of these participants is a gift for.

    A count, never a list: the page has to know whether the note box is worth showing at all — one
    giver means nobody would ever read what was written there — and the family does not need to learn
    who the other households are. It is the only piece of draw structure the participant page is
    given, and a number says nothing about who pige qui.
    """
    if not receiver_ids:
        return {}
    marks = ", ".join("?" * len(receiver_ids))
    return {row["receiver_id"]: row["givers"] for row in conn.execute(
        f"SELECT receiver_id, COUNT(*) AS givers FROM assignments "
        f"WHERE receiver_id IN ({marks}) GROUP BY receiver_id", receiver_ids)}


@app.get("/api/draw/{token}", dependencies=[Depends(enforce_draw_limit)])
def get_draw(
    token: str,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    participant = _participant_by_token(conn, token)
    # The link decides which draw this is, not a server-wide "current" one: with several draws open
    # at once, the event title and the locked/unlocked state a relative sees must come from the
    # draw their token belongs to.
    config = conn.execute(
        "SELECT event_title, budget_note, is_locked FROM draws WHERE id = ?",
        (participant["draw_id"],),
    ).fetchone()

    if not config["is_locked"]:
        return {
            "status": "PENDING",
            "event_title": config["event_title"],
            "participant": {
                "name": participant["name"],
                "role": participant["role"],
                "wishlist": participant["wishlist"],
                # Photos are the person's own here: before the draw there is nobody else's to show.
                "images": _image_list(conn, participant["id"]),
                # The two automatic mails, as this person's own switches. They are here even before the
                # draw so the settings panel is one panel and not a surprise that appears at draw time.
                "mail": _mail_flags(conn, [participant["id"]]),
            },
        }

    first_view = participant["viewed_at"] is None
    if first_view:
        conn.execute(
            "UPDATE participants SET viewed_at = ? WHERE id = ?",
            (utc_now(), participant["id"]),
        )
        audit("link_opened", participant_id=participant["id"])

    rows = conn.execute(
        "SELECT p.id AS receiver_id, p.name, p.role, p.wishlist, a.note_key FROM assignments a "
        "JOIN participants p ON p.id = a.receiver_id "
        "WHERE a.giver_id = ? ORDER BY p.id",
        (participant["id"],),
    ).fetchall()
    receiver_ids = [row["receiver_id"] for row in rows]
    notes = _notes_map(conn, receiver_ids, participant["id"])
    # Who else is giving to each of my picks — see _giver_counts for why that is a number.
    givers = _giver_counts(conn, receiver_ids)
    # Each pick's photos, in the same one-query shape as the notes. Ids and content types only; the
    # bytes come from the image route, which applies this same token to decide what may be read.
    images = _images_map(conn, receiver_ids)
    return {
        "status": "READY",
        "event_title": config["event_title"],
        "budget_note": config["budget_note"],
        "participant": {
            "name": participant["name"],
            "role": participant["role"],
            "wishlist": participant["wishlist"],
            "images": _image_list(conn, participant["id"]),
            "mail": _mail_flags(conn, [participant["id"]]),
        },
        "assignments": [
            {
                "name": row["name"],
                "role": row["role"],
                "wishlist": row["wishlist"],
                # The handle this pick's note is written against. Not an id, and not a credential:
                # save_note resolves it only among the caller's own pairings.
                "note_key": row["note_key"],
                "co_givers": givers.get(row["receiver_id"], 1),
                "notes": notes.get(row["receiver_id"], []),
                "images": images.get(row["receiver_id"], []),
            }
            for row in rows
        ],
    }


class MailPreferences(BaseModel):
    """The two automatic mails, as one person's own inbox switches."""
    note: bool
    wishlist: bool


@app.put("/api/draw/{token}/mail", dependencies=[Depends(enforce_draw_limit)])
def set_mail_preferences(
    token: str,
    payload: MailPreferences,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Which automatic mails this person wants. Nothing else on the page depends on this.

    The same switches exist at the bottom of the mails themselves, and this route is where they are
    turned back on: a link in an inbox is the only way to stop a mail, so it should not be the only way
    to start one again either.
    """
    participant = _participant_by_token(conn, token)
    conn.execute("UPDATE participants SET note_mail = ?, wishlist_mail = ? WHERE id = ?",
                 (1 if payload.note else 0, 1 if payload.wishlist else 0, participant["id"]))
    audit("mail_preferences", ip=client_ip(request), participant_id=participant["id"],
          draw_id=participant["draw_id"], note=payload.note, wishlist=payload.wishlist)
    return {"status": "OK", "mail": _mail_flags(conn, [participant["id"]])}


@app.put("/api/draw/{token}/note", dependencies=[Depends(enforce_draw_limit)])
def save_note(
    token: str,
    payload: NoteUpdate,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Write (or clear) this participant's one note about one of their picks.

    Three checks, in this order, and each one is a different mistake:

    * the draw has to have run — a note is "what I am buying for the person I got", and before the
      draw there is no person they got;
    * the handle has to resolve through *this* participant's pairing, which is what stops a note being
      written about anybody in the family, and stops one cousin submitting another cousin's handle:
      the handle is looked up with `giver_id = me` in the WHERE clause, so a key from someone else's
      card is simply not found;
    * an empty text deletes the note rather than leaving a blank line on a relative's card.

    The response is the note list for that person, so the page can repaint without a round trip. The
    other households see it on their next load *and* get one email each about it, whenever this write
    actually changed something: a note sitting on a card is worth nothing to the relative already in
    the store with three wishlists open on their phone, and that is exactly who has to be told the
    cookbook is taken. The mail quotes the sentence and says Anonymous, and nothing about the author is
    ever returned or mailed, so this endpoint cannot be used to ask "did Mario write something?" — the
    answer is always the same anonymous list.
    """
    participant = _participant_by_token(conn, token)
    if not conn.execute("SELECT is_locked FROM draws WHERE id = ?",
                        (participant["draw_id"],)).fetchone()["is_locked"]:
        raise HTTPException(status_code=409, detail=NOTE_TOO_EARLY)

    picked = conn.execute(
        "SELECT receiver_id FROM assignments WHERE note_key = ? AND giver_id = ?",
        (payload.to, participant["id"]),
    ).fetchone()
    if picked is None:
        raise HTTPException(status_code=404, detail=NOTE_NOT_A_PICK)

    receiver_id = picked["receiver_id"]
    # The note this write is about to replace, read once before it is replaced: a mail is planned only
    # for a note that *changed*. A relative who opens the box, finds their own sentence still there and
    # presses "Enregistrer" again has told the other households nothing.
    previous = conn.execute("SELECT text FROM notes WHERE author_id = ? AND receiver_id = ?",
                            (participant["id"], receiver_id)).fetchone()

    if payload.text:
        conn.execute(
            "INSERT INTO notes (author_id, receiver_id, text, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(author_id, receiver_id) DO UPDATE SET text = excluded.text, "
            "updated_at = excluded.updated_at",
            (participant["id"], receiver_id, payload.text, utc_now()),
        )
    else:
        conn.execute("DELETE FROM notes WHERE author_id = ? AND receiver_id = ?",
                     (participant["id"], receiver_id))
    # The mail is *scheduled*, not sent — see `schedule_update_mail`. The note box saves itself on every
    # pause in the typing, so sending here would mail the family once per thought; the window also means
    # the sentence that arrives is the one the relative settled on. The note's text never reaches the
    # log (it is family conversation), but the time it is due at does, because that is what answers
    # "why has nobody received it yet".
    due_at = ""
    if payload.text and (previous is None or previous["text"] != payload.text):
        due_at = schedule_update_mail(conn, "note", participant["id"], receiver_id)
    audit("note_saved", ip=client_ip(request), participant_id=participant["id"],
          draw_id=participant["draw_id"], cleared=not payload.text, notify_at=due_at or None)
    return {"status": "OK",
            "notes": _notes_map(conn, [receiver_id], participant["id"]).get(receiver_id, [])}


@app.put("/api/draw/{token}/wishlist", dependencies=[Depends(enforce_draw_limit)])
def update_wishlist(
    token: str,
    payload: WishlistUpdate,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    participant = _participant_by_token(conn, token)
    previous = conn.execute("SELECT wishlist FROM participants WHERE id = ?",
                            (participant["id"],)).fetchone()["wishlist"]
    conn.execute(
        "UPDATE participants SET wishlist = ? WHERE id = ?",
        (payload.wishlist, participant["id"]),
    )
    # The same waiting rules as a note, for the same reason: this field saves itself while the person
    # is still typing, and the households shopping from the list need the version they can use, not a
    # mail per keystroke pause. Only a real change schedules anything, and an emptied list schedules
    # nothing — a list that disappeared tells the givers nothing to buy.
    due_at = ""
    if payload.wishlist.strip() and payload.wishlist != previous:
        due_at = schedule_update_mail(conn, "wishlist", participant["id"], participant["id"])
    audit("wishlist_saved", participant_id=participant["id"], draw_id=participant["draw_id"],
          cleared=not payload.wishlist.strip(), notify_at=due_at or None)
    return {"status": "OK", "wishlist": payload.wishlist}


# --------------------------------------------------------------------------- #
# Wishlist photos (public, token-scoped)
# --------------------------------------------------------------------------- #
#
# Three routes, one rule: an image belongs to the person whose link uploaded it, and that is the only
# key the reads and deletes are matched with. There is no admin route for the bytes on purpose — the
# console's contract is that it reads the roster and never the pairings, and a gallery endpoint opened
# by password is one credential away from a photo album of people who never agreed to show one.
#
# The bytes are served through their own URL instead of inlined as base64 in the participant payload,
# because that payload is refetched every 25 s by the poll and a giver with two picks and twenty
# photos would pay megabytes per poll. The URL carries the participant token, so it is exactly as
# private as the page that draws it — and the same token decides which images that page may load.
#
# Photos are allowed while the draw is locked, like the wishlist text: the moment a photo is worth
# having is exactly the moment somebody is shopping for the person who wrote it.


def _image_field_or_422(raw: bytes) -> str:
    """The `image` field of an upload body, read without a body model reading the body.

    The same three rejections Pydantic made — an object, an `image` key, a non-empty string — and one
    more: a body that is not JSON at all. Anything unusable gets the one "not a supported image"
    answer, because the difference between "malformed JSON" and "not a picture" helps neither the
    relative at the other end nor whoever reads the log, and the ceiling has already been enforced on
    the bytes by the time this runs.
    """
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    encoded = parsed.get("image")
    if not isinstance(encoded, str) or not encoded.strip():
        raise HTTPException(status_code=422, detail=IMAGE_NOT_SUPPORTED)
    return encoded


async def image_upload_body(request: Request) -> str:
    """One photo, as base64 (bare, or a `data:` URL — the browser has both at hand).

    One image per request, deliberately: eleven photos in one body would need an eleven-fold ceiling
    on every POST to this server, and a set that fails halfway would be one anonymous error instead of
    a message naming the one photo that was too big. One at a time keeps the ceiling at
    MAX_IMAGE_BYTES and keeps the failure the size of the mistake.

    A dependency rather than a body model, for one reason: the wire ceiling has to be enforced **as the
    bytes arrive**, and FastAPI's body parsing reads all of them first. As a dependency it also runs
    after this route's rate limiter — FastAPI resolves the route's `dependencies=` before the ones in
    the signature, so an oversized flood is charged like any other request instead of being free
    (pinned by a test, because it is an ordering detail nobody would think to check twice).
    """
    return _image_field_or_422(await read_body_capped(request, MAX_IMAGE_BODY_BYTES))


def _image_list(conn: sqlite3.Connection, participant_id: int) -> list[dict[str, Any]]:
    """The photos of one person, as the page addresses them: id and type, never bytes."""
    return [{"id": row["id"], "content_type": row["content_type"]}
            for row in conn.execute(
                "SELECT id, content_type FROM wishlist_images WHERE participant_id = ? ORDER BY id",
                (participant_id,))]

def _images_map(conn: sqlite3.Connection, participant_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Every photo of several people, in one query, keyed by who they belong to.

    Same shape as `_notes_map`: the participant payload needs the photos of each of the reader's picks
    and cannot afford one query per pick. Only ids and content types come out — the bytes are fetched
    by the browser, per image, through the URL built from the id.
    """
    if not participant_ids:
        return {}
    marks = ", ".join("?" * len(participant_ids))
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in conn.execute(
            f"SELECT id, participant_id, content_type FROM wishlist_images "
            f"WHERE participant_id IN ({marks}) ORDER BY id", participant_ids):
        grouped.setdefault(row["participant_id"], []).append(
            {"id": row["id"], "content_type": row["content_type"]})
    return grouped


@app.post("/api/draw/{token}/images", status_code=201, dependencies=[Depends(enforce_draw_limit)])
def add_wishlist_image(
    token: str,
    request: Request,
    encoded: str = Depends(image_upload_body),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Attach one photo to this participant's own wishlist.

    The validation lives in `_image_bytes_or_422` and is the whole security story of this feature;
    what is left here is the product limit — at most MAX_IMAGES per person. The wire ceiling of this
    route was already enforced on the way in, by `image_upload_body`, chunk by chunk rather than after
    the fact.
    """
    participant = _participant_by_token(conn, token)
    data, content_type = _image_bytes_or_422(encoded)

    held = conn.execute("SELECT COUNT(*) FROM wishlist_images WHERE participant_id = ?",
                        (participant["id"],)).fetchone()[0]
    if held >= MAX_IMAGES:
        raise HTTPException(status_code=409, detail=IMAGE_TOO_MANY)

    inserted = conn.execute(
        "INSERT INTO wishlist_images (participant_id, content_type, data, created_at) "
        "VALUES (?, ?, ?, ?)",
        (participant["id"], content_type, sqlite3.Binary(data), utc_now()),
    )
    # Size and type are worth a line; the bytes never are, and neither is a name: this is somebody's
    # photo of a gift they want.
    audit("wishlist_image_added", ip=client_ip(request), participant_id=participant["id"],
          draw_id=participant["draw_id"], image_id=inserted.lastrowid,
          content_type=content_type, bytes=len(data))
    return {"status": "OK", "image": {"id": inserted.lastrowid, "content_type": content_type},
            "images": _image_list(conn, participant["id"])}


@app.get("/api/draw/{token}/images/{image_id}", dependencies=[Depends(enforce_draw_limit)])
def get_wishlist_image(
    token: str,
    image_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    """One photo's bytes. Yours, or one of your picks' — nothing else, and always a 404 otherwise.

    Two lookups rather than a join, because the second one is the access rule and it reads as one:
    * your own photos, at any time — the page you uploaded them on has to show them back to you;
    * the photos of a person you are buying for, which requires an assignment row for that pair, so
      before the draw there are none to reach and after a re-draw the old ones are gone with the
      pairings;
    * nobody else's, ever: the id is an integer and it is deliberately not a capability, so guessing
      one buys a 404 shaped exactly like a photo that does not exist. An id that is not an integer at
      all is a 422 from the route's own typing.

    `no-store` is a privacy call, not a performance one: the URL in the `src` is a family member's
    secret link, and a photo of what someone wants for Christmas is not something to leave in a shared
    browser's cache. Each image is a few hundred kilobytes on a home server; that is the cost, and it
    is paid once per view.
    """
    participant = _participant_by_token(conn, token)
    row = conn.execute("SELECT participant_id, content_type, data FROM wishlist_images WHERE id = ?",
                       (image_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=IMAGE_NOT_FOUND)
    if row["participant_id"] != participant["id"]:
        allowed = conn.execute("SELECT 1 FROM assignments WHERE giver_id = ? AND receiver_id = ?",
                               (participant["id"], row["participant_id"])).fetchone()
        if allowed is None:
            raise HTTPException(status_code=404, detail=IMAGE_NOT_FOUND)
    return Response(content=bytes(row["data"]), media_type=row["content_type"],
                    headers={"Cache-Control": "no-store"})


@app.delete("/api/draw/{token}/images/{image_id}", dependencies=[Depends(enforce_draw_limit)])
def delete_wishlist_image(
    token: str,
    image_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Remove one of your own photos — changing your mind is the normal case, not an edge case.

    Matched on `participant_id` as well as the id, so the row this link can remove is only ever its own
    and a relative cannot delete a cousin's album by id. Same 404 as a missing id, for the same reason
    as the read: no enumeration.
    """
    participant = _participant_by_token(conn, token)
    deleted = conn.execute("DELETE FROM wishlist_images WHERE id = ? AND participant_id = ?",
                           (image_id, participant["id"]))
    if not deleted.rowcount:
        raise HTTPException(status_code=404, detail=IMAGE_NOT_FOUND)
    audit("wishlist_image_removed", ip=client_ip(request), participant_id=participant["id"],
          draw_id=participant["draw_id"], image_id=image_id)
    return {"status": "OK", "deleted": image_id, "images": _image_list(conn, participant["id"])}

# --------------------------------------------------------------------------- #
# Static frontend and the two page routes
# --------------------------------------------------------------------------- #

SHARE_TITLE = "Échange de cadeaux · Père Noël secret"
SHARE_DESCRIPTION = ("Chacun reçoit son lien secret. Personne sait qui pige qui, même pas "
                     "l’organisateur. Adultes et enfants, jamais dans la même famille.")
SHARE_IMAGE = "/static/og-image.png"
SHARE_IMAGE_ALT = "Un cadeau doré et un flocon sur fond de sapin"
SHARE_META_MARKER = "<!--share-meta-->"
ROUTE_MARKER = "<!--app-route-->"

# Where the organizer console lives. The site root used to be the console, so a relative who typed
# the address the family was handed landed on a password form — and every bookmark, dashboard card
# and screenshot pointed at the same page the family was meant to see. The root is now the family's
# page; the console is one path down.
#
# `ADMIN_PATH` moves it again, which is a nicety and not a control: what guards the console is the
# login limit, the lockout and the password, never nobody guessing a path. Read **once at import**,
# because routes are registered at import — changing the value means restarting the container.
DEFAULT_ORGANIZER_PATH = "/admin"
# One path segment the server is willing to name a console after: no `..`, no spaces, no percent
# escapes, nothing that would have to be escaped again on its way back out into an HTML document.
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,63}$")
# Paths that are never the family's page, in either direction: `api` and `static` are routes this
# server owns; `openapi.json`, `docs` and `redoc` are the schema and the docs pages it switches off
# on purpose (see the FastAPI constructor). A console registered under one of the first two would be
# shadowed and look broken in a way nobody would think to check; a stray GET for any of the five is a
# machine probing the API surface, so it gets the API's JSON 404 rather than a warm card.
RESERVED_PATHS = ("api", "static", "openapi.json", "docs", "redoc")
# A path whose last segment looks like a file (`favicon.ico`, `apple-touch-icon.png`) is either a
# broken reference or a probe. Either way the answer is a 404, never the landing card: a 200 full of
# HTML where an asset was expected is how a missing icon turns into a silently wrong page for weeks.
FILE_SEGMENT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def normalize_organizer_path(raw: Optional[str]) -> str:
    """`ADMIN_PATH` as a usable route, or the documented default when it is not one.

    Sloppy input (`admin`, `/Admin/`, `//`, `/../static`, `/api`) is corrected where the intent is
    obvious and refused where it is not, falling back to the default rather than refusing to boot:
    a gift exchange that will not start is a worse outcome than a console at the expected path.
    """
    value = (raw or "").strip()
    if not value:
        return DEFAULT_ORGANIZER_PATH
    segments = [part for part in value.strip("/").split("/") if part and part != "."]
    if not segments or any(not _PATH_SEGMENT_RE.match(part) for part in segments):
        audit("organizer_path_rejected", value=value[:80])
        return DEFAULT_ORGANIZER_PATH
    if segments[0].lower() in RESERVED_PATHS:
        audit("organizer_path_rejected", value=value[:80], reason="reserved")
        return DEFAULT_ORGANIZER_PATH
    return "/" + "/".join(segments)


ORGANIZER_PATH = normalize_organizer_path(os.environ.get("ADMIN_PATH"))

# The Host header only has to be echoed into og:url and og:image, so accept what a hostname or an
# address (with optional port) can look like and fall back to the parsed URL otherwise: a preview
# pointing at the wrong host is cosmetic, a preview carrying injected quotes is not.
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-\[\]:]{1,253}$")

INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")


def public_base_url(request: Request) -> str:
    """Absolute origin for the share tags, or "" when the request carries no usable one.

    There is no clean fallback to fall back to: Starlette builds `request.url` from the same Host
    header, so a hostile header is hostile in both places. When the host is not a host, the
    URL-dependent tags are skipped — a preview that loses its image beats a preview that points a
    crawler at a host the client chose.

    Behind your own proxy (TRUST_PROXY=1) `X-Forwarded-Proto` is the only way to learn the visit
    arrived over https; without it the tags would advertise `http://` and several crawlers quietly
    drop the card.
    """
    host = request.headers.get("host", "")
    if not _HOST_RE.match(host):
        audit("share_meta_rejected_host", host=host[:40])
        return ""
    scheme = request.url.scheme
    if trust_proxy():
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        if forwarded in ("http", "https"):
            scheme = forwarded
    return f"{scheme}://{host}"


def share_meta(request: Request) -> str:
    """Open Graph / Twitter tags so a shared link shows the gift card and the description.

    Deliberately the same block for "/" and for a private "/?t=<uuid>": crawlers read this, so it
    carries the generic card only — never a name, an event title, or a token.
    """
    pairs = [
        ('property="og:type"', "website"),
        ('property="og:site_name"', "Échange de cadeaux"),
        ('property="og:title"', SHARE_TITLE),
        ('property="og:description"', SHARE_DESCRIPTION),
        ('property="og:locale"', "fr_CA"),
        ('property="og:locale:alternate"', "en_US"),
        ('name="twitter:card"', "summary_large_image"),
        ('name="twitter:title"', SHARE_TITLE),
        ('name="twitter:description"', SHARE_DESCRIPTION),
    ]
    base = public_base_url(request)
    if base:
        image = f"{base}{SHARE_IMAGE}"
        pairs += [
            ('property="og:url"', f"{base}/"),
            ('property="og:image"', image),
            ('property="og:image:width"', "1200"),
            ('property="og:image:height"', "630"),
            ('property="og:image:alt"', SHARE_IMAGE_ALT),
            ('name="twitter:image"', image),
        ]
    return "\n".join(f'<meta {attr} content="{html.escape(value, quote=True)}">' for attr, value in pairs)


def spa_shell(organizer: bool, request: Request) -> HTMLResponse:
    """One document, stamped for the route it is being served at.

    Injected instead of served as a file because two parts of it depend on the request: the share
    tags have to name the host the family was actually given (the public domain, a LAN override, an
    IP:port), and the screen the SPA shows depends on whether this document is the family's page or
    the console. `no-cache` for the first reason: the head differs per host.

    The console gets no share tags — a console is not something anybody shares, and `og:url`
    pointing back at the family's page from it would be a lie — and it gets `noindex`, because a
    search result for the organizer login is exactly the accidental discovery this path is for.
    """
    body = INDEX_HTML.replace(ROUTE_MARKER, route_tag(organizer))
    body = body.replace(SHARE_META_MARKER, "" if organizer else share_meta(request))
    headers = {"Cache-Control": "no-cache"}
    if organizer:
        headers["X-Robots-Tag"] = "noindex, nofollow"
    return HTMLResponse(body, headers=headers)


def route_tag(organizer: bool) -> str:
    """The one fact the SPA cannot read off its own URL: which screen this document is.

    A boolean and nothing else — the console's path never gets echoed into a document a relative
    might be holding, and there is nothing here to escape.
    """
    return f"<script>window.__GE_ORGANIZER__={'true' if organizer else 'false'};</script>"


@app.get("/")
def family_page(request: Request) -> HTMLResponse:
    """The address the family is given: their landing screen, or their own page with `?t=<uuid>`.

    This is the page a relative sees when they type the hostname from the email. It has no login
    form on it — the console is at ORGANIZER_PATH, and no link on this page points there.
    """
    return spa_shell(organizer=False, request=request)


@app.get(ORGANIZER_PATH)
def organizer_console(request: Request) -> HTMLResponse:
    """The organizer console. Deliberately not linked from the family's page."""
    return spa_shell(organizer=True, request=request)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# Last, on purpose: FastAPI matches in registration order, so every API route and the static mount
# above are answered first and this only ever sees what they refused.
@app.get("/{unmatched:path}", include_in_schema=False)
def unmatched_path(request: Request) -> HTMLResponse:
    """Anything else is a mistyped address, not a JSON error to show a grandmother.

    A relative who fat-fingers the hostname, or who still has a stale link from an early mailing in
    an inbox, gets the page that explains where their real link is. This is not a redirect and it
    does not rescue a token: the old `/draw/<uuid>` links are gone, and the landing page says what
    the family needs to know either way. POST/PUT/DELETE on a nonsense path are untouched, because
    this route is GET-only and the API routes are registered first.

    Three kinds of unmatched GET stay JSON 404s, because for them a card would be a wrong answer:
    a path under a segment the server owns or deliberately leaves unanswered (`/api/…` typo,
    `/openapi.json`, `/docs`) is a machine asking for an endpoint and HTML is how a broken client
    fails silently; a path whose last segment looks like a file (`/favicon.ico`) is a broken
    reference, and a 200 full of HTML where an icon was expected hides that for months; and anything
    hanging under the console path (`/admin/settings`) is a probe, not a relative.
    """
    path = request.url.path
    head = path.lstrip("/").split("/")[0].lower()
    if (head in RESERVED_PATHS or FILE_SEGMENT_RE.search(path.rsplit("/", 1)[-1])
            or path.startswith(f"{ORGANIZER_PATH}/")):
        raise HTTPException(status_code=404, detail="Not Found")
    return spa_shell(organizer=False, request=request)


if __name__ == "__main__":  # pragma: no cover - convenience entrypoint
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
