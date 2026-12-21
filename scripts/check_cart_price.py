"""Read-only check of what a bundle cart line SHOULD total, straight from the database.

Prints the product's per-piece MRP/DP and the set type's pieces/set, then the correct
line total and the two classic wrong answers, so you can compare against what the app shows.

Nothing is written.

Example (inside the app container):
    docker exec vismay_app python scripts/check_cart_price.py --product VSCBF26 --set-type BOX-8 --count 2
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.product import Product
from app.models.set_type import SetType


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--product", required=True, help="product name fragment, e.g. VSCBF26")
    ap.add_argument("--set-type", help="set type name fragment, e.g. BOX-8 (default: product's own)")
    ap.add_argument("--count", type=int, default=2, help="number of boxes (cart stepper qty)")
    ap.add_argument("--price-type", choices=["mrp", "dp"], default="mrp")
    args = ap.parse_args()

    async with AsyncSessionLocal() as db:
        prods = (await db.execute(
            select(Product).where(Product.name.ilike(f"%{args.product}%"))
        )).scalars().all()
        if not prods:
            print(f"No product matching '{args.product}'.")
            return

        for p in prods:
            # set type: explicit arg, else the product's own default set type
            st = None
            if args.set_type:
                st = (await db.execute(
                    select(SetType).where(SetType.name.ilike(f"%{args.set_type}%"))
                )).scalars().first()
            elif p.set_type_id:
                st = await db.get(SetType, p.set_type_id)

            per_piece = float(p.mrp if args.price_type == "mrp" else p.dp_price)
            pcs = int(st.total_pieces) if st and st.total_pieces else None

            print("=" * 64)
            print(f"Product : {p.name}")
            print(f"  MRP/piece = {float(p.mrp):.2f}   DP/piece = {float(p.dp_price):.2f}")
            print(f"  using {args.price_type.upper()} → per-piece = {per_piece:.2f}")
            print(f"Set type: {st.name if st else '(none)'}   pieces/set = {pcs}")
            print(f"Boxes (count) = {args.count}")
            print("-" * 64)
            if pcs:
                correct = round(per_piece * pcs * args.count, 2)
                each_box = round(per_piece * pcs, 2)
                print(f"  'each' (per box)            = {per_piece} x {pcs}            = {each_box}")
                print(f"  ✅ CORRECT line total        = {per_piece} x {pcs} x {args.count}   = {correct}")
                print(f"  ❌ missing pcs/set (under)   = {per_piece} x {args.count}        "
                      f"      = {round(per_piece*args.count,2)}")
                print(f"  ❌ pcs/set twice (over)      = {per_piece} x {pcs} x {pcs} x {args.count} "
                      f"= {round(per_piece*pcs*pcs*args.count,2)}")
            else:
                print("  (no set type / pieces unknown — individual line)")
                print(f"  line total = {per_piece} x {args.count} = {round(per_piece*args.count,2)}")

        print("=" * 64)
        print("Nothing was written.")


if __name__ == "__main__":
    asyncio.run(main())
