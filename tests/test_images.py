"""Photos attached to a wishlist: what may be stored, who may read it, what dies with what.

The feature is a photo of a gift somebody wants, uploaded by a relative from their phone. The
failures worth testing are not crashes:

* **a stored script.** A wishlist image is served back into other people's browsers from a URL that
  carries a family member's secret link. If the server ever stored an SVG or an HTML document, or
  ever answered with a content type the uploader chose, one upload becomes JavaScript running on the
  page of everyone who receives a gift. So every rejection is asserted rather than assumed: the
  format is decided by the bytes, and the bytes are served as exactly one of four image types.
* **a size that is somebody else's problem.** A 1 MiB file can declare 40 000 × 40 000 pixels, and
  the memory that pays for it belongs to the reader's phone. The ceilings are asserted at the wire
  and in the headers.
* **a leak between people.** A photo belongs to one participant. A gift giver may see the photos of
  the person they are buying for and of nobody else — which is why the re-draw test is here: the
  photos stay with the person, while who may read them follows the pairings.

Byte-exact round trips matter as much as the rejections: a photo that comes back altered is a
corrupted memory, and a wishlist that comes back trimmed is a corrupted sentence.
"""

import asyncio
import base64
import sqlite3
import struct
from pathlib import Path

import pytest
from conftest import ADMIN, PASSWORD, add, set_config
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# One gift per household, so "my pick" is a known thing in every access test.
SOLO = dict(adult_draws_adult=1, adult_draws_child=0, child_draws_adult=0, child_draws_child=0)

# Real files, produced once and committed: the suite must not depend on an image library, and a photo
# that came out of an encoder is a better witness than one invented here.
IMAGES = {
    "image/png": "gift.png",
    "image/jpeg": "gift.jpg",
    "image/gif": "gift.gif",
    "image/webp": "gift.webp",
}


