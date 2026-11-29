"""The two mails this app sends by itself: a co-giver note, and a changed gift list.

Neither send has an organizer behind it, which is where the interesting failures live:

* **the audience.** A note goes to the *other* givers of that person; a changed list goes to the givers
  of that person. Never the author (their own words are already on their card), never the household that
  shares the author's mailbox, never the person a note is about (that spoils the gift twice: the note,
  and the fact that somebody else is buying).
* **the timing.** Both fields save themselves while a relative is still thinking, so a mail is
  scheduled rather than sent: a debounce window so one thought produces one mail, and a cooldown so one
  change cannot mail the family over and over. Both clocks live in `mail_pending`, because a pending
  mail a container restart swallowed is a family that never learns what is taken.
* **the anonymity stays intact.** No author name, id, token or timestamp in a note mail. The timestamp
  is the one people forget: the card refuses to order its notes by time for exactly the reason a mail
  must not carry one either.
* **the save is never hostage to the mail.** A provider that refuses is logged, not shown to a relative
  as "your note did not save", and a mail that left once is never sent twice about the same change.

The scenario is three adults and one child: with one child on the roster every adult necessarily draws
that child, so "who shares this person" is known without asking the solver.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

import main
from conftest import ADMIN, add, set_config
from test_emails import StubTransport, configure_emails

CHILD = "Elina"
NOTE = "je prends le livre de cuisine"
LIST = "- un jeu de société\n- des feutres"
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

# Three adults, one child, each adult drawing one child: the only possible draw is three gifts for
# the same child, which is the situation the notes and both mails exist for.
RULES = dict(adult_draws_adult=0, adult_draws_child=1, child_draws_adult=0, child_draws_child=0)


def co_givers(client, addresses=("anna@exemple.ca", "bo@exemple.ca", "chat@exemple.ca"),
              child_address="kid@exemple.ca"):
    """The three households that drew the same child, with the handle each one writes a note with.

    `addresses` is a parameter because the two household cases (two co-givers at one mailbox, and the
    author at the same mailbox as a co-giver) are ordinary family facts, not exotic ones.
    """
    names = ("Anna", "Bo", "Chat")
    for name, address, group in zip(names, addresses, ("A", "B", "C")):
        add(client, name, "ADULT", group, email=address)
    add(client, CHILD, "CHILD", "K", email=child_address)
    set_config(client, **RULES)
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    givers = []
    for name, address in zip(names, addresses):
        person = next(p for p in client.get("/api/admin/state", headers=ADMIN).json()["participants"]
                      if p["name"] == name)
        card = client.get(f"/api/draw/{person['token']}").json()["assignments"][0]
        assert card["name"] == CHILD and card["co_givers"] == 3, "this roster must share the child"
        givers.append({"id": person["id"], "name": name, "token": person["token"],
                       "email": address, "handle": card["note_key"]})
    return givers


def kid(client):
    """The shared child, as a participant — the person whose list the three households shop from.

    A child's list is really written by their parents, which is why this roster gives the child an
    address at all: the household that edits a list must not be mailed about the edit.
    """
    person = next(p for p in client.get("/api/admin/state", headers=ADMIN).json()["participants"]
                  if p["name"] == CHILD)
    return {"id": person["id"], "name": CHILD, "token": person["token"], "email": person["email"]}


def write(client, giver, text=NOTE):
    return client.put(f"/api/draw/{giver['token']}/note", json={"to": giver["handle"], "text": text})


def edit_list(client, giver, text=LIST):
    return client.put(f"/api/draw/{giver['token']}/wishlist", json={"wishlist": text})


def notes_on(client, giver):
    """The notes on that giver's card for the shared child — the part this file does not own."""
    return client.get(f"/api/draw/{giver['token']}").json()["assignments"][0]["notes"]


def flush():
    """One tick of the worker, called by hand. The suite's worker ticks once an hour on purpose."""
    conn = main.connect()
    try:
        return main.flush_due_update_mails(conn)
    finally:
        conn.close()


def pending(kind, author_id, subject_id):
    """The two clocks of one change, read straight out of the database."""
    conn = main.connect()
    try:
        row = conn.execute("SELECT notify_at, notified_at FROM mail_pending "
                           "WHERE kind = ? AND author_id = ? AND subject_id = ?",
                           (kind, author_id, subject_id)).fetchone()
        return dict(row) if row else {"notify_at": "", "notified_at": ""}
    finally:
        conn.close()


def mail_to(stub, address):
    return next(mail for mail in stub.sent if mail["to"] == address)


def body(mail):
    return f"{mail['subject']} {mail['html']} {mail['text']}"


