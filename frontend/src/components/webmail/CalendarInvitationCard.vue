<template>
  <div
    v-if="event || loading"
    class="mail-invitation"
    :class="{ 'mail-invitation-cancelled': cancelled }"
  >
    <div class="mail-invitation-date" aria-hidden="true">
      <template v-if="event?.start">
        <span class="mail-invitation-month">{{ month }}</span>
        <span class="mail-invitation-day">{{ day }}</span>
      </template>
      <v-icon v-else icon="mdi-calendar-outline" />
    </div>
    <div v-if="!event" class="mail-invitation-main mail-invitation-meta">
      {{ $gettext('Loading the invitation...') }}
      <v-progress-circular indeterminate size="14" width="2" class="ml-1" />
    </div>
    <div v-else class="mail-invitation-main">
      <div class="mail-invitation-title-line">
        <span class="mail-invitation-title" :title="event.summary">
          {{ event.summary || $gettext('Event') }}
        </span>
        <span
          v-if="status"
          class="mail-invitation-status"
          :class="status.color ? `text-${status.color}` : null"
        >
          <v-icon :icon="status.icon" size="small" />
          {{ status.text }}
        </span>
      </div>
      <div class="mail-invitation-meta">{{ when }}</div>
      <div v-if="event.organizer" class="mail-invitation-meta">
        <span :title="event.organizer.email">
          {{
            $gettext('Organized by %{ name }', {
              name: event.organizer.name || event.organizer.email,
            })
          }}
        </span>
      </div>
      <div v-if="message" class="mail-invitation-meta">{{ message }}</div>
      <v-alert
        v-if="event.organizer_mismatch"
        type="warning"
        variant="tonal"
        density="compact"
        class="mt-2"
      >
        {{
          $gettext(
            'This message does not come from the organizer of the event in your calendar.'
          )
        }}
      </v-alert>
      <div v-if="actions.length" class="mail-invitation-actions">
        <v-btn
          v-for="item in actions"
          :key="item.action"
          size="small"
          :color="item.active || item.danger ? item.color : undefined"
          :variant="item.active ? 'tonal' : 'text'"
          :prepend-icon="item.icon"
          :loading="working === item.action"
          :disabled="
            working !== null || (needsCalendar && item.store && !calendar)
          "
          @click="run(item.action)"
        >
          {{ item.text }}
        </v-btn>
        <template v-if="needsCalendar && calendars.length > 1">
          <span class="mail-invitation-separator" />
          <v-btn
            size="small"
            variant="text"
            prepend-icon="mdi-calendar-blank-outline"
            append-icon="mdi-menu-down"
            :title="$gettext('Calendar to add the event to')"
          >
            {{ selectedCalendarName }}
            <v-menu activator="parent">
              <v-list density="compact">
                <v-list-item
                  v-for="item in calendars"
                  :key="item.pk"
                  :title="item.name"
                  :active="item.pk === calendar"
                  @click="calendar = item.pk"
                />
              </v-list>
            </v-menu>
          </v-btn>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useGettext } from 'vue3-gettext'
import { DateTime } from 'luxon'
import { useBusStore } from '@/stores'
import { localeToBCP47 } from '@/utils'
import api from '@/api/webmail'
import calendarsApi from '@/api/calendars'

const props = defineProps({
  mailbox: { type: String, required: true },
  mailid: { type: String, required: true },
  partnum: { type: String, required: true },
})
// Tells whether the event is displayed (false if it can't be read)
const emit = defineEmits(['shown'])

const { $gettext, current } = useGettext()
const { displayNotification } = useBusStore()

const event = ref(null)
const loading = ref(false)
const calendars = ref([])
const calendar = ref(null)
const working = ref(null)

const PARTSTATS = {
  ACCEPTED: {
    text: $gettext('Accepted'),
    color: 'success',
    icon: 'mdi-check-circle-outline',
  },
  TENTATIVE: {
    text: $gettext('Maybe'),
    color: 'warning',
    icon: 'mdi-help-circle-outline',
  },
  DECLINED: {
    text: $gettext('Declined'),
    color: 'error',
    icon: 'mdi-close-circle-outline',
  },
  'NEEDS-ACTION': {
    text: $gettext('Awaiting your answer'),
    icon: 'mdi-clock-outline',
  },
}

const personLabel = (person) =>
  person.name ? `${person.name} <${person.email}>` : person.email

const localized = (value) =>
  DateTime.fromISO(value).setLocale(localeToBCP47(current))

const format = (value, fmt) => localized(value).toLocaleString(fmt)

const dates = computed(() => {
  const { start, end, all_day: allDay } = event.value
  if (!start) {
    return ''
  }
  if (allDay) {
    return start === end
      ? format(start, DateTime.DATE_HUGE)
      : `${format(start, DateTime.DATE_MED)} – ${format(end, DateTime.DATE_MED)}`
  }
  if (DateTime.fromISO(start).hasSame(DateTime.fromISO(end), 'day')) {
    return `${format(start, DateTime.DATE_HUGE)}, ${format(start, DateTime.TIME_SIMPLE)} – ${format(end, DateTime.TIME_SIMPLE)}`
  }
  return `${format(start, DateTime.DATETIME_MED)} – ${format(end, DateTime.DATETIME_MED)}`
})

