"""Personal workspace CLI with server imports deferred until serve."""

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from strata.config import StrataConfig, load_config


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="strata")
    actions = parser.add_subparsers(dest="command", required=True)
    ingest = actions.add_parser(
        "ingest", help="synchronize a directory of Markdown documents"
    )
    ingest.add_argument("docs_dir", nargs="?", type=Path)
    ingest.add_argument(
        "--no-sync",
        action="store_true",
        help="retain removed paths and refuse identity replacements",
    )
    ingest.add_argument(
        "--exclude", action="append", nargs="+", default=[], metavar="GLOB"
    )
    ingest.add_argument("--json", action="store_true")
    status = actions.add_parser("status", help="inspect the configured workspace")
    status.add_argument("--json", action="store_true")
    serve = actions.add_parser("serve", help="start a read-only MCP server")
    serve.add_argument("--transport", choices=("http", "stdio"), default="http")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--probe-map", type=Path)
    serve.add_argument(
        "--eager-load",
        action="store_true",
        help="initialize providers at HTTP startup (HTTP default)",
    )
    return parser


def _serve(config: StrataConfig, transport: str) -> None:
    from strata.mcp_server import create_http_app, create_server

    if transport == "stdio":
        create_server(config).run(transport="stdio")
        return
    import uvicorn

    uvicorn.run(
        create_http_app(config),
        host=config.mcp_host,
        port=config.mcp_port,
        lifespan="on",
        proxy_headers=False,
        ws="none",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    os.environ.update(
        {
            "HF_HUB_DISABLE_PROGRESS_BARS": "1",
            "TQDM_DISABLE": "1",
            "TOKENIZERS_PARALLELISM": "false",
        }
    )
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    try:
        if args.command == "serve":
            if args.transport == "stdio" and args.eager_load:
                parser.error("--eager-load applies to HTTP; stdio starts lazily")
            config = load_config(
                mcp_host=args.host, mcp_port=args.port, probe_map_path=args.probe_map
            )
            _serve(config, args.transport)
            return 0

        from strata.ingestion.ingest import ingest, status

        if args.command == "status":
            result = asyncio.run(status(load_config()))
        else:
            config = load_config(docs_dir=args.docs_dir)
            patterns = tuple(
                pattern.strip()
                for group in args.exclude
                for value in group
                for pattern in value.split(",")
            )
            if patterns:
                config = StrataConfig.model_validate(
                    config.model_dump()
                    | {"exclude_globs": config.exclude_globs + patterns}
                )
            documents = asyncio.run(ingest(config, no_sync=args.no_sync))
            result = {
                **Counter(doc.action for doc in documents),
                "documents": [doc.model_dump(mode="json") for doc in documents],
            }
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
        print(f"strata: invalid configuration ({fields})", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"strata: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary keeps provider payloads off output.
        print(f"strata: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0
