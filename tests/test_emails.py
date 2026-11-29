"""Email delivery: roster field, Resend transport, templates, endpoints.

The transport is stubbed in most of these — the point is the app's contract (who gets mailed,
what the mail contains, what gets stamped), not Resend's API. The tests near the bottom inspect
the actual outbound request instead, without leaving the process.
"""

import io
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import pytest

from conftest import ADMIN, add, png_size, set_config
from test_i18n import BANNED_FR

import main

# A "current release minus email" database — exactly what a live deployment carries.
OLD_SCHEMA = """
CREATE TABLE config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    event_title TEXT NOT NULL DEFAULT 'Christmas Gift Exchange',
    adult_draws_adult INTEGER NOT NULL DEFAULT 1,
    adult_draws_child INTEGER NOT NULL DEFAULT 2,
    child_draws_adult INTEGER NOT NULL DEFAULT 0,
    child_draws_child INTEGER NOT NULL DEFAULT 0,
    budget_note TEXT NOT NULL DEFAULT '',
    avoid_same_group INTEGER NOT NULL DEFAULT 1,
    is_locked INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO config (id) VALUES (1);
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
    FOREIGN KEY (giver_id) REFERENCES participants(id) ON DELETE CASCADE,
    FOREIGN KEY (receiver_id) REFERENCES participants(id) ON DELETE CASCADE,
    UNIQUE(giver_id, receiver_id)
);
"""

FESTIVE = dict(adult_draws_adult=1, adult_draws_child=1, child_draws_adult=0, child_draws_child=0)


class StubTransport:
    """Swap for main.send_email: records every send (with a timestamp), always accepts."""

    def __init__(self):
        self.sent = []

    def __call__(self, *, to, subject, html_body, text_body, ref_id):
        self.sent.append({"to": to, "subject": subject, "html": html_body, "text": text_body,
                          "ref_id": ref_id, "at": time.monotonic()})
        return "stub-message-id"


