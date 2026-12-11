<template>
  <v-card class="mt-6">
    <v-data-table-server
      v-model="selected"
      :headers="headers"
      :items="identities"
      :search="search"
      :loading="loading"
      :items-length="totalIdentities"
      :page="currentPage"
      :items-per-page="itemsPerPageR"
      :items-per-page-options="itemsPerPageOptions"
      item-value="pk"
      elevation="0"
      show-select
      :sort-by="sortByR"
      :row-props="getRowProps"
      @update:options="updatedOptions"
    >
      <template #top>
        <ListToolbar v-model:search="search">
          <template #start>
            <!-- pointer-events instead of disabled: no flicker on each load -->
            <v-btn-toggle
              v-model="identityType"
              :class="{ 'pointer-events-none': loading }"
              variant="outlined"
              density="compact"
              divided
              mandatory
              @update:model-value="updateType"
            >
              <v-btn value="account">{{ $gettext('Accounts') }}</v-btn>
              <v-btn value="alias">{{ $gettext('Alias') }}</v-btn>
            </v-btn-toggle>
          </template>
          <template #actions>
            <slot name="extraActions" />
          </template>
          <template #filters>
            <v-autocomplete
              v-model="domainFilter"
              :items="domainsStore.domains"
              item-title="name"
              return-object
              clearable
              :label="$gettext('Domain')"
              variant="outlined"
              hide-details
              density="compact"
              style="flex: 0 1 220px; min-width: 180px"
              @update:model-value="filterByDomain"
            />
            <!-- Set by clicking on the badge of an account -->
            <v-chip
              v-if="badgeFilter"
              :color="badgeFilter.color"
              :prepend-icon="badgeFilter.icon"
              label
              size="small"
              closable
              @click:close="filterByBadge(null)"
            >
              {{ badgeFilter.label }}
            </v-chip>
          </template>
          <template #tools>
            <v-menu location="bottom">
              <template #activator="{ props }">
                <v-btn
                  append-icon="mdi-chevron-down"
                  v-bind="props"
                  size="small"
                  variant="flat"
                  :disabled="selected.length < 2 || deletingIds.length > 0"
                >
                  {{ $gettext('Actions') }}
                </v-btn>
              </template>
              <v-list density="compact">
                <MenuItems :items="getActionMenuItems()" />
              </v-list>
            </v-menu>
            <v-btn
              variant="text"
              icon="mdi-format-columns"
              :title="$gettext('Customize displayed columns')"
              @click="showColumnsForm = true"
            ></v-btn>
            <v-btn
              variant="text"
              icon="mdi-reload"
              :title="$gettext('Reload')"
              @click="fetchIdentities"
            ></v-btn>
          </template>
        </ListToolbar>
      </template>
      <template #[`item.username`]="{ item }">
        <router-link :to="{ name: 'AccountDetail', params: { id: item.pk } }">
          {{ item.username }}
        </router-link>
        <!-- Provided by plugins (shared mailbox...) -->
        <v-chip
          v-for="badge in item.badges || []"
          :key="badge.name"
          :color="badge.color"
          :prepend-icon="badge.icon"
          :title="badge.title"
          size="x-small"
          class="ml-2"
          @click="filterByBadge(badge)"
        >
          {{ badge.label }}
        </v-chip>
      </template>
      <template #[`item.address`]="{ item }">
        <router-link :to="{ name: 'AliasDetail', params: { id: item.pk } }">
          {{ item.address }}
        </router-link>
      </template>
      <template #[`item.is_active`]="{ item }">
        <v-icon
          :color="item.is_active ? 'success' : 'error'"
          :icon="item.is_active ? 'mdi-check-circle' : 'mdi-close-circle'"
          variant="flat"
        />
      </template>
      <template #[`item.enabled`]="{ item }">
        <v-icon
          :color="item.enabled ? 'success' : 'error'"
          :icon="item.enabled ? 'mdi-check-circle' : 'mdi-close-circle'"
          variant="flat"
        />
      </template>
      <template #[`item.recipients`]="{ item }">
        {{ displayRecipients(item) }}
      </template>
      <template #[`item.date_joined`]="{ item }">
        {{ $date(item.date_joined) }}
      </template>
      <template #[`item.creation`]="{ item }">
        {{ $date(item.creation) }}
      </template>
      <template #[`item.last_modification`]="{ item }">
        {{ $date(item.last_modification) }}
      </template>
      <template #[`item.last_login`]="{ item }">
        <template v-if="item.last_login">
          {{ $date(item.last_login) }}
        </template>
        <template v-else>
          {{ $gettext('Never logged-in') }}
        </template>
      </template>
      <template #[`item.last_mail_login`]="{ item }">
        <template v-if="item.last_mail_login">
          {{ $date(item.last_mail_login) }}
        </template>
        <template v-else>
          {{ $gettext('Never logged-in') }}
        </template>
      </template>
      <template #[`item.role`]="{ item }">
        <v-chip color="default" size="small">
          {{ item.role }}
        </v-chip>
      </template>
      <template #[`item.quota_usage`]="{ item }">
        <template v-if="item.mailbox">
          <v-progress-linear
            v-if="item.mailbox.quota !== '0'"
            :color="item.mailbox.quota_usage < 80 ? 'primary' : 'warning'"
            :model-value="item.mailbox.quota_usage"
            height="20"
            rounded
          >
            <span class="quota-label px-2">
              {{ $filesize(item.mailbox.quota_used, mailboxSizeFormat) }} /
              {{ $filesize(item.mailbox.quota * 1048576, mailboxSizeFormat) }}
            </span>
          </v-progress-linear>
          <span v-else class="text-caption text-no-wrap">
            {{ $filesize(item.mailbox.quota_used, mailboxSizeFormat) }} /
            {{ $gettext('Unlimited') }}
          </span>
        </template>
        <template v-else>
          {{ $gettext('No mailbox') }}
        </template>
      </template>
      <template #[`item.sent_messages_in_percent`]="{ item }">
        <template v-if="item.mailbox">
          <template
            v-if="
              item.mailbox.message_limit !== null &&
              item.mailbox.message_limit !== undefined
            "
          >
            <v-progress-linear
              v-if="item.mailbox.message_limit !== 0"
              :color="
                item.mailbox.sent_messages_in_percent < 80
                  ? 'primary'
                  : 'warning'
              "
              :model-value="item.mailbox.sent_messages_in_percent"
            />
            <span v-else>
              {{ $gettext('Sending forbidden') }}
            </span>
          </template>
          <template v-else>
            {{ $gettext('Unlimited') }}
          </template>
        </template>
        <template v-else>
          {{ $gettext('No mailbox') }}
        </template>
      </template>
      <template #[`item.actions`]="{ item }">
        <div
          v-if="isDeleting(item)"
          class="d-inline-flex align-center text-error"
        >
          <span class="text-caption mr-2">{{ $gettext('Deleting...') }}</span>
          <v-progress-circular
            color="error"
            indeterminate
            size="18"
            width="2"
          />
        </div>
        <template v-else>
          <template
            v-if="
              item.possible_actions !== undefined &&
              item.possible_actions.length !== 0
            "
          >
            <v-icon size="large" color="blue">mdi-circle-small</v-icon>
          </template>
          <v-menu location="bottom">
            <template #activator="{ props }">
              <v-btn
                v-bind="props"
                size="small"
                icon="mdi-dots-horizontal"
                variant="text"
              >
              </v-btn>
            </template>
            <MenuItems :items="getMenuItems(item)" :obj="item" />
          </v-menu>
        </template>
      </template>
    </v-data-table-server>
    <ConfirmDialog ref="confirmAlias" />
    <ConfirmDialog ref="confirmAccount">
      <v-checkbox
        v-if="'handle_mailboxes' in globalStore.capabilities"
        v-model="keepAccountFolder"
        :label="$gettext('Do not delete account folder')"
        hide-details
      />
    </ConfirmDialog>
    <v-dialog v-model="showColumnsForm" max-width="500">
      <ChooseColumnsForm
        :columns="columns"
        :available-columns="currentAvailableColumns"
        :mandatory-columns="mandatoryColumns"
        @apply="updateDisplayedColumns"
      />
    </v-dialog>
  </v-card>
