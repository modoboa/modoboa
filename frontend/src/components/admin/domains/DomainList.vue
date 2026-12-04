<template>
  <v-card class="mt-6">
    <v-data-table-server
      v-model="selected"
      v-model:expanded="expanded"
      :headers="domainHeaders"
      :items="domains"
      :items-length="totalDomains"
      :page="currentPage"
      :items-per-page="itemsPerPageR"
      :items-per-page-options="itemsPerPageOptions"
      item-value="pk"
      :search="search"
      show-select
      show-expand
      :loading="loading"
      @update:options="optionsUpdated"
    >
      <template #top>
        <ListToolbar v-model:search="search">
          <template #actions>
            <slot name="extraActions" />
          </template>
          <template #tools>
            <v-menu v-if="canDeleteDomain" location="bottom">
              <template #activator="{ props }">
                <v-btn
                  append-icon="mdi-chevron-down"
                  v-bind="props"
                  size="small"
                  variant="flat"
                  :disabled="selected.length < 2"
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
              icon="mdi-reload"
              :title="$gettext('Reload')"
              @click="reloadDomains"
            ></v-btn>
          </template>
        </ListToolbar>
      </template>
      <template #[`item.name`]="{ item }">
        <router-link
          :to="{
            name: 'DomainDetail',
            params: { id: item.pk },
          }"
        >
          {{ item.name }}
        </router-link>
        <v-chip
          v-if="item.type === 'relaydomain'"
          size="small"
          color="primary"
          class="ml-2"
        >
          {{ $gettext('Relay') }}
        </v-chip>
      </template>

      <template #[`item.enabled`]="{ item }">
        <BooleanIcon :value="item.enabled" />
      </template>

      <template
        #[`item.data-table-expand`]="{
          item,
          internalItem,
          isExpanded,
          toggleExpand,
        }"
      >
        {{ item.domainalias_count }} aliases
        <v-btn
          v-if="item.domainalias_count"
          variant="text"
          size="small"
          :icon="
            isExpanded(internalItem) ? 'mdi-chevron-up' : 'mdi-chevron-down'
          "
          @click="loadAliases(item, internalItem, isExpanded, toggleExpand)"
        >
        </v-btn>
      </template>

      <template #[`item.dns_global_status`]="{ item }">
        <DNSStatusChip :status="item.dns_global_status" />
      </template>

      <template #[`item.message_limit`]="{ item }">
        <v-progress-linear
          v-if="item.message_limit"
          :color="item.sent_messages_in_percent < 80 ? 'primary' : 'warning'"
          :model-value="item.sent_messages_in_percent"
        />
        <span v-else>
          {{ $gettext('Unlimited') }}
        </span>
      </template>

      <template #[`item.allocated_quota_in_percent`]="{ item }">
        <v-progress-linear
          v-if="item.quota !== '0'"
          :color="item.allocated_quota_in_percent < 80 ? 'primary' : 'warning'"
          :model-value="item.allocated_quota_in_percent"
          height="20"
          rounded
        >
          <span class="quota-label px-2">
            {{ $filesize(item.allocated_quota * 1048576, mailboxSizeFormat) }} /
            {{ $filesize(item.quota * 1048576, mailboxSizeFormat) }}
          </span>
        </v-progress-linear>
        <span v-else>
          {{ $gettext('Unlimited') }}
        </span>
      </template>

      <template #[`item.actions`]="{ item }">
        <div class="text-right">
          <v-menu location="bottom">
            <template #activator="{ props }">
              <v-badge
                v-if="item.opened_alarms_count"
                bordered
                color="error"
                icon="mdi-bell"
                overlap
              >
                <v-btn icon="mdi-dots-horizontal" variant="text" v-bind="props">
                </v-btn>
              </v-badge>
              <v-btn
                v-else
                icon="mdi-dots-horizontal"
                variant="text"
                v-bind="props"
              >
              </v-btn>
            </template>
            <MenuItems :items="getDomainMenuItems(item)" :obj="item" />
          </v-menu>
        </div>
      </template>

      <template #expanded-row="{ item, columns }">
        <tr class="grey lighten-4">
          <td :colspan="columns.length">
            <span
              v-for="alias in aliases[item.name]"
              :key="alias.name"
              class="mr-4"
            >
              <v-chip class="mr-2" @click="editDomainAlias(item, alias)">
                {{ alias.name }}
              </v-chip>
            </span>
          </td>
        </tr>
      </template>
    </v-data-table-server>
    <ConfirmDialog ref="confirm">
      <v-checkbox
        v-if="'handle_mailboxes' in globalStore.capabilities"
        v-model="keepDomainFolder"
        :label="$gettext('Do not delete domain folder')"
        hide-details
      />
    </ConfirmDialog>
    <v-dialog v-model="showAliasForm" persistent max-width="800px">
      <DomainAliasForm
        :domain-alias="selectedDomainAlias"
        @close="closeDomainAliasForm"
        @alias-deleted="reloadDomains"
      />
    </v-dialog>
    <v-dialog v-model="showAdminList" persistent max-width="800px">
      <DomainAdminList
        :domain="selectedDomain"
        dialog-mode
        @close="showAdminList = false"
      />
    </v-dialog>
  </v-card>
