# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Wishlist photos**: up to 10 photos per person, added from the participant's own link (click to pick, click to remove). Format is decided by magic bytes — PNG, JPEG, GIF or WebP, at most 8 MB and 40 megapixels — and the bytes live in the new `wishlist_images` table, not in a URL or in the polled payload: `GET /api/draw/<token>/images/<id>` serves them to their owner and to the givers who drew that person, and to nobody else (identical 404 either way). The organizer's console sees a count and has no route to the bytes.
- **Readable wishlists**: 2 000 characters instead of 1 000, with the writer's line breaks and bullets kept and any URL or e-mail address made tappable. Everything reaches the page through one renderer that HTML-escapes first and only then adds a line, a bullet or a link, and the same renderer previews the text while it is being typed.
- **Browser checks**: `tests/test_screenshots.py` starts its own server on a spare port, with its own database, and drives Chromium at it — uploads through the real file dialog, thumbnails decoded as pixels, a wishlist full of tags staying text. It skips where Playwright is not installed.
- **The console opens a relative's page**: each roster row has a link that opens that person's own page in a new tab, so the organizer can read their own instructions as that person sees them — their list, their photos, their pick. The roster already carried every token and already copied that exact URL, so this is a shortcut to a link the organizer owns, not a new way in: the console still never shows a pairing or a photo.

### Fixed
- **An upload cost whatever the client sent, not what the server allowed**: the photo route's 12 MB ceiling was compared against a body that had already been read into memory. A 40 MB chunked `POST` — no `Content-Length`, so the middleware's header check never saw it — took the process from 47 MB to 89 MB of resident memory before answering 413, and kept it. The body is now streamed and refused at the ceiling while the bytes arrive, and the refusal closes the connection: the same request costs 13 MB and the memory comes back. The route's rate limiter is charged before any byte is read, so an oversized flood is no longer free.
- **Concurrent requests and SQLite**: FastAPI solves a synchronous dependency on one worker thread and then runs the endpoint on another, so a page asking for several images at once got a 500 on the ones that landed on a different thread. Connections are opened per request with `check_same_thread=False`, and the rule that a connection belongs to one request is now pinned by a test.

## [1.0.0] - 2026-11-20

### Added
- **Multi-draw support**: Run multiple gift exchanges (family, office, cousins) on a single instance, with one-click roster cloning into a new draw with fresh private tokens.
- **Role-based quotas & household grouping**: Configurable adult/child draw quotas (`0..10`), soft household grouping (`group_key`) with minimum-crossing relaxation when zero crossings is impossible.
- **Participant experience**: Private `/?t=<uuid>` links, gift-box reveal animation (respecting `prefers-reduced-motion`), autosaving wishlists, and anonymous co-giver coordination notes when `co_givers > 1`.
- **Email delivery (Resend)**: Optional household-bundled emails (one message per mailbox with labelled links), empty-wishlist reminder emails, and live template previews.
- **Live non-pairing edits**: Update `event_title`, `budget_note`, `email_language`, and participant email addresses after a draw is locked without resetting pairings.
- **Bilingual UI (`fr-CA` / `en-CA`)**: Full French and English UI parity (272 keys each) plus per-draw `email_language`.
- **Hardened Docker deployment**: Standard and hardened Compose setups (`127.0.0.1:8085`, read-only root filesystem, uid `1000`), rate limiting, token redaction in logs, and automated CI builds to GHCR.
- **Versioning & repo metadata**: Semver `VERSION` file (`1.0.0`), `CHANGELOG.md`, automated GitHub Release workflow, and README status badges.

[1.0.0]: https://github.com/alecc08/gift-exchange/releases/tag/v1.0.0