</template>

<script setup lang="js">
import { ref, onMounted, computed, watch } from 'vue'
import { useGettext } from 'vue3-gettext'
import MenuItems from '@/components/tools/MenuItems.vue'
import ListToolbar from '@/components/tools/ListToolbar.vue'
import ConfirmDialog from '@/components/tools/ConfirmDialog.vue'
import ChooseColumnsForm from '@/components/tools/ChooseColumnsForm.vue'
import { useRouter } from 'vue-router'
import {
  useAuthStore,
  useBusStore,
  useDomainsStore,
  useGlobalStore,
} from '@/stores'
import { useStoredRef } from '@/composables/storage'
import accountsApi from '@/api/accounts'
import aliasesApi from '@/api/aliases'
import debounce from 'debounce'

const { $gettext } = useGettext()
const router = useRouter()
const { displayNotification } = useBusStore()
const domainsStore = useDomainsStore()
const authStore = useAuthStore()
const globalStore = useGlobalStore()

const availableAliasesColumns = {
  address: { title: $gettext('Address'), key: 'address' },
  enabled: { title: $gettext('Enabled'), key: 'enabled' },
  recipients: {
    title: $gettext('Recipients'),
    key: 'recipients',
  },
  expire_at: {
    title: $gettext('Expire at'),
    key: 'expire_at',
  },
  description: {
    title: $gettext('Description'),
    key: 'description',
  },
  creation: {
    title: $gettext('Creation date'),
    key: 'creation',
  },
  last_modification: {
    title: $gettext('Last modification'),
    key: 'last_modification',
  },
}

