"""Static guards over the SPA's JavaScript.

The frontend is one file of Alpine with no build step and no bundler, so nothing checks its shape
before a human clicks it. Two mistakes here are invisible until the page is open: an Alpine scope
assumption (markup can call a component method by bare name, JavaScript cannot) and an admin call
that forgot which draw it belongs to. Both are regex-detectable, so they are tests.
"""

import re

import main

APP_SCRIPT_RE = re.compile(r"<script[^>]*>(?:(?!</script>).)*function giftExchange(?:(?!</script>).)*</script>",
                           re.DOTALL)
# Methods of the component object. Markup may call them bare (`x-text="formatDate(...)"` — Alpine
# puts the component on its scope chain); code inside the component cannot.
COMPONENT_METHODS = ("formatDate", "relative", "locale", "t", "toast", "drawsOf", "looksLikeEmail",
                     "drawPath", "showAdminError", "clearAdminError", "loadState", "loadDraws",
                     "parseDate", "tallyBy", "addressKey", "participantUrl", "consoleUrl",
                     "flashFlag", "enterAdmin",
                     # The participant page's note composer: `mine(a)` in markup is fine, `mine(a)` in
                     # JavaScript is a ReferenceError, and Alpine's absence of an error message made
                     # that expensive once.
                     "mine", "planOpen", "startPlan", "closePlan", "savePlan",
                      # The reminder send and the wishlist counters behind it.
                      "hasIdeas", "sendReminders",
                     # The wishlist renderer and the photo widget. Listed because the markup calls
                     # them bare, and a typo inside the component is a silent ReferenceError.
                     "wishlistHtml", "linkify", "escapeHtml", "anchor", "mailto", "safeHref",
                     "linkLabel", "hostCandidate", "shotUrl", "pickPhotos", "onPhotosPicked",
                     "uploadPhoto", "fileReason", "pixelReason", "refusePhoto", "readAsDataUrl",
                     "readImageSize", "removeShot", "openShot", "closeShot")
CALL_RE = re.compile(r"([\w$]*)\s*\(")
API_CALL_RE = re.compile(r"this\.api\((`[^`]*`|'[^']*')")
# Not draw-scoped by design: the list of draws, and the two calls that happen before a draw exists.
NOT_DRAW_SCOPED = ("/api/admin/draws", "/api/admin/login", "/api/admin/logout")


def app_script() -> tuple[str, int]:
    """The inline Alpine script, and the line of index.html where it starts."""
    found = APP_SCRIPT_RE.search(main.INDEX_HTML)
    assert found, "the Alpine component was not found in static/index.html — the markup changed shape"
    return found.group(0), main.INDEX_HTML[:found.start()].count("\n")


def test_no_component_method_is_called_without_this_in_javascript():
    """`formatDate(x)` inside a method body is a ReferenceError, not a date.

    This bit for real: the draw list's status line called `formatDate` bare through a helper, and
    Alpine swallowed the error, so the chip rendered empty on a locked draw.
    """
    js, offset = app_script()
    bare = []
    for number, line in enumerate(js.splitlines(), start=offset + 1):
        for name in COMPONENT_METHODS:
            # `(?<![\w$.])` skips longer identifiers and every `this.name(` call.
            if not re.search(rf"(?<![\w$.])\b{name}\s*\(", line):
                continue
            if re.match(rf"^\s*(async\s+)?{name}\s*\(", line):
                continue  # the method's own definition
            bare.append(f"line {number}: {line.strip()[:90]}")
    assert not bare, "call component methods through `this.`:\n" + "\n".join(bare)


def test_every_draw_scoped_admin_call_carries_the_draw():
    """A new admin endpoint that forgets `drawPath()` silently acts on the wrong event.

    With one draw the server still resolves it; with two it answers 400 "Choisis un tirage", which
    only shows up once somebody opens the office exchange. So the rule is checked in code.
    """
    js, _ = app_script()
    calls = [match.group(1).strip("`'") for match in API_CALL_RE.finditer(js)]
    assert calls, "no API calls found — the SPA changed shape"
    unscoped = []
    for path in calls:
        if not path.startswith("/api/admin/"):
            continue
        if any(path.startswith(endpoint) for endpoint in NOT_DRAW_SCOPED):
            continue
        unscoped.append(path)
    assert not unscoped, f"wrap these in this.drawPath(...): {sorted(set(unscoped))}"
    scoped = js.count("this.drawPath(")
    assert scoped >= 10, f"only {scoped} scoped calls — the draw plumbing looks half-finished"


def test_the_one_mail_per_mailbox_rule_is_visible_before_the_click():
    """The console has to say "un courriel par boîte" in three places, or the rule looks broken.

    A twelve-person roster with five addresses produces five sends. If the only place that says so is
    the README, an organizer who clicks "Envoyer" on each relative thinks the app forgot people. So
    the row hint, the bulk counter and the report all have to be wired, and a multi-link preview has
    to exist to show what a shared mail looks like.
    """
    markup = main.INDEX_HTML
    assert "sendHelpFor(p)" in markup, "the row's send button explains the static help again"
    assert 'x-text="t(\'roster.mailboxes\'' in markup, "the people/mailboxes counter is gone"
    assert "previewEmail(3)" in markup, "no way to preview the household template"
    assert "response.body.messages" in markup, "the bulk report stopped saying how many mails left"


