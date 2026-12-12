import { contrastRatio } from '@hermes/shared/color'
import { describe, expect, it } from 'vitest'

import {
  BUILTIN_THEME_LIST,
  BUILTIN_THEMES,
  DEFAULT_SKIN_NAME,
  DEFAULT_TYPOGRAPHY,
  nousAltTheme,
  nousTheme,
  readableDarkTheme
} from './presets'

// #40364: none of the UI text/mono fonts carry emoji glyphs, so every font
// stack must end with a color-emoji fallback or emoji render as tofu on
// platforms whose default font lacks them (e.g. Linux).
describe('theme typography emoji fallback (#40364)', () => {
  const stacks: Array<[string, string]> = [
    ['DEFAULT_TYPOGRAPHY.fontSans', DEFAULT_TYPOGRAPHY.fontSans],
    ['DEFAULT_TYPOGRAPHY.fontMono', DEFAULT_TYPOGRAPHY.fontMono],
    // A theme may override only fontMono (fontSans then falls back to the
    // default, which already carries the emoji stack), so skip undefined.
    ...BUILTIN_THEME_LIST.flatMap(theme =>
      (
        [
          [`${theme.name}.fontSans`, theme.typography?.fontSans],
          [`${theme.name}.fontMono`, theme.typography?.fontMono]
        ] as Array<[string, string | undefined]>
      ).filter((entry): entry is [string, string] => typeof entry[1] === 'string')
    )
  ]

  it.each(stacks)('%s includes a color-emoji font', (_label, stack) => {
    expect(stack).toMatch(/Apple Color Emoji|Segoe UI Emoji|Noto Color Emoji|(^|,\s*)emoji\b/)
  })
})

describe('theme typography Latin Extended fallback (#61392)', () => {
  const monoStacks: Array<[string, string]> = [
    ['DEFAULT_TYPOGRAPHY.fontMono', DEFAULT_TYPOGRAPHY.fontMono],
    ...BUILTIN_THEME_LIST.map(
      theme =>
        [
          `${theme.name}.effectiveFontMono`,
          theme.typography?.fontMono ?? nousTheme.typography?.fontMono ?? DEFAULT_TYPOGRAPHY.fontMono
        ] as [string, string]
    )
  ]

  it.each(monoStacks)('%s falls back to bundled JetBrains Mono before generic fonts', (_label, stack) => {
    const jetbrains = stack.indexOf('JetBrains Mono')

    expect(jetbrains).toBeGreaterThanOrEqual(0)

    const genericIndexes = [
      stack.indexOf('ui-monospace'),
      stack.indexOf('monospace'),
      stack.indexOf('Apple Color Emoji'),
      stack.indexOf('Segoe UI Emoji'),
      stack.indexOf('Noto Color Emoji')
    ].filter(index => index >= 0)

    expect(genericIndexes.length).toBeGreaterThan(0)
    expect(jetbrains).toBeLessThan(Math.min(...genericIndexes))
  })

  it('default stack includes common Linux monospace glyph fallbacks', () => {
    expect(DEFAULT_TYPOGRAPHY.fontMono).toContain('DejaVu Sans Mono')
    expect(DEFAULT_TYPOGRAPHY.fontMono).toContain('Liberation Mono')
    expect(DEFAULT_TYPOGRAPHY.fontMono).toContain('Noto Sans Mono')
  })
})

describe('theme typography Thai script fallback (HADESK-266)', () => {
  const thaiFamilies = ['Noto Sans Thai', 'Sukhumvit Set', 'Thonburi', 'Leelawadee UI']

  // A theme may override only fontMono (fontSans then falls back to the
  // default, which already carries the Thai families), so test the stack each
  // skin actually renders with — the portal shell included.
  const sansStacks: Array<[string, string]> = [
    ['DEFAULT_TYPOGRAPHY.fontSans', DEFAULT_TYPOGRAPHY.fontSans],
    ...BUILTIN_THEME_LIST.map(
      theme =>
        [
          `${theme.name}.effectiveFontSans`,
          theme.typography?.fontSans ?? DEFAULT_TYPOGRAPHY.fontSans
        ] as [string, string]
    )
  ]

  it.each(sansStacks)('%s places Thai sans-serif fallbacks before generic families', (label, stack) => {
    // Cyberpunk's sans stack falls back through the mono chain, so `monospace`
    // is the generic family that follows its Thai faces.
    const genericIndexes = ['system-ui', 'sans-serif', 'monospace']
      .map(face => stack.indexOf(face))
      .filter(index => index >= 0)

    expect(genericIndexes.length).toBeGreaterThan(0)

    const genericIdx = Math.min(...genericIndexes)

    for (const face of thaiFamilies) {
      const idx = stack.indexOf(face)

      expect(idx, `${face} missing from ${label}`).toBeGreaterThanOrEqual(0)
      expect(idx, `${face} must precede the generic families in ${label}`).toBeLessThan(genericIdx)
    }
  })
})

// The pre-GitHub Nous palette stays available as nous-alt; Readable Dark is
// the accessibility default for this Omarchy build.
describe('nous-alt remains available while Readable Dark is the default', () => {
  it('is registered under its own name and leaves Readable Dark as the default', () => {
    expect(DEFAULT_SKIN_NAME).toBe('readable-dark')
    expect(BUILTIN_THEMES['nous-alt']).toBe(nousAltTheme)
    expect(BUILTIN_THEMES.nous).not.toBe(nousAltTheme)
    expect(nousAltTheme.darkColors?.background).toBe('#0D2F86')
    expect(BUILTIN_THEMES.nous.darkColors?.background).not.toBe(nousAltTheme.darkColors?.background)
  })
})

describe('readable-dark accessibility palette', () => {
  it('is registered as the Omarchy default', () => {
    expect(DEFAULT_SKIN_NAME).toBe('readable-dark')
    expect(BUILTIN_THEMES['readable-dark']).toBe(readableDarkTheme)
    expect(BUILTIN_THEMES.nous).not.toBe(readableDarkTheme)
  })

  it.each([
    ['background', readableDarkTheme.colors.background, readableDarkTheme.colors.foreground],
    ['card', readableDarkTheme.colors.card, readableDarkTheme.colors.cardForeground],
    ['muted', readableDarkTheme.colors.muted, readableDarkTheme.colors.mutedForeground],
    ['popover', readableDarkTheme.colors.popover, readableDarkTheme.colors.popoverForeground],
    ['primary', readableDarkTheme.colors.primary, readableDarkTheme.colors.primaryForeground],
    ['secondary', readableDarkTheme.colors.secondary, readableDarkTheme.colors.secondaryForeground],
    ['accent', readableDarkTheme.colors.accent, readableDarkTheme.colors.accentForeground],
    ['destructive', readableDarkTheme.colors.destructive, readableDarkTheme.colors.destructiveForeground],
    ['userBubble', readableDarkTheme.colors.userBubble!, readableDarkTheme.colors.foreground]
  ])('%s text contrast is WCAG AA', (_name, background, foreground) => {
    expect(contrastRatio(background, foreground)).toBeGreaterThanOrEqual(4.5)
  })
})