def mark_due(kind, author_id, subject_id=None):
    """Push a scheduled mail's window into the past, the way the clock does on its own.

    The suite never sleeps: a test that wants to see what happens when a window closes says so here,
    and the code path afterwards is the real one — the same due query the worker runs.
    """
    conn = main.connect()
    try:
        conn.execute(
            "UPDATE mail_pending SET notify_at = ? WHERE kind = ? AND author_id = ? "
            "AND (? = 0 OR subject_id = ?)",
            (main._iso(datetime.now(timezone.utc) - timedelta(seconds=1)), kind, author_id,
             0 if subject_id is None else 1, subject_id or 0))
    finally:
        conn.close()


def child_id(client):
    return next(p["id"] for p in client.get("/api/admin/state", headers=ADMIN).json()["participants"]
                if p["name"] == CHILD)


# --------------------------------------------------------------------------- #
# The two clocks: nothing is mailed at the moment of the write
# --------------------------------------------------------------------------- #


def test_a_saved_note_is_scheduled_and_not_mailed(client, monkeypatch):
    """The field autosaves while the person is still typing, so the send has to wait.

    This is the whole point of the debounce: a note box filled in three sittings is one mail, not
    three, and the sentence that arrives is the one the relative settled on.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setenv("MAIL_DEBOUNCE_S", "1200")
    first, _, _ = co_givers(client)

    assert write(client, first).status_code == 200
    assert stub.sent == [], "the mail left the moment the note was saved"
    due = pending("note", first["id"], child_id(client))["notify_at"]
    assert due, "the write scheduled nothing"
    assert main._parse_iso(due) > datetime.now(timezone.utc), "the window is not in the future"


def test_the_window_closes_and_the_note_finally_mails(client, monkeypatch):
    """A due mail is one tick away, and the mail carries the note as it now reads."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    assert write(client, first).status_code == 200
    assert flush() == 2, "the note did not reach the two other households when its window closed"
    assert sorted(mail["to"] for mail in stub.sent) == ["bo@exemple.ca", "chat@exemple.ca"]
    assert NOTE in stub.sent[0]["text"]


def test_editing_inside_the_window_sends_one_mail_with_the_last_version(client, monkeypatch):
    """Three saves, one envelope: the family reads what the relative ended up writing."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setenv("MAIL_DEBOUNCE_S", "1200")
    first, _, _ = co_givers(client)

    write(client, first, "je prends le livre")
    write(client, first, "non je prends le jeu")
    write(client, first, "finalement les légos")
    assert stub.sent == []

    # The window opened at the first save and no later save moved it, so closing it once is enough.
    mark_due("note", first["id"], child_id(client))
    assert flush() == 2
    assert len(stub.sent) == 2
    mail = mail_to(stub, "bo@exemple.ca")
    assert "légos" in body(mail), "the mail carried an old version of the note"
    assert "je prends le livre" not in body(mail), "a superseded version reached a relative's inbox"


def test_more_editing_never_pushes_the_window_back(client, monkeypatch):
    """A pending mail keeps its time, so a relative who saves forever still delivers.

    Without this rule, an edit every nineteen minutes would mail the family never — the debounce would
    starve the feature instead of pacing it.
    """
    configure_emails(monkeypatch)
    monkeypatch.setenv("MAIL_DEBOUNCE_S", "1200")
    first, _, _ = co_givers(client)

    write(client, first, "une première idée")
    due_at = pending("note", first["id"], child_id(client))["notify_at"]
    write(client, first, "une idée retravaillée")
    assert pending("note", first["id"], child_id(client))["notify_at"] == due_at, (
        "the second save postponed the mail instead of changing its text")


def test_the_cooldown_holds_the_next_mail_back(client, monkeypatch):
    """One change, one mail: a note rewritten four times an afternoon is not four envelopes."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setenv("MAIL_COOLDOWN_S", "7200")
    first, _, _ = co_givers(client)

    write(client, first, "je prends le livre de cuisine")
    assert flush() == 2
    stub.sent.clear()

    write(client, first, "finalement je prends le jeu")
    held = pending("note", first["id"], child_id(client))["notify_at"]
    assert main._parse_iso(held) > datetime.now(timezone.utc) + timedelta(minutes=60), (
        "the cooldown did not hold the second mail back")
    assert flush() == 0, "the same change mailed the family twice inside the cooldown"

    # And the new wording is still eventually told: the cooldown delays, it does not veto.
    mark_due("note", first["id"], child_id(client))
    assert flush() == 2
    assert "jeu" in body(mail_to(stub, "bo@exemple.ca")), "the final wording never arrived"


# --------------------------------------------------------------------------- #
# What a send may not do to the family or to the roster
# --------------------------------------------------------------------------- #


