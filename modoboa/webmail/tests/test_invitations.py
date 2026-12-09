"""Calendar invitations (iMIP) received in the webmail."""

from unittest import mock
from urllib.parse import quote

import icalendar
from caldav.lib import error as caldav_error

from django.core import mail
from django.urls import reverse

from modoboa.admin import models as admin_models
from modoboa.calendars import factories as calendar_factories
from modoboa.webmail.lib.imaputils import IMAPconnector

from .test_viewsets import WebmailTestCase

UID = "040000008200E00074C5B7101A82E008@example.com"

TIMEZONE = """BEGIN:VTIMEZONE
TZID:Romance Standard Time
BEGIN:STANDARD
DTSTART:16010101T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:16010101T020000
TZOFFSETFROM:+0100
TZOFFSETTO:+0200
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3
END:DAYLIGHT
END:VTIMEZONE
"""


def build_ics(
    method="REQUEST",
    sequence=0,
    organizer="bob@example.com",
    partstat="NEEDS-ACTION",
    rrule=None,
    recurrence_id=None,
    dtstamp="20261201T100000Z",
):
    extra = ""
    if rrule:
        extra += f"RRULE:{rrule}\n"
    if recurrence_id:
        extra += f"RECURRENCE-ID;TZID=Romance Standard Time:{recurrence_id}\n"
    start = recurrence_id or "20261210T140000"
    end = start[:9] + "150000"
    return (
        f"BEGIN:VCALENDAR\nPRODID:Test\nVERSION:2.0\nMETHOD:{method}\n{TIMEZONE}"
        "BEGIN:VEVENT\n"
        f"ORGANIZER;CN=Bob:mailto:{organizer}\n"
        f"ATTENDEE;PARTSTAT={partstat};RSVP=TRUE;CN=User:mailto:User@test.com\n"
        "ATTENDEE;PARTSTAT=ACCEPTED:mailto:other@example.com\n"
        "SUMMARY:Réunion\n"
        f"DTSTART;TZID=Romance Standard Time:{start}\n"
        f"DTEND;TZID=Romance Standard Time:{end}\n"
        f"UID:{UID}\nDTSTAMP:{dtstamp}\nSEQUENCE:{sequence}\n{extra}"
        "END:VEVENT\nEND:VCALENDAR\n"
    ).replace("\n", "\r\n")


class FakeCalDAVServer:
    """Events stored by URL."""

    def __init__(self):
        self.events = {}

    def put(self, url, data, headers=None):
        self.events[url] = data
        return mock.Mock(status=201)

    def delete(self, url):
        del self.events[url]

    def calendar(self, client, path):
        """Replace caldav.Calendar."""
        base = f"http://localhost/{quote(path)}"
        server = self

        class FakeCalendar:
            url = mock.Mock(geturl=lambda: base)

            def event_by_url(self, url):
                if url not in server.events:
                    raise caldav_error.NotFoundError(url)
                return mock.Mock(url=url, data=server.events[url])

            def search(self, uid, event, post_filter):
                # Like Radicale: substring match on the UID
                return [
                    mock.Mock(url=url, data=data, id=data.split("UID:")[1].split()[0])
                    for url, data in server.events.items()
                    if url.startswith(base + "/") and uid in data
                ]

        return FakeCalendar()