def photo(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def upload(client, token, data: bytes, declared_type: str = "image/png"):
    """POST one photo the way the page does: base64 in JSON.

    `declared_type` is only ever a hint the client writes — the Content-Type header is JSON, and the
    `data:` prefix it puts on the string is ignored — so the tests hand it a *wrong* one on purpose.
    """
    return upload_raw(client, token, base64.b64encode(data).decode(), declared_type)


def upload_raw(client, token, encoded, declared_type: str = ""):
    body = f"data:{declared_type or 'image/png'};base64,{encoded}" if declared_type else encoded
    return client.post(f"/api/draw/{token}/images", json={"image": body})


def own_images(client, token) -> list[int]:
    return [image["id"] for image in client.get(f"/api/draw/{token}").json()["participant"]["images"]]


def images_of(client, token, name: str) -> list[int]:
    payload = client.get(f"/api/draw/{token}").json()
    card = next(a for a in payload["assignments"] if a["name"] == name)
    return [image["id"] for image in card["images"]]


def count_rows(db) -> int:
    conn = db()
    try:
        return conn.execute("SELECT COUNT(*) FROM wishlist_images").fetchone()[0]
    finally:
        conn.close()


def bytes_of(db, image_id: int) -> bytes:
    conn = db()
    try:
        return conn.execute("SELECT data FROM wishlist_images WHERE id = ?",
                            (image_id,)).fetchone()[0]
    finally:
        conn.close()


def token_of(client, name: str) -> str:
    return next(p["token"] for p in client.get("/api/admin/state", headers=ADMIN)
                .json()["participants"] if p["name"] == name)


# --------------------------------------------------------------------------- #
# What is accepted, byte for byte
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("content_type,filename", sorted(IMAGES.items()),
                         ids=sorted(IMAGES.values()))
def test_a_real_photo_round_trips_exactly(client, db, content_type, filename):
    """The photo a relative uploaded is the photo the family sees.

    Three claims in one: it is stored, it comes back with the type its *bytes* say (the client
    declared something else), and the bytes are identical — no re-encoding, no metadata quietly
    dropped, nothing truncated.
    """
    person = add(client, "Mario", "ADULT", "Tremblay")
    original = photo(filename)

    response = upload(client, person["token"], original, declared_type="application/octet-stream")
    assert response.status_code == 201, response.text
    image_id = response.json()["image"]["id"]
    assert response.json()["image"]["content_type"] == content_type

    served = client.get(f"/api/draw/{person['token']}/images/{image_id}")
    assert served.status_code == 200
    assert served.headers["content-type"] == content_type
    assert served.content == original
    assert bytes_of(db, image_id) == original, "the stored bytes differ from the uploaded ones"


def test_a_data_url_upload_is_accepted_and_its_declared_type_is_ignored(client):
    """`FileReader.readAsDataURL` hands the page a `data:image/png;base64,` string.

    Accepting the prefix is convenience for the client; what it *claims* is not a fact. A photo whose
    prefix lies about its type is stored under the type its bytes carry.
    """
    person = add(client, "Lise", "ADULT", "Gagnon")
    response = upload(client, person["token"], photo("gift.jpg"), declared_type="image/svg+xml")
    assert response.status_code == 201, response.text
    assert response.json()["image"]["content_type"] == "image/jpeg"


def test_a_large_but_normal_photo_is_accepted(client):
    """4 000 × 3 000 is an ordinary camera output; the ceilings must not bite on it.

    "Not too restrictive" has to be a tested property, not a promise: the reject path is one
    character off from ruining the feature.
    """
    person = add(client, "Steven", "ADULT", "Bouchard")
    response = upload(client, person["token"], photo("large.webp"))
    assert response.status_code == 201, response.text
    assert own_images(client, person["token"]), "the photo is not on the person's own payload"


# --------------------------------------------------------------------------- #
# What is refused, and why the refusal is the security boundary
# --------------------------------------------------------------------------- #

# Every one of these is a file that would be dangerous if it were ever stored and served as something
# a browser parses. They are the whole reason the format decision lives in the bytes.
HOSTILE = {
    "svg with a script": b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    "html document": b"<html><body><img src=x onerror=alert(1)></body></html>",
    "xhtml served as png": b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
                           b"<script>alert(1)</script></html>",
    "windows executable": b"MZ\x90\x00" + b"\x00" * 64,
    "shell script": b"#!/bin/sh\nid\n",
    "pdf": b"%PDF-1.7\n%\xc7\xec\x8f\xa2\n",
    "plain text": b"ceci n'est pas une image",
    "empty": b"",
    "just a png signature": b"\x89PNG\r\n\x1a\n",
    "gif header only": b"GIF89a",
    "webp without a chunk": b"RIFF\x00\x00\x00\x00WEBP",
    "jpeg without a frame": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00",
    # A JPEG segment whose declared length runs past the end of the file: a parser that trusts it walks
    # out of the buffer, and one that ignores it walks for a minute.
    "jpeg lying about its length": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01"
                                   b"\x00\x00\xff\xc0\x00\xff",
    "png with no ihdr": b"\x89PNG\r\n\x1a\n" + b"\x00" * 40,
}


@pytest.mark.parametrize("label,payload", sorted(HOSTILE.items()), ids=sorted(HOSTILE))
def test_a_file_that_is_not_a_photo_is_refused(client, label, payload):
    """A renamed file, a truncated container and a script all get the same answer.

    The filename, the `Content-Type` and the `data:` prefix are the uploader's; none of them is
    consulted. Nothing is stored, and the answer does not say which of the hundred forbidden formats
    the file almost was.
    """
    person = add(client, "Josée", "ADULT", "Roy")
    response = upload(client, person["token"], payload)
    assert response.status_code == 422, f"{label}: {response.status_code} {response.text}"
    assert response.json()["detail"] == main.IMAGE_NOT_SUPPORTED
    assert own_images(client, person["token"]) == []


def test_a_polyglot_is_stored_as_an_image_and_served_as_an_image(client):
    """`GIF89a` + HTML is a real GIF as far as any browser is concerned, so it is accepted.

    What makes it harmless is not the acceptance, it is the answer: the bytes go out as `image/gif`
    with `nosniff`, so no browser parses them as a document. Asserting both halves is the point —
    the one that matters most is the header on the response.
    """
    polyglot = b"GIF89a" + b"\x01\x00\x01\x00\x00\x00\x00" + b"<script>alert(1)</script>"
    person = add(client, "Yvan", "ADULT", "Ouellet")
    response = upload(client, person["token"], polyglot)
    assert response.status_code == 201, response.text
    image_id = response.json()["image"]["id"]

    served = client.get(f"/api/draw/{person['token']}/images/{image_id}")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/gif"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert b"script" in served.content            # untouched: it is stored as bytes, never interpreted


# --------------------------------------------------------------------------- #
# The ceilings: disk on the server, memory in the reader's browser
# --------------------------------------------------------------------------- #


def png_declaring(width: int, height: int) -> bytes:
    """A PNG header that declares a size, with no pixel data at all.

    Enough for the server's check, which reads IHDR and stops: the number that matters is the one a
    browser would allocate, and it is capped before anything is stored.
    """
    import zlib

    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")


def webp_extending(width: int, height: int) -> bytes:
    """A VP8X (alpha/animated) WebP header, whose canvas fields are 24 bits wide."""
    body = (b"\x10" + b"\x00" * 3 + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little"))
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(body)) + b"WEBP"
            + b"VP8X" + struct.pack("<I", len(body)) + body)


def test_an_oversized_photo_is_refused(client, monkeypatch):
    """Over the byte ceiling: 413, and nothing stored.

    The ceiling is lowered rather than an 8 MB file uploaded — the thing under test is the check, not
    the size of the fixture.
    """
    monkeypatch.setattr(main, "MAX_IMAGE_BYTES", 1_000)
    person = add(client, "Carole", "ADULT", "Tremblay")
    response = upload(client, person["token"], photo("gift.png"))
    assert response.status_code == 413
    assert response.json()["detail"] == main.IMAGE_TOO_LARGE
    assert own_images(client, person["token"]) == []


