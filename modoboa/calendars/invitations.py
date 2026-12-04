"""Calendar invitations received by email (iMIP, RFC 6047).

Only the personal calendars of the user are looked at and modified.
"""

import datetime

import icalendar
from caldav.lib import error as caldav_error

from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy

from . import backends, models
from .backends.caldav_ import convert_date, same_date

#: Methods describing an event the user can store in a calendar
STORE_METHODS = ("REQUEST", "PUBLISH", "ADD")

#: Answers to an invitation and the participation status they set
PARTSTATS = {"accept": "ACCEPTED", "tentative": "TENTATIVE", "decline": "DECLINED"}


class InvitationError(Exception):
    """The invitation can't be read or the action can't be applied."""


def parse(content) -> icalendar.Calendar:
    """Parse the calendar data of a message: one event, maybe several occurrences."""
    try:
        cal = icalendar.Calendar.from_ical(content)
    except ValueError as exc:
        raise InvitationError(_("Invalid calendar data")) from exc
    uids = {str(vevent.get("UID", "")) for vevent in _vevents(cal)}
    if cal.name != "VCALENDAR" or len(uids) != 1 or "" in uids:
        raise InvitationError(_("The message does not describe a single event"))
    return cal


def _vevents(cal):
    return [comp for comp in cal.subcomponents if comp.name == "VEVENT"]


def _recurrence_id(vevent):
    rid = vevent.get("RECURRENCE-ID")
    return rid.dt if rid is not None else None


def _find_vevent(cal, rid):
    """Return the vevent of an occurrence (the master one when rid is None)."""
    for vevent in _vevents(cal):
        if _recurrence_id(vevent) == rid:
            return vevent
    return None


def _main_vevent(cal):
    return _find_vevent(cal, None) or _vevents(cal)[0]


def _address(value) -> str:
    value = str(value)
    return value[7:].lower() if value.lower().startswith("mailto:") else value.lower()


def _attendees(vevent) -> list:
    value = vevent.get("ATTENDEE", [])
    return value if isinstance(value, list) else [value]


def _find_attendee(vevent, addresses):
    for attendee in _attendees(vevent):
        if _address(attendee) in addresses:
            return attendee
    return None


def _person(value) -> dict:
    return {"email": _address(value), "name": str(value.params.get("CN", ""))}


def _version(vevent) -> tuple:
    """Order versions of an event as RFC 5546 does: SEQUENCE, then DTSTAMP."""
    dtstamp = vevent.get("DTSTAMP")
    dtstamp = dtstamp.dt if dtstamp else datetime.datetime.min
    if not isinstance(dtstamp, datetime.datetime):
        dtstamp = datetime.datetime.combine(dtstamp, datetime.time.min)
    if dtstamp.tzinfo is None:
        dtstamp = dtstamp.replace(tzinfo=datetime.UTC)
    return int(vevent.get("SEQUENCE", 0)), dtstamp


def _exdates(vevent) -> list:
    value = vevent.get("EXDATE", [])
    return [
        d.dt
        for dates in (value if isinstance(value, list) else [value])
        for d in dates.dts
    ]


def _occurrence_cancelled(stored, rid) -> bool:
    if _find_vevent(stored, rid) is not None:
        return False
    master = _find_vevent(stored, None)
    if master is None:
        return True
    start = master["DTSTART"].dt
    rid = convert_date(rid, start)
    return any(same_date(rid, convert_date(d, start)) for d in _exdates(master))


def _state(method, cal, stored) -> str:
    """Tell where the stored event stands compared to the message."""
    if method == "CANCEL":
        if stored is None:
            return "cancelled"
        if _find_vevent(cal, None) is not None:
            return "cancel"
        rids = [_recurrence_id(vevent) for vevent in _vevents(cal)]
        if all(_occurrence_cancelled(stored, rid) for rid in rids):
            return "cancelled"
        return "cancel"
    if method not in STORE_METHODS:
        return "unsupported"
    if stored is None:
        return "new"
    newer = older = False
    for vevent in _vevents(cal):
        current = _find_vevent(stored, _recurrence_id(vevent))
        if current is None or _version(vevent) > _version(current):
            newer = True
        elif _version(vevent) < _version(current):
            older = True
    if newer:
        return "outdated"
    return "obsolete" if older else "up_to_date"


def _find_stored(request, uid):
    """Look for the event in the personal calendars of the user."""
    for calendar in models.UserCalendar.objects.filter(mailbox__user=request.user):
        backend = backends.get_backend_from_request("caldav_", request, calendar)
        try:
            event = backend.find_event(uid)
        except caldav_error.AuthorizationError:
            # ponytail: skipped, e.g. a path left stale by an account rename
            continue
        if event is not None:
            return backend, event, icalendar.Calendar.from_ical(event.data)
    return None, None, None