def test_two_ticks_send_one_mail_because_the_row_is_the_lock(client, monkeypatch):
    """The due row is claimed before the send, so a tick and a hand-flush cannot both mail.

    This is what makes the pending row safe: the worker, a manual flush and (in principle) a second
    process all run the same compare-and-set, and exactly one of them gets the row.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    assert flush() == 0, "a second tick mailed the same note again"
    assert len(stub.sent) == 2


def test_a_refusing_provider_never_undoes_the_note_and_never_retries_it(client, monkeypatch):
    """Two rules in one: the write already happened, and a failed mail is not mailed forty times.

    A provider that refuses loses that one envelope. The relative can save again to get it back, and
    editing the note in the meantime schedules a fresh one — which is the right recovery, because it is
    the family's own action rather than the worker hammering a server that is down.
    """
    configure_emails(monkeypatch)

    def refusal(**_kwargs):
        raise main.EmailSendError(422, "rejected by the provider")

    monkeypatch.setattr(main, "send_email", refusal)
    first, second, _ = co_givers(client)

    answer = write(client, first)
    assert answer.status_code == 200, "a failed mail turned a saved note into an error"
    assert notes_on(client, second) == [{"text": NOTE, "mine": False}], (
        "the note did not survive the failed send")
    assert flush() == 0
    assert flush() == 0, "a refused mail was retried on the next tick"


def test_a_server_that_cannot_send_mail_schedules_everything_and_sends_nothing(client, monkeypatch):
    """No key: the participant's page is unchanged and no envelope is attempted.

    The schedule still happens, which is deliberate — configuring the mail server later is an
    organizer's act, and a note written that same day should still reach the family.
    """
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("RESEND_FROM", raising=False)
    first, second, _ = co_givers(client)

    assert write(client, first).status_code == 200
    assert edit_list(client, kid(client)).status_code == 200
    assert pending("note", first["id"], child_id(client))["notify_at"], "the note scheduled nothing"
    assert flush() == 0, "an unconfigured server attempted a send"
    assert notes_on(client, second) == [{"text": NOTE, "mine": False}]


def test_the_waiting_lives_in_the_database_not_in_a_timer(client, monkeypatch):
    """A restart in the middle of a window still mails: nothing was held in memory to lose.

    The flush opens its own connection, which is exactly what the worker does after a container
    restart — so this is the restart case, without pretending to reboot anything.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setenv("MAIL_DEBOUNCE_S", "1200")
    first, _, _ = co_givers(client)

    write(client, first)
    mark_due("note", first["id"], child_id(client))
    assert flush() == 2, "a mail that was only pending in memory was lost"


def test_the_two_mails_share_one_send_budget_billed_to_the_person_who_changed_something(
        client, monkeypatch):
    """One ceiling for every mail this server sends, and the household that started it pays for it.

    Two things are pinned at once. The ceiling is shared with the link mails and the reminders, because
    the family's spam filter and Resend's free tier are sized for the total rather than per feature.
    And the bucket is the *participant*, because these mails go to other people's mailboxes: one
    relative editing their list forty times can only burn their own share, never the organizer's.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setattr(main, "EMAIL_SEND_LIMIT", 3)
    first, second, _ = co_givers(client)
    main.LIMITER.reset("email", f"note:{first['id']}")

    write(client, first)
    assert flush() == 2, "the first note should fit in a budget of three"
    assert main.LIMITER.count("email", "testclient") == 0, (
        "an automatic send was billed to the organizer's address")

    # A second change, the same afternoon: the budget is gone, so the mail waits instead of failing.
    stub.sent.clear()
    write(client, first, "je prends plutôt le jeu")
    assert flush() == 0, "the second note outran the send budget"
    assert pending("note", first["id"], child_id(client))["notify_at"], (
        "a full budget dropped the mail instead of delaying it")

    monkeypatch.setattr(main, "EMAIL_SEND_LIMIT", 30)
    mark_due("note", first["id"], child_id(client))
    assert flush() == 2, "the mail was lost rather than late"
    assert "jeu" in body(mail_to(stub, "bo@exemple.ca"))
    assert second["email"] in [mail["to"] for mail in stub.sent]


# --------------------------------------------------------------------------- #
# The link at the bottom of the mail
# --------------------------------------------------------------------------- #


def test_every_automatic_mail_carries_a_link_that_silences_it(client, monkeypatch):
    """A mail a family cannot silence is a mail that gets the whole family to stop reading.

    The link is not the participant's own token: that string opens their list, their pick and their
    photos, and a footer link travels in a mail that forwards easily.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, _ = co_givers(client)

    write(client, first)
    edit_list(client, kid(client))
    assert flush() == 5
    for mail in stub.sent:
        assert "/notifications/" in body(mail), "the mail offered no way to switch itself off"
        assert second["token"] not in mail["html"].split("/notifications/")[1], (
            "the unsubscribe link reused a participant token")
    assert any("Ne plus recevoir les notes" in body(mail) for mail in stub.sent)
    assert any("Ne plus recevoir les listes modifiées" in body(mail) for mail in stub.sent)


def token_for(mail):
    """The link this mail offers, exactly as printed in its HTML part."""
    match = re.search(r"/notifications/([A-Za-z0-9_.=-]+)", mail["html"])
    assert match, "the mail carried no unsubscribe link"
    return match.group(1)


