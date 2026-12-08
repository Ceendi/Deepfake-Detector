import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import fixture from '../../../../orchestrator/src/test/resources/contracts/fusion-v1-results.json'
import type { Analysis, FusionBasis, FusionDetails, Verdict } from '@/api/types'

import { SummarySection } from './components/SummarySection'
import { VerdictHero } from './components/VerdictHero'
import { verdictLabel, verdictTone } from './result-utils'

interface Expected {
  verdict: string
  confidence: number
  predictionSet?: string[]
}

const cases = fixture.cases.flatMap((c) =>
  (['linearV1', 'fourState'] as const).map((strategy) => ({
    label: `${c.label} ${strategy}`,
    c,
    strategy,
    applied: c.expected[strategy] as Expected,
  })),
)

function fusionDetails(c: (typeof fixture.cases)[number], strategy: 'linearV1' | 'fourState') {
  const applied = c.expected[strategy] as Expected
  const details: FusionDetails = {
    version: fixture.contract,
    configVersion: fixture.configVersion,
    appliedStrategy: strategy === 'linearV1' ? 'LINEAR_V1' : 'FOUR_STATE',
    basis: c.expected.basis as FusionBasis,
    states: { pRvRa: null, pFvRa: null, pRvFa: null, pFvFa: null, ...c.expected.states },
    pFake: c.expected.pFake,
    linearProb: c.expected.linearProb,
    decisionThreshold: fixture.decisionThreshold,
    conformal: {
      enabled: c.conformal === true,
      bucket: c.expected.bucket,
      qhatReal: null,
      qhatFake: null,
      predictionSet: (applied.predictionSet as Verdict[] | undefined) ?? null,
    },
  }
  return details
}

function analysis(verdict: Verdict, confidence: number, details: FusionDetails): Analysis {
  return {
    id: 'fusion-contract',
    userId: 'alice',
    fileId: 'file',
    fileKey: 'key',
    type: 'FULL',
    status: 'COMPLETED',
    verdict,
    confidence,
    videoProb: null,
    audioProb: null,
    details: null,
    fusionDetails: details,
    errorMessage: null,
    createdAt: '2026-12-08T10:00:00Z',
    updatedAt: '2026-12-08T10:00:00Z',
  }
}

describe('fusion contract fixture', () => {
  it.each(cases)('renders $label', ({ c, strategy, applied }) => {
    const verdict = applied.verdict as Verdict
    const details = fusionDetails(c, strategy)
    const result = analysis(verdict, applied.confidence, details)

    render(
      <>
        <VerdictHero verdict={verdict} confidence={applied.confidence} />
        <SummarySection analysis={result} />
      </>,
    )

    expect(screen.getAllByText(verdictLabel(verdict)).length).toBeGreaterThan(0)
    expect(result.fusionDetails?.basis).toBe(c.expected.basis)
    if (verdict === 'UNCERTAIN') {
      expect(verdictTone(verdict)).toBe('warning')
      expect(screen.getByText('margines decyzji')).toBeInTheDocument()
      expect(screen.getAllByText(/ręczną weryfikację/).length).toBe(2)
    }
  })

  it('covers every verdict the backend can emit', () => {
    const verdicts = new Set(cases.map(({ applied }) => applied.verdict))
    expect(verdicts).toEqual(new Set(['FAKE', 'REAL', 'UNCERTAIN']))
  })

  it('labels UNCERTAIN neutrally and keeps legacy labels', () => {
    expect(verdictLabel('UNCERTAIN')).toBe('Niejednoznaczny')
    expect(verdictLabel('FAKE')).toBe('FAKE')
    expect(verdictTone('REAL')).toBe('success')
    expect(verdictTone(null)).toBe('success')
  })
})
