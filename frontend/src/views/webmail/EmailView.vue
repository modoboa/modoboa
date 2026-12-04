<template>
  <div v-show="loaded" class="bg-white rounded-lg pa-4 h-100 overflow-y-auto">
    <v-toolbar
      class="mail-header"
      color="surface"
      flat
      :height="48"
      :extension-height="40"
    >
      <v-btn
        icon="mdi-arrow-left"
        variant="text"
        size="small"
        :title="$gettext('Back to the mailbox')"
        @click="close"
      />
      <h2 class="mail-subject" :title="email?.subject">
        {{ email?.subject }}
      </h2>
      <TagChips :keywords="email?.tags" />
      <template #extension>
        <v-btn
          variant="text"
          size="small"
          prepend-icon="mdi-reply"
          @click="() => replyToEmail()"
        >
          {{ $gettext('Reply') }}
        </v-btn>
        <v-btn
          variant="text"
          size="small"
          prepend-icon="mdi-reply-all"
          @click="() => replyToEmail(true)"
        >
          {{ $gettext('Reply all') }}
        </v-btn>
        <v-btn
          variant="text"
          size="small"
          prepend-icon="mdi-share-outline"
          @click="forwardEmail"
        >
          {{ $gettext('Forward') }}
        </v-btn>
        <template v-if="$route.query.mailbox !== 'Scheduled'">
          <v-btn
            v-if="isDraftsFolder"
            variant="text"
            size="small"
            prepend-icon="mdi-pencil"
            @click="editDraft"
          >
            {{ $gettext('Edit') }}
          </v-btn>
          <span class="mail-header-separator" />
          <v-btn
            icon="mdi-trash-can-outline"
            color="error"
            variant="text"
            size="small"
            :loading="working"
            :disabled="!webmailStore.hasRights('te')"
            :title="$gettext('Delete')"
            @click="deleteEmail"
          />
          <v-btn
            v-if="!isJunkFolder"
            icon="mdi-fire"
            color="warning"
            variant="text"
            size="small"
            :loading="working"
            :disabled="!webmailStore.hasRights('te')"
            :title="$gettext('Mark as junk')"
            @click="markEmailAsJunk"
          />
          <v-btn
            v-else
            icon="mdi-thumb-up-outline"
            color="success"
            variant="text"
            size="small"
            :loading="working"
            :disabled="!webmailStore.hasRights('te')"
            :title="$gettext('Mark as not junk')"
            @click="markEmailAsNotJunk"
          />
          <TagMenu
            :title="$gettext('Tag')"
            :active="email?.tags || []"
            :disabled="!webmailStore.hasRights('w')"
            @toggle="toggleTag"
          />
        </template>
        <v-btn
          icon
          variant="text"
          size="small"
          :title="$gettext('Display options')"
        >
          <v-icon icon="mdi-cog-outline" />
          <v-menu activator="parent">
            <v-list density="compact">
              <v-list-item
                v-if="!enableLinks"
                :title="$gettext('Enable links')"
                @click="enableLinks = true"
              />
              <v-list-item
                v-else
                :title="$gettext('Disable links')"
                @click="enableLinks = false"
              />
              <v-list-item
                v-if="!enableImages"
                :title="$gettext('Display images')"
                @click="enableImages = true"
              />
              <v-list-item
                v-else
                :title="$gettext('Hide images')"
                @click="enableImages = false"
              />
              <v-list-item
                :title="$gettext('Display source')"
                @click="openEmailSourceDialog"
              />
            </v-list>
          </v-menu>
        </v-btn>
      </template>
    </v-toolbar>

    <MessageHeader
      v-if="email"
      :message="headerMessage"
      class="mb-3"
      @download="downloadAttachment"
    />
    <v-alert
      v-if="email?.scheduled_datetime"
      type="info"
      variant="tonal"
      density="compact"
      class="mb-2"
    >
      {{ $gettext('Message scheduled at:') }}
      {{ $date(email.scheduled_datetime) }}
    </v-alert>
    <CalendarInvitationCard
      v-if="invitationPart"
      :mailbox="$route.query.mailbox"
      :mailid="$route.query.mailid"
      :partnum="invitationPart.partnum"
      @shown="hideInvitationPart = $event"
    />
    <RemoteContentBanner
      v-if="email?.remote_content_blocked && !enableImages"
      @show="enableImages = true"
    />
    <EmailMessageBody :body="email?.body" :enable-images="enableImages" />
    <v-dialog v-model="showEmailSource" max-width="1200">
      <v-card :title="$gettext('Message source')">
        <v-card-text class="text-body-small overflow-x-auto">
          <pre>{{ emailSource }}</pre>
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn
            :text="$gettext('Close')"
            @click="showEmailSource = false"
          ></v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useGettext } from 'vue3-gettext'
import { useBusStore, useWebmailStore } from '@/stores'
import { useSpecialFolders } from '@/composables/webmail'
import api from '@/api/webmail'
import { downloadBlob } from '@/utils'
import CalendarInvitationCard from '@/components/webmail/CalendarInvitationCard.vue'
import EmailMessageBody from '@/components/webmail/EmailMessageBody.vue'
import MessageHeader from '@/components/webmail/MessageHeader.vue'
import RemoteContentBanner from '@/components/webmail/RemoteContentBanner.vue'
import TagChips from '@/components/webmail/TagChips.vue'
import TagMenu from '@/components/webmail/TagMenu.vue'