def test_the_link_page_asks_and_the_button_answers(client, monkeypatch):
    """GET changes nothing; the POST on the same URL is what switches the mail off.

    A mail client's prefetcher or a security scanner follows links in an inbox. If the link itself
    acted, a family's settings would change by accident — so the page only shows the two switches and
    the buttons behind them are a form POST.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    mail = mail_to(stub, "bo@exemple.ca")
    token = token_for(mail)

    page = client.get(f"/notifications/{token}")
    assert page.status_code == 200
    assert "Notes des autres familles" in page.text and "Allumés" in page.text
    assert page.text.count("<form") == 2, "the page that can change something must show both switches"
    assert f'action="/notifications/{token}?enable=0"' in page.text
    flags = _flags(client, "bo@exemple.ca")
    assert flags == {"note": True, "wishlist": True}, "the GET changed something"

    page = client.post(f"/notifications/{token}?enable=0")
    assert page.status_code == 200
    assert "Éteints" in page.text
    assert _flags(client, "bo@exemple.ca")["note"] is False


def _flags(client, address):
    """The two switches as the database holds them for one mailbox."""
    conn = main.connect()
    try:
        row = conn.execute("SELECT MAX(note_mail) AS note, MAX(wishlist_mail) AS wishlist "
                           "FROM participants WHERE email = ?", (address,)).fetchone()
        return {"note": bool(row["note"]), "wishlist": bool(row["wishlist"])}
    finally:
        conn.close()


def test_switching_one_mail_off_silences_it_at_that_mailbox_only(client, monkeypatch):
    """The switch is a household's, and it is per kind.

    A relative who does not want note mails still hears that a list they shop from changed — those are
    different questions, and the mail that offers the switch says which one it is asking about.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    client.post(f"/notifications/{token_for(mail_to(stub, 'bo@exemple.ca'))}?enable=0")

    stub.sent.clear()
    write(client, first, "je prends le papier d’emballage")
    edit_list(client, kid(client))
    # Two mails, not three: that mailbox no longer hears about notes, and it still hears that a list it
    # shops from changed.
    assert flush() == 4, "the silenced mailbox still got the note mail, or the list mail was lost"
    note_mails = [mail for mail in stub.sent if "note" in mail["subject"]]
    assert [mail["to"] for mail in note_mails] == ["chat@exemple.ca"], (
        "the note mail arrived at a mailbox that had switched it off")
    assert "bo@exemple.ca" in [mail["to"] for mail in stub.sent], (
        "switching the notes off also silenced the list mail")
    assert _flags(client, "chat@exemple.ca") == {"note": True, "wishlist": True}, (
        "one household’s choice was applied to everybody")


def test_a_forged_or_stale_link_changes_nothing(client, monkeypatch):
    """The token is a signature, not a formality.

    One byte altered, or a token from another draw's secret, and the page says the link is no longer
    valid — rather than applying whatever the payload claims. A link in a mail can be forwarded,
    retyped and pasted from a screenshot; the page has to be able to say no.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    token = token_for(mail_to(stub, "bo@exemple.ca"))
    body, _, signature = token.partition(".")
    forged = f"{body}.{signature[:-1]}{'0' if signature[-1] != '0' else '1'}"

    page = client.post(f"/notifications/{forged}?enable=0")
    assert "plus valide" in page.text, "a forged token was treated as a real one"
    assert _flags(client, "bo@exemple.ca")["note"] is True, "a forged token changed a setting"

    page = client.post(f"/notifications/not-a-token?enable=0")
    assert page.status_code == 200 and "plus valide" in page.text

    # The message is the whole page. Offered the two switches anyway, the page tells a relative their
    # mails are "on" when nothing can be read or changed, and its buttons post to `/notifications/` with
    # an empty token — a route that does not exist, so the one thing they tried would have failed.
    for page in (client.get(f"/notifications/{forged}"),
                 client.get(f"/notifications/not-a-token"),
                 client.post(f"/notifications/not-a-token?enable=0")):
        assert page.status_code == 200 and "plus valide" in page.text
        assert "<form" not in page.text and "<button" not in page.text, "a dead link offered a button"
        assert "/notifications/?" not in page.text, "a dead link pointed at a route that does not exist"


def test_the_participant_page_carries_the_same_two_switches(client, monkeypatch):
    """The link in the mail stops a mail; the person's own page is where they start one again.

    A footer link is the only way to *stop* something arriving in an inbox, so it should not also be
    the only way to undo it — a relative who silenced the mails by accident has to be able to find that
    from the page they already use.
    """
    configure_emails(monkeypatch)
    first, _, _ = co_givers(client)
    card = client.get(f"/api/draw/{first['token']}").json()
    assert card["participant"]["mail"] == {"note": True, "wishlist": True}

    answer = client.put(f"/api/draw/{first['token']}/mail",
                        json={"note": False, "wishlist": True})
    assert answer.status_code == 200
    assert answer.json()["mail"] == {"note": False, "wishlist": True}
    assert (client.get(f"/api/draw/{first['token']}").json()["participant"]["mail"]
            == {"note": False, "wishlist": True})


def test_the_two_mails_survive_a_restart_of_the_worker(client, monkeypatch):
    """The thread is a detail; the database is the promise.

    Stopping and starting the worker must not lose a scheduled mail and must not start two threads
    mailing the same row.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    main.stop_update_mail_worker()
    main.start_update_mail_worker()
    thread = main._mail_thread
    main.start_update_mail_worker()
    assert main._mail_thread is thread, "starting the worker twice created a second thread"
    assert thread.daemon, "the worker could keep the process alive"
    try:
        mark_due("note", first["id"], child_id(client))
        assert flush() == 2
    finally:
        main.stop_update_mail_worker()


