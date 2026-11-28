# Academia-Industry-Match

An agent-driven matching system for academic research outputs and industry needs. It structures paper metadata, aligns concepts across research and industry terminology, and uses LLM reranking to improve match quality.
The MVP targets new energy battery materials and selected energy storage technologies.

## Run the full MVP (second round)

The second-round MVP runs the real publish → Celery match → two-sided recommendation → intent → mutual confirmation → mock contact flow on the development database `s2_mvp_20261125`.

```bash
cp .env.example .env   # fill local values; never commit .env
docker compose up -d --build
docker compose ps
```

Open `http://127.0.0.1:8080/` and sign in with the demo accounts `research_demo` / `enterprise_demo` (password from the local seed configuration). The acceptance evidence and limitations are recorded in [第二轮验收记录](docs/09-项目管理/第二轮验收记录_2026-11-25.md); the demo path is in [第二轮演示脚本](docs/09-项目管理/第二轮演示脚本_2026-11-25.md).

Do not run `seed_demo.py --unbind`, `create_dev_db.py --recreate`, `load_db.py`, or `docker compose down -v` on a state that is being used for the demo.

## Run the frontend demo

Run all commands below from the root of your cloned `Academia-Industry-Match` repository. No fixed drive, parent directory, or sibling handoff folder is required.

```bash
cd frontend
npm ci
npm run dev
```

Open `http://127.0.0.1:5173/` once the server starts. Demo fixtures ship inside the repository; you only need the private full dataset if you rebuild those fixtures or rerun the full demand checks. See the [frontend README](frontend/README.md) and [private data instructions](data/README.md).

## Review and handoff documents

- [Demand review v0.1](data/manifests/demands_review_v0.1.md): 30 reviewed demands, issues, and seven suggested patches to existing IDs.
- [Demand check evidence](data/manifests/demands_review_checks_v0.1.json): counts, IDs, hashes, and similarity candidates; no full demand text or source snapshots.
- [Frontend delivery and validation](frontend/docs/交付与验收记录.md): local checks and repository-contained screenshots.
- [Frontend design notes](frontend/DESIGN.md): layout, colours, and interaction rules.
- [Frontend path compatibility](frontend/HANDOFF.md): repo-relative startup with in-repo fixtures, optional sample rebuilds, and checks on a renamed checkout.

All links above resolve inside this repository. Private handoff packages and full source snapshots are shared separately by the data owner and can live in any folder you choose.

## Data workstream

- `data/spec/` — data contract, taxonomy v0.1, and evaluation spec.
- `data/samples/` — 20 repo-safe achievement previews (abstracts truncated), 10 anonymized enterprise profiles, and 20 simulated demands.
- `data/eval/` — 20 retrieval queries and 50 pair-label templates.
- `scripts/data/` — OpenAlex fetch, cleaning, thin-slice build, seed generation, evaluation templates, and validation.
- Current status: `v0.1.2` — final first-round data delivery (300 achievements, 100 demands, 25 simulated enterprises, 811 achievement tags); see [v0.1.2 release notes](docs/09-项目管理/v0.1.2_release_notes.md).

Data policy: OpenAlex is the primary source; CNKI/Wanfang are not scraped; all enterprise/demand seeds are simulated and marked `is_simulated=true`; full abstracts stay local, and only truncated samples are committed because of publisher copyright.

## Team

- [Data-side work assignment](docs/09-项目管理/数据侧分工安排.md) — first sprint, due 2026-11-22; who does what.
- [Agent handoff instructions](AGENTS.md) — first sprint, due 2026-11-22; read order, task dependencies, do-not-touch list.
- [Repository submission and management rules](docs/09-项目管理/仓库提交与管理规范.md) — branch, commit, PR, data and secret rules.