class InvitationTestCase(WebmailTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.calendar = calendar_factories.UserCalendarFactory(
            mailbox=cls.user.mailbox, name="Perso"
        )

    def setUp(self):
        super().setUp()
        self.server = FakeCalDAVServer()
        for target, value in [
            ("caldav.DAVClient", mock.Mock(return_value=self.server)),
            ("modoboa.calendars.backends.caldav_.Calendar", self.server.calendar),
        ]:
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_global_parameter("server_location", "http://localhost", "calendars")
        self.url = reverse("v2:webmail-email-invitation")
        self.authenticate()
        mail.outbox = []

    def receive(self, ics, content_type="text/calendar"):
        patcher = mock.patch.object(
            IMAPconnector,
            "fetchpart",
            return_value=(
                {"Content-Type": content_type, "encoding": "8bit"},
                ics.encode(),
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self):
        return self.client.get(
            self.url, {"mailbox": "INBOX", "mailid": "1", "partnum": "2"}
        )

    def post(self, action, **extra):
        data = {"mailbox": "INBOX", "mailid": "1", "partnum": "2", "action": action}
        return self.client.post(self.url, {**data, **extra}, format="json")

    def stored(self):
        self.assertEqual(len(self.server.events), 1)
        return icalendar.Calendar.from_ical(list(self.server.events.values())[0])

    def store(self, ics, name=UID):
        url = f"http://localhost/{quote(self.calendar.encoded_path)}/{name}.ics"
        self.server.events[url] = ics.replace("METHOD:REQUEST\r\n", "")

    def test_new_invitation(self):
        self.receive(build_ics())
        response = self.get()
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["state"], "new")
        self.assertEqual(data["summary"], "Réunion")
        self.assertEqual(data["start"], "2026-12-10T14:00:00+01:00")
        self.assertEqual(data["organizer"]["email"], "bob@example.com")
        self.assertEqual(data["partstat"], "NEEDS-ACTION")
        self.assertTrue(data["can_reply"])
        self.assertIsNone(data["calendar"])

    def test_accept(self):
        self.receive(build_ics())
        response = self.post("accept", calendar=self.calendar.pk)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["state"], "up_to_date")
        self.assertEqual(data["partstat"], "ACCEPTED")
        self.assertEqual(data["calendar"]["pk"], self.calendar.pk)
        stored = self.stored()
        self.assertNotIn("METHOD", stored)
        # The organizer's version is kept, and the timezone it uses
        self.assertEqual(stored.walk("VEVENT")[0]["SEQUENCE"], 0)
        self.assertEqual(len(stored.walk("VTIMEZONE")), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["bob@example.com"])
        self.assertIn("user@test.com", message.from_email)
        part = [
            part
            for part in message.message().walk()
            if part.get_content_type() == "text/calendar"
        ][0]
        self.assertEqual(part.get_param("method"), "REPLY")
        reply = icalendar.Calendar.from_ical(part.get_payload(decode=True))
        attendee = reply.walk("VEVENT")[0]["ATTENDEE"]
        self.assertEqual(str(attendee), "mailto:User@test.com")
        self.assertEqual(attendee.params["PARTSTAT"], "ACCEPTED")

    def test_accept_requires_own_calendar(self):
        self.receive(build_ics())
        other = calendar_factories.UserCalendarFactory(
            mailbox=admin_models.Mailbox.objects.exclude(user=self.user).first()
        )
        for extra in [{}, {"calendar": other.pk}]:
            response = self.post("accept", **extra)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.server.events, {})
        self.assertEqual(len(mail.outbox), 0)

    def test_cannot_answer_when_not_invited(self):
        self.receive(build_ics().replace("User@test.com", "someone@example.com"))
        self.assertFalse(self.get().json()["can_reply"])
        response = self.post("accept", calendar=self.calendar.pk)
        self.assertEqual(response.status_code, 400)
        # Can still be added without answering
        response = self.post("save", calendar=self.calendar.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_find_event_stored_under_another_name(self):
        """Events saved by other clients are found by a UID search."""
        # Another event whose UID contains the one looked for
        self.store(build_ics().replace(f"UID:{UID}", f"UID:x{UID}"), name="other")
        self.receive(build_ics())
        self.assertEqual(self.get().json()["state"], "new")
        self.store(build_ics(partstat="ACCEPTED"), name="foreign")
        data = self.get().json()
        self.assertEqual(data["state"], "up_to_date")
        self.assertEqual(data["partstat"], "ACCEPTED")

    def test_update(self):
        self.store(build_ics(partstat="ACCEPTED"))
        self.receive(build_ics(sequence=1))
        data = self.get().json()
        self.assertEqual(data["state"], "outdated")
        self.assertEqual(data["partstat"], "ACCEPTED")
        response = self.post("save")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "up_to_date")
        vevent = self.stored().walk("VEVENT")[0]
        self.assertEqual(vevent["SEQUENCE"], 1)
        # A new version must be answered again
        self.assertEqual(response.json()["partstat"], "NEEDS-ACTION")

    def test_minor_update_keeps_answer(self):
        self.store(build_ics(partstat="ACCEPTED"))
        self.receive(build_ics(dtstamp="20261202T100000Z"))
        self.assertEqual(self.get().json()["state"], "outdated")
        response = self.post("save")
        self.assertEqual(response.json()["partstat"], "ACCEPTED")

    def test_obsolete(self):
        self.store(build_ics(sequence=2))
        self.receive(build_ics(sequence=1))
        self.assertEqual(self.get().json()["state"], "obsolete")

    def test_organizer_mismatch(self):
        self.store(build_ics())
        self.receive(build_ics(method="CANCEL", organizer="mallory@example.com"))
        data = self.get().json()
        self.assertEqual(data["state"], "cancel")
        self.assertTrue(data["organizer_mismatch"])
        self.assertFalse(data["can_reply"])

    def test_cancel(self):
        self.receive(build_ics(method="CANCEL"))
        self.assertEqual(self.get().json()["state"], "cancelled")
        self.assertEqual(self.post("delete").status_code, 400)
        self.store(build_ics())
        self.assertEqual(self.get().json()["state"], "cancel")
        response = self.post("delete")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "cancelled")
        self.assertEqual(self.server.events, {})

    def test_cancel_occurrence(self):
        self.store(build_ics(rrule="FREQ=WEEKLY;COUNT=4"))
        self.receive(build_ics(method="CANCEL", recurrence_id="20261217T140000"))
        self.assertEqual(self.get().json()["state"], "cancel")
        response = self.post("delete")
        self.assertEqual(response.json()["state"], "cancelled")
        master = self.stored().walk("VEVENT")[0]
        self.assertIn("RRULE", master)
        self.assertEqual(
            master["EXDATE"].dts[0].dt.isoformat(), "2026-12-17T14:00:00+01:00"
        )

    def test_occurrence_update_is_merged(self):
        self.store(build_ics(rrule="FREQ=WEEKLY;COUNT=4"))
        self.receive(build_ics(sequence=1, recurrence_id="20261217T140000"))
        self.assertEqual(self.get().json()["state"], "outdated")
        self.post("save")
        vevents = self.stored().walk("VEVENT")
        self.assertEqual(len(vevents), 2)
        self.assertIn("RRULE", vevents[0])
        self.assertIn("RECURRENCE-ID", vevents[1])

    def test_decline(self):
        self.store(build_ics())
        self.receive(build_ics())
        response = self.post("decline")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "new")
        self.assertEqual(self.server.events, {})
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("Declined"))

    def test_reply_is_not_actionable(self):
        self.receive(build_ics(method="REPLY"))
        self.assertEqual(self.get().json()["state"], "unsupported")
        self.assertEqual(self.post("save", calendar=self.calendar.pk).status_code, 400)

    def test_not_a_calendar_part(self):
        self.receive(build_ics(), content_type="text/plain")
        self.assertEqual(self.get().status_code, 404)

    def test_invalid_data(self):
        self.receive("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
        self.assertEqual(self.get().status_code, 400)

    def test_too_big(self):
        self.set_global_parameter("max_ics_file_size", "100", "calendars")
        self.receive(build_ics())
        self.assertEqual(self.get().status_code, 400)
