<template>
  <v-card v-if="domain">
    <v-card-title>
      <div class="headline">{{ $gettext('General information') }}</div>
    </v-card-title>
    <v-card-text>
      <v-row>
        <v-col cols="6">{{ $gettext('Creation date') }}</v-col>
        <v-col cols="6">{{ $date(domain.creation) }}</v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Last modification date') }}</v-col>
        <v-col cols="6">{{ $date(domain.last_modification) }}</v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Quota') }}</v-col>
        <v-col v-if="domain.quota === '0'" cols="6">{{
          $gettext('Unlimited')
        }}</v-col>
        <v-col v-else cols="6">
          <v-progress-linear
            :color="
              domain.allocated_quota_in_percent < 80 ? 'primary' : 'warning'
            "
            :model-value="domain.allocated_quota_in_percent"
            height="20"
            rounded
          >
            <span class="quota-label px-2">
              {{
                $filesize(domain.allocated_quota * 1048576, mailboxSizeFormat)
              }}
              /
              {{ $filesize(domain.quota * 1048576, mailboxSizeFormat) }}
            </span>
          </v-progress-linear>
        </v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Default mailbox quota') }}</v-col>
        <v-col v-if="domain.default_mailbox_quota === '0'" cols="6">{{
          $gettext('Unlimited')
        }}</v-col>
        <v-col v-else cols="6">{{ domain.default_mailbox_quota }} MB</v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Daily sending limit') }}</v-col>
        <v-col
          v-if="
            domain.message_limit !== undefined && domain.message_limit !== null
          "
          cols="6"
        >
          <template v-if="domain.message_limit === 0">
            {{ $gettext('Sending forbidden') }}
          </template>
          <v-progress-linear
            v-else
            :color="
              domain.sent_messages_in_percent < 80 ? 'primary' : 'warning'
            "
            :model-value="domain.sent_messages_in_percent"
            height="25"
            class="white--text"
          >
            <template #default="{ value }">
              {{ Math.ceil(value) }}% ({{ domain.message_limit }}
              {{ $gettext('messages') }})
            </template>
          </v-progress-linear>
        </v-col>
        <v-col v-else cols="6">
          {{ $gettext('Unlimited') }}
        </v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Mailboxes') }}</v-col>
        <v-col cols="6">{{ domain.mailbox_count }}</v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Aliases') }}</v-col>
        <v-col cols="6">{{ domain.mbalias_count }}</v-col>
      </v-row>
      <v-row>
        <v-col cols="6">{{ $gettext('Enabled') }}</v-col>
        <v-col cols="6">
          <BooleanIcon :value="domain.enabled" variant="flat" />
        </v-col>
      </v-row>
    </v-card-text>
  </v-card>
</template>

<script setup lang="js">
import { useGettext } from 'vue3-gettext'
import BooleanIcon from '@/components/tools/BooleanIcon'

const { $gettext } = useGettext()
defineProps({ domain: { type: Object, default: null } })

// Domain quotas are set in MB meaning 1048576 bytes
const mailboxSizeFormat = { base: 2, standard: 'jedec' }
</script>
