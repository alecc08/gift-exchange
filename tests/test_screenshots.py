"""The wishlist feature seen through a real browser, plus the stills that document it.

    ./run_tests.sh -q tests/test_screenshots.py             # asserts, writes nothing
    GE_SHOTS=1 ./run_tests.sh -q tests/test_screenshots.py  # asserts, and writes PNG stills

Everything else in this directory talks to the API or reads the SPA's source. Two things this feature
can get wrong are only visible in a browser: a photo that arrives as a thumbnail instead of a broken
image icon, and wishlist text that becomes a live element on a cousin's screen. So this file starts a
server of its own, on its own port, against its own throwaway database, and drives Chromium at it.

It is optional by construction. `run_tests.sh` installs fastapi, uvicorn, httpx and pytest and nothing
else, so on CI — and on any machine that never installed a browser — every test here skips instead of
failing. The stills are opt-in for the same reason: a test run should not leave files in the repository
unless somebody asked for the gallery.

`GE_SHOTS=1` writes raw PNG captures, which is what tools/build_docs_media.py expects: it downscales
them to README-sized JPEGs and deletes the PNGs. Commit the JPEGs, add the README rows, and
tests/test_docs.py keeps the two in step.
"""

import base64
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
SHOTS = REPO / "docs" / "screenshots"
PASSWORD = os.environ.get("ADMIN_PASSWORD", "s3cret")
WRITE_STILLS = bool(os.environ.get("GE_SHOTS"))

playwright = pytest.importorskip(
    "playwright.sync_api",
    reason="browser checks need Playwright: uv pip install playwright && playwright install chromium")

# One relative's wishlist, written the way relatives actually write it: several lines, dashes, and a
# link to the exact thing they mean. Everything the display revamp is for is in these four lines.
RICH_WISHLIST = ("Un roman policier : exemple.ca/livre\n"
                 "- des mitaines en laine\n"
                 "- un jeu de société (Stratego)\n"
                 "https://www.amazon.ca/dp/B081XYZ")

# What a hostile relative could type. None of it may become an element; all of it must stay readable
# as the text it is, and the one real link in the middle of it still has to become tappable.
HOSTILE_WISHLIST = ('<script>alert(1)</script>\n'
                    '<img src=x onerror="alert(2)">\n'
                    'javascript:alert(3) et data:text/html;base64,PHNjcmlwdD4=\n'
                    '<a href="https://exemple.ca">un lien</a> — le vrai est ici : exemple.ca/idee')

# name, household, wishlist. Two people per household and `avoid_same_group`, so every pairing crosses
# households — which is also what makes the giver of a given person worth looking up rather than typing.
PEOPLE = [("Mario", "Tremblay (chez Réjean)", RICH_WISHLIST),
          ("Lise", "Tremblay (chez Réjean)", HOSTILE_WISHLIST),
          ("Steven", "Gagnon", "des cartes à collectionner"),
          ("Josée", "Gagnon", "un livre de cuisine"),
          ("Yvan", "Roy", "un vin rouge, un livre de recettes"),
          ("Carole", "Roy", "")]

