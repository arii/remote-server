import { useEffect, useRef } from 'react';

export default function NowComposer({
  prompt,
  onChange,
  onSend,
  focusRequest,
  blockedReason,
  repoChoices = null,
  chosenRepo = '',
  onChooseRepo,
}: {
  prompt: string;
  onChange: (text: string) => void;
  onSend: () => void;
  focusRequest: number;
  blockedReason: string | null;
  // On All repos the box asks which repo the prompt is for.
  repoChoices?: string[] | null;
  chosenRepo?: string;
  onChooseRepo?: (name: string) => void;
}) {
  const input = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (focusRequest > 0) {
      input.current?.focus();
      input.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [focusRequest]);
  const reason = blockedReason ?? (!prompt.trim() ? 'Enter a prompt to send.' : null);
  return (
    <form
      data-testid="now-composer"
      onSubmit={(e) => {
        e.preventDefault();
        if (!reason) onSend();
      }}
    >
      <label htmlFor="now-prompt">Ask agent</label>
      <textarea
        id="now-prompt"
        ref={input}
        rows={3}
        value={prompt}
        onChange={(e) => onChange(e.target.value)}
      />
      <span className="control-with-hint">
        {repoChoices && (
          <select
            aria-label="Repository for this prompt"
            data-testid="now-composer-repo"
            value={chosenRepo}
            onChange={(e) => onChooseRepo?.(e.target.value)}
          >
            <option value="">Choose a repo…</option>
            {repoChoices.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        )}
        <button
          type="submit"
          disabled={reason !== null}
          title={reason ?? 'Send prompt'}
          aria-describedby={reason ? 'now-send-reason' : undefined}
        >
          Send
        </button>
        {reason && (
          <span id="now-send-reason" className="row-meta control-hint" data-testid="now-send-reason">
            {reason}
          </span>
        )}
      </span>
    </form>
  );
}