def test_a_file_declaring_a_giant_image_is_refused(client):
    """A 45-byte PNG that declares 100 000 × 100 000 pixels is refused before it is stored.

    This is the decompression bomb: the file is tiny, so a byte ceiling alone would let it through,
    and the bill would arrive in the memory of every relative who opens the page.
    """
    person = add(client, "Manon", "ADULT", "Bouchard")
    response = upload(client, person["token"], png_declaring(100_000, 100_000))
    assert response.status_code == 413
    assert response.json()["detail"] == main.IMAGE_TOO_LARGE_PIXELS
    assert own_images(client, person["token"]) == []


def test_a_webp_naming_its_maximum_canvas_is_refused(client):
    """VP8X carries a 24-bit canvas: 16 777 215 per side is a legal file and an unusable image."""
    person = add(client, "Réjean", "ADULT", "Roy")
    response = upload(client, person["token"], webp_extending(16_777_215, 16_777_215))
    assert response.status_code == 413
    assert response.json()["detail"] == main.IMAGE_TOO_LARGE_PIXELS


def test_the_wire_ceiling_refuses_a_huge_body_before_the_handler_runs(client, monkeypatch):
    """The upload route gets its own, larger body ceiling — and it is still a ceiling.

    The client announced the length here, so the answer comes without the body being read at all; a
    client that does not announce one is refused by the next test instead. Either way nothing is
    base64-decoded and no participant is looked up to answer.
    """
    monkeypatch.setattr(main, "MAX_IMAGE_BODY_BYTES", 2_000)
    person = add(client, "Nicole", "ADULT", "Ouellet")
    response = upload(client, person["token"], photo("gift.gif"))
    assert response.status_code == 413
    assert response.json()["detail"] == main.TOO_LARGE


def test_the_photo_ceiling_does_not_loosen_any_other_endpoint(client, monkeypatch):
    """Raising the budget for one route must not become a raised budget for the whole server."""
    monkeypatch.setattr(main, "MAX_BODY_BYTES", 300)
    person = add(client, "Nicole", "ADULT", "Ouellet")
    token = person["token"]
    assert client.put(f"/api/draw/{token}/wishlist",
                      json={"wishlist": "x" * 400}).status_code == 413
    assert client.post("/api/admin/config", headers=ADMIN,
                       json={"budget_note": "y" * 400}).status_code == 413


@pytest.mark.parametrize("encoded", ["", "not base64 at all!!", "aGVs", "-w-_-w-", "\x00\x01"])
def test_junk_in_the_image_field_is_refused(client, encoded):
    """Base64 is validated strictly: no whitespace, no URL-safe alphabet, no truncated padding.

    A payload that decodes to nothing, or to garbage, must not reach the database as a row the family
    will see as a broken thumbnail.
    """
    person = add(client, "Florent", "CHILD", "Tremblay")
    response = upload_raw(client, person["token"], encoded)
    assert response.status_code in (413, 422)
    assert own_images(client, person["token"]) == []


# --------------------------------------------------------------------------- #
# Ten photos, and taking them back off again
# --------------------------------------------------------------------------- #


def test_the_tenth_photo_is_accepted_and_the_eleventh_is_not(client, db):
    """The product limit, asserted at the boundary rather than somewhere near it.

    Ten is what the page offers and what the server enforces; both halves are pinned so a change to
    one cannot silently outrun the other.
    """
    person = add(client, "Magalie", "CHILD", "Gagnon")
    for _ in range(main.MAX_IMAGES):
        response = upload(client, person["token"], photo("gift.png"))
        assert response.status_code == 201, response.text
    assert len(own_images(client, person["token"])) == main.MAX_IMAGES

    response = upload(client, person["token"], photo("gift.png"))
    assert response.status_code == 409
    assert response.json()["detail"] == main.IMAGE_TOO_MANY
    assert count_rows(db) == main.MAX_IMAGES, "the refused upload stored something"


def test_removing_a_photo_is_immediate_and_makes_room(client, db):
    """Changing your mind is the normal case: delete, and the album and the count both follow."""
    person = add(client, "Émile", "CHILD", "Bouchard")
    token = person["token"]
    first = upload(client, token, photo("gift.png")).json()["image"]["id"]
    for _ in range(main.MAX_IMAGES - 1):
        upload(client, token, photo("gift.png"))
    assert upload(client, token, photo("gift.png")).status_code == 409

    removed = client.delete(f"/api/draw/{token}/images/{first}")
    assert removed.status_code == 200, removed.text
    assert first not in own_images(client, token)
    assert client.get(f"/api/draw/{token}/images/{first}").status_code == 404
    assert count_rows(db) == main.MAX_IMAGES - 1
    assert upload(client, token, photo("gift.png")).status_code == 201, "the cap did not move"