# --------------------------------------------------------------------------- #
# The two templates
# --------------------------------------------------------------------------- #


def sample_people():
    return [{"name": "Bo", "link": "https://tirage.example.org/?t=11111111-1111-4111-8111-111111111111"},
            {"name": "Chat", "link": "https://tirage.example.org/?t=22222222-2222-4222-8222-222222222222"}]


def test_both_templates_quote_their_content_and_substitute_every_placeholder():
    """A template with a hole left in it reaches a relative as a literal `{receiver}`."""
    for kind, build in (("note", main.build_note_email), ("wishlist", main.build_wishlist_email)):
        for language in ("fr", "en"):
            mail = build("Élina", "du bois de corde", sample_people(), "Réveillon Bernier", language,
                         assets_base="https://tirage.example.org",
                         opt_out="https://tirage.example.org/notifications/abc.def")
            text = body(mail)
            assert "Élina" in text and "du bois de corde" in text
            assert not PLACEHOLDER_RE.search(text), f"the {kind} mail left a placeholder in {language}"
            assert mail["subject"], f"the {kind} mail has no subject in {language}"


def test_a_wishlist_keeps_its_lines_and_never_becomes_a_set_of_links():
    """The list is somebody else's words, and the mail is not allowed to make them clickable.

    The page linkifies a wishlist because the page is the writer's own family looking at their own
    text. A mail is a different room: an address that turns into a link there is a promise this feature
    never made, and a forwardable one.
    """
    wishlist = "des crayons https://exemple.ca/piege\nun coupon: NOEL2026\n<a href=x>balise</a>"
    for language in ("fr", "en"):
        mail = main.build_wishlist_email("Élina", wishlist, sample_people(), "Réveillon", language,
                                         assets_base="https://tirage.example.org")
        assert "https://exemple.ca/piege" in mail["text"], "the list lost what it said"
        assert 'href="https://exemple.ca/piege"' not in mail["html"], "a typed URL became a link"
        assert "NOEL2026" in mail["text"]
        assert "<a href=x>" not in mail["html"], "the list was allowed to write its own markup"
        assert "&lt;a href=x&gt;" in mail["html"]
        assert "white-space:pre-wrap" in mail["html"], "the list lost its line breaks"


def test_a_note_is_escaped_the_same_way():
    """Same rule, other end of the pairing: the quotation is quoted, never executed."""
    note = '<script>piège</script> & "guillemets" <https://exemple.ca>'
    mail = main.build_note_email("Élina", note, sample_people(), "Réveillon", "fr",
                                 assets_base="https://tirage.example.org")
    assert "<script>" not in mail["html"]
    assert "&lt;script&gt;" in mail["html"]
    assert 'href="https://exemple.ca"' not in mail["html"]
    assert note in mail["text"], "the plain-text part lost what the note said"


def test_the_two_automatic_mails_wear_the_same_clothes_as_the_other_ones():
    """One house style, because a mail that looks different looks like it did not come from the family.

    The art is a PNG (Gmail re-serves images through its own proxy and refuses an SVG), the pine-and-gold
    shell, the same kicker. A template can drift from the others one class at a time, and nobody notices
    until a relative asks whether the mail is real.
    """
    for mail in (main.build_note_email("Élina", NOTE, sample_people()[:1], "Réveillon", "fr",
                                       assets_base="https://tirage.example.org"),
                 main.build_wishlist_email("Élina", LIST, sample_people()[:1], "Réveillon", "fr",
                                           assets_base="https://tirage.example.org")):
        for fragment in ('<img', '/static/email-gift.png', '/static/email-gift-strip.png',
                         'Réveillon', '#143c2e'):
            assert fragment in mail["html"], f"the automatic mail lost {fragment!r} of the chrome"