// The day of the event, shown like a calendar leaf
const month = computed(() => localized(event.value.start).toFormat('LLL'))
const day = computed(() => localized(event.value.start).toFormat('d'))

const when = computed(() =>
  [
    dates.value,
    event.value.recurrent ? $gettext('Recurring event') : null,
    event.value.location,
  ]
    .filter(Boolean)
    .join(' · ')
)

const cancelled = computed(() =>
  ['cancel', 'cancelled'].includes(event.value?.state)
)

const selectedCalendarName = computed(
  () => calendars.value.find((item) => item.pk === calendar.value)?.name
)

const status = computed(() => {
  if (cancelled.value) {
    return {
      text: $gettext('Cancelled'),
      color: 'error',
      icon: 'mdi-calendar-remove-outline',
    }
  }
  return event.value.can_reply ? PARTSTATS[event.value.partstat] : null
})

const calendarName = computed(() => event.value.calendar?.name)

const message = computed(() => {
  const name = calendarName.value
  switch (event.value.state) {
    case 'new':
      return event.value.method === 'PUBLISH'
        ? null
        : $gettext('This event is not in your calendars yet.')
    case 'outdated':
      return $gettext(
        'This message updates the event of your calendar "%{ name }".',
        { name }
      )
    case 'up_to_date':
      return $gettext('This event is in your calendar "%{ name }".', { name })
    case 'obsolete':
      return $gettext(
        'This message is older than the event of your calendar "%{ name }".',
        { name }
      )
    case 'cancel':
      return $gettext(
        'This event has been cancelled. It is still in your calendar "%{ name }".',
        { name }
      )
    case 'cancelled':
      return $gettext('This event has been cancelled.')
    case 'unsupported':
      // Answers sent by attendees
      return event.value.attendees
        .map(
          (attendee) =>
            `${personLabel(attendee)}: ${(PARTSTATS[attendee.partstat] || PARTSTATS['NEEDS-ACTION']).text}`
        )
        .join(', ')
  }
  return null
})

const needsCalendar = computed(() => event.value.state === 'new')

const actions = computed(() => {
  const { state, can_reply: canReply, partstat } = event.value
  const result = []
  if (canReply && ['new', 'outdated', 'up_to_date'].includes(state)) {
    result.push(
      {
        action: 'accept',
        text: $gettext('Accept'),
        icon: 'mdi-check',
        color: 'success',
        store: true,
        active: partstat === 'ACCEPTED',
      },
      {
        action: 'tentative',
        text: $gettext('Maybe'),
        icon: 'mdi-help',
        color: 'warning',
        store: true,
        active: partstat === 'TENTATIVE',
      },
      {
        action: 'decline',
        text: $gettext('Decline'),
        icon: 'mdi-close',
        color: 'error',
        active: partstat === 'DECLINED',
      }
    )
  }
  if (state === 'new') {
    result.push({
      action: 'save',
      text: canReply
        ? $gettext('Add without answering')
        : $gettext('Add to calendar'),
      icon: 'mdi-calendar-plus',
      store: true,
    })
  } else if (state === 'outdated') {
    result.push({
      action: 'save',
      text: canReply
        ? $gettext('Update without answering')
        : $gettext('Update the event'),
      icon: 'mdi-calendar-sync',
    })
  } else if (state === 'cancel') {
    result.push({
      action: 'delete',
      text: $gettext('Remove from my calendar'),
      icon: 'mdi-calendar-remove',
      color: 'error',
      danger: true,
    })
  }
  return result
})

const DONE = {
  save: $gettext('Calendar updated'),
  delete: $gettext('Event removed from your calendar'),
  accept: $gettext('Your answer has been sent'),
  tentative: $gettext('Your answer has been sent'),
  decline: $gettext('Your answer has been sent'),
}

let calendarsRequest = null

// Loaded once, while the invitation is: needed for an event to add
function loadCalendars() {
  calendarsRequest ??= calendarsApi
    .getUserCalendars({ ignoreErrors: true })
    .then((resp) => {
      calendars.value = resp.data
      calendar.value = calendars.value[0]?.pk ?? null
    })
    .catch(() => {
      calendarsRequest = null
    })
}

async function load() {
  loading.value = true
  loadCalendars()
  try {
    const resp = await api.getInvitation(
      props.mailbox,
      props.mailid,
      props.partnum
    )
    event.value = resp.data
    emit('shown', true)
  } catch {
    // Calendars disabled or unreachable: the message is shown without it
    event.value = null
    emit('shown', false)
  } finally {
    loading.value = false
  }
}

async function run(action) {
  working.value = action
  try {
    const resp = await api.applyInvitationAction(
      props.mailbox,
      props.mailid,
      props.partnum,
      action,
      needsCalendar.value ? calendar.value : undefined
    )
    event.value = resp.data
    displayNotification({ msg: DONE[action] })
  } catch {
    // Already notified. The calendar may have changed even if the answer
    // could not be sent.
    await load()
  } finally {
    working.value = null
  }
}

watch(() => [props.mailbox, props.mailid, props.partnum], load, {
  immediate: true,
})
</script>