# The photos this scene uses: real PNG/JPEG/GIF/WebP bytes from tests/fixtures, the same files the API
# suite validates. A generated 1x1 square would prove the pipe works and nothing about a photo.
PHOTOS = ["gift.png", "gift.jpg", "gift.webp"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def api(base, path, method="GET", body=None):
    """The server's own API, called the way any client calls it.

    The admin header rides along everywhere; a participant route ignores it, because a participant
    route is authorized by the link in its path and by nothing else. That is the point of the photo
    seeding below: those writes go through the same door a relative uses.
    """
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    request = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "X-Admin-Password": PASSWORD})
    try:
        raw = urllib.request.urlopen(request, timeout=10).read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{method} {path} -> {error.code}: "
                           f"{error.read().decode('utf-8', 'replace')}") from None
    return json.loads(raw) if raw else {}


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    """A server of our own, on a port of our own, against a database of our own.

    Not the developer's running instance and not `data/exchange.db`: this file writes a roster, runs a
    draw and uploads pictures, and none of that belongs in a family's real exchange.
    """
    database = tmp_path_factory.mktemp("stills") / "exchange.db"
    port = free_port()
    env = {**os.environ, "DB_PATH": str(database), "ADMIN_PASSWORD": PASSWORD,
           "LOGIN_RATE_LIMIT": "100000", "API_RATE_LIMIT": "100000", "DRAW_RATE_LIMIT": "100000"}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app",
                               "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
                              cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
                              # `GE_SERVER_LOG=~/something.log` when a check fails and the answer is
                              # in the traceback rather than the assertion.
                              stdout=open(os.path.expanduser(env.get("GE_SERVER_LOG", os.devnull)), "a",
                                         encoding="utf-8", errors="replace"),
                              stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        for _attempt in range(80):
            try:
                urllib.request.urlopen(f"{base}/api/limits", timeout=2).read()
                break
            except OSError:
                if server.poll() is not None:
                    raise RuntimeError(f"uvicorn exited with {server.returncode} before answering") from None
                time.sleep(0.25)
        else:
            raise RuntimeError(f"no answer from the server on port {port}") from None
        yield base
    finally:
        server.terminate()
        server.wait(timeout=10)


@pytest.fixture(scope="module")
def scene(live):
    """A drawn exchange, with photos already on one person's wishlist.

    Drawn on purpose: the privacy rule this feature lives or dies by is about the pairing, so the
    pairings have to be the engine's rather than typed in. The photos go in through the person's own
    link, which is the only door that writes them.
    """
    api(live, "/api/admin/config", "PUT", {
        "event_title": "Réveillon chez Réjean", "budget_note": "25 $ par personne",
        "adult_draws_adult": 1, "adult_draws_child": 0,
        "child_draws_adult": 0, "child_draws_child": 0, "avoid_same_group": True})
    for name, group, wishlist in PEOPLE:
        api(live, "/api/admin/participants", "POST", {
            "name": name, "role": "ADULT", "family_group": group.split(" (")[0],
            "group_key": group, "wishlist": wishlist})
    api(live, "/api/admin/draw", "POST")

    people = {person["name"]: person for person in api(live, "/api/admin/state")["participants"]}
    for name in ("Mario",):
        token = people[name]["token"]
        for photo in PHOTOS:
            api(live, f"/api/draw/{token}/images", "POST",
                {"image": base64.b64encode((FIXTURES / photo).read_bytes()).decode()})

    # Who gives to whom, read the way a relative reads it: from each person's own payload.
    givers = {}
    for person in people.values():
        for card in api(live, f"/api/draw/{person['token']}").get("assignments", []):
            givers[card["name"]] = person["name"]
    return {"base": live, "people": people, "givers": givers}


@pytest.fixture(scope="module")
def browser():
    try:
        with playwright.sync_playwright() as driver:
            instance = driver.chromium.launch()
            yield instance
            instance.close()
    except Exception as error:                      # noqa: BLE001 - a missing browser is not a failure
        pytest.skip(f"no Chromium for Playwright: {error}")


def still(page, name: str) -> None:
    """Write a raw PNG capture, only when somebody asked for the gallery.

    Viewport-sized rather than full page on purpose: these stills go into the README gallery next to
    the others, and a 4 000 px strip is not something a reader looks at.
    """
    if not WRITE_STILLS:
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / name), animations="allow")


def relative_page(browser, base: str, token: str, width: int = 1000, height: int = 1100, **options):
    """Open one relative's link, unwrap the gift, and hand back the page.

    `fr-CA` because that is the language the family reads this page in, and the sentences under test
    are French sentences. Extra context options (a phone viewport) are passed straight through.
    """
    page = browser.new_context(viewport={"width": width, "height": height},
                               device_scale_factor=2, locale="fr-CA", **options).new_page()
    errors = []
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    # The console message Chromium logs for a failed request says "Failed to load resource" and nothing
    # about which one, so the failing URL is recorded too: a 500 on a photo route is a different bug
    # from a 500 on the poll, and the check should say which.
    page.on("response", lambda response: errors.append(f"{response.status} {response.url}")
            if response.status >= 500 else None)
    dialogs = []
    page.on("dialog", lambda dialog: dialogs.append(dialog.message) or dialog.dismiss())
    page.goto(f"{base}/?t={token}", wait_until="networkidle")
    page.wait_for_selector("#reveal-btn")
    page.click("#reveal-btn")
    page.wait_for_selector("article")
    page._ge_errors = errors
    page._ge_dialogs = dialogs
    return page