def test_removing_a_photo_works_after_the_draw_has_run(client):
    """The wishlist is editable while the draw is locked, and so are its photos.

    The moment a photo is worth having is the moment somebody is shopping: a giver needs to see what
    the person they drew meant, and that person needs to be able to swap the picture out.
    """
    person = add(client, "Rosalie", "CHILD", "Roy")
    add(client, "Zack", "CHILD", "Ouellet")
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    added = upload(client, person["token"], photo("gift.jpg"))
    assert added.status_code == 201, added.text
    image_id = added.json()["image"]["id"]
    assert client.delete(f"/api/draw/{person['token']}/images/{image_id}").status_code == 200


def test_deleting_twice_and_deleting_nothing_answer_the_same_way(client):
    """A photo of mine that is gone and a photo I never had are one indistinguishable 404."""
    person = add(client, "Béatrice", "CHILD", "Tremblay")
    token = person["token"]
    image_id = upload(client, token, photo("gift.png")).json()["image"]["id"]
    assert client.delete(f"/api/draw/{token}/images/{image_id}").status_code == 200
    assert client.delete(f"/api/draw/{token}/images/{image_id}").status_code == 404
    assert client.delete(f"/api/draw/{token}/images/999999").status_code == 404
    assert client.get(f"/api/draw/{token}/images/not-a-number").status_code == 422


# --------------------------------------------------------------------------- #
# Whose photos whom: the part that is a privacy feature
# --------------------------------------------------------------------------- #


def givers_of(db, receiver_name: str) -> list[str]:
    conn = db()
    try:
        return [row["name"] for row in conn.execute(
            "SELECT g.name FROM assignments a JOIN participants g ON g.id = a.giver_id "
            "JOIN participants r ON r.id = a.receiver_id WHERE r.name = ?", (receiver_name,))]
    finally:
        conn.close()


def test_a_relative_cannot_read_another_relatives_photos(client):
    """Before the draw there are no pairings, so the only link that can read a photo is its owner's.

    The id is an integer, not a capability: guessing one is a supported attack and gets a 404 shaped
    exactly like a photo that never existed.
    """
    mine = add(client, "Mario", "ADULT", "Tremblay")
    theirs = add(client, "Lise", "ADULT", "Gagnon")
    image_id = upload(client, mine["token"], photo("gift.png")).json()["image"]["id"]

    assert own_images(client, mine["token"]) == [image_id]
    assert own_images(client, theirs["token"]) == []
    assert client.get(f"/api/draw/{theirs['token']}/images/{image_id}").status_code == 404


def test_the_photos_of_a_person_are_readable_only_by_whoever_is_shopping_for_them(client, db):
    """After the draw: the giver sees them, everybody else does not.

    Four adults, one gift each, so there is a real derangement to read back — and a third person who
    is definitely not that person's giver, rather than an assumption about who the engine chose.
    """
    people = [add(client, f"Adulte {index}", "ADULT", f"Famille {index}") for index in range(4)]
    set_config(client, **SOLO)
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    target = people[0]
    image_id = upload(client, target["token"], photo("gift.jpg")).json()["image"]["id"]
    giver_name = givers_of(db, target["name"])[0]
    outsiders = [p for p in people[1:] if p["name"] != giver_name]

    giver = next(p for p in people[1:] if p["name"] == giver_name)
    assert client.get(f"/api/draw/{giver['token']}/images/{image_id}").status_code == 200
    assert images_of(client, giver["token"], target["name"]) == [image_id]
    for outsider in outsiders:
        assert client.get(f"/api/draw/{outsider['token']}/images/{image_id}").status_code == 404
        assert client.delete(f"/api/draw/{outsider['token']}/images/{image_id}").status_code == 404
    assert own_images(client, target["token"]) == [image_id], "a foreign delete removed a real photo"


def test_a_redraw_keeps_the_photos_with_the_person_and_moves_who_may_read_them(client, db):
    """The privacy property of the whole feature, in one scenario.

    A photo belongs to the person who uploaded it, so a reset does not delete it and a new event's
    roster can re-use it. But the *readers* are the pairings, so when the pairings change, the old
    giver loses access with them. Both halves are asserted: the bytes still exist, and the old link
    can no longer reach them.

    Four adults, one gift each: nine derangements, so a few resets are enough to move who gives to
    whom, which is exactly the situation the test needs.
    """
    set_config(client, **SOLO)
    people = [add(client, f"Adulte {index}", "ADULT", f"Famille {index}") for index in range(4)]
    target = people[0]
    image_id = upload(client, target["token"], photo("gift.png")).json()["image"]["id"]

    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200
    first_giver = givers_of(db, target["name"])[0]
    assert client.get(f"/api/draw/{token_of(client, first_giver)}/images/{image_id}").status_code == 200

    moved_to = None
    for _attempt in range(8):
        assert client.post("/api/admin/reset", headers=ADMIN).status_code == 200
        assert count_rows(db) == 1, "a reset deleted the person's photo"
        assert own_images(client, target["token"]) == [image_id]
        assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200
        second_giver = givers_of(db, target["name"])[0]
        if second_giver != first_giver:
            moved_to = second_giver
            break
    assert moved_to, "eight re-draws never moved who gives to the target, so this proves nothing"

    assert client.get(f"/api/draw/{token_of(client, moved_to)}/images/{image_id}").status_code == 200
    gone = client.get(f"/api/draw/{token_of(client, first_giver)}/images/{image_id}")
    assert gone.status_code == 404, "the previous giver can still open a photo they were never given"


