# Release train (issue #1081)

One rollup PR per upstream boomtick release — never a PR per commit,
per file, or per failing check.

## What the rollup pins

- BoomTick isn't pinned: images, workflows and `twt` build from its `main`.
  Rebuild the images to pick up a new commit.
- `skills-lock.json`: repinned via `bash scripts/verify-skills.sh
  --repin`, then verified with the CI skills-lock job.
- `backend/agents/requirements.txt`: `==` pins stay exact; LangChain on
  the 1.0 LTS line or newer with `langchain-core` pinned explicitly.
  Bumps arrive as reviewed Dependabot diffs (grouped per cycle).

## Failure flow

A failing PR yields a comment on the PR (the CI `report` job posts
and updates one marker comment). Never file a follow-up issue per
failing PR.

## After the bump

Run `python3 -m dev_tools.maintenance doctor` on the console and confirm green before merge. The
release is consumed when the tag above, the lockfile, and doctor all
agree.
