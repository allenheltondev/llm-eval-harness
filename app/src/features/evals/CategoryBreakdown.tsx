/**
 * Results by kind of work: UI, algorithmic, agent, ...
 *
 * Each suite case has at most one category, given by the suite's author or by
 * the judge, which classifies the *task* (never an answer), so every arm of a
 * comparison counts a case under the same category (`docs/suites.md`). These
 * pieces show a case's category, a suite's pass rate per category, and each
 * arm's per category in a comparison. Results stored before categories existed
 * simply show none of them.
 */

import type { EvaluationResult, ModelComparison } from '../../api'
import { percent, points } from './comparisonFormat'

function formatScore(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : value.toFixed(2)
}

/** A case's category, marked when the judge (not the author) assigned it. */
export function CategoryBadge({
  category,
  source
}: {
  category: string | null | undefined
  source: 'author' | 'judge' | null | undefined
}) {
  if (!category) return null
  const byJudge = source === 'judge'
  return (
    <span
      className="inline-block rounded border border-border px-1.5 py-0.5 text-xs text-muted-foreground"
      title={byJudge ? 'Classified by the judge' : "Set by the suite's author"}
      data-testid="case-category"
      data-source={source ?? undefined}
    >
      {category}
      {byJudge && <span aria-label="classified by the judge"> · judge</span>}
    </span>
  )
}

/** A suite's pass rate and mean score per category, and what went unclassified. */
export function CategorySummaryTable({ result }: { result: EvaluationResult }) {
  const breakdown = result.categories ?? []
  const classification = result.classification
  const errors = classification?.errors ?? []
  if (breakdown.length === 0 && errors.length === 0) return null
  return (
    <section
      aria-labelledby="eval-categories-heading"
      className="mb-4"
      data-testid="eval-categories"
    >
      <h4 id="eval-categories-heading" className="text-xs font-medium text-muted-foreground mb-1">
        By category
      </h4>
      {breakdown.length > 0 && (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th scope="col" className="py-1 pr-3">
                Category
              </th>
              <th scope="col" className="py-1 pr-3">
                Passed
              </th>
              <th scope="col" className="py-1">
                Mean score
              </th>
            </tr>
          </thead>
          <tbody>
            {breakdown.map(entry => (
              <tr
                key={entry.category}
                className="border-b border-border last:border-0"
                data-testid={`eval-category-${entry.category}`}
              >
                <th scope="row" className="py-1 pr-3 text-left font-medium">
                  {entry.category}
                </th>
                <td className="py-1 pr-3">
                  {entry.cases_passed}/{entry.cases} ({percent(entry.pass_rate)})
                </td>
                <td className="py-1 font-mono text-xs">{formatScore(entry.mean_score)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {classification && classification.uncategorized > 0 && (
        <p className="mt-1 text-xs text-muted-foreground" data-testid="eval-uncategorized">
          {classification.uncategorized} case{classification.uncategorized === 1 ? '' : 's'} without
          a category
          {errors.length > 0 &&
            `: classifying failed for ${errors.map(error => error.id).join(', ')}`}
        </p>
      )}
    </section>
  )
}

/** Each arm's pass rate per category, with its change from the baseline. */
export function ComparisonCategories({ comparison }: { comparison: ModelComparison }) {
  const breakdown = comparison.categories ?? []
  if (breakdown.length === 0) return null
  const labels = [
    ...comparison.ranking,
    ...comparison.arms.map(arm => arm.label).filter(label => !comparison.ranking.includes(label))
  ]
  return (
    <section aria-labelledby="compare-categories-heading" data-testid="compare-categories">
      <h3 id="compare-categories-heading" className="text-sm font-semibold mb-2">
        By category
      </h3>
      <div className="relative overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">Each arm&apos;s pass rate per category of work</caption>
          <thead>
            <tr className="text-left text-xs text-muted-foreground border-b border-border">
              <th scope="col" className="py-2 pr-3">
                Category
              </th>
              <th scope="col" className="py-2 pr-3">
                Cases
              </th>
              {labels.map(label => (
                <th key={label} scope="col" className="py-2 pr-3 whitespace-nowrap">
                  {label}
                  {label === comparison.baseline && ' (baseline)'}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {breakdown.map(entry => (
              <tr
                key={entry.category}
                className="border-b border-border last:border-0"
                data-testid={`compare-category-${entry.category}`}
              >
                <th scope="row" className="py-2 pr-3 text-left font-medium">
                  {entry.category}
                </th>
                <td className="py-2 pr-3">{entry.cases}</td>
                {labels.map(label => {
                  const figures = entry.arms[label]
                  const delta = figures?.pass_rate_delta
                  return (
                    <td key={label} className="py-2 pr-3 whitespace-nowrap">
                      {percent(figures?.pass_rate)}
                      {delta !== undefined && delta !== null && (
                        <span
                          className={`ml-1 text-xs ${
                            delta < 0
                              ? 'text-error-700'
                              : delta > 0
                                ? 'text-success-700'
                                : 'text-muted-foreground'
                          }`}
                        >
                          ({points(delta)})
                        </span>
                      )}
                      {figures && figures.mean_score !== null && (
                        <span className="ml-1 text-xs text-muted-foreground">
                          · {formatScore(figures.mean_score)}
                        </span>
                      )}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}