const defaultAliasColumns = [
  availableAliasesColumns.address,
  availableAliasesColumns.enabled,
  availableAliasesColumns.recipients,
]

const availableAccountsColumns = {
  username: { title: $gettext('Name'), key: 'username' },
  first_name: {
    title: $gettext('First name'),
    key: 'first_name',
  },
  last_name: {
    title: $gettext('Last Name'),
    key: 'last_name',
  },
  is_active: { title: $gettext('Enabled'), key: 'is_active' },
  role: { title: $gettext('Role'), key: 'role' },
  quota: { title: $gettext('Quota'), key: 'quota_usage' },
  message_limit: {
    title: $gettext('Message limit'),
    key: 'sent_messages_in_percent',
  },
  language: { title: $gettext('Language'), key: 'language' },
  phone_number: {
    title: $gettext('Phone number'),
    key: 'phone_number',
  },
  secondary_email: {
    title: $gettext('Secondary email'),
    key: 'secondary_email',
  },
  tfa_enabled: {
    title: $gettext('TFA enabled'),
    key: 'tfa_enabled',
  },
  totp_enabled: {
    title: $gettext('TOTP enabled'),
    key: 'totp_enabled',
  },
  webauth_enabled: {
    title: $gettext('WebAutn enabled'),
    key: 'webauth_enabled',
  },
  date_joined: {
    title: $gettext('Creation date'),
    key: 'date_joined',
  },
  last_login: {
    title: $gettext('Last web login'),
    key: 'last_login',
  },
  last_mail_login: {
    title: $gettext('Last mail login'),
    key: 'last_mail_login',
  },
}

const defaultAccountsColumns = [
  availableAccountsColumns.username,
  availableAccountsColumns.is_active,
  availableAccountsColumns.role,
  availableAccountsColumns.quota,
]

// Mailbox quotas are set in MB meaning 1048576 bytes
const mailboxSizeFormat = { base: 2, standard: 'jedec' }
const availableColumns = {
  account: availableAccountsColumns,
  alias: availableAliasesColumns,
}
const defaultColumns = {
  account: defaultAccountsColumns,
  alias: defaultAliasColumns,
}

const itemsPerPageOptions = [
  { value: 10, title: '10' },
  { value: 25, title: '25' },
  { value: 50, title: '50' },
  { value: 100, title: '100' },
]

const storageKey = `admin.identities.${authStore.authUser.username}`
// Display preferences, kept across sessions
const prefs = useStoredRef(`${storageKey}.prefs`, {
  columns: {},
  sortBy: {},
  itemsPerPage: 10,
})
// Filters, kept while the tab is open only so they are not forgotten
const filters = useStoredRef(
  `${storageKey}.filters`,
  { type: 'account', domain: null, badge: null, search: '' },
  sessionStorage
)

const identityType = ref(filters.value.type)
const totalIdentities = ref(0)
const identities = ref([])
const loading = ref(false)
const search = ref(filters.value.search)
const selected = ref([])
const keepAccountFolder = ref(false)
const confirmAlias = ref()
const confirmAccount = ref()
const currentPage = ref(1)
const itemsPerPageR = ref(prefs.value.itemsPerPage)
const sortByR = ref(prefs.value.sortBy[identityType.value] || [])
const columns = ref(columnsFor(identityType.value))
const showColumnsForm = ref(false)
// Badge (provided by a plugin) the accounts are filtered by
const badgeFilter = ref(filters.value.badge)
// Kept when switching between accounts and aliases
const domainFilter = ref(filters.value.domain)
const deletingIds = ref([])