def test_the_organizer_can_preview_both_automatic_mails(client):
    """The organizer reads these mails before a relative does — there is no other way to see them.

    Neither send has a button anywhere, so without a preview the only way to learn what lands in a
    family's inbox is to become a family.
    """
    for state, needle in (("note", "je prends le livre de cuisine"), ("wishlist", "jeu de société")):
        answer = client.post("/api/admin/emails/preview", headers=ADMIN,
                             json={"state": state, "links": 2})
        assert answer.status_code == 200, answer.text
        mail = answer.json()
        assert needle in mail["text"], f"the {state} preview carries no sample content"
        assert "Aline" in mail["html"] and "/notifications/" in mail["html"], (
            f"the {state} preview is missing the readers or the way to silence it")
    english = client.post("/api/admin/emails/preview", headers=ADMIN,
                          json={"state": "wishlist", "language": "en"}).json()
    assert "board game" in english["text"] and "/notifications/" in english["text"]


def test_the_pending_clocks_and_the_two_switches_exist_after_a_migration(client, db):
    """The schema is the contract the worker is written against.

    A fresh database gets the table from the script; an existing one gets the participant columns from
    the migration list, defaulting to on — a family that never heard of the feature keeps receiving it.
    """
    conn = db()
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "mail_pending" in tables
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(participants)")}
    assert {"note_mail", "wishlist_mail"} <= columns
    rows = conn.execute("SELECT note_mail, wishlist_mail FROM participants").fetchall()
    assert all(row["note_mail"] == 1 and row["wishlist_mail"] == 1 for row in rows)
    assert conn.execute("SELECT COUNT(*) AS n FROM mail_pending").fetchone()["n"] == 0


@pytest.mark.parametrize("language", ["fr", "en"])
def test_both_templates_exist_in_both_languages(language):
    """Two headings and one label each, checked as the strings a relative would see."""
    french = language == "fr"
    cases = {"note": ("Une note pour Élina" if french else "A note about Élina",
                      "Anonyme" if french else "Anonymous", main.build_note_email),
             "wishlist": ("Élina vient de changer sa liste" if french
                          else "Élina changed their list",
                          "Sa liste d’idées" if french else "Their list",
                          main.build_wishlist_email)}
    for kind, (heading, label, build) in cases.items():
        mail = build("Élina", NOTE, sample_people()[:1], "Réveillon", language,
                     assets_base="https://x")
        assert heading in mail["html"], f"{kind} has no {language} heading"
        assert label in mail["html"], f"{kind} lost its {language} quotation label"
        assert mail["subject"].startswith("Élina —"), f"{kind} lost its subject in {language}"
        assert "Réveillon" in mail["subject"]
        assert NOTE in mail["text"], f"{kind} lost its content in the {language} text part"


NEW_MAIL_KEYS = (
    "subject_note", "heading_note", "body_note", "body_note_many", "note_by", "note_quote",
    "note_hint", "note_hint_many", "privacy_note",
    "subject_wishlist", "heading_wishlist", "body_wishlist", "body_wishlist_many", "wishlist_by",
    "wishlist_quote", "wishlist_hint", "wishlist_hint_many", "privacy_wishlist",
    "opt_out_note", "opt_out_wishlist", "opt_out_link_note", "opt_out_link_wishlist",
)


def test_the_new_copy_has_the_same_placeholders_in_both_languages():
    """A missing `{receiver}` renders literal braces in somebody's subject line.

    Every string the two mails show, because both templates share one copy table with the link mails
    and a hole in any of them is invisible until a relative screenshots it.
    """
    french, english = main.EMAIL_STRINGS["fr"], main.EMAIL_STRINGS["en"]
    for key in NEW_MAIL_KEYS:
        assert french[key].strip() and english[key].strip(), key
        assert sorted(PLACEHOLDER_RE.findall(french[key])) == sorted(
            PLACEHOLDER_RE.findall(english[key])), key
    for language in ("fr", "en"):
        page = main.UNSUBSCRIBE_STRINGS[language]
        assert page["title"].strip() and page["bad_link"].strip()
        assert set(page) == set(main.UNSUBSCRIBE_STRINGS["fr"]), language


def test_no_preview_ever_names_a_real_participant(client):
    """The preview is screenshot-able, and these two templates are the easiest ones to leak through.

    A note mail and a list mail both quote family text; the sample sentence and the sample names are the
    only content either one may carry.
    """
    add(client, "Ghislaine", "ADULT", "Bernier", email="g@exemple.ca")
    real = [p["name"] for p in client.get("/api/admin/state", headers=ADMIN).json()["participants"]]
    assert real
    for state in ("note", "wishlist"):
        for language in ("fr", "en"):
            answer = client.post("/api/admin/emails/preview", headers=ADMIN,
                                 json={"state": state, "language": language, "links": 2})
            assert answer.status_code == 200, answer.text
            mail = answer.json()
            for name in real:
                assert name not in mail["html"], f"{name} reached a {state} sample mail"
            assert "00000000-0000-0000-0000-000000000000" in mail["html"], (
                "the sample link is missing, so the check above proves nothing")