def card_for(page, name: str):
    """The gift card for one person, the same way the notes checks find one: by the name on the card."""
    return page.locator("article", has_text=name)


def painted_thumbs(scope, expected: int | None = None) -> int:
    """Thumbnails inside `scope` whose bytes really arrived and decoded.

    `complete && naturalWidth` is the honest check: an <img> with a broken src is still in the DOM, and
    the whole point of the feature is that the picture arrives — as this person's bytes, from the route
    that decides by the link in the URL.

    `expected` also scrolls the strip into view first: the thumbnails are `loading="lazy"` on purpose (a
    giver with ten pictures should not download them before looking), so an off-screen thumbnail has not
    been requested yet and counting it as painted would be counting a promise.
    """
    if expected is not None:
        scope.scroll_into_view_if_needed()
        scope.wait_for_function(
            """(root, expected) => [...root.querySelectorAll('.shot img')].filter(
                   image => image.complete && image.naturalWidth > 0).length === expected""",
            arg=expected, timeout=15000)
    return scope.evaluate(
        """(root) => [...root.querySelectorAll('.shot img')].filter(
               image => image.complete && image.naturalWidth > 0).length""")


def test_the_photos_somebody_attached_arrive_on_the_givers_card(scene, browser):
    """The whole feature in one line of sight: Mario photographed three ideas, his giver sees three.

    Checked as pixels, not as JSON — `naturalWidth` is the browser saying it decoded the bytes it pulled
    out of `/api/draw/<giver link>/images/<id>`, which is the one route that decides whether this
    person is allowed to see this picture.
    """
    giver = scene["givers"]["Mario"]
    page = relative_page(browser, scene["base"], scene["people"][giver]["token"])
    card = card_for(page, "Mario")

    card.locator(".label", has_text="Ses photos").wait_for()
    assert painted_thumbs(card, len(PHOTOS)) == len(PHOTOS), "a photo did not reach the giver's card"
    assert "25 $" in page.locator("body").inner_text(), "the budget note vanished on the way"

    src = card.locator(".shot img").first.get_attribute("src")
    assert src == f"/api/draw/{scene['people'][giver]['token']}/images/1", \
        "a thumbnail is not being fetched through the reader's own link"
    still(page, "27-giver-photos.png")

    assert not page._ge_errors, f"the card logged a browser error: {page._ge_errors}"
    page.context.close()


def test_the_same_person_cannot_be_their_own_audience(scene, browser):
    """Mario sees his own photos and nobody else's — and a stranger's link cannot reach his bytes.

    The negative half matters more than the positive one: the ids are sequential, so the only thing
    between a relative and somebody else's picture of what they want for Christmas is the pairing.
    """
    base, people = scene["base"], scene["people"]
    own = relative_page(browser, base, people["Mario"]["token"])
    own.locator("#own-photos").wait_for()
    assert painted_thumbs(own.locator("#own-photos"), len(PHOTOS)) == len(PHOTOS), \
        "the owner's own thumbnails are missing"

    stranger = next(name for name in people if name not in (scene["givers"]["Mario"], "Mario"))
    image_id = own.evaluate("""async (token) => (
        await (await fetch(`/api/draw/${token}/images/1`)).status)""", people["Mario"]["token"])
    assert image_id == 200
    foreign = own.evaluate("""async (token) => (
        await (await fetch(`/api/draw/${token}/images/1`)).status)""", people[stranger]["token"])
    assert foreign == 404, "a link that was never given this person opened their photo"
    own.context.close()


