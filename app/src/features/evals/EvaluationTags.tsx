/**
 * An evaluation's tags as chips (`evals/tags.py`: the request's, then its
 * suite's — `repo:owner/name`, `suite:name`, anything the caller added).
 *
 * With `onSelect` each chip is a button that narrows the list to that tag;
 * without it the chips are plain labels. Clicks stop here, because a list row
 * is itself clickable and choosing a tag is not opening the evaluation.
 */

import type { MouseEvent } from 'react'

const CHIP =
  'inline-flex items-center rounded-full border border-border bg-muted/50 px-2 py-0.5 ' +
  'text-xs font-mono text-muted-foreground'

interface EvaluationTagsProps {
  tags: string[] | null | undefined
  /** Prefix for each chip's `data-testid`: `<prefix>-<tag>`. */
  testId: string
  onSelect?: (tag: string) => void
}

export default function EvaluationTags({ tags, testId, onSelect }: EvaluationTagsProps) {
  if (!tags || tags.length === 0) return null

  function choose(tag: string, event: MouseEvent) {
    event.stopPropagation()
    onSelect?.(tag)
  }

  return (
    <span className="flex flex-wrap items-center gap-1" data-testid={testId}>
      {tags.map(tag =>
        onSelect ? (
          <button
            key={tag}
            type="button"
            className={`${CHIP} hover:bg-primary-50 hover:text-foreground cursor-pointer`}
            title={`Show only evaluations tagged ${tag}`}
            aria-label={`Filter by tag ${tag}`}
            data-testid={`${testId}-${tag}`}
            onClick={event => choose(tag, event)}
            onKeyDown={event => event.stopPropagation()}
          >
            {tag}
          </button>
        ) : (
          <span key={tag} className={CHIP} data-testid={`${testId}-${tag}`}>
            {tag}
          </span>
        )
      )}
    </span>
  )
}
