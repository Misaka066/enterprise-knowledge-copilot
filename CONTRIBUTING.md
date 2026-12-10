# Contributing

Contributions, bug reports, and architecture discussions are welcome.

## Development Setup

### Backend (Python 3.11+ / uv)

```bash
cd backend
uv sync --locked
PYTHONPATH=. uv run --locked pytest -q
uv run --locked ruff check app tests scripts alembic ../infra/scripts
```

### Frontend (Node 22)

```bash
cd frontend
npm ci
npm run lint
npm run test:unit
npm run typecheck
npm run build
```

## Pull Request Guidelines

- Keep changes focused and include targeted unit/integration tests for behavioral changes or bug fixes.
- Never commit `.env` files, API keys, local database dumps, or generated build/experiment artifacts.
- Update relevant documentation under `docs/` when changing configuration keys, API contracts, or operational workflows.
- Ensure CI checks (`quality.yml`) pass before requesting review.
