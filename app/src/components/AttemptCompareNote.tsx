/**
 * Shared wording for comparing two attempts (trajectory comparison).
 * An attempt is one case, arm and trial. The server flags attempts that do not
 * share a task or starting revision, and withholds a paired conclusion when
 * evidence differs (detailed transcript, step summary, aggregate, identity only).
 */
export default function AttemptCompareNote({ where }: { where: 'history' | 'benchmarks' }) {
  return (
    <p className="text-xs text-muted-foreground" data-testid={`attempt-compare-note-${where}`}>
      Compare attempts: pick two by case, arm and trial. Attempts with different tasks, starting
      revisions or evidence levels get no paired conclusion.
    </p>
  )
}
