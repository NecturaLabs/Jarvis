// focus({ focusVisible }) is in Chrome, Firefox and Safari but not yet in TypeScript 5.9's lib files.
interface FocusOptions {
  /** Whether the browser should draw the focus ring for this focus; browsers without it ignore it. */
  focusVisible?: boolean;
}