def test_the_two_switches_are_on_the_page_before_the_draw_too(client):
    """A family meets these choices before anybody is picked, not at the moment they are.

    A settings panel that only appears once the pairings exist is a panel that explains a mail the
    relative has already received — and the pre-draw payload is the one a relative reads while they are
    writing their ideas.
    """
    grown = add(client, "Anna", "ADULT", "A", email="anna@exemple.ca")
    add(client, CHILD, "CHILD", "K", email="kid@exemple.ca")
    card = client.get(f"/api/draw/{grown['token']}").json()
    assert card["status"] == "PENDING", "this roster must not be drawn yet"
    assert card["participant"]["mail"] == {"note": True, "wishlist": True}

    answer = client.put(f"/api/draw/{grown['token']}/mail", json={"note": False, "wishlist": False})
    assert answer.status_code == 200
    assert answer.json()["mail"] == {"note": False, "wishlist": False}
    assert (client.get(f"/api/draw/{grown['token']}").json()["participant"]["mail"]
            == {"note": False, "wishlist": False})


def test_a_link_that_has_expired_changes_nothing(client, monkeypatch):
    """The mail's link ages out, so a footer link forwarded around the family stops being a switch.

    The TTL is set to the past here rather than waited out: what matters is that the expiry is part of
    the signed body and is checked before anything is applied.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    monkeypatch.setattr(main, "UNSUBSCRIBE_TOKEN_TTL_S", -60)
    first, _, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    page = client.post(f"/notifications/{token_for(mail_to(stub, 'bo@exemple.ca'))}?enable=0")
    assert page.status_code == 200 and "plus valide" in page.text
    assert _flags(client, "bo@exemple.ca")["note"] is True, "an expired link flipped a setting"


def test_a_second_identical_save_schedules_nothing(client, monkeypatch):
    """A click is not news: re-saving your own unchanged sentence tells the family nothing."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    stub.sent.clear()
    write(client, first)
    assert pending("note", first["id"], child_id(client))["notify_at"] == "", (
        "an unchanged note scheduled a second mail")
    assert flush() == 0


def test_clearing_a_note_or_a_list_schedules_no_mail(client, monkeypatch):
    """An empty box deletes the line, and a mail announcing nothing quoted is noise.

    The others see the line disappear when they next open their card; there is no sentence to put in an
    envelope, and "the note is gone" is not something a relative can act on in a store.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    assert write(client, first, "").status_code == 200
    edit_list(client, first, "")
    assert flush() == 0, "clearing something mailed the family"
    assert stub.sent == []


# --------------------------------------------------------------------------- #
# Who is told
# --------------------------------------------------------------------------- #


def test_a_note_mails_the_other_two_households_and_nobody_else(client, monkeypatch):
    """The feature, in one test: one note, two mails, and the third party is nobody."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    assert write(client, first).status_code == 200
    assert flush() == 2
    assert sorted(mail["to"] for mail in stub.sent) == ["bo@exemple.ca", "chat@exemple.ca"], (
        "the note did not reach exactly the other two households")


def test_the_author_is_never_mailed_and_never_the_person_the_note_is_about(client, monkeypatch):
    """Two absences, one test, because both are the same mistake seen from either end.

    The author's own sentence is already on their card; mailing it back is noise. And the child is the
    last person who should learn that two other households are buying for them.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, _ = co_givers(client)

    write(client, first)
    flush()
    assert first["email"] not in [mail["to"] for mail in stub.sent]
    assert "kid@exemple.ca" not in [mail["to"] for mail in stub.sent]

    stub.sent.clear()
    write(client, second, "je prends le papier d’emballage")
    flush()
    assert sorted(mail["to"] for mail in stub.sent) == ["anna@exemple.ca", "chat@exemple.ca"], (
        "the second note reached the first author and the child")


def test_a_person_with_one_giver_gets_no_mail(client, monkeypatch):
    """The rule that makes the note box disappear also makes the mail impossible: nobody to tell.

    The row is dropped at flush time rather than refused at save time — the write is a person's own,
    and a solo pick is not their mistake to be told about.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    set_config(client, **RULES)
    adult = add(client, "Solo", "ADULT", "A", email="solo@exemple.ca")
    add(client, "Unique", "CHILD", "K", email="kid@exemple.ca")
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200
    handle = client.get(f"/api/draw/{adult['token']}").json()["assignments"][0]["note_key"]

    assert client.put(f"/api/draw/{adult['token']}/note",
                      json={"to": handle, "text": NOTE}).status_code == 200
    assert flush() == 0
    assert stub.sent == [], "a note with no co-giver mailed somebody"