def test_photos_do_not_cross_between_draws(client):
    """Two events on one server: the links of one must not open the photos of the other."""
    set_config(client, **SOLO)
    first = add(client, "Dans le premier", "ADULT", "Roy")
    image_id = upload(client, first["token"], photo("gift.png")).json()["image"]["id"]
    second = client.post("/api/admin/draws", headers=ADMIN,
                         json={"event_title": "Échange du bureau"}).json()["draw"]
    other = add(client, "Dans le second", "ADULT", "Nolin", draw_id=second["id"])

    assert client.get(f"/api/draw/{other['token']}/images/{image_id}").status_code == 404
    assert own_images(client, other["token"]) == []


def test_the_console_sees_a_count_and_never_the_bytes(client):
    """The organizer learns that somebody attached photos; the organizer does not get to open them.

    The console's contract has always been that it reads the roster and not the pairings, and a
    gallery endpoint reachable with the admin password would be one credential away from a photo
    album of people who never agreed to show one. So: a count on the roster row, no route to the
    bytes, and no base64 anywhere in the console payload.
    """
    person = add(client, "Charlie", "CHILD", "Bouchard")
    upload(client, person["token"], photo("gift.png"))
    upload(client, person["token"], photo("gift.jpg"))

    state = client.get("/api/admin/state", headers=ADMIN)
    assert state.status_code == 200
    row = next(p for p in state.json()["participants"] if p["name"] == "Charlie")
    assert row["image_count"] == 2
    assert "data" not in row and "images" not in row
    assert "base64" not in state.text

    token = person["token"]
    image_id = own_images(client, token)[0]
    for path in (f"/api/admin/images/{image_id}", f"/api/admin/participants/{row['id']}/images",
                 f"/api/admin/draw/{token}/images/{image_id}"):
        assert client.get(path, headers=ADMIN).status_code == 404, path


def test_the_participant_payload_carries_ids_and_never_the_bytes(client):
    """The page is polled every 25 s; megabytes of photo must not ride along on every poll.

    A giver with two picks and twenty photos would otherwise pay the album per poll. So the JSON says
    *which* photos exist and the browser fetches the bytes per photo, through a route that re-checks
    the same token.
    """
    set_config(client, **SOLO)
    giver = add(client, "Ghislaine", "ADULT", "Bernier")
    receiver = add(client, "Réjean", "ADULT", "Gagnon")
    original = photo("gift.png")
    image_id = upload(client, receiver["token"], original).json()["image"]["id"]
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    payload = client.get(f"/api/draw/{giver['token']}")
    assert payload.status_code == 200
    assert base64.b64encode(original).decode() not in payload.text
    assert payload.json()["assignments"][0]["images"] == [{"id": image_id,
                                                           "content_type": "image/png"}]


def test_an_invalid_link_cannot_use_any_of_the_photo_routes(client):
    """A photo route is a participant route: the link decides everything, including the writes."""
    add(client, "Pauline", "ADULT", "Chamberland")
    assert client.get("/api/draw/not-a-real-token/images/1").status_code == 404
    assert client.delete("/api/draw/not-a-real-token/images/1").status_code == 404
    assert client.post("/api/draw/not-a-real-token/images", json={"image": "aGVsbG8="}).status_code == 404


def test_the_photo_routes_answer_like_the_rest_of_the_server(client):
    """Same headers as every other response, plus a deliberate `no-store` on the bytes.

    The URL in an `<img src>` is a family member's secret link, so the response is not cacheable:
    a photo of what someone wants for Christmas does not belong in a shared browser's cache.
    """
    person = add(client, "Odile", "ADULT", "Chamberland")
    image_id = upload(client, person["token"], photo("gift.png")).json()["image"]["id"]
    response = client.get(f"/api/draw/{person['token']}/images/{image_id}")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/api/limits").json()["default_password"] is False


def test_the_token_is_redacted_on_the_photo_routes_too(client, monkeypatch):
    """`/api/draw/<uuid>/images/7` still has a credential in its path, and the log must not carry it."""
    person = add(client, "Alec", "ADULT", "Couture")
    token = person["token"]
    image_id = upload(client, token, photo("gift.png")).json()["image"]["id"]

    lines = []
    monkeypatch.setattr(main.LOGGER, "info", lambda message, *args: lines.append(message % args))
    assert client.get(f"/api/draw/{token}/images/{image_id}").status_code == 200
    assert client.delete(f"/api/draw/{token}/images/{image_id}").status_code == 200

    joined = "\n".join(lines)
    assert token not in joined, "a participant link was written to the log"
    assert "GET path=/api/draw/<token>/images" in joined
    assert "wishlist_image_removed" in joined and token not in joined


