# soar-harvester

Minimal foundation for a local Soar Atlas imagery and metadata harvester.

## Setup

1. Create and activate a Python 3.12+ virtual environment.
2. Install dependencies:

```bash
pip install -e .[dev]
```

3. Copy `.env.example` to `.env` and adjust values if needed.
4. Start the database:

```bash
docker compose up -d
```

5. Run the CLI:

```bash
soar --help
soar db-check
```

## Development

Run tests and checks:

```bash
pytest
ruff check .
mypy src tests
```
