"""One-off: move a specific list of products from one category to another.

Matches products BY NAME (case-insensitive, trimmed) but only among products whose
current category is the given source category — so a stray name that happens to exist
in another category is never touched. Multi-tenant safe: each matched product is moved
to the target category *in its own tenant*.

Dry-run by default (prints what it would do, writes nothing). Add --apply to commit.

Names are read one-per-line from a file (blank lines and lines starting with '#' are
ignored). Prepare that file from your Excel "Product" column.

Run inside the app container:

    # 1. dry run — review the matched / unmatched report, writes nothing
    docker exec vismay_app python scripts/recategorize_products.py \
        --source "KNITTED-BRA" --target "WOVEN-BRA" \
        --names-file scripts/bras_to_move.txt

    # 2. once the report looks right, actually move them
    docker exec vismay_app python scripts/recategorize_products.py \
        --source "KNITTED-BRA" --target "WOVEN-BRA" \
        --names-file scripts/bras_to_move.txt --apply
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, func

from app.database import AsyncSessionLocal
from app.models.category import Category
from app.models.product import Product


def _norm(s: str) -> str:
    return " ".join(s.strip().split()).lower()


def _load_names(path: str) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        out = []
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            out.append(line)
        return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="exact source category name, e.g. KNITTED-BRA")
    ap.add_argument("--target", required=True, help="exact target category name, e.g. WOVEN-BRA")
    ap.add_argument("--names-file", required=True, help="file with one product name per line")
    ap.add_argument("--apply", action="store_true", help="commit the move (otherwise dry-run)")
    args = ap.parse_args()

    wanted_names = _load_names(args.names_file)
    if not wanted_names:
        print("No names found in file — nothing to do.")
        return
    wanted_norm = {_norm(n) for n in wanted_names}
    print(f"Loaded {len(wanted_names)} name(s) from {args.names_file} "
          f"({len(wanted_norm)} unique).\n")

    async with AsyncSessionLocal() as db:
        # Resolve source / target categories (may exist per-tenant).
        src_cats = (await db.execute(
            select(Category).where(
                func.lower(Category.name) == args.source.lower(),
                Category.is_deleted == False,  # noqa: E712
            )
        )).scalars().all()
        tgt_cats = (await db.execute(
            select(Category).where(
                func.lower(Category.name) == args.target.lower(),
                Category.is_deleted == False,  # noqa: E712
            )
        )).scalars().all()

        if not src_cats:
            print(f"ABORT: no category named '{args.source}' found.")
            return
        if not tgt_cats:
            print(f"ABORT: no category named '{args.target}' found.")
            return

        tgt_by_tenant = {c.tenant_id: c for c in tgt_cats}
        src_ids = [c.id for c in src_cats]
        for c in src_cats:
            if c.tenant_id not in tgt_by_tenant:
                print(f"ABORT: source '{args.source}' exists in tenant {c.tenant_id} "
                      f"but there is no '{args.target}' in that tenant.")
                return
        print(f"Source '{args.source}': {len(src_cats)} category row(s).")
        print(f"Target '{args.target}': {len(tgt_cats)} category row(s).\n")

        # Candidate products: everything currently in a source category.
        candidates = (await db.execute(
            select(Product).where(
                Product.category_id.in_(src_ids),
                Product.is_deleted == False,  # noqa: E712
            )
        )).scalars().all()
        by_norm: dict[str, list[Product]] = {}
        for p in candidates:
            by_norm.setdefault(_norm(p.name), []).append(p)

        to_move: list[Product] = []
        matched_norms: set[str] = set()
        for n in wanted_norm:
            hits = by_norm.get(n, [])
            if hits:
                matched_norms.add(n)
                to_move.extend(hits)

        unmatched = [n for n in wanted_names if _norm(n) not in matched_norms]

        print(f"Products currently in source category : {len(candidates)}")
        print(f"Names matched (will move)             : {len(to_move)}")
        print(f"Names NOT found in source category    : {len(unmatched)}\n")

        if to_move:
            print("WILL MOVE:")
            for p in sorted(to_move, key=lambda x: x.name.lower()):
                print(f"  - {p.name}")
        if unmatched:
            print("\nNOT FOUND in source category (check spelling / already moved):")
            for n in unmatched:
                print(f"  - {n}")

        if not args.apply:
            print("\n[DRY RUN] No changes written. Re-run with --apply to commit.")
            return

        for p in to_move:
            p.category_id = tgt_by_tenant[p.tenant_id].id
        await db.commit()
        print(f"\nAPPLIED: moved {len(to_move)} product(s) "
              f"from '{args.source}' to '{args.target}'.")


if __name__ == "__main__":
    asyncio.run(main())