def test_a_refused_action_has_a_place_to_say_so():
    """The draw list has no panel of its own, so the error strip has to sit above both screens.

    It used to live inside the console, which meant a refused action on the list (deleting a locked
    draw) came back as a 400 the organizer could only see in the browser console.
    """
    markup = main.INDEX_HTML
    panel = markup.index('x-show="adminError"')
    list_screen = markup.index('x-show="activeDraw === null"')
    console_screen = markup.index('x-show="activeDraw !== null"')
    assert markup.count('x-show="adminError"') == 1, "the error strip exists twice"
    assert panel < list_screen < console_screen, "the error strip is trapped inside one screen"


def test_x_html_is_only_ever_the_wishlist_renderer():
    """`x-text` cannot run anything; `x-html` can. So `x-html` is allowed exactly twice here.

    Both uses are the same function — `wishlistHtml`, which escapes the relative's writing before it
    adds a line, a bullet or a link — and both render a value the server already capped. Anything else
    reaching `x-html` is a stored-XSS door left open on the page every family member opens, and the
    test that fails when someone opens it is cheaper than the incident.
    """
    markup = main.INDEX_HTML
    uses = re.findall(r'x-html="([^"]*)"', markup)
    assert uses, "the wishlist renderer vanished from the markup"
    offenders = [expression for expression in uses
                 if not re.fullmatch(r"wishlistHtml\((this\.)?(wishlistDraft|a\.wishlist)\)", expression)]
    assert not offenders, f"x-html must be wishlistHtml(...): {offenders}"


def test_the_wishlist_renderer_escapes_every_value_it_interpolates():
    """The one function that may emit markup may only emit *escaped* writer text.

    Checked literally: inside the renderer, every template interpolation has to go through
    `escapeHtml`, with one exception — the variable `body`, which is what `linkify` returns, and whose
    job is exactly to be escaped text plus the markup this file owns. A new interpolation that skips
    the escape is how a relative's `<img onerror=…>` becomes a live element on a cousin's screen.
    """
    js, _ = app_script()
    start = js.index("escapeHtml(value) {")
    end = js.index("wishlistHtml(text) {") + js[js.index("wishlistHtml(text) {"):].index("\n    },")
    renderer = js[start:end]
    assert renderer.count("escapeHtml") >= 6, "the renderer lost its escaping"
    unescaped = []
    for expression in re.findall(r"\$\{([^}]*)\}", renderer):
        stripped = expression.strip()
        if stripped.startswith("this.escapeHtml(") or stripped == "${body}" or stripped == "body":
            continue
        unescaped.append(stripped)
    assert not unescaped, f"interpolate through escapeHtml (or linkify's output): {unescaped}"
    assert "innerHTML" not in js, "the page must let Alpine own x-html, not assign HTML by hand"


def test_photo_urls_are_built_from_the_link_and_the_id_only():
    """An image URL on this page is exactly two values, both encoded.

    It is the page's only route to somebody else's bytes, so it must not be able to carry anything the
    server has not already named: the participant's own token and the id the server handed back. A
    `src` assembled from user text (a filename, a caption, a `data:` URL) would be a way to make the
    page load something it was never given.
    """
    js, _ = app_script()
    shot = re.search(r"shotUrl\(id\) \{(.*?)\n    \},", js, re.DOTALL)
    assert shot, "shotUrl is gone — the thumbnails have no URL builder"
    body = shot.group(1)
    assert "encodeURIComponent(this.token)" in body and "encodeURIComponent(id)" in body
    assert "file.name" not in body and "data:" not in body
    bound = re.findall(r':src="([^"]*)"', main.INDEX_HTML)
    assert bound and all("shotUrl(" in expression for expression in bound), \
        f"every <img> src must come from shotUrl: {bound}"


def test_the_limits_the_page_mirrors_are_the_servers():
    """The upload widget quotes limits to the family; quoting a number the server does not enforce is
    a promise the app cannot keep, and a missing one is a 413 with no explanation.
    """
    defaults = re.search(r"const DEFAULT_LIMITS = \{(.*)\};", main.INDEX_HTML).group(1)
    mirrored = set(re.findall(r"(\w+):", defaults))
    server = set(main.limits())
    assert server <= mirrored, f"the page has no fallback for {sorted(server - mirrored)}"
    assert {"max_images", "max_image_bytes", "max_pixels", "max_side", "image_types"} <= server


def test_the_console_links_to_each_persons_own_page():
    """The organizer can open what a relative sees, from the row they are already looking at.

    Two things are asserted because both broke elsewhere in this app's history. The href comes from
    `participantUrl`, the same builder the copy button and the mailed link use: a second place that
    assembles `?t=` is a second thing that can drift away from the link the family was sent. And the
    tab is opened `rel="noopener"`, which is not decoration — a `target="_blank"` page can reach back
    through `window.opener` into the console that opened it, and that console holds every link in the
    family.
    """
    link = re.search(r'<a [^>]*?:href="participantUrl\(p\)"[^>]*>', main.INDEX_HTML, re.DOTALL)
    assert link, "the roster has lost its link to a participant's own page"
    tag = link.group(0)
    assert 'target="_blank"' in tag, "the page would replace the console the organizer is working in"
    assert 'rel="noopener"' in tag, "the opened tab could reach back into the console"
    js, _ = app_script()
    builder = re.search(r"participantUrl\(person\) \{(.*?)\n    \},", js, re.DOTALL)
    assert builder and "encodeURIComponent(person.token)" in builder.group(1), \
        "the token goes into a URL: it has to be encoded where it is built"