def configure_emails(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_real")
    monkeypatch.setenv("RESEND_FROM", "Tirage de Noël <tirage-noel@example.org>")


def roster(client):
    add(client, "Ghislaine", "ADULT", "Bernier", email="ghislaine@exemple.ca")
    add(client, "Réjean", "ADULT", "Bernier", email="rejean@exemple.ca")
    add(client, "Florent", "CHILD", "Bernier", email="")


def by_name(state_payload, name):
    return next(p for p in state_payload["participants"] if p["name"] == name)


# --------------------------------------------------------------------------- #
# Schema and migration
# --------------------------------------------------------------------------- #


def test_old_database_gains_the_email_columns_with_safe_defaults(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute("INSERT INTO participants (name, role, family_group, group_key, token) "
                 "VALUES ('Aline','ADULT','Roy','Roy','t1')")
    conn.commit()
    conn.close()

    monkeypatch.setenv("DB_PATH", str(path))
    main.init_db()
    main.init_db()  # idempotent

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    person = conn.execute("SELECT email, email_sent_at FROM participants WHERE id = 1").fetchone()
    config = conn.execute(
        "SELECT email_language, auto_email_on_draw FROM draws WHERE id = 1").fetchone()
    conn.close()
    assert person["email"] == "" and person["email_sent_at"] is None
    assert config["email_language"] == "fr" and config["auto_email_on_draw"] == 0


def test_limits_advertise_the_email_field(client):
    assert client.get("/api/limits").json()["email"] == main.MAX_EMAIL


# --------------------------------------------------------------------------- #
# Roster field: free-text in, editable, locked-draw rules
# --------------------------------------------------------------------------- #


def test_email_is_free_text_and_normalized(client):
    created = add(client, "Lise", "ADULT", "Roy", email="  Lise.Roy@Exemple.CA  ")
    assert created["email"] == "lise.roy@exemple.ca"
    weird = add(client, "Oncle Gaétan", "ADULT", "Roy", email="pas un email")
    assert weird["email"] == "pas un email"  # stored, never refused — flagging is the UI's job


def test_admin_can_edit_a_participant(client):
    created = add(client, "Réjean", "ADULT", "Roy", email="vieux@exemple.ca")
    response = client.put(f"/api/admin/participants/{created['id']}", headers=ADMIN,
                          json={"name": "Réjean", "email": "neuf@exemple.ca"})
    assert response.status_code == 200, response.text
    updated = response.json()["participant"]
    assert updated["email"] == "neuf@exemple.ca"
    assert updated["token"] == created["token"], "editing must not burn the participant's link"


def test_editing_the_email_clears_the_sent_stamp(client, monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setattr(main, "send_email", StubTransport())
    created = add(client, "Ghislaine", "ADULT", "Bernier", email="vieux@exemple.ca")
    client.post(f"/api/admin/participants/{created['id']}/email", headers=ADMIN)
    assert by_name(client.get("/api/admin/state", headers=ADMIN).json(),
                   "Ghislaine")["email_sent_at"] is not None

    client.put(f"/api/admin/participants/{created['id']}", headers=ADMIN,
               json={"email": "neuf@exemple.ca"})
    row = by_name(client.get("/api/admin/state", headers=ADMIN).json(), "Ghislaine")
    assert row["email"] == "neuf@exemple.ca"
    assert row["email_sent_at"] is None, "the old send went somewhere else"


def test_while_locked_only_the_email_is_editable(client):
    created = add(client, "Lise", "ADULT", "Roy", email="lise@exemple.ca")
    add(client, "Paul", "ADULT", "Tremblay")
    add(client, "Florent", "CHILD", "Roy")
    set_config(client, **FESTIVE)
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    fixed = client.put(f"/api/admin/participants/{created['id']}", headers=ADMIN,
                       json={"email": "lise.corrige@exemple.ca"})
    assert fixed.status_code == 200, fixed.text

    rename = client.put(f"/api/admin/participants/{created['id']}", headers=ADMIN,
                        json={"name": "Lise Marie"})
    assert rename.status_code == 400
    assert "locked" in rename.json()["detail"]


def test_edit_unknown_or_empty_is_refused(client):
    assert client.put("/api/admin/participants/999", headers=ADMIN,
                      json={"email": "x@y.ca"}).status_code == 404
    created = add(client, "Paul", "ADULT", "Roy")
    assert client.put(f"/api/admin/participants/{created['id']}", headers=ADMIN,
                      json={}).status_code == 422


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #


def test_without_a_key_the_feature_is_off_everywhere(client, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    roster(client)
    state = client.get("/api/admin/state", headers=ADMIN).json()
    assert state["email_enabled"] is False
    assert client.post("/api/admin/emails", headers=ADMIN).status_code == 503
    person = state["participants"][0]
    assert client.post(f"/api/admin/participants/{person['id']}/email",
                       headers=ADMIN).status_code == 503
    # the preview still works: seeing the template never needs credentials
    assert client.post("/api/admin/emails/preview", headers=ADMIN, json={}).status_code == 200


def test_a_key_with_no_sender_address_is_not_configured(client, monkeypatch):
    """Half a mail setup has to read as off, not as "your relatives' inbox is broken".

    `send_email` refuses when the sender address is missing; if the console only asked for the key, its
    buttons would light up and every row of the report would come back blaming the provider.
    """
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_not_real")
    monkeypatch.delenv("RESEND_FROM", raising=False)
    roster(client)
    assert client.get("/api/admin/state", headers=ADMIN).json()["email_enabled"] is False
    assert client.post("/api/admin/emails", headers=ADMIN).status_code == 503
    assert client.post("/api/admin/emails/reminder", headers=ADMIN).status_code == 503


def test_send_one_stamps_and_carries_only_that_participants_link(client, monkeypatch):
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    roster(client)
    ghislaine = by_name(client.get("/api/admin/state", headers=ADMIN).json(), "Ghislaine")

    response = client.post(f"/api/admin/participants/{ghislaine['id']}/email", headers=ADMIN)
    assert response.status_code == 200, response.text

    assert len(stub.sent) == 1
    mail = stub.sent[0]
    assert mail["to"] == "ghislaine@exemple.ca"
    assert f"/?t={ghislaine['token']}" in mail["html"]
    # A link in an email is only worth what it resolves to: follow it and demand the interface,
    # not a JSON 404. This is the check that the first real send failed — the mail carried the
    # API's path shape (`/draw/<uuid>`), a route the server never served.
    href = re.search(r'href="(https?://[^"]*/\?t=[0-9a-f-]{36})"', mail["html"]).group(1)
    where = urllib.parse.urlparse(href)
    landing = client.get(f"{where.path}?{where.query}")
    assert landing.status_code == 200, href
    assert "landing" in landing.text or "giftExchange" in landing.text
    assert "text/html" in landing.headers["content-type"]
    assert ghislaine["token"] in landing.text or "?t=" in landing.text
    assert ghislaine["name"] in mail["subject"], "the mailbox sorts by subject; the name must be in it"
    # the mail names its own recipient and nobody else — no roster leak, no pairing
    assert "Réjean" not in mail["html"] and "Florent" not in mail["html"]
    assert mail["ref_id"] == f"gift-exchange-{ghislaine['id']}"

    row = by_name(client.get("/api/admin/state", headers=ADMIN).json(), "Ghislaine")
    assert row["email_sent_at"] is not None


def test_free_text_nonsense_is_skipped_at_send_time_not_at_save_time(client, monkeypatch):
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    created = add(client, "Oncle Gaétan", "ADULT", "Roy", email="gaetan (téléphone)")
    response = client.post(f"/api/admin/participants/{created['id']}/email", headers=ADMIN)
    assert response.status_code == 422
    assert response.json()["detail"] == main.EMAIL_NO_ADDRESS
    assert stub.sent == [], "a doomed address must not spend an API call"


def test_bulk_send_reports_row_by_row(client, monkeypatch):
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Ghislaine", "ADULT", "Bernier", email="g@exemple.ca")
    add(client, "Réjean", "ADULT", "Bernier", email="r@exemple.ca")
    add(client, "Sans-Adresse", "ADULT", "Roy")

    response = client.post("/api/admin/emails", headers=ADMIN)
    assert response.status_code == 200
    report = response.json()
    assert (report["sent"], report["failed"]) == (2, 1)
    results = {r["name"]: r for r in report["results"]}
    assert results["Sans-Adresse"]["reason"] == main.EMAIL_NO_ADDRESS
    assert {m["to"] for m in stub.sent} == {"g@exemple.ca", "r@exemple.ca"}


# --------------------------------------------------------------------------- #
# Throttling: providers have request ceilings, inboxes have patience
# --------------------------------------------------------------------------- #


def test_bulk_sends_one_email_per_mailbox_carrying_every_link(client, monkeypatch):
    """Three kids at their parent's address cost one mail with three links, not three mails.

    The old behaviour was "interleave so the repeats are spaced out"; this is the stronger promise —
    there is no repeat at all. A burst of near-identical mails in one inbox reads as abuse both to a
    spam filter and to a tired parent.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    for name in ("Enfant Un", "Enfant Deux", "Enfant Trois"):
        add(client, name, "CHILD", "Bernier", email="parent@exemple.ca")
    add(client, "Oncle", "ADULT", "Roy", email="oncle@exemple.ca")

    report = client.post("/api/admin/emails", headers=ADMIN).json()
    assert [m["to"] for m in stub.sent] == ["parent@exemple.ca", "oncle@exemple.ca"]
    assert (report["sent"], report["messages"]) == (4, 2), "four people, two mailboxes, two sends"

    family_mail = next(m for m in stub.sent if m["to"] == "parent@exemple.ca")
    for name in ("Enfant Un", "Enfant Deux", "Enfant Trois"):
        assert name in family_mail["subject"], f"{name} missing from the subject"
        assert name in family_mail["html"], f"{name}'s link missing from the mail"
    assert "Oncle" not in family_mail["html"], "a household mail leaked an outsider's link"
    outsider = next(m for m in stub.sent if m["to"] == "oncle@exemple.ca")
    assert "Enfant Un" not in outsider["html"], "the single person at another address got the family"


def test_a_single_row_send_still_groups_the_household(client, monkeypatch):
    """One row's "Envoyer" click sends the household, so clicking it per relative cannot stack mails."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Enfant Un", "CHILD", "Bernier", email="parent@exemple.ca")
    add(client, "Enfant Deux", "CHILD", "Bernier", email="parent@exemple.ca")
    ids = [person["id"] for person in client.get("/api/admin/state", headers=ADMIN).json()["participants"]]

    first = client.post(f"/api/admin/participants/{ids[0]}/email", headers=ADMIN).json()
    assert first["messages"] == 1 and first["with"] == ["Enfant Deux"]
    second = client.post(f"/api/admin/participants/{ids[1]}/email", headers=ADMIN).json()
    assert second["with"] == ["Enfant Un"]
    assert len(stub.sent) == 2, "two clicks, two mails — but each one already held both links"
    assert all("Enfant Un" in mail["html"] and "Enfant Deux" in mail["html"] for mail in stub.sent)


def test_same_address_sends_keep_their_distance(client, monkeypatch):
    """Two sends to one mailbox (two clicks, or a bulk run right after a single send) stay spaced."""
    configure_emails(monkeypatch)
    monkeypatch.setenv("EMAIL_SAME_ADDRESS_GAP_S", "1")
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_MS", "0")
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Enfant Un", "CHILD", "Bernier", email="parent@exemple.ca")
    add(client, "Enfant Deux", "CHILD", "Roy", email="roy@exemple.ca")
    ids = [person["id"] for person in client.get("/api/admin/state", headers=ADMIN).json()["participants"]]

    client.post(f"/api/admin/participants/{ids[0]}/email", headers=ADMIN)
    client.post("/api/admin/emails", headers=ADMIN)   # the bulk run re-mails that same mailbox
    assert [m["to"] for m in stub.sent] == ["parent@exemple.ca", "parent@exemple.ca", "roy@exemple.ca"]
    gap = stub.sent[1]["at"] - stub.sent[0]["at"]
    assert gap >= 0.95, f"two mails to one inbox {gap:.2f}s apart"


def test_global_spacing_holds_across_different_addresses(client, monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_MS", "60")
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    for name, mail in (("A", "a@x.ca"), ("B", "b@x.ca"), ("C", "c@x.ca"), ("D", "d@x.ca")):
        add(client, name, "ADULT", "Roy", email=mail)

    client.post("/api/admin/emails", headers=ADMIN)
    gaps = [b["at"] - a["at"] for a, b in zip(stub.sent, stub.sent[1:])]
    assert len(gaps) == 3
    assert all(g >= 0.05 for g in gaps), gaps


def test_provider_429_gets_exactly_one_polite_retry(monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setenv("EMAIL_RETRY_AFTER_S", "0")
    calls = []

    def flaky(request, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError("https://api.resend.com/emails", 429,
                                         "Too Many Requests", {},
                                         io.BytesIO(b'{"message":"rate limited"}'))
        return fake_response({"id": "second-time-lucky"})

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    assert main.send_email(to="g@exemple.ca", subject="s", html_body="h", text_body="t",
                           ref_id="r") == "second-time-lucky"
    assert len(calls) == 2


def test_a_second_429_is_reported_not_retried_forever(monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setenv("EMAIL_RETRY_AFTER_S", "0")
    calls = []

    def always_429(request, timeout):
        calls.append(1)
        raise urllib.error.HTTPError("https://api.resend.com/emails", 429, "Too Many Requests",
                                     {}, io.BytesIO(b'{"message":"rate limited"}'))

    monkeypatch.setattr(urllib.request, "urlopen", always_429)
    with pytest.raises(main.EmailSendError) as caught:
        main.send_email(to="g@exemple.ca", subject="s", html_body="h", text_body="t", ref_id="r")
    assert caught.value.status == 429
    assert len(calls) == 2


def test_throttle_state_is_process_wide(client, monkeypatch):
    """A manual single send fired right after a bulk run still respects the gate."""
    configure_emails(monkeypatch)
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_MS", "80")
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    a = add(client, "A", "ADULT", "Roy", email="a@x.ca")
    b = add(client, "B", "ADULT", "Roy", email="b@x.ca")

    client.post("/api/admin/emails", headers=ADMIN)          # bulk: A and B
    client.post(f"/api/admin/participants/{b['id']}/email", headers=ADMIN)  # manual follow-up
    gaps = [y["at"] - x["at"] for x, y in zip(stub.sent, stub.sent[1:])]
    assert len(gaps) == 2 and all(g >= 0.07 for g in gaps), gaps


def test_provider_refusal_is_reported_and_leaves_no_stamp(client, monkeypatch):
    configure_emails(monkeypatch)

    def refusal(*, to, subject, html_body, text_body, ref_id):
        raise main.EmailSendError(422, "rejected the address")

    monkeypatch.setattr(main, "send_email", refusal)
    created = add(client, "Ghislaine", "ADULT", "Bernier", email="g@exemple.ca")
    response = client.post(f"/api/admin/participants/{created['id']}/email", headers=ADMIN)
    assert response.status_code == 422
    assert response.json()["detail"] == main.EMAIL_SEND_FAILED
    row = by_name(client.get("/api/admin/state", headers=ADMIN).json(), "Ghislaine")
    assert row["email_sent_at"] is None


def test_reset_clears_the_stamps_but_keeps_the_addresses(client, monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setattr(main, "send_email", StubTransport())
    created = add(client, "Ghislaine", "ADULT", "Bernier", email="g@exemple.ca")
    client.post(f"/api/admin/participants/{created['id']}/email", headers=ADMIN)
    assert by_name(client.get("/api/admin/state", headers=ADMIN).json(),
                   "Ghislaine")["email_sent_at"] is not None

    assert client.post("/api/admin/reset", headers=ADMIN).status_code == 200
    row = by_name(client.get("/api/admin/state", headers=ADMIN).json(), "Ghislaine")
    assert row["email_sent_at"] is None
    assert row["email"] == "g@exemple.ca"


def test_auto_email_on_draw_is_off_by_default_and_sends_when_on(client, monkeypatch):
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    roster(client)

    set_config(client, **FESTIVE)
    quiet = client.post("/api/admin/draw", headers=ADMIN)
    assert quiet.status_code == 200 and "emails" not in quiet.json()
    assert stub.sent == []
    assert client.post("/api/admin/reset", headers=ADMIN).status_code == 200

    set_config(client, **FESTIVE, auto_email_on_draw=True)
    drawn = client.post("/api/admin/draw", headers=ADMIN)
    assert drawn.status_code == 200
    assert drawn.json()["emails"]["sent"] == 2  # Florent has no address and is simply not mailed
    assert all(m["to"] in {"ghislaine@exemple.ca", "rejean@exemple.ca"} for m in stub.sent)


def test_the_auto_send_after_a_draw_mails_the_ready_copy_not_the_pending_one(client, monkeypatch):
    """A mail sent by "draw and send" has to say the draw is done — and this failed once.

    The copy choice is the state `send_link_emails` reads from `config_row["is_locked"]`, and `run_draw`
    reads its settings row *before* it locks. So the one send that always launches immediately after a
    draw carried the pending copy: "Le tirage n’a pas encore été fait", in a mail whose link opens
    straight onto the reveal. Reading the row once and passing it along is right everywhere except for
    the single column that caller just changed.

    The first half matters as much as the second: a send *before* the draw must still say "not yet",
    otherwise a green test here would only prove the flag is stuck on.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    roster(client)

    set_config(client, **FESTIVE, auto_email_on_draw=False)
    before = client.post("/api/admin/emails", headers=ADMIN)
    assert before.status_code == 200 and before.json()["sent"] == 2
    assert stub.sent, "the pre-draw send mailed nothing, so the direction below proves nothing"
    for mail in stub.sent:
        assert "Le tirage n’a pas encore été fait" in mail["html"], mail["subject"]

    stub.sent.clear()
    set_config(client, **FESTIVE, auto_email_on_draw=True)
    drawn = client.post("/api/admin/draw", headers=ADMIN)
    assert drawn.status_code == 200 and drawn.json()["emails"]["sent"] == 2
    assert stub.sent, "auto-email on draw mailed nothing"
    for mail in stub.sent:
        assert "ton lien secret" in mail["subject"], mail["subject"]
        assert "Ton lien secret est prêt" in mail["html"]
        assert "Le tirage est fait." in mail["html"]
        assert "Le tirage n’a pas encore été fait" not in mail["html"]

    # Scope of the bug, pinned: the manual send button always read its settings at send time, so it
    # said "ready" on this same locked draw all along. Only the auto-send inherited the stale row.
    stub.sent.clear()
    someone = client.get("/api/admin/state", headers=ADMIN).json()["participants"][0]["id"]
    single = client.post(f"/api/admin/participants/{someone}/email", headers=ADMIN)
    assert single.status_code == 200
    assert stub.sent and "ton lien secret" in stub.sent[0]["subject"]


def test_email_language_is_one_event_wide_choice(client, monkeypatch):
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    created = add(client, "Alec", "ADULT", "Chamberland", email="alec@exemple.ca")

    assert client.put("/api/admin/config", headers=ADMIN,
                      json={"email_language": "de"}).status_code == 422
    set_config(client, email_language="en")
    client.post(f"/api/admin/participants/{created['id']}/email", headers=ADMIN)
    assert "Open my link" in stub.sent[0]["html"]
    assert "Ouvrir mon lien" not in stub.sent[0]["html"]


# --------------------------------------------------------------------------- #
# The reminder: ask the people whose own wishlist is empty
# --------------------------------------------------------------------------- #


def reminder_roster(client):
    """Five relatives: one with ideas, two without (one of them a box of spaces), one elsewhere with
    ideas, one with neither an address nor ideas. That last one is the interesting row — a reminder
    that cannot go anywhere has to be reported, not counted as sent."""
    add(client, "Ghislaine", "ADULT", "Bernier", email="ghislaine@exemple.ca", wishlist="Deux coupes à vin")
    add(client, "Réjean", "ADULT", "Bernier", email="ghislaine@exemple.ca", wishlist="")
    add(client, "Florent", "CHILD", "Bernier", email="ghislaine@exemple.ca", wishlist="   ")
    add(client, "Pauline", "ADULT", "Chamberland", email="pauline@exemple.ca", wishlist="Un livre")
    return add(client, "Odile", "ADULT", "Chamberland", email="", wishlist="")


def test_the_reminder_names_only_the_people_with_nothing_written(client, monkeypatch):
    """The whole feature in one test: one mail per mailbox, and inside it only the people who need it.

    Ghislaine and Florent share the Bernier mailbox with Réjean. A reminder about Réjean and Florent
    therefore lands in Ghislaine's inbox — which is exactly why the mail must not carry her link too:
    a nudge about two people is not a licence to re-send a third person's credential.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    odile = reminder_roster(client)

    response = client.post("/api/admin/emails/reminder", headers=ADMIN)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["asked"] == 3, "Réjean, Florent and Odile have nothing written"
    assert report["sent"] == 2 and report["failed"] == 1, "Odile has no address and cannot be mailed"
    assert report["messages"] == 1, "two people at one mailbox is one email"

    assert len(stub.sent) == 1
    mail = stub.sent[0]
    assert mail["to"] == "ghislaine@exemple.ca"
    assert "Réjean et Florent" in mail["subject"]
    state = client.get("/api/admin/state", headers=ADMIN).json()
    tokens = {person["name"]: person["token"] for person in state["participants"]}
    assert f"/?t={tokens['Réjean']}" in mail["html"] and f"/?t={tokens['Florent']}" in mail["html"]
    for name in ("Ghislaine", "Pauline", "Odile"):
        assert tokens[name] not in mail["html"], f"{name}'s link rode along in a reminder"
        assert name not in mail["text"], f"{name} was named in a reminder that is not about them"

    skipped = next(row for row in report["results"] if row["name"] == "Odile")
    assert not skipped["ok"] and skipped["reason"] == main.EMAIL_NO_ADDRESS

    # The shared stamp is deliberate: the column answers "did a mail about this person's link leave?",
    # and a reminder is one. The two people who already wrote their ideas get nothing and stay blank.
    sent_at = {person["name"]: person["email_sent_at"] for person in
               client.get("/api/admin/state", headers=ADMIN).json()["participants"]}
    assert sent_at["Réjean"] and sent_at["Florent"]
    assert not sent_at["Ghislaine"] and not sent_at["Pauline"] and not sent_at[odile["name"]]


def test_a_box_of_spaces_is_not_an_idea(client, monkeypatch):
    """The rule the console shows and the rule that picks recipients have to be one rule.

    A wishlist of nothing but spaces saves fine — the participant page trims on send, but a relative
    who typed a space and left is precisely the person the reminder is for.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Florent", "CHILD", "Bernier", email="florent@exemple.ca", wishlist=" \t ")

    assert client.post("/api/admin/emails/reminder", headers=ADMIN).status_code == 200
    assert len(stub.sent) == 1
    assert "Ta liste d’idées est vide" in stub.sent[0]["html"]


def test_when_everybody_wrote_their_ideas_the_answer_says_so(client, monkeypatch):
    """Not "no email address": the organizer would go looking for a field that is fine."""
    configure_emails(monkeypatch)
    monkeypatch.setattr(main, "send_email", StubTransport())
    add(client, "Ghislaine", "ADULT", "Bernier", email="ghislaine@exemple.ca", wishlist="Coupes")

    response = client.post("/api/admin/emails/reminder", headers=ADMIN)
    assert response.status_code == 422
    assert response.json()["detail"] == main.NO_MISSING_IDEAS


def test_the_reminder_is_not_the_link_email(client, monkeypatch):
    """Same layout, different ask — and the same words before and after the draw, on purpose.

    The link mail changes when the draw locks ("here is your link" → "the gift is waiting"). The
    reminder's ask does not depend on the draw at all, so it has one pair of strings; inventing a
    before/after pair would be three more paragraphs for a parent's inbox to sort through.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    reminder_roster(client)
    set_config(client, **FESTIVE)

    before = client.post("/api/admin/emails/reminder", headers=ADMIN)
    assert before.status_code == 200
    pending_words = stub.sent[0]["html"]
    assert "liste d’idées" in pending_words
    assert "Ton lien secret est prêt" not in pending_words
    assert "Le tirage n’a pas encore été fait" not in pending_words

    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200
    stub.sent.clear()
    after = client.post("/api/admin/emails/reminder", headers=ADMIN)
    assert after.status_code == 200, "a reminder is not gated on the draw being open"
    assert stub.sent[0]["html"] == pending_words, "the reminder changed with the draw"


def test_a_reminder_after_a_draw_says_nothing_about_who_picks_who(client, db, monkeypatch):
    """The reminder is an email the organizer may forward, so it stays as blind as the console.

    It goes out while the draw is locked, which is exactly when the roster knows who is buying for
    whom — and now the `notes` table exists too, holding sentences like "je prends le livre". The mail
    may carry the reader's own link and their own blank wishlist; nothing else.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    reminder_roster(client)
    set_config(client, adult_draws_adult=2, adult_draws_child=0,
               child_draws_adult=0, child_draws_child=0)
    assert client.post("/api/admin/draw", headers=ADMIN).status_code == 200

    # A real note between two co-givers, so the leak below is a sentence that actually exists.
    state = client.get("/api/admin/state", headers=ADMIN).json()
    giver = state["participants"][0]
    card = client.get(f"/api/draw/{giver['token']}").json()["assignments"][0]
    note = "je prends le livre de cuisine"
    assert client.put(f"/api/draw/{giver['token']}/note",
                      json={"to": card["note_key"], "text": note}).status_code == 200

    assert client.post("/api/admin/emails/reminder", headers=ADMIN).status_code == 200
    body = " ".join(f"{mail['subject']} {mail['html']} {mail['text']}" for mail in stub.sent)
    assert note not in body, "a coordination note travelled in an email"

    conn = db()
    handles = [row["note_key"] for row in conn.execute("SELECT note_key FROM assignments")]
    conn.close()
    assert handles, "the draw produced no pairing, so this proves nothing"
    assert not [handle for handle in handles if handle in body], \
        "a note handle travelled in an email: it would let a stranger write one"

    # Every recipient's own name may appear; nobody else's may.
    for person in state["participants"]:
        if person["name"] in ("Réjean", "Florent"):
            continue
        assert person["name"] not in body, f"{person['name']} was named in someone else's reminder"


def test_reminders_are_scoped_to_the_draw_being_organised(client, monkeypatch):
    """Two families on one server: nudging the Bernier exchange must not touch the office swap."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    reminder_roster(client)

    second = client.post("/api/admin/draws", headers=ADMIN,
                         json={"event_title": "Réveillon au bureau"}).json()["draw"]
    client.post("/api/admin/participants", headers=ADMIN, params={"draw_id": second["id"]},
                json={"name": "Alec", "role": "ADULT", "family_group": "Chamberland",
                      "group_key": "Chamberland", "wishlist": "", "email": "alec@exemple.ca"})

    first = client.post("/api/admin/emails/reminder", headers=ADMIN,
                        params={"draw_id": 1}).json()
    assert first["asked"] == 3 and first["messages"] == 1
    assert [mail["to"] for mail in stub.sent] == ["ghislaine@exemple.ca"], \
        "the first draw mailed outside itself"
    stub.sent.clear()

    both = client.post("/api/admin/emails/reminder", headers=ADMIN,
                       params={"draw_id": second["id"]}).json()
    assert both["asked"] == 1, "the second draw has exactly one empty wishlist (Alec)"
    assert [mail["to"] for mail in stub.sent] == ["alec@exemple.ca"]


def test_the_reminder_shares_the_budget_of_every_other_send(client, monkeypatch):
    """A reminder is a send. If it had its own counter, "links + reminders" could double the mail a
    minute that the provider and the family's spam filter were sized for."""
    configure_emails(monkeypatch)
    # Two sends are budgeted by this roster: the Bernier mailbox, plus the person with no address, who
    # stays a group of one so the report can name them. With that ceiling, the reminder's own second
    # click — and the bulk send after it — are refused by the same counter.
    monkeypatch.setattr(main, "EMAIL_SEND_LIMIT", 2)
    monkeypatch.setattr(main, "send_email", StubTransport())
    reminder_roster(client)

    assert client.post("/api/admin/emails/reminder", headers=ADMIN).status_code == 200
    assert client.post("/api/admin/emails/reminder", headers=ADMIN).status_code == 429
    assert client.post("/api/admin/emails", headers=ADMIN).status_code == 429


def test_the_preview_can_show_the_reminder_in_both_languages(client):
    """The organizer reads the words before firing seven of them at relatives."""
    single = client.post("/api/admin/emails/preview", headers=ADMIN,
                         json={"state": "reminder", "language": "fr"}).json()
    assert "Ta liste d’idées est vide" in single["html"]
    assert "Salut Aline," in single["text"]
    assert "Ton lien secret" not in single["subject"]

    many = client.post("/api/admin/emails/preview", headers=ADMIN,
                       json={"state": "reminder", "language": "fr", "links": 3}).json()
    assert "Des listes d’idées sont vides" in many["html"]
    assert "Vous êtes 3 ici à n’avoir encore rien écrit" in many["html"]

    english = client.post("/api/admin/emails/preview", headers=ADMIN,
                          json={"state": "reminder", "language": "en", "links": 2}).json()
    assert "Your wishlists are empty" not in english["html"]      # that heading is the *links* mail's
    assert "Some wishlists are empty" in english["html"]
    assert "There are 2 of you at this address" in english["html"]

    assert client.post("/api/admin/emails/preview", headers=ADMIN,
                       json={"state": "nagging", "language": "fr"}).status_code == 422


def test_the_reminder_copy_is_plain_french_like_the_rest_of_the_mail(client):
    """The same copy rules the interface has, applied to the newest strings."""
    for key in ("title_reminder", "body_reminder", "subject_reminder", "title_many_reminder",
                "body_many_reminder", "subject_many_reminder"):
        for language in ("fr", "en"):
            assert main.EMAIL_STRINGS[language][key].strip(), f"{language}:{key} is empty"
    french = main.EMAIL_STRINGS["fr"]
    assert "liste d’idées" in french["body_reminder"].lower()
    assert "courriel" not in french["body_reminder"]      # nothing about the mail itself, no meta-copy
    assert "🎁" not in french["body_reminder"] + french["body_many_reminder"]


# --------------------------------------------------------------------------- #
# Templates and preview
# --------------------------------------------------------------------------- #


def test_preview_never_contains_the_real_roster(client):
    add(client, "Ghislaine", "ADULT", "Bernier", email="g@exemple.ca")
    add(client, "Réjean", "ADULT", "Bernier", email="r@exemple.ca")
    response = client.post("/api/admin/emails/preview", headers=ADMIN, json={"state": "ready"})
    assert response.status_code == 200
    payload = response.json()
    text = json.dumps(payload)
    for forbidden in ("Ghislaine", "Réjean", "g@exemple.ca", "r@exemple.ca"):
        assert forbidden not in text
    tokens = {p["token"] for p in client.get("/api/admin/state", headers=ADMIN).json()["participants"]}
    assert not any(token in text for token in tokens), "a preview link must be a sample"
    assert "00000000-0000-0000-0000-000000000000" in payload["html"]


def test_preview_follows_the_event_language_and_the_state(client):
    set_config(client, email_language="en")
    pending = client.post("/api/admin/emails/preview", headers=ADMIN,
                          json={"state": "pending"}).json()
    assert pending["language"] == "en" and "draw has not happened" in pending["text"]
    fr = client.post("/api/admin/emails/preview", headers=ADMIN,
                     json={"language": "fr", "state": "ready"}).json()
    assert "tirage est fait" in fr["text"]


def test_names_are_escaped_before_they_touch_the_html():
    content = main.build_email('Al<script>x</script>', "Noël <2026>", "https://x/draw/t", "fr", "ready")
    assert "<script>" not in content["html"]
    assert "&lt;script&gt;" in content["html"]
    assert "Noël &lt;2026&gt;" in content["html"]


def test_a_mail_that_would_point_at_the_server_itself_is_not_sent(client, monkeypatch):
    """A link to 127.0.0.1 is a dead link in somebody's inbox, so it is refused, not mailed.

    This is the bug the mail art made visible: an admin call made from inside the container carries
    `Host: 127.0.0.1:8000`, and every link and every image URL in the mail inherited that — Gmail
    cannot fetch the loopback network, and a relative who clicked the link landed on nothing. The
    send refuses instead, and says which knob to turn.
    """
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Alec", "ADULT", "Chamberland", email="alec@exemple.ca")

    answer = client.post("http://127.0.0.1:8000/api/admin/emails", headers=ADMIN)
    assert answer.status_code == 503
    assert "PUBLIC_BASE_URL" in answer.json()["detail"], "the answer has to name the knob"
    assert stub.sent == [], "a mail with unreachable links must not leave the process"

    single = client.post("http://localhost:8000/api/admin/participants/1/email", headers=ADMIN)
    assert single.status_code == 503, "the per-row send refuses the same way"
    assert stub.sent == []


def test_public_base_url_wins_over_the_host_header(monkeypatch, client):
    """The operator's configured origin is the only one known reachable from outside."""
    configure_emails(monkeypatch)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://tirage-noel.example.org/")
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Alec", "ADULT", "Chamberland", email="alec@exemple.ca")

    answer = client.post("http://127.0.0.1:8000/api/admin/emails", headers=ADMIN)
    assert answer.status_code == 200, "a configured origin makes even a loopback request mailable"
    mail = stub.sent[0]
    assert "https://tirage-noel.example.org/?t=" in mail["html"], "the link came from the Host header"
    assert "https://tirage-noel.example.org/static/email-gift.png" in mail["html"]
    assert "127.0.0.1" not in mail["html"] and "127.0.0.1" not in mail["text"]


def test_auto_email_on_draw_refuses_an_unreachable_base_too(client, monkeypatch):
    """The automatic send obeys the same rule — and still never undoes the draw."""
    configure_emails(monkeypatch)
    stub = StubTransport()
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Alec", "ADULT", "Chamberland", email="alec@exemple.ca")
    add(client, "Gaby", "ADULT", "Roy", email="gaby@exemple.ca")
    set_config(client, adult_draws_adult=1, adult_draws_child=0,
               child_draws_adult=0, child_draws_child=0, auto_email_on_draw=True)

    answer = client.post("http://127.0.0.1:8000/api/admin/draw", headers=ADMIN)
    assert answer.status_code == 200, "the draw commits: mail problems never roll it back"
    assert answer.json()["emails"]["sent"] == 0 and answer.json()["emails"]["failed"] == 2
    reasons = {row["reason"] for row in answer.json()["emails"]["results"]}
    assert reasons == {main.EMAIL_BAD_BASE_URL}, reasons
    assert stub.sent == []


def test_the_preview_resolves_its_origin_like_a_send_does(monkeypatch, client):
    """A preview that shows one URL while the mail carries another stops being proof of anything.

    The first prod debugging session hit exactly this: an admin call made inside the container showed
    `127.0.0.1` links in the preview, which made the *art* look broken when the real problem was the
    base URL. Both the preview and the send now ask the same question.
    """
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://tirage-noel.example.org")
    preview = client.post("http://127.0.0.1:8000/api/admin/emails/preview", headers=ADMIN,
                          json={"state": "ready", "language": "fr", "links": 3}).json()
    assert "https://tirage-noel.example.org/?t=" in preview["html"]
    assert "https://tirage-noel.example.org/static/email-gift.png" in preview["html"]
    assert "127.0.0.1" not in preview["html"]


def test_template_carries_the_site_art_over_absolute_urls():
    content = main.build_email("Aline", "Noël", "https://x.test/draw/t", "fr", "ready",
                               assets_base="https://tirage-noel.example.org")
    assert 'src="https://tirage-noel.example.org/static/email-flake.png"' in content["html"]
    assert 'src="https://tirage-noel.example.org/static/email-gift-strip.png"' in content["html"]
    assert 'src="https://tirage-noel.example.org/static/email-gift.png"' in content["html"]
    # inline <svg> is stripped by Gmail; the art is always <img>-referenced, never inline
    assert "<svg" not in content["html"]
    bare = main.build_email("Aline", "Noël", "https://x.test/draw/t", "fr", "ready")
    assert "<img" not in bare["html"], "no absolute base means no art, not a broken relative src"


def test_the_mail_art_is_a_png_because_gmail_does_not_serve_svg():
    """The art shipped as SVG, served `200 image/svg+xml`, and Gmail drew nothing.

    Not a fetch failure — Google's image proxy simply refuses SVG (they have said so publicly, and
    cani.email lists it as non-Google-only). So the mail loads rasters, and the SVGs stay the source
    art for the site. This test is the difference between fixing that once and re-introducing it the
    next time somebody "improves" the art by pointing at the vector file.
    """
    content = main.build_email("Aline", "Noël", "https://x.test/draw/t", "fr", "ready",
                               assets_base="https://tirage-noel.example.org")
    assert ".svg" not in content["html"], "the mail is pointing at vector art again"
    for name in ("email-flake", "email-gift", "email-gift-strip"):
        path = main.STATIC_DIR / f"{name}.png"
        assert path.exists(), f"{name}.png missing — run tools/build_email_art.py"
        assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", f"{name}.png is not a PNG"

    # Every <img> says how big it is, and the file really is that size (2x, so a phone is sharp):
    # a mail client that has to guess resamples the art, and one that gets no size collapses the row.
    for source, width, height in re.findall(r'<img src="[^"]*?/static/([\w.-]+)" width="(\d+)" '
                                            r'height="(\d+)"', content["html"]):
        pixels = png_size((main.STATIC_DIR / source).read_bytes())
        assert pixels == (int(width) * 2, int(height) * 2), f"{source}: {pixels} vs {width}x{height}"


def test_the_email_has_no_animation_to_lose():
    """The gift is drawn mid-joke (lid off, somebody pushing), which is a still-frame joke.

    Keyframes would be the cute thing to add and the wrong one: Outlook ignores them, Gmail strips
    them, and half the family reading a mail whose art silently froze is worse than a mail that was
    never animated.
    """
    content = main.build_email("Aline", "Noël", "https://x.test/draw/t", "fr", "ready",
                               assets_base="https://tirage-noel.example.org")
    for forbidden in ("<style", "@keyframes", "animation"):
        assert forbidden not in content["html"], forbidden
    # `text-transform: uppercase` is a real style in this mail; `transform:` on its own is the
    # animation's lever, and that is the one that must not appear.
    assert not re.search(r"(?<!text-)\btransform\s*:", content["html"]), "a transform was added"
    art_path = main.STATIC_DIR / "email-gift.svg"
    art = art_path.read_text(encoding="utf-8")
    # Checked on the parsed tree, not the raw text: the art's own comment says the word "animation"
    # out loud to explain why there is none, and a text match would flag the warning as the bug.
    root = ET.fromstring(art)
    tags = {element.tag.rpartition("}")[2] for element in root.iter()}
    attributes = {name for element in root.iter() for name in element.attrib}
    assert not (tags & {"style", "animate", "animateTransform", "animateMotion", "script"}), tags
    assert not any(name.startswith("animation") or name == "transform-origin" for name in attributes)


def test_the_hero_gift_is_described_in_the_language_of_the_mail():
    """A screen reader gets the joke or gets nothing; either way it must not get a raw alt='<'."""
    french = main.build_email("Aline", "Noël", "https://x.test/draw/t", "fr", "ready",
                              assets_base="https://x.test")["html"]
    english = main.build_email("Aline", "Noël", "https://x.test/draw/t", "en", "ready",
                               assets_base="https://x.test")["html"]
    assert 'alt="Un cadeau bien fermé' in french
    assert 'alt="A tightly closed gift' in english
    assert 'alt=""' not in french.split("email-gift.png")[1][:120], "the hero has no description"


def test_email_art_assets_exist_and_are_valid_svg():
    for name in ("email-flake.svg", "email-gift-strip.svg", "email-gift.svg"):
        path = main.STATIC_DIR / name
        assert path.exists(), name
        root = ET.fromstring(path.read_text(encoding="utf-8"))
        assert root.tag == "{http://www.w3.org/2000/svg}svg", name


def test_pending_mail_never_promises_a_result():
    pending = main.build_email("Aline", "Noël", "https://x/draw/t", "fr", state="pending")
    assert "tirage n’a pas encore été fait" in pending["text"]
    assert "liste d’idées" in pending["text"]  # the link is useful before the draw too


def test_french_email_copy_follows_the_same_rule_as_the_interface():
    """The i18n suite polices the SPA dictionary; the email copy is copy too."""
    for key, value in main.EMAIL_STRINGS["fr"].items():
        for pattern, why in BANNED_FR:
            assert not re.search(pattern, value, re.IGNORECASE), f"{key}: {value!r} -> {why}"


def test_both_email_languages_offer_the_same_subject_placeholders():
    """A subject that lost its {name} in one language mails the braces to a grandmother."""
    french, english = main.EMAIL_STRINGS["fr"], main.EMAIL_STRINGS["en"]
    assert set(french) == set(english)
    for key in set(french) & set(english):
        assert set(re.findall(r"\{(\w+)\}", french[key])) == set(
            re.findall(r"\{(\w+)\}", english[key])), key


def test_the_subject_names_the_person_because_a_family_shares_one_inbox():
    """Six mails from one sender with one subject are indistinguishable in a phone's list view."""
    ready = main.build_email("Ghislaine", "Réveillon chez Gaétan", "https://x.test/?t=t", "fr", "ready")
    assert ready["subject"].startswith("Ghislaine")
    assert "ton lien" in ready["subject"]
    assert "Réveillon chez Gaétan" in ready["subject"]
    pending = main.build_email("Enfant", "Réveillon", "https://x.test/?t=t", "en", "pending")
    assert pending["subject"].startswith("Enfant") and "your link" in pending["subject"]


# --------------------------------------------------------------------------- #
# The link in the mail has to be a route the server serves
# --------------------------------------------------------------------------- #


def test_the_link_shape_the_mail_carries_is_the_shape_the_spa_reads():
    """The console's copy button and the email must agree — one builder, not two guesses."""
    assert main.participant_link("https://tirage-noel.example.org", "abc") == \
        "https://tirage-noel.example.org/?t=abc"
    # the SPA reads its token from the query string, so the two cannot drift apart silently
    assert "params.get('t')" in main.INDEX_HTML
    # The one builder the console uses. It encodes the token on the way into the URL — a uuid4 is
    # unchanged by that, so the shape the mail carries and the shape the page reads stay the same.
    assert "${window.location.origin}/?t=${encodeURIComponent(person.token)}" in main.INDEX_HTML


def test_the_send_throttle_forgets_addresses_that_can_no_longer_be_spaced(monkeypatch):
    """One remembered timestamp per address is the design; a process that never forgets leaks.

    A family roster is a few dozen addresses, so this is not a hot path — but the same process serves
    the next event with the next family, and the map only ever grew. What gets dropped is what is too
    old to influence a gap, so the address that just got a mail keeps its spacing.
    """
    monkeypatch.setenv("EMAIL_SEND_INTERVAL_MS", "0")
    monkeypatch.setenv("EMAIL_SAME_ADDRESS_GAP_S", "0")
    age = time.monotonic() - main.ADDRESS_MEMORY_SECONDS - 1
    main._email_gate_at["by_address"] = {f"old{i}@x.test": age for i in range(main.ADDRESS_MEMORY_MAX)}
    main._throttle_before_send("fresh@x.test")

    remembered = main._email_gate_at["by_address"]
    assert "fresh@x.test" in remembered
    assert not any(name.startswith("old") for name in remembered), "stale addresses were kept"


def test_the_old_api_path_is_gone_and_leaks_nothing(client):
    """`/draw/<uuid>` was the wrong URL in the first real mailing, and it was kept alive by a 302.

    The shim is gone: nothing in any inbox uses that shape any more (the links were re-sent from the
    correct builder, and every console copy button uses it too), and a redirect whose only customer
    is a mistake from 2026 is a route nobody maintains. What is left is the honest behaviour: the
    address is not an endpoint, so it lands on the family's landing card, which explains where the
    real link is. It is not a rescue — the token in the path is never read, and it must not appear
    anywhere in the response.
    """
    created = add(client, "Ghislaine", "ADULT", "Bernier")
    token = created["token"]

    page = client.get(f"/draw/{token}", follow_redirects=False)
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "window.__GE_ORGANIZER__=false" in page.text, "a stale link must not reach the console"
    assert token not in page.text
    for path in ("/draw/pas-un-jeton", "/draw/1234", "/draw/"):
        assert token not in client.get(path).text


# --------------------------------------------------------------------------- #
# The transport itself (no network: urlopen is the stub)
# --------------------------------------------------------------------------- #


def fake_response(payload):
    class Response:
        status = 200

        def read(self):
            return json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return Response()


def test_send_email_posts_to_resend_with_the_headers_that_matter(monkeypatch):
    configure_emails(monkeypatch)
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return fake_response({"id": "real-id"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    message_id = main.send_email(to="g@exemple.ca", subject="s", html_body="<b>x</b>",
                                 text_body="x", ref_id="gift-exchange-1")
    assert message_id == "real-id"
    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["headers"]["authorization"] == "Bearer re_test_key_not_real"
    # the DNS provider answers 403/1010 to the default Python-urllib agent — this header is load-bearing.
    assert captured["headers"]["user-agent"] == main.EMAIL_USER_AGENT
    assert "Python-urllib" not in str(captured["headers"])
    assert captured["body"]["from"] == "Tirage de Noël <tirage-noel@example.org>"
    assert captured["body"]["headers"]["X-Entity-Ref-ID"] == "gift-exchange-1"
    assert captured["timeout"] == main.EMAIL_TIMEOUT


def test_send_email_never_leaks_the_key_into_logs_or_errors(monkeypatch, caplog):
    configure_emails(monkeypatch)

    def boom(request, timeout):
        raise urllib.error.URLError("no route to api.resend.com")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with caplog.at_level("INFO"):
        with pytest.raises(main.EmailSendError) as caught:
            main.send_email(to="g@exemple.ca", subject="s", html_body="h", text_body="t",
                            ref_id="gift-exchange-1")
    assert "no route" in caught.value.message
    assert "re_test_key_not_real" not in caplog.text
    assert "re_test_key_not_real" not in str(caught.value)


def test_http_error_becomes_the_providers_own_message(monkeypatch):
    configure_emails(monkeypatch)

    def http_422(request, timeout):
        body = io.BytesIO(json.dumps(
            {"statusCode": 422, "message": "Invalid `to` field"}).encode())
        raise urllib.error.HTTPError("https://api.resend.com/emails", 422,
                                     "Unprocessable Entity", {}, body)

    monkeypatch.setattr(urllib.request, "urlopen", http_422)
    with pytest.raises(main.EmailSendError) as caught:
        main.send_email(to="x", subject="s", html_body="h", text_body="t", ref_id="r")
    assert caught.value.status == 422
    assert "Invalid `to` field" in caught.value.message


def test_base_url_hook_redirects_the_send(monkeypatch):
    configure_emails(monkeypatch)
    monkeypatch.setenv("RESEND_BASE_URL", "http://127.0.0.1:9/stub")
    seen = {}

    def refused(request, timeout):
        seen["url"] = request.full_url
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    with pytest.raises(main.EmailSendError):
        main.send_email(to="g@exemple.ca", subject="s", html_body="h", text_body="t", ref_id="r")
    assert seen["url"] == "http://127.0.0.1:9/stub/emails"


# --------------------------------------------------------------------------- #
# One email per mailbox: the household template
# --------------------------------------------------------------------------- #


def household(**kwargs):
    return main.build_links_email(
        [{"name": name, "link": f"https://x.test/?t={token}"} for name, token in
         (("Alec", "aaaa"), ("Gabrielle", "bbbb"), ("Hugo", "cccc"))][:kwargs.pop("count", 3)],
        "Pige Adultes", kwargs.get("language", "fr"), kwargs.get("state", "ready"),
        assets_base="https://tirage-noel.example.org")


def test_names_join_as_a_sentence_and_the_subject_stays_scannable():
    copy = main.EMAIL_STRINGS["fr"]
    assert main._join_names(["Alec"], copy) == "Alec"
    assert main._join_names(["Alec", "Gabrielle"], copy) == "Alec et Gabrielle"
    assert main._join_names(["Alec", "Gabrielle", "Hugo"], copy) == "Alec, Gabrielle et Hugo"
    long_join = main._join_names(["A", "B", "C", "D", "E"], copy)
    assert long_join.startswith("A, B, C") and "2 autre(s)" in long_join
    english = main.EMAIL_STRINGS["en"]
    assert main._join_names(["Alec", "Gabrielle"], english) == "Alec and Gabrielle"


def test_the_household_mail_names_every_person_and_carries_every_link():
    content = household()
    assert content["subject"].startswith("Alec, Gabrielle et Hugo")
    assert "Pige Adultes" in content["subject"]
    for name, token in (("Alec", "aaaa"), ("Gabrielle", "bbbb"), ("Hugo", "cccc")):
        assert f"?t={token}" in content["html"]
        assert name in content["text"]
    assert "Vous êtes 3 à recevoir ce courriel" in content["html"]
    # the singular promise must not survive into a plural mail
    assert "ton lien secret" not in content["html"]
    assert "Gardez ces liens dans la famille" in content["html"]


def test_one_person_at_an_address_still_gets_the_singular_letter():
    content = main.build_links_email([{"name": "Alec", "link": "https://x.test/?t=aaaa"}],
                                     "Pige Adultes", "fr", "ready")
    assert "Salut Alec," in content["text"]
    assert "ton lien" in content["subject"]
    assert "Vous êtes 1 à recevoir" not in content["html"]


def test_household_names_are_escaped_like_every_other_field():
    people = [{"name": "A<script>x</script>", "link": "https://x.test/?t=a"},
              {"name": "B", "link": "https://x.test/?t=b"}]
    content = main.build_links_email(people, "Noël", "fr", "ready")
    assert "<script>" not in content["html"]
    assert "&lt;script&gt;" in content["html"]


def test_the_household_mail_carries_the_same_art_without_animation():
    content = household()
    for asset in ("email-flake.png", "email-gift.png", "email-gift-strip.png"):
        assert f"/static/{asset}" in content["html"], asset
    for forbidden in ("<style", "@keyframes", "animation"):
        assert forbidden not in content["html"], forbidden


def test_the_household_mail_works_in_english_too():
    """Both languages are shipped and the family forwards the mail, so the plural copy is tested
    in both — an English mail that still says 'your link' (singular) is the same bug in another
    language."""
    content = main.build_links_email(
        [{"name": "Alec", "link": "https://x.test/?t=a"}, {"name": "Gaby", "link": "https://x.test/?t=b"}],
        "Office swap", "en", "ready", assets_base="https://tirage-noel.example.org")
    assert content["subject"].startswith("Alec and Gaby")
    assert "Office swap" in content["subject"]
    assert "your link ·" not in content["subject"], "the singular subject was reused for two people"
    assert "Hi Alec and Gaby," in content["text"]
    assert "Your secret links are ready" in content["html"]
    assert "There are 2 of you at this address" in content["html"]
    assert "Open Alec’s link" in content["html"] and "Open Gaby’s link" in content["html"]


def test_the_preview_can_show_the_household_template(client):
    single = client.post("/api/admin/emails/preview", headers=ADMIN,
                         json={"state": "ready", "language": "fr"}).json()
    assert single["links"] == 1 and "Salut Aline," in single["text"]
    many = client.post("/api/admin/emails/preview", headers=ADMIN,
                       json={"state": "pending", "language": "fr", "links": 3}).json()
    assert many["links"] == 3
    assert "Aline, Gabrielle et Hugo" in many["subject"]
    assert "Le tirage n’a pas encore été fait" in many["text"]
    # sample links only: the preview must never be able to name a real participant
    assert many["html"].count("00000000-0000-0000-0000-000000000000") >= 3
    assert client.post("/api/admin/emails/preview", headers=ADMIN,
                       json={"links": 99}).status_code == 422


def test_auto_email_on_draw_also_sends_once_per_mailbox(client, monkeypatch):
    """The rule lives in one place, so the automatic send after a draw obeys it too."""
    stub = StubTransport()
    configure_emails(monkeypatch)
    monkeypatch.setattr(main, "send_email", stub)
    add(client, "Enfant Un", "CHILD", "Bernier", email="parent@exemple.ca")
    add(client, "Enfant Deux", "CHILD", "Bernier", email="parent@exemple.ca")
    add(client, "Maman", "ADULT", "Bernier", email="parent@exemple.ca")
    add(client, "Oncle", "ADULT", "Roy", email="oncle@exemple.ca")
    set_config(client, **FESTIVE, auto_email_on_draw=True)

    answer = client.post("/api/admin/draw", headers=ADMIN).json()
    assert answer["emails"]["messages"] == 2, "four people, two mailboxes, two sends"
    assert answer["emails"]["sent"] == 4
    assert [m["to"] for m in stub.sent] == ["parent@exemple.ca", "oncle@exemple.ca"]
    assert len(stub.sent[0]["html"]) > len(stub.sent[1]["html"]), "the household mail carries 3 links"
    stamps = [person["email_sent_at"] for person in
              client.get("/api/admin/state", headers=ADMIN).json()["participants"]]
    assert all(stamps), "everyone in a grouped mail is stamped, not just the first"
