import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { ToastProvider } from '@readysetcloud/ui'
import EvalResultView from '../EvalResultView'
import EvaluationDetailView from '../EvaluationDetailView'
import { CategoryBadge, CategorySummaryTable, ComparisonCategories } from '../CategoryBreakdown'
import type {
  ClassificationSummary,
  EvaluationDetail,
  EvaluationResult,
  ModelComparison,
  SuiteCaseResult
} from '../../../api'

function suiteCase(
  id: string,
  category: string | null,
  source: 'author' | 'judge' | null
): SuiteCaseResult {
  return {
    id,
    status: 'passed',
    passed: true,
    score: 0.9,
    scores: [0.9],
    reasoning: null,
    error: null,
    run_ids: [`run-${id}`],
    runs: { total: 1, succeeded: 1 },
    category,
    category_source: source
  }
}

const classification: ClassificationSummary = {
  enabled: true,
  model_id: 'judge-model',
  categories: ['ui', 'algorithmic', 'other'],
  author: 1,
  requested: 2,
  classified: 1,
  uncategorized: 1,
  errors: [{ id: 'mystery', message: 'throttled' }],
  remapped: []
}

const result: EvaluationResult = {
  grade: 'B',
  score: 85,
  reasoning: '3/3 cases passed',
  judge: { model_id: 'judge-model', system_prompt_used: false, rubric_used: false },
  metrics: { pass_rate: 1 },
  run_ids: ['run-sort', 'run-button', 'run-mystery'],
  failed_runs: [],
  suite: { name: 'kinds', repeats: 1, pass_threshold: 0.7 },
  cases: [
    suiteCase('sort', 'algorithmic', 'judge'),
    suiteCase('button', 'ui', 'author'),
    suiteCase('mystery', null, null)
  ],
  categories: [
    { category: 'ui', cases: 1, cases_passed: 1, pass_rate: 1, mean_score: 0.9 },
    { category: 'algorithmic', cases: 2, cases_passed: 1, pass_rate: 0.5, mean_score: null }
  ],
  classification
}

describe('CategorySummaryTable', () => {
  it('shows each category’s pass rate and mean score, in the suite’s order', () => {
    render(<EvalResultView result={result} />)

    const table = screen.getByTestId('eval-categories')
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows.map(row => row.getAttribute('data-testid'))).toEqual([
      'eval-category-ui',
      'eval-category-algorithmic'
    ])
    expect(screen.getByTestId('eval-category-ui')).toHaveTextContent('1/1 (100%)')
    expect(screen.getByTestId('eval-category-ui')).toHaveTextContent('0.90')
    expect(screen.getByTestId('eval-category-algorithmic')).toHaveTextContent('1/2 (50%)')
    expect(screen.getByTestId('eval-category-algorithmic')).toHaveTextContent('—')
    expect(screen.getByTestId('eval-uncategorized')).toHaveTextContent(
      '1 case without a category: classifying failed for mystery'
    )
  })

  it('says how many cases have no category even when nothing failed', () => {
    render(
      <CategorySummaryTable
        result={{ ...result, classification: { ...classification, uncategorized: 2, errors: [] } }}
      />
    )
    expect(screen.getByTestId('eval-uncategorized')).toHaveTextContent(
      /^2 cases without a category$/
    )
  })

  it('shows only the failures when no case has a category', () => {
    render(<CategorySummaryTable result={{ ...result, categories: [] }} />)
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(screen.getByTestId('eval-uncategorized')).toHaveTextContent('mystery')
  })

  it('shows nothing for a result from before categories', () => {
    const { container } = render(
      <CategorySummaryTable
        result={{ ...result, categories: undefined, classification: undefined }}
      />
    )
    expect(container).toBeEmptyDOMElement()
  })
})