def test_the_button_opens_the_file_dialog_and_the_photos_arrive_one_by_one(scene, browser):
    """Click to upload, then look: no drag-and-drop story to explain to a family, one button.

    The file chooser is asserted to actually open, because a button that only *looks* like an upload
    button is the usual way this feature ships broken: the hidden `<input type=file>` is there, the
    label is not.
    """
    person = scene["people"]["Lise"]
    page = relative_page(browser, scene["base"], person["token"])
    section = page.locator("section", has=page.locator("#photo-pick"))

    with page.expect_file_chooser() as chooser:
        page.click("#photo-pick")
    chooser.value.set_files([str(FIXTURES / name) for name in PHOTOS])
    page.wait_for_function("document.querySelectorAll('#own-photos .shot').length === 3")
    assert painted_thumbs(page.locator("#own-photos"), len(PHOTOS)) == len(PHOTOS), "an upload never painted"
    assert section.locator("text=3 sur 10").count() == 1, "the counter does not follow the uploads"
    still(page, "28-upload-photos.png")

    # The file input is emptied after every pick, so the same file can be chosen again after a removal.
    assert page.evaluate("document.getElementById('photo-input').value") == ""

    page.locator("#own-photos .shot-remove").first.click()
    page.wait_for_function("document.querySelectorAll('#own-photos .shot').length === 2")
    assert painted_thumbs(page.locator("#own-photos"), 2) == 2, "a removal left a thumbnail on screen"
    assert section.locator("text=2 sur 10").count() == 1, "the counter kept the deleted photo"
    still(page, "29-photo-removed.png")

    left = api(scene["base"], f"/api/draw/{person['token']}")["participant"]["images"]
    assert len(left) == 2, "the row survived the button"
    assert not page._ge_errors, f"the upload widget logged a browser error: {page._ge_errors}"
    page.context.close()


def test_a_file_that_is_not_a_picture_is_answered_in_their_language(scene, browser, tmp_path):
    """A relative picks a note or a PDF, and reads a sentence instead of watching nothing happen.

    The refusal happens in the browser here (the file never travels) and again at the server from the
    bytes — `tests/test_images.py` covers that half. What only a browser check can see is whether the
    person is told.
    """
    person = scene["people"]["Josée"]
    page = relative_page(browser, scene["base"], person["token"])
    quiet = tmp_path / "notes-de-cuisine.txt"
    quiet.write_text("poutine, deux fois\n", encoding="utf-8")

    page.set_input_files("#photo-input", str(quiet))
    page.wait_for_selector("text=Format non accepté")
    assert page.locator("#own-photos").count() == 0, "the refused file became a thumbnail anyway"
    still(page, "30-photo-refused.png")
    quiet.unlink()
    page.context.close()


def test_the_tenth_photo_closes_the_door_and_a_removal_opens_it_again(scene, browser):
    """Ten pictures is the whole allowance, and the page says so instead of failing on the eleventh.

    The cap has to be visible *and* reversible: a relative who filled it by accident has to be able to
    take one out and add the one they meant. The server enforces the same number — this is the half
    where the number is explained.
    """
    person = scene["people"]["Steven"]
    page = relative_page(browser, scene["base"], person["token"])
    limit = page.evaluate("() => Alpine.$data(document.querySelector('[x-data]')).limits.max_images")
    assert limit == 10, "the page is not reading the server's allowance"

    page.set_input_files("#photo-input", [str(FIXTURES / "gift.png")] * limit)
    page.wait_for_function(f"document.querySelectorAll('#own-photos .shot').length === {limit}")
    assert page.locator("text=10 photos maximum").count() == 1, "the full album says nothing about being full"
    assert page.locator("#photo-pick").is_disabled(), "the button still invites an eleventh photo"
    still(page, "31-photos-full.png")

    page.locator("#own-photos .shot-remove").last.click()
    page.wait_for_function(f"document.querySelectorAll('#own-photos .shot').length === {limit - 1}")
    assert not page.locator("#photo-pick").is_disabled(), "removing a photo did not open the door again"

    ids = [api(scene["base"], f"/api/draw/{person['token']}")["participant"]["images"]]
    assert len(ids[0]) == limit - 1, "the server's album and the page's album disagree"
    page.context.close()


