import { TriangleAlert, ShieldCheck, CircleHelp } from 'lucide-react'

import type { Verdict } from '@/api/types'
import { RadialGauge } from '@/components/ui/RadialGauge/RadialGauge'

import { verdictLabel } from '../result-utils'

import styles from '../AnalysisResult.module.css'

const COPY: Record<Verdict, { title: string; text: string }> = {
  FAKE: {
    title: 'Wykryto manipulację',
    text: 'Materiał wykazuje cechy sztucznej ingerencji w obraz lub dźwięk. Zaleca się ostrożność oraz weryfikację źródła przed dalszą publikacją.',
  },
  REAL: {
    title: 'Nie wykryto manipulacji',
    text: 'Nie stwierdzono oznak przeróbki ani sztucznego generowania materiału. W przypadku materiałów wrażliwych zaleca się dodatkowe potwierdzenie źródła.',
  },
  UNCERTAIN: {
    title: 'Niejednoznaczny',
    text: 'Dostępne sygnały nie pozwalają jednoznacznie ocenić materiału. Zaleca się ręczną weryfikację materiału i jego źródła.',
  },
}

const TONE: Record<Verdict, 'fake' | 'real' | 'uncertain'> = {
  FAKE: 'fake',
  REAL: 'real',
  UNCERTAIN: 'uncertain',
}
const ICON: Record<Verdict, typeof TriangleAlert> = {
  FAKE: TriangleAlert,
  REAL: ShieldCheck,
  UNCERTAIN: CircleHelp,
}

export function VerdictHero({ verdict, confidence }: { verdict: Verdict; confidence: number }) {
  const copy = COPY[verdict]
  const Icon = ICON[verdict]

  return (
    <section className={styles.hero} data-tone={TONE[verdict]}>
      <div className={styles.heroMain}>
        <span className={styles.verdictPill}>
          <Icon size={26} strokeWidth={2.4} aria-hidden="true" />
          {verdictLabel(verdict)}
        </span>
        <h2 className={styles.heroTitle}>{copy.title}</h2>
        <p className={styles.heroText}>{copy.text}</p>
      </div>

      <div className={styles.heroAside}>
        <RadialGauge
          value={confidence * 100}
          tone={verdict === 'FAKE' ? 'danger' : verdict === 'REAL' ? 'success' : 'accent'}
          label={verdict === 'UNCERTAIN' ? 'margines decyzji' : 'pewność werdyktu'}
          size={150}
        />
      </div>
    </section>
  )
}