def test_the_photo_routes_share_the_link_budget(client, monkeypatch):
    """Uploading is rate limited like reading a page: one relative cannot fill the disk by looping."""
    monkeypatch.setenv("DRAW_RATE_LIMIT", "3")
    monkeypatch.setattr(main, "DRAW_LIMIT", 3)
    main.LIMITER.reset("draw", "testclient")
    person = add(client, "Boutique", "ADULT", "Roy")
    token = person["token"]
    for _ in range(3):
        assert upload(client, token, photo("gift.png")).status_code == 201
    blocked = upload(client, token, photo("gift.png"))
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"]


# --------------------------------------------------------------------------- #
# Upgrading a database that already has a family in it
# --------------------------------------------------------------------------- #

# The schema as it stood before photos existed — exactly what a live deployment carries, including
# the original `config` table and a `participants` table with no FK on `draw_id` (SQLite cannot add
# one by ALTER, which is why the app writes its cascades out by hand).
PRE_IMAGE_SCHEMA = """
CREATE TABLE config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    event_title TEXT NOT NULL,
    adult_draws_adult INTEGER NOT NULL DEFAULT 1,
    adult_draws_child INTEGER NOT NULL DEFAULT 0,
    child_draws_adult INTEGER NOT NULL DEFAULT 0,
    child_draws_child INTEGER NOT NULL DEFAULT 0,
    budget_note TEXT NOT NULL DEFAULT '',
    avoid_same_group INTEGER NOT NULL DEFAULT 1,
    is_locked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('ADULT', 'CHILD')),
    family_group TEXT NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    wishlist TEXT NOT NULL DEFAULT '',
    token TEXT UNIQUE NOT NULL,
    viewed_at TEXT DEFAULT NULL
);
CREATE TABLE assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    giver_id INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    UNIQUE(giver_id, receiver_id)
);
INSERT INTO config (id, event_title, is_locked) VALUES (1, 'Acceptance — Reveillon', 1);
INSERT INTO participants (id, name, role, family_group, group_key, wishlist, token, viewed_at) VALUES
    (11, 'Mario', 'ADULT', 'Tremblay', 'Tremblay', 'Un livre de cuisine', 'tok-mario',
     '2026-11-13T13:16:51+00:00'),
    (12, 'Lise', 'ADULT', 'Gagnon', 'Gagnon', '', 'tok-lise', NULL);
INSERT INTO assignments (id, giver_id, receiver_id) VALUES (19, 11, 12), (20, 12, 11);
"""


def seed_legacy(path):
    conn = sqlite3.connect(path)
    conn.executescript(PRE_IMAGE_SCHEMA)
    conn.commit()
    conn.close()


def legacy_snapshot(path) -> dict:
    """Everything the upgrade must not change, read the same way before and after it.

    The event title is read from `config` before the upgrade and from `draws` after it — that rename
    *is* part of the upgrade, so the value is what is compared, not the table it lives in.
    """
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        source = "draws" if "draws" in tables else "config"
        # Only the columns this vintage of the row has. The email and multi-draw rounds legitimately
        # add columns on the way up — test_emails and test_draws pin those — so what is compared here
        # is that the *values a family is already using* survive: the names, the wishlist, and above
        # all the token, which is the link somebody already has in their inbox.
        return {
            "people": [dict(row) for row in conn.execute(
                "SELECT id, name, role, family_group, group_key, wishlist, token, viewed_at "
                "FROM participants ORDER BY id")],
            "pairs": [tuple(row) for row in conn.execute(
                "SELECT giver_id, receiver_id FROM assignments ORDER BY id")],
            "title": conn.execute(f"SELECT event_title FROM {source} WHERE id = 1").fetchone()[0],
        }
    finally:
        conn.close()


def test_upgrading_a_live_database_adds_the_table_and_changes_nothing(tmp_path, monkeypatch):
    """The upgrade a family actually gets: a database with people, links and results in it.

    Every existing value is compared before and after — tokens included, because a token is the link
    a relative already has in their inbox — and the one new thing asserted is the new table plus its
    index. Nothing here is allowed to touch a row.
    """
    path = tmp_path / "legacy.db"
    seed_legacy(path)
    before = legacy_snapshot(path)

    monkeypatch.setenv("DB_PATH", str(path))
    main.init_db()
    main.init_db()                       # idempotent, like test_emails pins for the email round

    after = legacy_snapshot(path)
    assert after["people"] == before["people"], "an existing participant changed"
    assert after["pairs"] == before["pairs"], "an existing pairing changed"
    assert after["title"] == before["title"], "the event title changed on the way up"

    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    finally:
        conn.close()
    assert "wishlist_images" in tables, "the photo table was not created on a migrated database"
    assert "wishlist_images_participant" in indexes

    with TestClient(main.app) as migrated:
        token = "tok-mario"
        added = upload(migrated, token, photo("gift.png"))
        assert added.status_code == 201, added.text
        image_id = added.json()["image"]["id"]
        assert migrated.get(f"/api/draw/{token}/images/{image_id}").content == photo("gift.png")
        # the pairing that survived the upgrade is the pairing allowed to read it
        assert migrated.get(f"/api/draw/tok-lise/images/{image_id}").status_code == 200