def test_their_ideas_keep_their_lines_and_their_links(scene, browser):
    """A wishlist is a list, not a paragraph: the dashes, the breaks and the URL survive the trip.

    Asserted on the giver's card, because that is where the formatting was lost before — one grey lump
    of a stored string, with the link unreadable and unclickable.
    """
    giver = scene["givers"]["Mario"]
    page = relative_page(browser, scene["base"], scene["people"][giver]["token"])
    wish = card_for(page, "Mario").locator(".wish")
    wish.wait_for()

    assert wish.locator(".wish-bullet").count() == 2, "the dashes did not become bullets"
    assert wish.locator(".wish-line").count() >= 2, "the lines were joined back into one paragraph"
    links = wish.locator("a")
    assert links.count() == 2, "the two URLs in the list did not both become tappable"
    for anchor in links.all():
        href = anchor.get_attribute("href")
        assert href.startswith("https://"), f"a link points somewhere else: {href}"
        assert anchor.get_attribute("target") == "_blank"
        assert "noopener" in anchor.get_attribute("rel"), "a family's link could be opened by a window"
    assert wish.locator(".wish-line").first.inner_text().startswith("Un roman policier"), \
        "the first line is not the one they wrote"
    still(page, "32-wishlist-text.png")
    page.context.close()


def test_nothing_a_relative_types_becomes_an_element_on_a_cousins_screen(scene, browser):
    """The security property of the display revamp, checked where markup actually exists.

    `tests/test_frontend.py` reads the renderer's source; this opens the page a family opens. A wish
    full of tags has to stay readable text, its one real link still has to work, and no dialog may
    ever ask this page a question.
    """
    giver = scene["givers"]["Lise"]
    page = relative_page(browser, scene["base"], scene["people"][giver]["token"])
    card = card_for(page, "Lise")
    wish = card.locator(".wish")
    wish.wait_for()

    text = wish.inner_text()
    assert "<script>alert(1)</script>" in text, "the text itself was swallowed instead of escaped"
    assert "onerror" in text, "the attempted <img> tag disappeared rather than being shown as text"
    assert wish.locator("script, img, iframe, object, embed").count() == 0, "a tag became an element"
    assert not card.evaluate(
        """(root) => [...root.querySelectorAll('.wish *')]
             .some(el => [...el.attributes].some(a => /^on/i.test(a.name)))"""), \
        "an inline handler survived the renderer"
    assert wish.locator("a").count() >= 1, "escaping the tags also broke the one real link"
    hrefs = [anchor.get_attribute("href") for anchor in wish.locator("a").all()]
    assert "https://exemple.ca/idee" in hrefs, "the link they meant is not the one you can tap"
    assert all(href.startswith("https://") for href in hrefs), f"a tag produced a link: {hrefs}"
    assert not any(any(char in href for char in '<>"') for href in hrefs), \
        f"a tag's punctuation got into an href: {hrefs}"
    assert not page._ge_dialogs, f"a wishlist managed to open a dialog: {page._ge_dialogs}"
    page.context.close()


def test_the_console_counts_the_photos_and_never_opens_them(scene, browser):
    """The organizer sees that Mario attached pictures, and has no way in the page to look at them.

    The roster is the console's only view of people, and photos are not the organizer's to read. So the
    chip counts and the DOM holds no image route: a screenshot of the console cannot carry an album.
    """
    base = scene["base"]
    page = browser.new_context(viewport={"width": 1440, "height": 950}, locale="fr-CA").new_page()
    page.goto(f"{base}/admin", wait_until="networkidle")
    page.wait_for_selector("#pw")
    page.fill("#pw", PASSWORD)
    page.press("#pw", "Enter")
    page.wait_for_selector("#draw-cards article")
    page.locator("#draw-cards article").first.get_by_role("button", name="Ouvrir").click()
    page.wait_for_selector("text=Copier tous les liens")
    page.locator("h2", has_text="Les participants").scroll_into_view_if_needed()

    row = page.locator("tr.part", has_text="Mario")
    row.locator("text=3 photo(s)").wait_for()
    assert page.locator("img[src*='/images/']").count() == 0, "the console is loading photo bytes"
    still(page, "33-console-photo-count.png")
    page.context.close()