def test_two_co_givers_at_one_mailbox_get_one_note_mail_carrying_both_links(client, monkeypatch):
    """One mailbox, one mail — the same rule every other send obeys, with no organizer to enforce it."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, third = co_givers(client, addresses=["anna@exemple.ca", "partage@exemple.ca",
                                                        "partage@exemple.ca"])

    assert write(client, first).status_code == 200
    assert flush() == 1, "one household received two note mails"
    mail = stub.sent[0]
    assert mail["to"] == "partage@exemple.ca"
    assert second["token"] in mail["html"] and third["token"] in mail["html"]
    assert "Salut Bo et Chat," in mail["text"], "the household mail did not greet both readers"
    assert "Pas besoin d’ouvrir vos liens" in mail["text"], "the plural mail kept the singular copy"
    assert "Anna" not in body(mail), "the mail named a reader's co-giver who is not at that address"


def test_an_author_never_mails_their_own_home_even_when_a_co_giver_shares_the_mailbox(client,
                                                                                      monkeypatch):
    """A couple can each draw the same cousin: two givers, one address, zero mail to that address.

    The rule is about the household, not the row — dropping only the author's participant id would
    leave their partner's row as a "recipient", and a family receiving their own anonymous sentence
    from their own app is the noise that makes people stop reading the real ones.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, third = co_givers(client, addresses=["partage@exemple.ca", "partage@exemple.ca",
                                                        "chat@exemple.ca"])

    assert write(client, first).status_code == 200
    assert flush() == 1
    assert [mail["to"] for mail in stub.sent] == ["chat@exemple.ca"], (
        "the author's own mailbox received the note it wrote")
    assert second["token"] not in body(stub.sent[0]), "a household was mailed its own second link"


def test_a_changed_list_mails_the_givers_and_not_the_owner(client, monkeypatch):
    """The second automatic mail, and its audience is the mirror image of the note's.

    A list is written for the people shopping from it, so *they* are the ones who hear about the change
    — and the owner never is: mail about one's own edits is the noise that trains a family to ignore the
    mails that matter. The child here is a person like any other, and the list is theirs.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, third = co_givers(client)

    assert edit_list(client, kid(client)).status_code == 200
    assert flush() == 3, "the three households shopping from that list were not all told"
    assert sorted(mail["to"] for mail in stub.sent) == ["anna@exemple.ca", "bo@exemple.ca",
                                                        "chat@exemple.ca"]
    assert "kid@exemple.ca" not in [mail["to"] for mail in stub.sent], (
        "the owner was mailed about their own list")
    mail = mail_to(stub, "bo@exemple.ca")
    assert CHILD in body(mail), "the mail did not say whose list changed"
    assert LIST in mail["text"], "the list itself did not reach the plain-text part"
    for giver in (first, second, third):
        others = [g["token"] for g in (first, second, third) if g is not giver]
        for token in others:
            assert token not in body(mail_to(stub, giver["email"])), (
                "a giver was handed somebody else's link")


def test_a_changed_list_never_mails_the_household_that_edited_it(client, monkeypatch):
    """A parent edits the child's list at their own mailbox: that mailbox is not a recipient.

    The SQL exclusion drops the owner's own row, and this is the case it cannot reach — the owner has no
    row among the givers, but their address is one of the givers' addresses.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    co_givers(client, addresses=["maison@exemple.ca", "bo@exemple.ca", "chat@exemple.ca"],
              child_address="maison@exemple.ca")

    assert edit_list(client, kid(client)).status_code == 200
    assert flush() == 2, "the editor's own mailbox was told about their own edit"
    assert sorted(mail["to"] for mail in stub.sent) == ["bo@exemple.ca", "chat@exemple.ca"]


# --------------------------------------------------------------------------- #
# Hygiene: what these sends may never do
# --------------------------------------------------------------------------- #


def test_the_mail_carries_the_note_and_never_names_who_wrote_it(client, monkeypatch, db):
    """Anonymity in an email, including the field a helpful developer would add next.

    The timestamp is the one that looks harmless — "Note ajoutée à 14:02" — and cannot exist: with two
    co-givers, arrival order *is* the pairing. So the row's own `updated_at` is read out of the database
    and required to be absent from every mail.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, second, _ = co_givers(client)

    write(client, first)
    assert flush() == 2
    conn = db()
    stamp = conn.execute("SELECT updated_at FROM notes WHERE author_id = ?",
                         (first["id"],)).fetchone()["updated_at"]
    assert stamp
    for mail in stub.sent:
        assert NOTE in body(mail), "the mail quoted nothing"
        assert "Anonyme" in body(mail), "the quotation was not attributed to Anonymous"
        for secret in (first["name"], first["token"], stamp):
            assert secret not in body(mail), f"a note mail leaked {secret!r}"
    assert second["token"] in mail_to(stub, second["email"])["html"]


def test_the_note_mail_leaves_nobody_marked_as_mailed(client, monkeypatch):
    """`email_sent_at` is the console's "has this person been invited yet".

    A coordination note is not an invitation, and note mails to a parent must not turn the roster's
    "Envoyer les liens" into a no-op that silently skips that household.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    first, _, _ = co_givers(client)

    write(client, first)
    edit_list(client, kid(client))
    assert flush() == 5, "no mail left, so the stamps below would prove nothing"
    assert all(person["email_sent_at"] is None
               for person in client.get("/api/admin/state", headers=ADMIN).json()["participants"])
