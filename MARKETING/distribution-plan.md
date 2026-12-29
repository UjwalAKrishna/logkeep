# Distribution plan

## Repository description

> Docker logs that survive redeploys: one container that keeps every service's logs, with search, live tail, deploy markers and new-error alerts.

## Topics and metadata

Topics: `docker`, `docker-compose`, `docker-logs`, `logs`, `logging`, `log-viewer`, `log-management`, `log-search`, `live-tail`, `self-hosted`, `homelab`, `monitoring`, `alerting`, `ntfy`, `sqlite`, `python`, `developer-tools`, `devops`.

```sh
gh repo edit UjwalAKrishna/logkeep \
  --description "Docker logs that survive redeploys: one container that keeps every service's logs, with search, live tail, deploy markers and new-error alerts." \
  --homepage "https://logkeep.pages.dev" \
  --add-topic docker,docker-compose,docker-logs,logs,logging,log-viewer,log-management,log-search,live-tail \
  --add-topic self-hosted,homelab,monitoring,alerting,ntfy,sqlite,python,developer-tools,devops
```

## Publish checklist

Work through this in order. Nothing is published until the tag is pushed.

### 1. Before the release

- [ ] Make the repository public (Settings > General > Danger Zone). GitHub environments on private repositories
      depend on the account plan, and the README images and PyPI links need public access.
- [ ] Turn on private vulnerability reporting (Settings > Advanced Security), which `SECURITY.md` relies on.
- [ ] Create the PyPI account with two-factor authentication, then add a pending trusted publisher at
      <https://pypi.org/manage/account/publishing/>:
      project `logkeep`, owner `UjwalAKrishna`, repository `logkeep`, workflow `release.yml`, environment `pypi`.
      A pending publisher does not reserve the name, so release soon after adding it.
- [ ] Create the GitHub environment `pypi` (Settings > Environments > New environment).

### 2. Merge to `main`

```sh
git checkout develop && git pull
git checkout -b release/v1.0.0
git push -u origin release/v1.0.0
gh pr create --base main --title "chore(release): 1.0.0" --body "Release 1.0.0."
gh pr checks --watch
gh pr merge --merge --delete-branch
```

Use a merge commit, not a squash, so that `main` and `develop` keep a shared history.

### 3. Tag

The release workflow requires the tag to match the version in `pyproject.toml` and to be on `main`.

```sh
git checkout main && git pull
git tag v1.0.0
git push origin v1.0.0
gh run watch
```

### 4. PyPI (`uvx logkeep`, `pip install logkeep`)

- [ ] The `pypi` job succeeded.
- [ ] <https://pypi.org/project/logkeep/> shows the README with its images.
- [ ] `uvx logkeep --version` prints `logkeep 1.0.0` on a clean machine.

### 5. GHCR (`ghcr.io/ujwalakrishna/logkeep`)

This is the main way to install logkeep, so check it before announcing anything.

- [ ] The `ghcr` job succeeded.
- [ ] Set the package visibility to public: profile > Packages > logkeep > Package settings > Change visibility.
      Do this after the first image push.
- [ ] `docker run --rm ghcr.io/ujwalakrishna/logkeep:1 --version` works while logged out of ghcr.io, on amd64 and arm64.
- [ ] The `docker run` command from the README starts it and http://localhost:8377 shows the logs of other containers.

### 6. GitHub Releases

- [ ] The `github-release` job succeeded and the release has the sdist and the wheel attached.
- [ ] Read the generated notes and edit them if needed.

If one job fails, fix the cause and use "Re-run failed jobs". PyPI does not allow a version to be uploaded twice.

### 7. Website (Cloudflare Pages)

```sh
git checkout main && git pull
npx wrangler login
npx wrangler pages project create logkeep --production-branch main --force
npx wrangler pages deploy website --project-name logkeep --branch main
```

- [ ] <https://logkeep.pages.dev> loads, the video plays and the copy buttons work.
- [ ] If Cloudflare assigns a different subdomain because the name is taken, update the URL in
      `website/index.html`, `robots.txt`, `sitemap.xml`, `README.md`, `pyproject.toml` and the repository homepage.

### 8. Social preview

- [ ] Settings > General > Social preview > Edit > Upload an image, and choose `assets/og-preview.png`.

## Keywords by registry

| Registry | Where | Keywords |
| :-- | :-- | :-- |
| PyPI | `keywords` in `pyproject.toml` | docker, docker-compose, docker-logs, logs, log-viewer, log-management, log-search, live-tail, self-hosted, homelab, sqlite, fts5, ntfy, alerting |
| GitHub | repository topics | the list above |
| GHCR | no keyword field; the image takes its description from the repository through OCI labels | - |

## After release

- [ ] Run the quickstart from the README on a clean machine.
- [ ] Post from `MARKETING/launch-pack.md`, one channel at a time, and stay available to answer.