def test_deleting_a_person_on_a_migrated_database_leaves_no_bytes(tmp_path, monkeypatch):
    """The cascade an old database cannot be trusted with: the child table declares the FK, and the
    delete path writes it out anyway."""
    path = tmp_path / "legacy.db"
    seed_legacy(path)
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    main.init_db()

    with TestClient(main.app) as migrated:
        image_id = upload(migrated, "tok-mario", photo("gift.png")).json()["image"]["id"]
        # The roster of a locked draw cannot be edited — that is the existing rule, not this feature —
        # so the organizer resets first, which is exactly the sequence the console walks.
        assert migrated.post("/api/admin/reset", headers=ADMIN).status_code == 200
        assert migrated.delete("/api/admin/participants/11", headers=ADMIN).status_code == 200
        conn = sqlite3.connect(path)
        try:
            left = conn.execute("SELECT COUNT(*) FROM wishlist_images").fetchone()[0]
            people = conn.execute("SELECT COUNT(*) FROM participants").fetchone()[0]
        finally:
            conn.close()
        assert people == 1 and left == 0, f"{left} orphan photo rows behind participant {image_id}"


def test_re_running_the_startup_migration_keeps_existing_photos(client, db):
    """Restarting the container must not be an event that can lose a family's pictures.

    `init_db` runs on every start, and it is the same code path on a database that already has the
    photo table as on one that does not. So: upload, restart the app's startup, and read the exact
    bytes back.
    """
    person = add(client, "Xavier", "CHILD", "Gagnon")
    token = person["token"]
    original = photo("gift.jpg")
    image_id = upload(client, token, original).json()["image"]["id"]

    main.init_db()
    main.init_db()

    assert own_images(client, token) == [image_id]
    assert client.get(f"/api/draw/{token}/images/{image_id}").content == original
    assert bytes_of(db, image_id) == original


def test_the_limits_endpoint_advertises_the_photo_rules(client):
    """The page enforces what the server enforces, and it reads the numbers from here.

    A cap the frontend has to guess is a cap that drifts: the upload widget's copy, its accept list
    and its "that one is too big" message all come from these keys.
    """
    limits = client.get("/api/limits").json()
    assert limits["max_images"] == main.MAX_IMAGES
    assert limits["max_image_bytes"] == main.MAX_IMAGE_BYTES
    assert limits["image_types"] == ["image/gif", "image/jpeg", "image/png", "image/webp"]
    assert "image/svg+xml" not in limits["image_types"]
    assert limits["wishlist"] == 2000


def test_concurrent_photo_reads_keep_their_own_database_connection(client):
    """A page that shows six thumbnails fires six requests at once, and each one needs its own read.

    This is the shape that broke in a browser and nowhere else: one request at a time always landed on
    the same worker thread, so the connection created by `get_db` and the one used by the endpoint
    happened to be the same object's thread. Concurrent requests are handed different threads, and
    SQLite refuses a connection opened on another one — which came out as a 500 on a thumbnail.
    """
    import asyncio
    import concurrent.futures

    import httpx

    person = add(client, "Yvan", "ADULT", "Roy")
    token = person["token"]
    original = photo("gift.png")
    image_id = upload(client, token, original).json()["image"]["id"]

    async def read_all() -> list[int]:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as bag:
            answers = await asyncio.gather(*[bag.get(f"/api/draw/{token}/images/{image_id}")
                                             for _ in range(8)])
        return [answer.status_code for answer in answers]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _run: asyncio.run(read_all()), range(3)))

    flat = [status for run in statuses for status in run]
    assert all(status == 200 for status in flat), f"photo reads refused each other: {flat}"


# --------------------------------------------------------------------------- #
# The wire: what a request body costs before anybody has answered
# --------------------------------------------------------------------------- #

# The photo route is the one place in this app where the size of a request is chosen by a stranger,
# so the ceiling on it has to bound what the server *looks at*, not what the client says it will send.
# A status code cannot tell those two designs apart, which is why these tests count bytes read.


