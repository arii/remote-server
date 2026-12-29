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

## Pinned inputs (issue #2021)

Each of these names an exact revision, so a rebuild next month uses the
same bytes as today's.

| Input | Where | Pinned by |
| --- | --- | --- |
| GitHub Actions | `.github/workflows/*.yml`, `.github/actions/*/action.yml` | commit SHA, with the tag in a comment |
| Buttons image bases (`node`, `python`) | `Dockerfile` | `tag@sha256:` digest |
| Terminal image base (`debian`) | `terminal/Dockerfile`, `DEBIAN_RELEASE` | `tag@sha256:` digest |
| `caddy`, `oauth2-proxy`, `ollama`, `selenium`, `code-server` | `docker-compose.yml` | `tag@sha256:` digest |
| Python packages named in a requirements file | `backend/requirements.txt`, `backend/agents/requirements.txt`, `terminal/requirements.txt` | `==` version |

Not pinned, on purpose or not yet:

- BoomTick: images, workflows and `twt` build from its `main` (see above).
- The terminal image: Compose pulls `ghcr.io/arii/remote-server-terminal:latest`
  unless `TERMINAL_IMAGE` in `.env` names another. CI also pushes every build
  as `sha-<commit>`, which never moves.
- Python packages that the pinned ones pull in. There is no lock file for
  them, so two builds a month apart can resolve them differently.

### Update

Dependabot opens one reviewed PR a week for each of: Actions, the Docker
bases, the Compose images and the Python pins. To move one by hand, replace
the SHA or digest and keep the tag beside it true:

```sh
gh api repos/actions/checkout/commits/v7 --jq .sha
docker buildx imagetools inspect caddy:2-alpine --format '{{.Manifest.Digest}}'
```

### Roll back

A pin is a line in git, so rolling back is reverting the commit that moved
it and rebuilding: `git revert <commit>`, then
`docker compose up -d --build buttons` for the Buttons image, or
`docker compose up -d <service>` for an image Compose pulls. To hold the
terminal at a known build, set `TERMINAL_IMAGE=ghcr.io/arii/remote-server-terminal:sha-<commit>`
in `.env` and recreate `terminal` with the queue idle.

## Failure flow

A failing PR yields a comment on the PR (the CI `report` job posts
and updates one marker comment). Never file a follow-up issue per
failing PR.

## After the bump

Run `python3 -m dev_tools.maintenance doctor` on the console and confirm green before merge. The
release is consumed when the tag above, the lockfile, and doctor all
agree.
