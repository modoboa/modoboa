<template>
  <v-tabs v-model="tab" color="primary" class="mb-4">
    <v-tab value="web">{{ $gettext('Web interface') }}</v-tab>
    <v-tab v-if="authStore.userHasMailbox" value="mail">
      {{ $gettext('Mail clients') }}
    </v-tab>
  </v-tabs>
  <v-tabs-window v-model="tab">
    <v-tabs-window-item value="web">
      <v-card flat>
        <v-card-text>
          <p class="mb-4">
            {{
              $gettext(
                'The latest sign-ins and failed attempts on your account. If you do not recognize one of them, change your password.'
              )
            }}
          </p>
          <v-data-table
            :headers="headers"
            :items="logins"
            :loading="loading"
            :no-data-text="$gettext('No login recorded yet')"
            mobile-breakpoint="sm"
            hide-default-footer
            items-per-page="-1"
          >
            <template #[`item.date_created`]="{ item }">
              {{ $date(item.date_created) }}
            </template>
            <template #[`item.action`]="{ item }">
              <v-chip
                :color="
                  item.action === 'core.login.succeeded' ? 'success' : 'error'
                "
                :prepend-icon="
                  item.action === 'core.login.succeeded'
                    ? 'mdi-check-circle-outline'
                    : 'mdi-alert-circle-outline'
                "
                size="small"
                label
              >
                {{ item.action_label }}
              </v-chip>
            </template>
          </v-data-table>
        </v-card-text>
      </v-card>
    </v-tabs-window-item>
    <v-tabs-window-item v-if="authStore.userHasMailbox" value="mail">
      <v-card flat>
        <v-card-text>
          <p class="mb-4">
            {{
              $gettext(
                'The latest successful IMAP and POP3 sign-in from each address. Failed attempts are not listed. If you do not recognize one of them, change your password.'
              )
            }}
          </p>
          <v-data-table
            :headers="mailHeaders"
            :items="mailLogins"
            :loading="loading"
            :no-data-text="$gettext('No login recorded yet')"
            mobile-breakpoint="sm"
            hide-default-footer
            items-per-page="-1"
          >
            <template #[`item.last_access`]="{ item }">
              {{ $date(item.last_access) }}
            </template>
            <template #[`item.service`]="{ item }">
              {{ item.service.toUpperCase() }}
            </template>
          </v-data-table>
        </v-card-text>
      </v-card>
    </v-tabs-window-item>
  </v-tabs-window>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { useGettext } from 'vue3-gettext'
import accountApi from '@/api/account'
import { useAuthStore } from '@/stores'

const { $gettext } = useGettext()
const authStore = useAuthStore()
const tab = ref('web')
const loading = ref(true)
const logins = ref([])
const mailLogins = ref([])

const headers = [
  { title: $gettext('Date'), key: 'date_created', sortable: false },
  { title: $gettext('Result'), key: 'action', sortable: false },
  { title: $gettext('IP address'), key: 'ip_address', sortable: false },
]
const mailHeaders = [
  { title: $gettext('Date'), key: 'last_access', sortable: false },
  { title: $gettext('Protocol'), key: 'service', sortable: false },
  { title: $gettext('IP address'), key: 'remote_ip', sortable: false },
]

onMounted(async () => {
  try {
    const [history, mail] = await Promise.all([
      accountApi.getLoginHistory(),
      authStore.userHasMailbox ? accountApi.getMailLogins() : { data: [] },
    ])
    logins.value = history.data
    mailLogins.value = mail.data
  } finally {
    loading.value = false
  }
})
</script>