def _event_dates(vevent):
    try:
        start, end = vevent.start, vevent.end
    except ValueError:  # icalendar.IncompleteComponent: no DTSTART
        return None, None, False
    all_day = not isinstance(start, datetime.datetime)
    if all_day:
        # DTEND is exclusive for all day events
        end -= datetime.timedelta(days=1)
    return start, end, all_day


def describe(request, cal, addresses) -> dict:
    """Describe the event of a message and where the user's calendars stand."""
    method = str(cal.get("METHOD", "PUBLISH")).upper()
    main = _main_vevent(cal)
    backend, _event, stored = _find_stored(request, str(main["UID"]))
    current = stored and _find_vevent(stored, _recurrence_id(main))
    # The answer already given is in the stored copy
    answered = _find_attendee(current or main, addresses)
    organizer = main.get("ORGANIZER")
    stored_organizer = current.get("ORGANIZER") if current else None
    start, end, all_day = _event_dates(main)
    return {
        "method": method,
        "uid": str(main["UID"]),
        "summary": str(main.get("SUMMARY", "")),
        "location": str(main.get("LOCATION", "")),
        "start": start,
        "end": end,
        "all_day": all_day,
        "recurrent": "RRULE" in main,
        "organizer": _person(organizer) if organizer else None,
        "attendees": [
            {
                **_person(att),
                "partstat": str(att.params.get("PARTSTAT", "NEEDS-ACTION")),
            }
            for att in _attendees(main)
        ],
        "partstat": (
            str(answered.params.get("PARTSTAT", "NEEDS-ACTION")) if answered else None
        ),
        "state": _state(method, cal, stored),
        "calendar": (
            {"pk": backend.calendar.pk, "name": backend.calendar.name}
            if backend
            else None
        ),
        # Anyone can send a message about an event: warn when it is not
        # the organizer of the stored one
        "organizer_mismatch": bool(
            organizer
            and stored_organizer
            and _address(organizer) != _address(stored_organizer)
        ),
        "can_reply": can_reply(cal, addresses),
    }


def _set_partstat(cal, addresses, partstat):
    for vevent in _vevents(cal):
        attendee = _find_attendee(vevent, addresses)
        if attendee is not None:
            attendee.params["PARTSTAT"] = partstat
            attendee.params.pop("RSVP", None)


def _keep_partstat(stored, cal, addresses):
    """Keep the answer of the user to a version of the event they answered."""
    for vevent in _vevents(cal):
        current = _find_vevent(stored, _recurrence_id(vevent))
        if current is None or _version(current)[0] != _version(vevent)[0]:
            continue
        given = _find_attendee(current, addresses)
        attendee = _find_attendee(vevent, addresses)
        if given is not None and attendee is not None:
            attendee.params["PARTSTAT"] = given.params.get("PARTSTAT", "NEEDS-ACTION")


def _merge(stored, cal):
    """Merge the event of a message into the stored one.

    A message with the master event replaces everything; otherwise it
    only carries some occurrences.
    """
    if _find_vevent(cal, None) is not None:
        return cal
    rids = {_recurrence_id(vevent) for vevent in _vevents(cal)}
    tzids = {str(tz["TZID"]) for tz in stored.walk("VTIMEZONE")}
    stored.subcomponents = [
        comp
        for comp in stored.subcomponents
        if comp.name != "VEVENT" or _recurrence_id(comp) not in rids
    ]
    for comp in cal.subcomponents:
        if comp.name == "VEVENT" or (
            comp.name == "VTIMEZONE" and str(comp["TZID"]) not in tzids
        ):
            stored.add_component(comp)
    return stored


def _cancel(stored, cal):
    """Remove the cancelled event or occurrences, return what is left (or None)."""
    if _find_vevent(cal, None) is not None:
        return None
    rids = {_recurrence_id(vevent) for vevent in _vevents(cal)}
    stored.subcomponents = [
        comp
        for comp in stored.subcomponents
        if comp.name != "VEVENT" or _recurrence_id(comp) not in rids
    ]
    master = _find_vevent(stored, None)
    if master is None:
        return stored if _vevents(stored) else None
    for rid in rids:
        master.add("EXDATE", convert_date(rid, master["DTSTART"].dt))
    return stored