</template>

<script setup lang="js">
import { useBusStore, useGlobalStore } from '@/stores'
import ListToolbar from '@/components/tools/ListToolbar.vue'
import { useGettext } from 'vue3-gettext'
import { useRouter } from 'vue-router'
import { usePermissions } from '@/composables/permissions'
import BooleanIcon from '@/components/tools/BooleanIcon.vue'
import DomainAdminList from './DomainAdminList.vue'
import ConfirmDialog from '@/components/tools/ConfirmDialog.vue'
import DNSStatusChip from './DNSStatusChip.vue'
import DomainAliasForm from './DomainAliasForm.vue'
import MenuItems from '@/components/tools/MenuItems.vue'
import domainsApi from '@/api/domains'

import { ref, onMounted } from 'vue'

const { $gettext } = useGettext()
const router = useRouter()

const { canSetRole, canDeleteDomain } = usePermissions()
const busStore = useBusStore()
const globalStore = useGlobalStore()

const domainHeaders = [
  { title: $gettext('Name'), key: 'name' },
  { title: $gettext('Enabled'), key: 'enabled', width: '5%' },
  { title: $gettext('Aliases'), key: 'data-table-expand', width: '10%' },
  {
    title: $gettext('DNS status'),
    key: 'dns_global_status',
    sortable: false,
  },
  { title: $gettext('Sending limit'), key: 'message_limit' },
  {
    title: $gettext('Quota'),
    key: 'allocated_quota_in_percent',
    sortable: false,
  },
]
// Domain quotas are set in MB meaning 1048576 bytes
const mailboxSizeFormat = { base: 2, standard: 'jedec' }

const itemsPerPageOptions = [
  { value: 10, title: '10' },
  { value: 25, title: '25' },
  { value: 50, title: '50' },
  { value: 100, title: '100' },
]

if (canSetRole.value) {
  domainHeaders.push({
    title: $gettext('Actions'),
    value: 'actions',
    sortable: false,
    align: 'end',
  })
}

const aliases = ref({})
const confirm = ref()
const domains = ref([])
const keepDomainFolder = ref(false)
const loading = ref(false)
const selectedDomain = ref(null)
const selectedDomainAlias = ref(null)
const showAdminList = ref(false)
const showAliasForm = ref(false)
const search = ref('')
const selected = ref([])
const expanded = ref([])
const totalDomains = ref(0)
const currentPage = ref(1)
const itemsPerPageR = ref(10)
const sortByR = ref([])

async function reloadDomains() {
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

  aliases.value = {}
  loading.value = true
  expanded.value = []
  try {
    const resp = await domainsApi.getDomains(params)
    domains.value = resp.data.results
    totalDomains.value = resp.data.count
  } finally {
    loading.value = false
  }
}

