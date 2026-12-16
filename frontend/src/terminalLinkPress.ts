/**
 * Who a press on a terminal link belongs to.
 *
 * xterm answers one press twice: its link handler opens the URL, and, when the application
 * holds the mouse, the same press is also reported to it. An application that opens links
 * itself then opens the page a second time. Claude Code's fullscreen renderer does, on
 * Ctrl+click, unless the terminal names itself as xterm.js in answer to XTVERSION, which
 * xterm.js 6.0 cannot.
 *
 * The pane wins rather than the application, because only the pane opens the page where the
 * person is: the application runs on the daemon's host, and a click from a phone or another
 * computer would open a tab there. It is also what routes a link to a plugin or a Preview.
 *
 * Only the modified press is withheld. A plain press on link text can be the start of the
 * application's own drag selection, and Shift is xterm's gesture for selecting over an
 * application that holds the mouse, which it never reports.
 */

export const LINK_PRESS_WITHHELD_PHASE = 'terminal_link_press_withheld'

export type LinkPress = {
  button: number
  ctrlKey: boolean
  metaKey: boolean
  shiftKey: boolean
}

export function withholdLinkPress(
  press: LinkPress,
  pane: { overLink: boolean; applicationHoldsMouse: boolean },
): boolean {
  return pane.overLink
    && pane.applicationHoldsMouse
    && press.button === 0
    && (press.ctrlKey || press.metaKey)
    && !press.shiftKey
}
