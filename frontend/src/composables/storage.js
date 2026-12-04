import { ref, watch } from 'vue'

/**
 * A ref whose value is kept in the browser storage under the given key.
 *
 * The stored value is merged over the default one, so that keys added
 * later get their default value.
 *
 * @param {string} key the storage key
 * @param {Object} defaultValue the value used when nothing is stored
 * @param {Storage} storage localStorage or sessionStorage
 */
export function useStoredRef(key, defaultValue, storage = localStorage) {
  let initial = defaultValue
  try {
    initial = { ...defaultValue, ...JSON.parse(storage.getItem(key)) }
  } catch {
    // Storage unavailable or corrupted: start from the default value
  }
  const state = ref(initial)
  watch(
    state,
    (value) => {
      try {
        storage.setItem(key, JSON.stringify(value))
      } catch {
        // Storage unavailable (private browsing...): nothing is remembered
      }
    },
    { deep: true }
  )
  return state
}
