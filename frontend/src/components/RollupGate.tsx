// Rollup guard (issue #610, #1386): per-repo views with no
// `repo=all` API. The gate lists the repos so one tap opens the view
// on that repo: a bare "pick one above" was a dead end on the
// default All repos scope.
export function RollupGate({
  view,
  repos = [],
  onPick,
}: {
  view: string;
  repos?: string[];
  onPick?: (name: string) => void;
}) {
  return (
    <section data-testid="rollup-gate" role="status">
      <p className="row-meta">{view} needs one repo. Choose one:</p>
      {onPick && repos.length > 0 && (
        <div className="actions rollup-gate-repos">
          {repos.map((name) => (
            <button
              key={name}
              type="button"
              data-testid={`rollup-gate-pick-${name}`}
              onClick={() => onPick(name)}
            >
              {name}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