def _remove(backend, event, stored, cal):
    uid = str(_main_vevent(cal)["UID"])
    remaining = _cancel(stored, cal)
    if remaining is None:
        backend.client.delete(str(event.url))
    else:
        backend.put_event(uid, remaining.to_ical().decode(), url=event.url)


def apply(request, cal, action, addresses, calendar_pk=None):
    """Apply an action to the personal calendars of the user."""
    method = str(cal.get("METHOD", "PUBLISH")).upper()
    main = _main_vevent(cal)
    uid = str(main["UID"])
    backend, event, stored = _find_stored(request, uid)
    if action == "delete":
        if method != "CANCEL" or stored is None:
            raise InvitationError(_("This event is not in your calendars"))
        _remove(backend, event, stored, cal)
        return
    if method not in STORE_METHODS:
        raise InvitationError(_("This message can't be added to a calendar"))
    if action in PARTSTATS and not can_reply(cal, addresses):
        raise InvitationError(_("You can't answer this invitation"))
    # Stored copies carry no METHOD (RFC 4791, section 4.1)
    incoming = icalendar.Calendar.from_ical(cal.to_ical())
    incoming.pop("METHOD", None)
    if action in PARTSTATS:
        _set_partstat(incoming, addresses, PARTSTATS[action])
    elif stored is not None:
        _keep_partstat(stored, incoming, addresses)
    if action == "decline":
        if stored is not None:
            _remove(backend, event, stored, incoming)
        return
    if stored is not None:
        data = _merge(stored, incoming).to_ical().decode()
        backend.put_event(uid, data, url=event.url)
        return
    calendar = models.UserCalendar.objects.filter(
        mailbox__user=request.user, pk=calendar_pk
    ).first()
    if calendar is None:
        raise InvitationError(_("Select one of your calendars"))
    backend = backends.get_backend_from_request("caldav_", request, calendar)
    backend.put_event(uid, incoming.to_ical().decode())


def can_reply(cal, addresses) -> bool:
    """Tell if the user can answer the invitation."""
    main = _main_vevent(cal)
    organizer = main.get("ORGANIZER")
    return (
        str(cal.get("METHOD", "")).upper() == "REQUEST"
        and _find_attendee(main, addresses) is not None
        and organizer is not None
        and _address(organizer) not in addresses
    )


#: Subject and body of an answer, by participation status
REPLY_TEXTS = {
    "ACCEPTED": (
        gettext_lazy("Accepted: %(summary)s"),
        gettext_lazy("%(name)s has accepted the invitation: %(summary)s"),
    ),
    "TENTATIVE": (
        gettext_lazy("Tentative: %(summary)s"),
        gettext_lazy("%(name)s has tentatively accepted the invitation: %(summary)s"),
    ),
    "DECLINED": (
        gettext_lazy("Declined: %(summary)s"),
        gettext_lazy("%(name)s has declined the invitation: %(summary)s"),
    ),
}


def build_reply(user, cal, addresses, action) -> tuple[dict, str]:
    """Build the answer to an invitation (RFC 5546, section 3.2.3).

    Return the attributes of the message and its iCalendar data.
    """
    partstat = PARTSTATS[action]
    reply = icalendar.Calendar()
    reply.add("prodid", "-//Modoboa//Calendar//EN")
    reply.add("version", "2.0")
    reply.add("method", "REPLY")
    for comp in cal.subcomponents:
        if comp.name == "VTIMEZONE":
            reply.add_component(comp)
    for vevent in _vevents(cal):
        attendee = _find_attendee(vevent, addresses)
        if attendee is None:
            continue
        answer = icalendar.Event()
        for name in (
            "UID",
            "SEQUENCE",
            "ORGANIZER",
            "RECURRENCE-ID",
            "DTSTART",
            "DTEND",
            "DURATION",
            "SUMMARY",
        ):
            if name in vevent:
                answer[name] = vevent[name]
        answer.add("dtstamp", timezone.now())
        answered = icalendar.vCalAddress(str(attendee))
        if "CN" in attendee.params:
            answered.params["CN"] = attendee.params["CN"]
        answered.params["PARTSTAT"] = partstat
        answer["ATTENDEE"] = answered
        reply.add_component(answer)
    main = _main_vevent(cal)
    sender = _address(_find_attendee(main, addresses))
    summary = str(main.get("SUMMARY", ""))
    subject, body = REPLY_TEXTS[partstat]
    values = {"summary": summary, "name": user.fullname or sender}
    attributes = {
        "sender": sender,
        "to": [_address(main["ORGANIZER"])],
        "subject": subject % values,
        "body": body % values,
        "body_format": "plain",
    }
    return attributes, reply.to_ical().decode()