def test_a_thumbnail_opens_the_picture_and_closes_again_on_a_key(scene, browser):
    """A model number in a 76 px square is not readable, so the photo opens properly.

    Escape is asserted because a keyboard user has no other way out, and the backdrop because a phone
    has no keyboard: those are the only two exits a relative actually uses.
    """
    giver = scene["givers"]["Mario"]
    page = relative_page(browser, scene["base"], scene["people"][giver]["token"])
    card = card_for(page, "Mario")
    card.locator(".shot").first.click()

    box = page.locator(".lightbox")
    box.wait_for()
    assert page.evaluate(
        """() => { const image = document.querySelector('.shot-large');
                   return image.complete && image.naturalWidth >= 240; }"""), \
        "the full-size view did not load the picture"
    still(page, "34-photo-opened.png")

    page.keyboard.press("Escape")
    box.wait_for(state="hidden")
    card.locator(".shot").first.click()
    box.wait_for()
    page.locator(".lightbox").click(position={"x": 5, "y": 5})
    box.wait_for(state="hidden")
    assert not page._ge_errors, f"the lightbox logged a browser error: {page._ge_errors}"
    page.context.close()


def test_a_phone_sees_the_same_album_without_a_wider_page(scene, browser):
    """The feature is used from a phone in a shop, so it is shot and checked from a phone.

    `scrollWidth - clientWidth` is the check that matters here: a photo strip, a long URL and a
    French sentence are three ways to push a card past the edge of a 390 px screen.
    """
    giver = scene["givers"]["Mario"]
    page = relative_page(browser, scene["base"], scene["people"][giver]["token"],
                         width=390, height=844, is_mobile=True, has_touch=True)
    card_for(page, "Mario").locator(".shot img").first.wait_for()
    assert painted_thumbs(card_for(page, "Mario"), len(PHOTOS)) == len(PHOTOS), "the album is not there on a phone"

    page.locator("section", has=page.locator("#photo-pick")).scroll_into_view_if_needed()
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 1, f"the photos push the page {overflow} px past a phone's width"
    still(page, "35-photos-phone.png")
    page.context.close()


def test_the_console_opens_a_persons_page_the_way_they_see_it(scene, browser):
    """The organizer's shortcut, checked by opening it: the row links to that person's own page.

    What matters is not that a tab opens but what is in it. It is Mario's link, so it shows Mario his
    ideas and his photos — the same screen he sees, which is the screen the organizer cannot otherwise
    predict when they write the instructions. And `window.opener` is null in the new tab: the console
    holds every link in the family, so the page it opens must not be able to reach back into it.
    """
    base, people = scene["base"], scene["people"]
    page = browser.new_context(viewport={"width": 1440, "height": 950}, locale="fr-CA").new_page()
    page.goto(f"{base}/admin", wait_until="networkidle")
    page.wait_for_selector("#pw")
    page.fill("#pw", PASSWORD)
    page.press("#pw", "Enter")
    page.wait_for_selector("#draw-cards article")
    page.locator("#draw-cards article").first.get_by_role("button", name="Ouvrir").click()
    page.locator("h2", has_text="Les participants").scroll_into_view_if_needed()

    row = page.locator("tr.part", has_text="Mario")
    link = row.get_by_role("link", name="Voir sa page")
    href = link.get_attribute("href")
    assert href == f"{base}/?t={people['Mario']['token']}", f"the row links somewhere else: {href}"

    with page.expect_popup() as opened:
        link.click()
    theirs = opened.value
    theirs.wait_for_selector("#reveal-btn")
    assert theirs.evaluate("window.opener") is None, "the opened tab can reach the console back"
    theirs.click("#reveal-btn")
    theirs.wait_for_selector("#own-photos .shot img")

    box = theirs.locator("textarea#my-wishlist")
    assert people["Mario"]["wishlist"][:40] in box.input_value(), "their own list is not in their own box"
    painted = theirs.evaluate(
        """() => [...document.querySelectorAll('#own-photos .shot img')]
               .filter(image => image.complete && image.naturalWidth > 0).length""")
    assert painted == len(PHOTOS), f"their own album is not there: {painted} of {len(PHOTOS)}"
    # The reveal animates the cards in; a still taken during it is a page half-faded.
    theirs.locator("#own-photos").scroll_into_view_if_needed()
    theirs.wait_for_timeout(900)
    still(theirs, "36-console-opened-their-page.png")
    still(page, "36b-console-open-link.png")
    page.context.close()
