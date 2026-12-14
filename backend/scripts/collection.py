"""`make collection` (owner, 2026-12-13): create or list collections in the configured tenant.

    make collection COLLECTION="Law > Constitution" CURATOR=<service number>  # create levels
    make collection LIST=1 CURATOR=<service number>                           # print tree

The curator must be an active user with documents.decide; the database enforces that and
the audit event for each new level. The admin screen replaces this in M3.
"""

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import text

from app.core.db import SystemJob, TenantContext, dispose_engine, system_session, tenant_session
from app.ingest.collections import CollectionError, ensure_path

EXIT_REJECTED = 2
EXIT_NOT_ALLOWED = 3


async def _curator(service_number: str) -> TenantContext | None:
    async with system_session(SystemJob.INGESTION) as session:
        tenant_id, user_id = (
            await session.execute(
                text(
                    "SELECT app.current_tenant(), (SELECT id FROM identity.app_user "
                    "WHERE service_number = :sn AND status = 'active')"
                ),
                {"sn": service_number},
            )
        ).one()
    if user_id is None:
        print("curator: no active user with that service number", file=sys.stderr)
        return None
    return TenantContext(tenant_id=tenant_id, user_id=user_id)


def _print_tree(rows: list[tuple[uuid.UUID, uuid.UUID | None, str, bool]]) -> None:
    children: dict[uuid.UUID | None, list[tuple[uuid.UUID, str, bool]]] = {}
    for collection_id, parent, name, shared in rows:
        children.setdefault(parent, []).append((collection_id, name, shared))
    visible = {r[0] for r in rows}

    def walk(parent: uuid.UUID | None, depth: int) -> None:
        for collection_id, name, shared in sorted(children.get(parent, []), key=lambda c: c[1]):
            label = " (shared)" if shared else ""
            print(f"{'  ' * depth}{name}{label}  [{collection_id}]")
            walk(collection_id, depth + 1)

    walk(None, 0)
    # Under a parent this session cannot see (should not happen; reported, not hidden).
    for parent in sorted(p for p in children if p is not None and p not in visible):
        walk(parent, 0)


async def run(path: str | None, list_tree: bool, service_number: str) -> int:
    try:
        ctx = await _curator(service_number)
        if ctx is None or ctx.user_id is None:
            return EXIT_NOT_ALLOWED
        async with tenant_session(ctx) as session:
            if path is not None:
                allowed = (
                    await session.execute(
                        text("SELECT app.user_has_permission(:u, 'documents.decide')"),
                        {"u": ctx.user_id},
                    )
                ).scalar_one()
                if allowed is not True:
                    print("curator: not allowed to manage collections", file=sys.stderr)
                    return EXIT_NOT_ALLOWED
                collection_id = await ensure_path(session, ctx.user_id, path)
                print(f"collection: {collection_id}")
            if list_tree:
                rows = await session.execute(
                    text("SELECT id, parent_id, name, tenant_id IS NULL FROM content.collection")
                )
                _print_tree([(r[0], r[1], r[2], r[3]) for r in rows])
        return 0
    except CollectionError as exc:
        print(f"collection: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    finally:
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", help='collection path, e.g. "Law > Constitution"')
    parser.add_argument("--list", action="store_true", help="print the collection tree")
    parser.add_argument("--curator", required=True, help="service number of the curator")
    args = parser.parse_args()
    if args.path is None and not args.list:
        parser.error("give --path, --list or both")
    return asyncio.run(run(args.path, args.list, args.curator))


if __name__ == "__main__":
    sys.exit(main())
