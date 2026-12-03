import gettext from './gettext'
import { DateTime } from 'luxon'
import { filesize } from 'filesize'
import { localeToBCP47 } from '@/utils'

const { $gettext } = gettext

export function formatDate(value) {
  return DateTime.fromISO(value)
    .setLocale(localeToBCP47(gettext.current))
    .toLocaleString(DateTime.DATETIME_MED)
}

export default {
  install: (app) => {
    app.config.globalProperties.$yesno = (value) => {
      return value ? $gettext('yes') : $gettext('no')
    }
    app.config.globalProperties.$date = formatDate
    app.config.globalProperties.$truncate = (value, length, clamp) => {
      clamp = clamp || '...'
      return value.length > length ? value.slice(0, length) + clamp : value
    }
    app.config.globalProperties.$filesize = (value, options) => {
      return filesize(value, {
        locale: localeToBCP47(gettext.current),
        ...options,
      })
    }
  },
}