const headers = computed(() => {
  const result = columns.value
  return result.concat([
    {
      title: $gettext('Actions'),
      key: 'actions',
      sortable: false,
      align: 'end',
    },
  ])
})

const currentAvailableColumns = computed(() =>
  Object.values(availableColumns[identityType.value])
)

const mandatoryColumns = computed(() => {
  if (identityType.value === 'account') {
    return ['username']
  }
  return ['address']
})

watch([identityType, domainFilter, badgeFilter, search], () => {
  const domain = domainFilter.value
  filters.value = {
    type: identityType.value,
    domain: domain && { pk: domain.pk, name: domain.name },
    badge: badgeFilter.value,
    search: search.value,
  }
})

// The stored domain may have been deleted or be no longer administered
watch(
  () => domainsStore.domainsLoaded,
  (loaded) => {
    if (!loaded || !domainFilter.value) {
      return
    }
    const domain = domainsStore.domains.find(
      (item) => item.pk === domainFilter.value.pk
    )
    domainFilter.value = domain || null
    if (!domain) {
      filterByDomain()
    }
  },
  { immediate: true }
)

/**
 * Columns saved for the given identity type, rebuilt from their keys so
 * titles follow the current language and removed columns are ignored.
 */
function columnsFor(type) {
  const keys = prefs.value.columns[type] || []
  const result = Object.values(availableColumns[type]).filter((col) =>
    keys.includes(col.key)
  )
  return result.length ? result : defaultColumns[type]
}

async function updateType(value) {
  loading.value = true
  identities.value = []
  sortByR.value = prefs.value.sortBy[value] || []
  badgeFilter.value = null
  columns.value = columnsFor(value)
  await fetchIdentities()
}

async function updatedOptions({ page, itemsPerPage, sortBy }) {
  currentPage.value = page
  itemsPerPageR.value = itemsPerPage
  sortByR.value = sortBy
  prefs.value.itemsPerPage = itemsPerPage
  prefs.value.sortBy[identityType.value] = sortBy
  fetchIdentities()
}

async function fetchIdentities() {
  loading.value = true
  const params = {
    page: currentPage.value || 1,
    page_size: itemsPerPageR.value || 10,
  }
  if (sortByR.value && sortByR.value.length) {
    params.ordering = sortByR.value
      .map((item) => (item.order !== 'asc' ? `-${item.key}` : item.key))
      .join(',')
  }
  if (search.value !== '') {
    params.search = search.value
  }
  if (identityType.value === 'account' && badgeFilter.value) {
    params.badge = badgeFilter.value.name
  }
  if (domainFilter.value) {
    // The accounts filter expects the domain pk, the aliases one its name
    params.domain =
      identityType.value === 'account'
        ? domainFilter.value.pk
        : domainFilter.value.name
  }
  try {
    const resp =
      identityType.value === 'account'
        ? await accountsApi.getAll(params)
        : await aliasesApi.getAll(params)
    identities.value = resp.data.results
    totalIdentities.value = resp.data.count
    selected.value = []
  } finally {
    loading.value = false
  }
}

function updateDisplayedColumns(selection) {
  columns.value = currentAvailableColumns.value.filter((col) =>
    selection.includes(col.key)
  )
  prefs.value.columns[identityType.value] = selection
  showColumnsForm.value = false
}

function isDeleting(item) {
  return deletingIds.value.includes(item.pk)
}

function getRowProps({ item }) {
  return isDeleting(item) ? { class: 'deleting-row' } : {}
}

function startDeletion(pks) {
  deletingIds.value = deletingIds.value.concat(pks)
}

/**
 * Remove deleted identities from the current page so that the user gets an
 * immediate feedback, the list is refreshed just after anyway.
 */
function endDeletion(pks, deleted) {
  deletingIds.value = deletingIds.value.filter((pk) => !pks.includes(pk))
  if (!deleted) {
    return
  }
  identities.value = identities.value.filter((item) => !pks.includes(item.pk))
  selected.value = selected.value.filter((pk) => !pks.includes(pk))
  totalIdentities.value -= pks.length
}

