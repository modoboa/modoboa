<template>
  <ResourcesView v-if="resources.length" :resources="resources" />
</template>

<script setup>
import { useAuthStore } from '@/stores'
import accountsApi from '@/api/accounts'
import ResourcesView from '@/components/tools/ResourcesView.vue'

const authStore = useAuthStore()

// The API omits resources when admin limits are disabled
const resp = await accountsApi.get(authStore.authUser.pk)
const resources = resp.data.resources || []
</script>
