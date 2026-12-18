"""Isolated API process used by the sample runner."""

import argparse
from pathlib import Path

import uvicorn

from quote_service.config import Settings, load_settings
from quote_service.main import create_app


def main() -> None:
    """Start an API instance with its own database and the assessment clock."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--stock-port", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    config = load_settings().model_dump()
    config.update(
        database_path=args.database,
        stock_url=f"http://127.0.0.1:{args.stock_port}",
        fixed_time="2026-10-12T09:30:00-05:00",
    )
    app = create_app(settings=Settings.model_validate(config))

    @app.get("/_sample-ready", include_in_schema=False)
    def sample_ready():
        return {"run_id": args.run_id}

    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
