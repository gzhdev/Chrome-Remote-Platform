"""Administrative CLI (bootstrap-admin, audit-verify)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid

from rbp_control.audit.service import record_audit_event, verify_audit_chain
from rbp_control.auth.service import bootstrap_admin
from rbp_control.config import get_settings
from rbp_control.db.session import create_engine_and_factory
from rbp_control.errors import AppError


async def _cmd_bootstrap_admin(name: str, force: bool, reason: str | None) -> int:
    if force and not reason:
        print("ERROR: --force requires --reason for audit trail", file=sys.stderr)
        return 2
    settings = get_settings()
    engine, factory = create_engine_and_factory(settings.database_url)
    try:
        async with factory() as session:
            try:
                admin, key_rec, plaintext = await bootstrap_admin(
                    session,
                    pepper=settings.auth.server_pepper,
                    name=name,
                    force=force,
                )
            except AppError as exc:
                print(f"ERROR [{exc.code.value}]: {exc.message}", file=sys.stderr)
                return 1
            await record_audit_event(
                session,
                actor_type="system",
                actor_id="bootstrap-cli",
                action="bootstrap.admin",
                resource_type="principal",
                resource_id=admin.id,
                result="success",
                request_id=str(uuid.uuid4()),
                reason=reason,
                metadata={"key_id": key_rec.id, "force": force},
            )
            await session.commit()
            print(
                json.dumps(
                    {
                        "principal_id": admin.id,
                        "name": admin.name,
                        "key_id": key_rec.id,
                        "prefix": key_rec.prefix,
                        "api_key": plaintext,
                    },
                    indent=2,
                )
            )
            return 0
    finally:
        await engine.dispose()


async def _cmd_audit_verify() -> int:
    settings = get_settings()
    engine, factory = create_engine_and_factory(settings.database_url)
    try:
        async with factory() as session:
            res = await verify_audit_chain(session)
            print(
                json.dumps(
                    {
                        "valid": res.valid,
                        "checked": res.checked,
                        "broken_seq": res.broken_seq,
                        "broken_event_id": res.broken_event_id,
                        "reason": res.reason,
                    },
                    indent=2,
                )
            )
            return 0 if res.valid else 1
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbp-control", description="RBP Control Server management CLI")
    sub = parser.add_subparsers(dest="command")

    bs = sub.add_parser("bootstrap-admin", help="Create initial Platform Admin principal and API key")
    bs.add_argument("--name", default="platform-admin")
    bs.add_argument("--force", action="store_true")
    bs.add_argument("--reason", default=None)

    sub.add_parser("audit-verify", help="Verify audit event hash chain integrity")

    args = parser.parse_args(argv)
    if args.command == "bootstrap-admin":
        rc = asyncio.run(_cmd_bootstrap_admin(args.name, args.force, args.reason))
        if argv is None:
            raise SystemExit(rc)
        return rc
    if args.command == "audit-verify":
        rc = asyncio.run(_cmd_audit_verify())
        if argv is None:
            raise SystemExit(rc)
        return rc

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
