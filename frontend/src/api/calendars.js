import repository from './repository'

export default {
  getUserCalendars(config) {
    return repository.get('/user-calendars/', config)
  },
  getUserCalendar(pk) {
    return repository.get(`/user-calendars/${pk}/`)
  },
  createUserCalendar(data) {
    return repository.post('/user-calendars/', data)
  },
  updateUserCalendar(pk, data) {
    return repository.put(`/user-calendars/${pk}/`, data)
  },
  deleteUserCalendar(pk) {
    return repository.delete(`/user-calendars/${pk}/`)
  },
  getCalendarsSharedWithMe() {
    return repository.get('/calendars-shared-with-me/')
  },
  patchCalendarSharedWithMe(pk, data) {
    return repository.patch(`/calendars-shared-with-me/${pk}/`, data)
  },

  getCalendarSubscriptions() {
    return repository.get('/calendar-subscriptions/')
  },
  createCalendarSubscription(data) {
    return repository.post('/calendar-subscriptions/', data)
  },
  updateCalendarSubscription(pk, data) {
    return repository.put(`/calendar-subscriptions/${pk}/`, data)
  },
  deleteCalendarSubscription(pk) {
    return repository.delete(`/calendar-subscriptions/${pk}/`)
  },
  getCalendarSubscriptionEvents(pk, params, config = {}) {
    return repository.get(`/calendar-subscriptions/${pk}/events/`, {
      params,
      ...config,
    })
  },

  getAccessRules(calendarPk) {
    return repository.get(`/user-calendars/${calendarPk}/accessrules/`)
  },
  createAccessRule(calendarPk, data) {
    return repository.post(`/user-calendars/${calendarPk}/accessrules/`, data)
  },
  updateAccessRule(calendarPk, ruleId, data) {
    return repository.put(
      `/user-calendars/${calendarPk}/accessrules/${ruleId}/`,
      data
    )
  },
  deleteAccessRule(calendarPk, ruleId) {
    return repository.delete(
      `/user-calendars/${calendarPk}/accessrules/${ruleId}/`
    )
  },

  getUserCalendarEvents(calendarPk, params, config = {}) {
    return repository.get(`/user-calendars/${calendarPk}/events/`, {
      params,
      ...config,
    })
  },
  getUserEvent(calendarPk, eventId) {
    return repository.get(`/user-calendars/${calendarPk}/events/${eventId}/`)
  },
  createUserEvent(calendarPk, data) {
    return repository.post(`/user-calendars/${calendarPk}/events/`, data)
  },
  patchUserEvent(calendarPk, eventId, data) {
    return repository.patch(
      `/user-calendars/${calendarPk}/events/${eventId}/`,
      data
    )
  },
  importUserEvents(calendarPk, data) {
    return repository.post(
      `/user-calendars/${calendarPk}/events/import_from_file/`,
      data,
      {
        headers: { 'Content-Type': 'multipart/form-data' },
      }
    )
  },
  deleteUserEvent(calendarPk, eventId, params) {
    return repository.delete(
      `/user-calendars/${calendarPk}/events/${eventId}/`,
      { params }
    )
  },
  getAttendees() {
    return repository.get('/attendees/')
  },
}