def test_the_ceiling_stops_the_read_at_the_ceiling_and_not_after_the_body():
    """A chunked upload sends no Content-Length, so the read itself has to be the ceiling.

    What is asserted is how many pieces the server took from a body it was about to refuse: the fake
    connection below has 8 MB ready to hand over and hands over four 64 kB ones. Buffering a body in
    order to measure it is what made the ceiling expensive — measured on this app, one 40 MB chunked
    POST to the photo route took uvicorn from 47 MB to 89 MB of RSS before it answered 413, and the
    allocator kept those pages afterwards: the memory of an upload nobody was ever going to store.
    """
    from starlette.requests import Request

    handed_over = 0

    async def receive():
        nonlocal handed_over
        handed_over += 1
        return {"type": "http.request", "body": b"x" * 65_536, "more_body": True}

    scope = {"type": "http", "method": "POST", "headers": [], "scheme": "http",
             "path": "/api/draw/x/images", "raw_path": b"/api/draw/x/images",
             "query_string": b"", "http_version": "1.1", "server": ("127.0.0.1", 80),
             "client": ("127.0.0.1", 50_000), "root_path": ""}
    request = Request(scope, receive)

    async def read():
        return await main.read_body_capped(request, 200_000)

    with pytest.raises(main.HTTPException) as refused:
        asyncio.run(read())
    assert refused.value.status_code == 413
    assert refused.value.detail == main.TOO_LARGE
    # 3 chunks is 196 kB, still under 200 kB; the fourth is what crosses it. 8 MB was on offer.
    assert handed_over == 4, f"read {handed_over * 64} kB of a body it refused at 200 kB"


def test_an_oversized_upload_is_charged_to_the_link_budget_like_any_other_request(client, monkeypatch):
    """The refusal happens inside the route, after the limiter — not in a middleware in front of it.

    A middleware that answers the 413 answers it for free, forever, to whoever asks, because nothing
    was counted before it spoke. FastAPI resolves a route's `dependencies=` before the ones written in
    its signature, so `enforce_draw_limit` has already taken its hit when the first body byte is read.
    Pinned because that ordering is a framework detail nobody would think to check twice, and losing it
    quietly turns the ceiling into a free flood.
    """
    import httpx

    monkeypatch.setattr(main, "DRAW_LIMIT", 2)
    monkeypatch.setattr(main, "MAX_IMAGE_BODY_BYTES", 1_000)
    main.LIMITER.reset("draw", "127.0.0.1")

    async def flood():
        async def chunks():                      # a generator body: no Content-Length is sent
            for _ in range(80):
                yield b"y" * 65_536

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as bag:
            answers = [await bag.post("/api/draw/00000000-0000-4000-8000-000000000000/images",
                                      content=chunks()) for _ in range(4)]
        return [answer.status_code for answer in answers]

    assert asyncio.run(flood()) == [413, 413, 429, 429], "the size refusal was free"


def test_refusing_a_huge_body_also_hangs_up(client, monkeypatch):
    """Stopping at the ceiling only bounds this code; the socket is somebody else's problem.

    A server that answers 413 and stays open for keep-alive keeps pulling the rest of the upload into
    its own request buffer, so the ceiling becomes an estimate. Measured on this app: 41 MB of RSS for
    a 40 MB upload answered 413 with the connection left open, against 13 MB with the answer closing it.
    """
    monkeypatch.setattr(main, "MAX_IMAGE_BODY_BYTES", 1_000)
    person = add(client, "Gisèle", "ADULT", "Ouellet")
    refused = upload(client, person["token"], photo("gift.png"))
    assert refused.status_code == 413
    assert refused.headers.get("connection") == "close"


@pytest.mark.parametrize("raw", [b"", b"ceci n'est pas du json", b"[]", b'{"wishlist": "rien"}',
                                 b'{"image": ""}', b'{"image": "   "}', b'{"image": 42}',
                                 b'{"image": null}', b'{"image": "ok", "extra": [1, 2]}'])
def test_a_body_that_is_not_one_photo_is_refused_as_a_photo(client, raw):
    """The body of an upload is read by this app, not by a request model, so the check is ours to write.

    The answer is the one the app already gives for a file that is not a picture: the relative has one
    thing to do about either mistake — send the photo again — and the difference between "malformed
    JSON" and "not a PNG" is not something a phone can act on. FastAPI used to produce its own
    field-by-field 422 here; a regression to that shape, or to a 500 on `json.loads`, fails this.
    """
    person = add(client, "Roger", "ADULT", "Roy")
    response = client.post(f"/api/draw/{person['token']}/images", content=raw,
                           headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"] == main.IMAGE_NOT_SUPPORTED
    assert own_images(client, person["token"]) == []


def test_an_upload_the_phone_stops_sending_halfway_is_answered_with_a_reason():
    """Two bars of WiFi and a tab closed mid-send are ordinary, and should not cost a traceback.

    Starlette turns a dead connection into `ClientDisconnect` inside the stream. Left alone it escapes
    the endpoint as a 500 with a stack about somebody's unremarkable connection drop, and the relative
    sees the generic failure. Named instead, so the page can say "the upload was cut off".
    """
    from starlette.requests import Request

    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b'{"image": "aGVsbG8', "more_body": True}
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "headers": [], "scheme": "http",
             "path": "/api/draw/x/images", "raw_path": b"/api/draw/x/images",
             "query_string": b"", "http_version": "1.1", "server": ("127.0.0.1", 80),
             "client": ("127.0.0.1", 50_000), "root_path": ""}

    async def read():
        return await main.read_body_capped(Request(scope, receive), 1_000_000)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(read())
    assert refused.value.status_code == 400
    assert refused.value.detail == main.UPLOAD_INTERRUPTED