const { $gettext } = useGettext()
const { displayNotification, reloadMailboxCounters } = useBusStore()
const route = useRoute()
const webmailStore = useWebmailStore()
const router = useRouter()
const { isJunkFolder, isDraftsFolder } = useSpecialFolders(
  () => route.query.mailbox
)

const enableLinks = ref(false)
const enableImages = ref(false)
const email = ref(null)
const emailSource = ref(null)
const loaded = ref(false)
const showEmailSource = ref(false)
const working = ref(false)

// Calendar part of an invitation (iMIP)
const invitationPart = computed(() =>
  email.value?.attachments?.find((attachment) =>
    ['text/calendar', 'application/ics'].includes(attachment.content_type)
  )
)
// The card replaces the calendar part, shown again only if it can't be read
const hideInvitationPart = ref(true)
const headerMessage = computed(() =>
  invitationPart.value && hideInvitationPart.value
    ? {
        ...email.value,
        attachments: email.value.attachments.filter(
          (attachment) => attachment !== invitationPart.value
        ),
      }
    : email.value
)

onMounted(() => {
  fetchMailContent()
  // Errors are notified: the message is displayed without tags
  webmailStore.loadTags().catch(() => {})
})

watch([enableLinks, enableImages], () => {
  fetchMailContent()
})

const close = () => {
  router.push({
    name: 'MailboxView',
    query: { mailbox: route.query.mailbox },
  })
}

const fetchMailContent = () => {
  const { mailbox, mailid } = route.query
  const options = {
    dformat: 'html',
    links: enableLinks.value ? '1' : '0',
    images: enableImages.value ? '1' : '0',
  }
  // Already opened, hence already read
  const cached = webmailStore.getContent(mailbox, mailid, options)
  if (cached) {
    email.value = cached
    loaded.value = true
    return
  }
  api.getEmailContent(mailbox, mailid, options).then((resp) => {
    webmailStore.setContent(mailbox, mailid, options, resp.data)
    webmailStore.flagInListing(mailbox, [mailid], 'read')
    reloadMailboxCounters()
    email.value = resp.data
    loaded.value = true
  })
}

const downloadAttachment = async (attachment) => {
  const resp = await api.getEmailAttachment(
    route.query.mailbox,
    route.query.mailid,
    attachment.partnum
  )
  // Axios lowercases header names
  const type =
    resp.headers['content-type'] ||
    attachment.content_type ||
    'application/octet-stream'
  downloadBlob(new Blob([resp.data], { type }), attachment.name)
}

const deleteEmail = () => {
  working.value = true
  api.deleteSelection(route.query.mailbox, [route.query.mailid]).then(() => {
    working.value = false
    webmailStore.removeFromListing(route.query.mailbox, [route.query.mailid])
    router.push({
      name: 'MailboxView',
      query: { mailbox: route.query.mailbox },
    })
    displayNotification({ msg: $gettext('Message deleted') })
  })
}

const markEmailAsJunk = () => {
  working.value = true
  api
    .markSelectionAsJunk(route.query.mailbox, [route.query.mailid])
    .then(() => {
      working.value = false
      webmailStore.removeFromListing(route.query.mailbox, [route.query.mailid])
      router.push({
        name: 'MailboxView',
        query: { mailbox: route.query.mailbox },
      })
      displayNotification({ msg: $gettext('Message marked as junk') })
    })
}

const markEmailAsNotJunk = () => {
  working.value = true
  api
    .markSelectionAsNotJunk(route.query.mailbox, [route.query.mailid])
    .then(() => {
      working.value = false
      webmailStore.removeFromListing(route.query.mailbox, [route.query.mailid])
      router.push({
        name: 'MailboxView',
        query: { mailbox: route.query.mailbox },
      })
      displayNotification({ msg: $gettext('Message marked as not junk') })
    })
}

const toggleTag = async (keyword, add) => {
  const action = add ? 'add' : 'remove'
  const { mailbox, mailid } = route.query
  await api.tagSelection(mailbox, [mailid], keyword, action)
  const tags = (email.value.tags || []).filter((tag) => tag !== keyword)
  email.value.tags = add ? [...tags, keyword] : tags
  // The other display options of this message are cached too
  webmailStore.setContentTags(mailbox, mailid, email.value.tags)
  webmailStore.tagInListing(mailbox, [mailid], keyword, action)
}

const openEmailSourceDialog = async () => {
  if (!emailSource.value) {
    const resp = await api.getEmailSource(
      route.query.mailbox,
      route.query.mailid
    )
    emailSource.value = resp.data.source
  }
  showEmailSource.value = true
}

const replyToEmail = (all) => {
  const query = { ...route.query }
  if (all) {
    query.all = all
  }
  router.push({ name: 'ReplyEmailView', query })
}

const forwardEmail = () => {
  router.push({ name: 'ForwardEmailView', query: route.query })
}

const editDraft = () => {
  router.push({
    name: 'ComposeEmailView',
    query: { mailbox: route.query.mailbox, mailid: route.query.mailid },
  })
}
</script>