function getMenuItems(item) {
  const result = []
  if (identityType.value === 'account') {
    item.possible_actions.forEach((element) => {
      result.push({
        label: element.label,
        icon: element.icon,
        onClick: (account) => {
          if (element.name === 'get_credentials') {
            downloadCredentials(account)
          }
          fetchIdentities()
        },
      })
    })
    result.push({
      label: $gettext('Edit'),
      icon: 'mdi-circle-edit-outline',
      onClick: editAccount,
    })
    result.push({
      label: $gettext('Delete'),
      icon: 'mdi-delete-outline',
      onClick: deleteAccount,
      color: 'red',
    })
  } else if (identityType.value === 'alias') {
    result.push({
      label: $gettext('Edit'),
      icon: 'mdi-circle-edit-outline',
      onClick: editAlias,
    })
    result.push({
      label: $gettext('Delete'),
      icon: 'mdi-delete-outline',
      onClick: deleteAlias,
      color: 'red',
    })
  }
  return result
}

function getActionMenuItems() {
  const result = []
  if (selected.value.length > 0 && identityType.value === 'account') {
    result.push({
      label: $gettext('Delete'),
      icon: 'mdi-delete-outline',
      onClick: deleteIdentities,
      color: 'red',
    })
  }
  return result
}

function editAccount(account) {
  router.push({ name: 'AccountEdit', params: { id: account.pk } })
}

async function deleteAccount(account) {
  const result = await confirmAccount.value.open(
    $gettext('Warning'),
    $gettext('Are you sure you want to delete this identity ?'),
    {
      color: 'error',
      agreeLabel: $gettext('Yes'),
      cancelLabel: $gettext('No'),
    }
  )
  if (!result) {
    return
  }

  let deleted = false
  startDeletion([account.pk])
  try {
    await accountsApi.delete(account.pk, { keepdir: keepAccountFolder.value })
    deleted = true
    displayNotification({ msg: $gettext('Account deleted') })
  } finally {
    endDeletion([account.pk], deleted)
    fetchIdentities()
  }
}

async function downloadCredentials(account) {
  const resp = await accountsApi.getCredentials(account.pk)
  const blob = new Blob([resp.data], { type: resp.headers['Content-Type'] })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = `credentials_${account.pk}.pdf`
  link.click()
  URL.revokeObjectURL(link.href)
}

function editAlias(alias) {
  router.push({ name: 'AliasEdit', params: { id: alias.pk } })
}

async function deleteIdentities() {
  const result = await confirmAccount.value.open(
    $gettext('Warning'),
    $gettext('Are you sure you want to delete the selected accounts?'),
    {
      color: 'error',
      agreeLabel: $gettext('Yes'),
      cancelLabel: $gettext('No'),
    }
  )
  if (!result) {
    return
  }
  const pks = [...selected.value]
  let deleted = false
  startDeletion(pks)
  try {
    await accountsApi.bulkDelete({
      ids: pks,
      keepdir: keepAccountFolder.value,
    })
    deleted = true
    displayNotification({ msg: $gettext('Accounts deleted') })
  } finally {
    endDeletion(pks, deleted)
    fetchIdentities()
  }
}

async function deleteAlias(alias) {
  const result = await confirmAlias.value.open(
    $gettext('Warning'),
    $gettext('Are you sure you want to delete this alias?'),
    {
      color: 'error',
      agreeLabel: $gettext('Yes'),
      cancelLabel: $gettext('No'),
    }
  )
  if (!result) {
    return
  }
  let deleted = false
  startDeletion([alias.pk])
  try {
    await aliasesApi.delete(alias.pk)
    deleted = true
    displayNotification({ msg: $gettext('Alias deleted') })
  } finally {
    endDeletion([alias.pk], deleted)
    fetchIdentities()
  }
}

function displayRecipients(alias) {
  if (!alias.recipients) {
    return ''
  }
  return alias.recipients.join(', ')
}

function filterByBadge(badge) {
  badgeFilter.value = badge
  currentPage.value = 1
  fetchIdentities()
}

function filterByDomain() {
  currentPage.value = 1
  fetchIdentities()
}

onMounted(() => {
  if (!domainsStore.domainsLoaded) {
    domainsStore.getDomains()
  }
  fetchIdentities()
})

defineExpose({
  fetchIdentities,
  identityType,
})

fetchIdentities = debounce(fetchIdentities, 500)
</script>

<style scoped lang="scss">
:deep(tr.deleting-row) {
  opacity: 0.5;
  pointer-events: none;
}

a {
  text-decoration: none;
  color: rgb(var(--v-theme-primary));

  &:visited {
    color: rgb(var(--v-theme-primary));
  }
}
</style>
