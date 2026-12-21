/**
 * Component-Tests für RunEnvSection.
 */

import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { RunEnvSection } from './RunEnvSection'

describe('RunEnvSection', () => {
  it('kennzeichnet nur maskierte Werte als Secret', () => {
    render(
      <RunEnvSection
        envVars={{ SMTP_LOGIN: '***', LOG_LEVEL: 'INFO', FILE_GLOB: '*' }}
        parameters={{}}
      />
    )

    const kindOf = (key: string) =>
      screen.getByText(key).closest('.env-row')?.querySelector('.env-kind')?.textContent

    expect(kindOf('SMTP_LOGIN')).toBe('secret')
    expect(kindOf('LOG_LEVEL')).toBe('plain')
    expect(kindOf('FILE_GLOB')).toBe('plain')
    expect(screen.getByText('INFO')).toBeInTheDocument()
  })
})
