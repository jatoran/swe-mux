import { t } from './localization/index.ts'
import { mobileLayout } from './deviceMode.ts'
import { hostProfile, type HostProfile } from './hostProfile.ts'
import { knownRunningVersion } from './updateCheck.ts'

/**
 * The app's one way to say something to its author: a new GitHub issue, opened in the
 * browser with the two facts every report needs already in it.
 *
 * swe-mux sends nothing itself. The text is a URL parameter the person reads, edits and
 * submits on GitHub, so it carries the version and the kind of device and never a path, a
 * Project or session name, or anything read from a terminal.
 */
export const NEW_ISSUE_URL = 'https://github.com/jatoran/swe-mux/issues/new'

const PLATFORMS: Record<HostProfile['platform'], string> = { win: 'Windows', mac: 'macOS', linux: 'Linux' }

export type FeedbackContext = {
  version: string | null
  host: HostProfile['host']
  platform: HostProfile['platform']
  phone: boolean
}

/** The facts stay in English whatever the interface language is: the reader needs them. */
export function feedbackBody(context: FeedbackContext): string {
  const surface = context.host === 'desktop' ? 'desktop app' : 'browser'
  const device = context.phone ? 'phone layout' : PLATFORMS[context.platform]
  return [
    t('feedback.prompt'), '', '', '---',
    `swe-mux ${context.version || '(version unknown)'}`,
    `Opened from: ${device}, ${surface}`,
    // A browser can be on another machine than the daemon, so its own platform is no answer.
    ...(context.host === 'desktop' ? [] : ['swe-mux runs on (Windows, macOS or Linux): ']),
  ].join('\n')
}

export function feedbackUrl(context: FeedbackContext): string {
  return `${NEW_ISSUE_URL}?body=${encodeURIComponent(feedbackBody(context))}`
}

/** Synchronous from the press, so no browser takes the new tab for a popup. */
export function openFeedback(): void {
  const { host, platform } = hostProfile()
  window.open(
    feedbackUrl({ version: knownRunningVersion(), host, platform, phone: mobileLayout() }),
    '_blank', 'noopener,noreferrer',
  )
}
