"""The ``ledgermind`` command line.

One entrypoint for every way the system is operated:

    ledgermind check-config     # what is configured, what is missing
    ledgermind init-db          # create the schema (dev; use migrations in prod)
    ledgermind seed             # load the demo workspace
    ledgermind serve            # run the API
    ledgermind worker           # run the background queue
    ledgermind tick             # drain the queue once and exit
    ledgermind openapi          # dump the OpenAPI document

``check-config`` deliberately exits non-zero when a production configuration
is unsafe. A deploy that would have started with a placeholder signing key
fails the command instead, which is far cheaper than discovering it later.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from ledgermind import __version__


def _settings(args: argparse.Namespace):
    from ledgermind.core.config import get_settings

    settings = get_settings()
    if getattr(args, "database_url", None):
        settings = settings.model_copy(update={"database_url": args.database_url})
    return settings


# -- commands --------------------------------------------------------------- #
def cmd_check_config(args: argparse.Namespace) -> int:
    settings = _settings(args)
    problems = settings.validate_for_runtime()

    print(f"ledgermind {__version__}")
    print(f"  environment      : {settings.environment}")
    print(f"  database         : {_redact_url(settings.database_url)}")
    print(f"  ai provider      : {settings.ai_provider}"
          f"{'  (deterministic, no API key needed)' if settings.ai_provider == 'offline' else ''}")
    print(f"  integrations     : {'sandbox (no outbound calls)' if settings.integration_sandbox else 'live'}")
    print(f"  embedded worker  : {settings.embed_worker}")
    print(f"  auto-approve <=  : {settings.auto_approve_ceiling_major:,.2f}")
    print(f"  confidence floor : {settings.ai_confidence_floor}")
    print(f"  redis            : {settings.redis_url or 'not configured (in-process limits)'}")

    connectors = [
        ("email intake secret", settings.email_intake_signing_secret),
        ("slack signing secret", settings.slack_signing_secret),
        ("slack bot token", settings.slack_bot_token),
        ("accounting sync url", settings.accounting_sync_url),
    ]
    print("  connectors:")
    for name, value in connectors:
        print(f"    - {name:22}: {'configured' if value else 'not configured'}")

    if problems:
        print("\nproblems:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        if settings.is_production:
            print("\nFATAL in production.", file=sys.stderr)
            return 1
        print("\n(warnings only -- these are fatal when ENVIRONMENT=production)", file=sys.stderr)
        return 0
    print("\nconfiguration OK")
    return 0


def cmd_init_db(args: argparse.Namespace) -> int:
    from ledgermind.infrastructure.db.base import Database

    async def run() -> None:
        settings = _settings(args)
        db = Database(settings)
        try:
            if args.drop:
                await db.drop_all()
                print("dropped all tables")
            await db.create_all()
            print(f"schema created on {_redact_url(settings.database_url)}")
        finally:
            await db.dispose()

    asyncio.run(run())
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    from ledgermind.seed.demo import seed

    async def run() -> None:
        report = await seed(_settings(args))
        print(json.dumps(report, indent=2, default=str))

    asyncio.run(run())
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings = _settings(args)
    uvicorn.run(
        "ledgermind.api.app:app_factory",
        factory=True,
        host=args.host or settings.host,
        port=args.port or settings.port,
        reload=args.reload,
        log_config=None,  # our own structured logging is already configured
    )
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    from ledgermind.application.container import Container

    async def run() -> None:
        container = Container.build(_settings(args))
        runner = container.worker()
        print(f"worker started (concurrency={container.settings.worker_concurrency}); Ctrl-C to stop")
        try:
            await runner.run_forever()
        except (KeyboardInterrupt, asyncio.CancelledError):
            runner.request_stop()
        finally:
            await container.aclose()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("worker stopped")
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    from ledgermind.application.container import Container

    async def run() -> None:
        container = Container.build(_settings(args))
        try:
            total = {"claimed": 0, "succeeded": 0, "failed": 0, "reclaimed": 0}
            while True:
                report = await container.dispatcher.tick(batch=args.batch)
                for key in total:
                    total[key] += getattr(report, key)
                if not report.did_work or not args.drain:
                    break
            print(json.dumps(total))
        finally:
            await container.aclose()

    asyncio.run(run())
    return 0


def cmd_openapi(args: argparse.Namespace) -> int:
    from ledgermind.api.app import create_app

    spec = create_app(_settings(args)).openapi()
    text = json.dumps(spec, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        print(f"wrote {args.out} ({len(spec['paths'])} paths)")
    else:
        print(text)
    return 0


# -- plumbing --------------------------------------------------------------- #
def _redact_url(url: str) -> str:
    """Never print a password, not even to a developer's terminal -- terminals
    get screenshotted and pasted into issues."""
    import re

    return re.sub(r"://([^:/@]+):([^@]+)@", r"://\1:***@", url)


def build_parser() -> argparse.ArgumentParser:
    # Shared options are declared on a parent parser and inherited by every
    # subcommand, so `ledgermind seed --database-url X` works as well as
    # `ledgermind --database-url X seed`. Argparse only accepts a parent-level
    # flag *before* the subcommand, and that ordering rule is a papercut
    # nobody should have to learn.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--database-url", help="Override DATABASE_URL for this command.")

    parser = argparse.ArgumentParser(prog="ledgermind", description="Ledgermind operations CLI",
                                     parents=[common])
    parser.add_argument("--version", action="version", version=f"ledgermind {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check-config", parents=[common],
                   help="Show the effective configuration and validate it")

    p_init = sub.add_parser("init-db", parents=[common], help="Create tables directly (development)")
    p_init.add_argument("--drop", action="store_true", help="Drop existing tables first. Destructive.")

    sub.add_parser("seed", parents=[common], help="Load the demo workspace")

    p_serve = sub.add_parser("serve", parents=[common], help="Run the API server")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_serve.add_argument("--reload", action="store_true")

    sub.add_parser("worker", parents=[common], help="Run the background job worker")

    p_tick = sub.add_parser("tick", parents=[common], help="Process queued jobs once and exit")
    p_tick.add_argument("--batch", type=int, default=10)
    p_tick.add_argument("--drain", action="store_true", help="Keep ticking until the queue is empty")

    p_openapi = sub.add_parser("openapi", parents=[common], help="Print the OpenAPI document")
    p_openapi.add_argument("--out", help="Write to this path instead of stdout")

    return parser


_COMMANDS = {
    "check-config": cmd_check_config,
    "init-db": cmd_init_db,
    "seed": cmd_seed,
    "serve": cmd_serve,
    "worker": cmd_worker,
    "tick": cmd_tick,
    "openapi": cmd_openapi,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return _COMMANDS[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