async function optionsUpdated({ page, itemsPerPage, sortBy }) {
  currentPage.value = page
  itemsPerPageR.value = itemsPerPage
  sortByR.value = sortBy
  await reloadDomains()
}

function closeDomainAliasForm() {
  showAliasForm.value = false
  selectedDomain.value = null
  selectedDomainAlias.value = null
}

async function deleteDomain(domain) {
  const result = await confirm.value.open(
    $gettext('Warning'),
    $gettext('Do you really want to delete the domain %{ domain }?', {
      domain: domain.name,
    }),
    {
      color: 'error',
      cancelLabel: $gettext('No'),
      agreeLabel: $gettext('Yes'),
    }
  )
  if (!result) {
    return
  }
  loading.value = true
  try {
    const data = { keep_folder: keepDomainFolder.value }
    await domainsApi.deleteDomain(domain.pk, data)
    reloadDomains()
    busStore.displayNotification({ msg: $gettext('Domain deleted') })
    keepDomainFolder.value = false
  } finally {
    loading.value = false
  }
}

async function deleteDomains() {
  const result = await confirm.value.open(
    $gettext('Warning'),
    $gettext('Do you really want to delete the selected domains?'),
    {
      color: 'error',
      cancelLabel: $gettext('No'),
      agreeLabel: $gettext('Yes'),
    }
  )
  if (!result) {
    return
  }
  loading.value = true
  try {
    await domainsApi.bulkDeleteDomains({
      ids: selected.value,
      keep_folder: keepDomainFolder.value,
    })
    selected.value = []
    keepDomainFolder.value = false
    reloadDomains()
    busStore.displayNotification({ msg: $gettext('Domains deleted') })
  } finally {
    loading.value = false
  }
}

function getActionMenuItems() {
  return [
    {
      label: $gettext('Delete'),
      icon: 'mdi-delete-outline',
      onClick: deleteDomains,
      color: 'red',
    },
  ]
}

function editDomain(domain) {
  router.push({ name: 'DomainEdit', params: { id: domain.pk } })
}

function editDomainAlias(domain, alias) {
  selectedDomain.value = domain
  selectedDomainAlias.value = alias
  showAliasForm.value = true
}

async function loadAliases(item, internalItem, isItemExpanded, toggleExpand) {
  const isExpanded = isItemExpanded(internalItem)
  if (!isExpanded) {
    const resp = await domainsApi.getDomainAliases(item.name)
    aliases.value[item.name] = resp.data
  }
  toggleExpand(internalItem)
}

function openAdminList(domain) {
  selectedDomain.value = domain
  showAdminList.value = true
}

function getDomainMenuItems(domain) {
  const result = [
    {
      label: $gettext('Administrators'),
      icon: 'mdi-account-supervisor',
      onClick: openAdminList,
    },
    {
      label: $gettext('Edit'),
      icon: 'mdi-circle-edit-outline',
      onClick: editDomain,
    },
    {
      label: $gettext('Delete'),
      icon: 'mdi-delete-outline',
      onClick: deleteDomain,
      color: 'red',
    },
  ]
  if (domain.opened_alarms_count) {
    result.push({
      label: $gettext('Alarms'),
      icon: 'mdi-bell',
      color: 'red',
      onClick: () =>
        router.push({ name: 'Alarms', query: { search: domain.name } }),
    })
  }
  return result
}

onMounted(() => {
  reloadDomains()
})

defineExpose({
  reloadDomains,
})
</script>

<style scoped lang="scss">
.v-text-field--outlined :deep(fieldset) {
  border-color: #bfc5d2;
}
.v-input--checkbox :deep(.v-label) {
  font-size: 0.875rem !important;
}

a {
  text-decoration: none;
  color: rgb(var(--v-theme-primary));

  &:visited {
    color: rgb(var(--v-theme-primary));
  }
}
</style>
