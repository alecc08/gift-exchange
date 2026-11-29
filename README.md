# Family Gift Exchange

[![Tests](https://github.com/alecc08/gift-exchange/actions/workflows/test.yml/badge.svg)](https://github.com/alecc08/gift-exchange/actions/workflows/test.yml)
[![Build](https://github.com/alecc08/gift-exchange/actions/workflows/build.yml/badge.svg)](https://github.com/alecc08/gift-exchange/actions/workflows/build.yml)
[![Release](https://img.shields.io/github/v/release/alecc08/gift-exchange?sort=semver)](https://github.com/alecc08/gift-exchange/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
[![GHCR](https://img.shields.io/badge/ghcr.io-alecc08%2Fgift--exchange-2496ED?logo=docker&logoColor=white)](https://github.com/alecc08/gift-exchange/pkgs/container/gift-exchange)

Self-hosted Secret Santa for a big family: role-based draw quotas (adult / child), soft household grouping, one private link per person, and an organizer console that **never sees the pairings**.

FastAPI + SQLite · zero-build SPA (Tailwind CDN + Alpine.js) · **Québec French (`fr-CA`, default) and English (`en-CA`)** · amounts in CAD.

| The gift-box reveal | Organizer flow |
|---|---|
| ![Gift-box reveal](docs/media/reveal.gif) | ![Organizer flow](docs/media/organizer-flow.gif) |

---

## Quick start

```bash
git clone https://github.com/alecc08/gift-exchange.git
cd gift-exchange
cp .env.example .env
```

Set `ADMIN_PASSWORD` and `SESSION_SECRET` in `.env`:

```bash
openssl rand -base64 18    # -> ADMIN_PASSWORD
openssl rand -hex 32       # -> SESSION_SECRET
```

Then start the container:

```bash
# LAN / local testing (publishes 8085 on all interfaces):
docker compose up -d

# Production behind a TLS reverse proxy (127.0.0.1:8085, read-only root FS, uid 1000):
mkdir -p data && chown -R 1000:1000 data
docker compose -f docker-compose.hardened.yml up -d
```

Prebuilt images are published to `ghcr.io/alecc08/gift-exchange:latest` (or pin a semver tag like `:1.0.0` or a commit SHA).

Open **`http://localhost:8085/admin`** to sign in, configure rules, add participants, and lock the draw. The root path `/` serves a family landing page with no admin link.

To load fictional demo data first:

```bash
ADMIN_PASSWORD=<your password> python3 tools/seed_demo.py --draw
```

### Without Docker

```bash
bash run_tests.sh
ADMIN_PASSWORD=<pw> SESSION_SECRET=<hex> \
  .venv/bin/uvicorn main:app --host 127.0.0.1 --port 8085 --no-access-log
```

### Backups

`data/exchange.db` holds all wishlists and private link tokens — keep backups private (`chmod 600`):

```bash
docker compose stop
cp -a data "/backups/santa-$(date +%F)" && chmod -R 600 "/backups/santa-$(date +%F)"
docker compose start
```

---

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/04-roster.jpg" alt="Organizer roster with group chips and email actions"><br><b>Roster &amp; households</b> — group chips, per-person gift counts, and per-household send buttons.</td>
    <td width="50%"><img src="docs/screenshots/12-revealed.jpg" alt="Participant view after unwrapping the gift"><br><b>Participant reveal</b> — who you buy for, their wishlist, and autosaving wishlist editor.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/21-email-preview.jpg" alt="Household email preview with one button per person"><br><b>Household email</b> — one email per mailbox with labelled links for each person at that address.</td>
    <td width="50%"><img src="docs/screenshots/24-co-giver-notes.jpg" alt="Anonymous co-giver notes on a shared recipient card"><br><b>Co-giver notes</b> — anonymous coordination notes when multiple givers draw the same person.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/27-giver-photos.jpg" alt="Recipient card with bullet points, clickable links and photo thumbnails"><br><b>Wishlists, as written</b> — line breaks and bullets kept, links clickable, and the photos they attached.</td>
    <td width="50%"><img src="docs/screenshots/28-upload-photos.jpg" alt="Wishlist editor with the click-to-upload photo widget and thumbnails"><br><b>Click to upload</b> — up to 10 photos per wishlist, each one removable, with a live preview of the text.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/31-photos-full.jpg" alt="Photo widget at the ten photo limit with the add button disabled"><br><b>The limit, explained</b> — the tenth photo closes the button and says why, instead of failing on the eleventh.</td>
    <td width="50%"><img src="docs/screenshots/35-photos-phone.jpg" alt="Phone screen showing the photo strip and the counter at nine of ten"><br><b>On a phone</b> — the strip wraps to three across at 390 px, counter and limits read from the server.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/36b-console-open-link.jpg" alt="Organizer roster with the icon that opens a participant's own page"><br><b>See what they see</b> — every roster row can open that person's link in a new tab: their ideas, their photos, what they were told to buy.</td>
    <td width="50%"><img src="docs/screenshots/36-console-opened-their-page.jpg" alt="A participant's own page opened from the console, with their wishlist and their photo album"><br><b>The other end of that link</b> — the same person's screen: their list, their album, the widget that filled it.</td>
  </tr>
</table>

---

## Key features

- **Multiple draws**: Run separate exchanges (family, office, cousins) on one instance, or copy an existing roster into a new draw with fresh tokens.
- **Quotas & household grouping**: Set adult/child draw quotas (`0..10`). `family_group` is a display surname; `group_key` is the household unit. If zero same-group crossings is impossible, the solver relaxes by the minimum crossings required and reports only the count.
- **Safe live edits**: Once a draw is locked, quotas and group rules are frozen, while `event_title`, `budget_note`, `email_language`, and participant email addresses can still be updated. `POST /api/admin/reset` clears pairings if you need to re-draw.
- **Participant experience**: Private `/?t=<uuid>` links, gift-box reveal animation (respects `prefers-reduced-motion`), autosaving wishlists, and anonymous co-giver notes when `co_givers > 1` (hidden from both the recipient and the admin).
- **Email delivery (Resend)**: Optional. Bundles participants sharing an email address into one household message, supports empty-wishlist reminder emails, and previews templates before sending.
- **Automatic mails (two of them)**: when a giver writes or edits a coordination note for a person several households drew, the *other* givers get one email each with the note quoted in it; when somebody changes a wishlist, the households shopping from it get one email each with the list quoted in it. Both wait out a debounce window first (the fields autosave), both obey a cooldown, and neither is ever mailed to the household that did the writing or to the person the mail is about. A note mail never carries an author name or a timestamp; a list mail never turns a typed URL into a link. Every one of them carries a signed link that switches that mail off for that mailbox, and the participant's own page carries the same two switches to turn them back on.
- **Wishlists you can read**: 2 000 characters, line breaks and bullets kept, and any URL or e-mail address in them becomes a link (escaped first, `rel="nofollow noopener"`). Up to 10 photos per person — click to add, click to remove — stored on the server and opened only by the givers who drew that person.
- **See what a relative sees**: every roster row can open that person's own page in a new tab — their ideas, their photos, what they were told to buy. The console itself still shows no pairing and no picture; the row already carries the link and the copy button, so this is the shortcut, not a new permission.
- **Bilingual (FR-CA / EN-CA)**: Complete UI parity (**286 keys each**, tested in `tests/test_i18n.py`) plus a separate `email_language` setting per draw.

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_PASSWORD` | `admin` (required in hardened) | Organizer password. Blank value disables `/admin` (`503`). |
| `SESSION_SECRET` | derived (required in hardened) | HMAC-SHA256 signing key for 12h admin session tokens. |
| `ADMIN_PATH` | `/admin` | Path where the organizer console is served. |
| `TRUST_PROXY` | `0` | Set to `1` only behind a reverse proxy so `X-Forwarded-For` / `X-Forwarded-Proto` are trusted. |
| `PUBLIC_BASE_URL` | unset | Public origin used for links and images in emails (required if sending from behind a local host). |
| `DB_PATH` | `data/exchange.db` | SQLite database path. |
| `RESEND_API_KEY` | unset | Enables email sending via Resend when set. |
| `RESEND_FROM` | unset | Verified sender address (e.g. `Santa <santa@example.com>`). |
| `LOGIN_RATE_LIMIT` / `LOGIN_LOCKOUT_THRESHOLD` / `LOGIN_LOCKOUT_SECONDS` | `10` / `5` / `300` | Admin login rate limiting and lockout. |
| `DRAW_RATE_LIMIT` / `API_RATE_LIMIT` / `EMAIL_RATE_LIMIT` | `120` / `300` / `60` | Per-minute IP/organizer rate limits. |
| `MAIL_DEBOUNCE_S` | `1200` | How long an automatic mail waits after the note or list is saved. The fields autosave, so without this window one thought becomes three emails. A later edit changes the text without pushing the window back. |
| `MAIL_COOLDOWN_S` | `7200` | Minimum spacing between two automatic mails about the same person's note or list. It delays the next mail; it never cancels it. |
| `MAIL_TICK_S` | `45` | How often the server looks for mails that are due. Mails are stored in the database, so a restart loses none. |

See [`.env.example`](.env.example) for the full list of tuning variables.

---

## Security notes

- Terminate TLS at a reverse proxy (Caddy/Traefik/nginx) with `TRUST_PROXY=1`; participant URLs contain bearer-equivalent UUIDv4 tokens.
- No admin endpoint ever returns pairings or co-giver notes.
- Wishlist photos are stored as blobs in `data/exchange.db` and served by `GET /api/draw/<token>/images/<id>`, which re-checkes the pairing on every request; the organizer's console sees a count and has no route to the bytes. Format is decided by magic bytes (PNG/JPEG/GIF/WebP), the answer carries `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`, and pixel ceilings reject decompression bombs.
- The size of an upload is bounded **while it arrives**, not afterwards: the photo route streams its own body and stops at `MAX_IMAGE_BODY_BYTES`, and the refusal closes the connection instead of waiting for the rest of a body it has already rejected. A 40 MB chunked POST to that route therefore costs the ceiling rather than 40 MB — measured at 13 MB of extra resident memory, against 41 MB when the body was buffered — and the memory comes back after the request instead of staying.
- The link at the bottom of an automatic mail is **not** a participant token. It is its own credential: a base64 body plus an HMAC-SHA256 signature under the draw's own `mail_secret`, naming the people at one mailbox, the kind of mail, and an expiry (400 days). It can flip that one switch and read nothing else, and a wrong signature, another draw's secret or an expired date renders a page that says so and changes nothing. The page only asks — the change is a `POST` to the same URL — so a mail client's link prefetcher or a security scanner cannot flip a household's setting by following it.
- API logs redact UUID tokens (`<token>`) and omit page routes; `/docs`, `/redoc`, and `/openapi.json` are disabled.
- Rate limits live in process memory and reset on restart; data at rest in `data/exchange.db` is unencrypted.

Full threat model and specification: [`PLAN.md`](PLAN.md).

---

## Development & tests

```bash
bash run_tests.sh                                      # full pytest suite
GE_SHOTS=1 bash run_tests.sh -q tests/test_screenshots.py  # browser checks + new README stills
ADMIN_PASSWORD=<pw> python3 tools/verify_acceptance.py # end-to-end check against a live instance
```

`tests/test_screenshots.py` starts its own server on a spare port with a throwaway database and drives
Chromium at it — the only way to check that a photo arrives as a picture and that a wishlist written with
`<script>` in it stays text. It skips when Playwright or its Chromium is not installed, so the suite the
CI runs (`fastapi`, `uvicorn`, `httpx`, `pytest`) is unaffected. `GE_SHOTS=1` writes the raw PNG captures
that `tools/build_docs_media.py` shrinks into the JPEGs above.

```
gift-exchange/
├── main.py                     # FastAPI app, SQLite schema/migrations, draw solver, emailer
├── static/index.html           # Single-file Alpine.js + Tailwind SPA (landing, participant, admin)
├── tests/                      # Pytest suite (engine, API, security, i18n, emails, notes, docs)
├── tools/                      # Demo seeding, acceptance check, art & media generators
├── docker-compose.yml          # Standard compose (all interfaces, port 8085)
└── docker-compose.hardened.yml # Hardened compose (127.0.0.1:8085, read-only FS, uid 1000)
```

---

## License

MIT — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