describe('CategoryBadge', () => {
  it('marks a category the judge assigned, and not one the author set', () => {
    const { rerender } = render(<CategoryBadge category="ui" source="judge" />)
    expect(screen.getByTestId('case-category')).toHaveTextContent('ui · judge')
    expect(screen.getByTestId('case-category')).toHaveAttribute('data-source', 'judge')

    rerender(<CategoryBadge category="ui" source="author" />)
    expect(screen.getByTestId('case-category')).toHaveTextContent(/^ui$/)
    expect(screen.getByTestId('case-category')).toHaveAttribute(
      'title',
      "Set by the suite's author"
    )
  })

  it('shows nothing for a case without a category', () => {
    const { container } = render(<CategoryBadge category={null} source={null} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('appears on each categorized case of an evaluation', () => {
    const evaluation: EvaluationDetail = {
      id: 'eval-kinds',
      ts: '2026-09-24T10:00:00Z',
      kind: 'suite',
      status: 'completed',
      execution: 'local',
      config: {
        kind: 'suite',
        n: 3,
        run_config: { model_id: 'model-x', user_prompt: '' },
        rubric: null,
        grader: { model_id: 'judge-model', system_prompt: null }
      },
      run_ids: result.run_ids,
      result,
      progress: null,
      error: null
    }
    render(
      <ToastProvider>
        <EvaluationDetailView evaluation={evaluation} result={result} />
      </ToastProvider>
    )
    expect(
      within(screen.getByTestId('eval-case-sort')).getByTestId('case-category')
    ).toHaveTextContent('algorithmic · judge')
    expect(
      within(screen.getByTestId('eval-case-button')).getByTestId('case-category')
    ).toHaveTextContent(/^ui$/)
    expect(
      within(screen.getByTestId('eval-case-mystery')).queryByTestId('case-category')
    ).not.toBeInTheDocument()
  })
})

const comparison: ModelComparison = {
  arms: [],
  ranking: ['base', 'cand'],
  winner: 'base',
  tied: [],
  cases: [],
  split_cases: [],
  suite: { name: 'kinds', cases: 3 },
  baseline: 'base',
  warnings: [],
  categories: [
    {
      category: 'ui',
      cases: 1,
      arms: {
        base: { cases: 1, cases_passed: 1, pass_rate: 1, mean_score: 0.9 },
        cand: {
          cases: 1,
          cases_passed: 0,
          pass_rate: 0,
          mean_score: 0.3,
          pass_rate_delta: -1,
          score_delta: -0.6
        }
      }
    },
    {
      category: 'algorithmic',
      cases: 2,
      arms: {
        base: { cases: 2, cases_passed: 1, pass_rate: 0.5, mean_score: null },
        cand: {
          cases: 2,
          cases_passed: 2,
          pass_rate: 1,
          mean_score: 1,
          pass_rate_delta: 0.5,
          score_delta: null
        }
      }
    },
    {
      category: 'data',
      cases: 1,
      arms: {
        base: { cases: 1, cases_passed: 1, pass_rate: 1, mean_score: 1 },
        cand: { cases: 1, cases_passed: 1, pass_rate: 1, mean_score: 1, pass_rate_delta: 0 }
      }
    }
  ]
}

describe('ComparisonCategories', () => {
  it('shows each arm’s pass rate per category, with its change from the baseline', () => {
    render(<ComparisonCategories comparison={comparison} />)

    const header = screen.getAllByRole('columnheader').map(cell => cell.textContent)
    expect(header).toEqual(['Category', 'Cases', 'base (baseline)', 'cand'])
    const ui = screen.getByTestId('compare-category-ui')
    expect(ui).toHaveTextContent('100%')
    expect(ui).toHaveTextContent('0%(−100 pts)')
    expect(within(ui).getByText('(−100 pts)')).toHaveClass('text-error-700')
    const algorithmic = screen.getByTestId('compare-category-algorithmic')
    expect(within(algorithmic).getByText('(+50 pts)')).toHaveClass('text-success-700')
    const data = screen.getByTestId('compare-category-data')
    expect(within(data).getByText('(±0 pts)')).toHaveClass('text-muted-foreground')
  })

  it('lists arms that were not ranked after the ranked ones, and a missing figure as a dash', () => {
    render(
      <ComparisonCategories
        comparison={{
          ...comparison,
          ranking: ['cand'],
          baseline: null,
          arms: [
            { label: 'base' } as ModelComparison['arms'][number],
            { label: 'cand' } as ModelComparison['arms'][number],
            { label: 'gone' } as ModelComparison['arms'][number]
          ]
        }}
      />
    )
    const header = screen.getAllByRole('columnheader').map(cell => cell.textContent)
    expect(header).toEqual(['Category', 'Cases', 'cand', 'base', 'gone'])
    const cells = within(screen.getByTestId('compare-category-ui')).getAllByRole('cell')
    expect(cells[cells.length - 1]).toHaveTextContent('—')
  })

  it('shows nothing when no case has a category', () => {
    const { container } = render(
      <ComparisonCategories comparison={{ ...comparison, categories: undefined }} />
    )
    expect(container).toBeEmptyDOMElement()
  })
})
