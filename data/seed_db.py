"""Create and seed data/enterprise_ops.db with a small, deterministic logistics dataset.

Run:  uv run python data/seed_db.py          (rebuilds the database from scratch)

Tables
------
customers  (customer_id, name, city, tier)
products   (sku, name, category, unit_price, weight_kg)
inventory  (warehouse_city, sku, qty_on_hand, qty_reserved, last_restocked)
orders     (order_id, customer_id, sku, quantity, unit_price, order_total,
            ship_city, status, order_date)
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "enterprise_ops.db"

SCHEMA = """
CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    tier        TEXT NOT NULL CHECK (tier IN ('Standard', 'Gold', 'Platinum'))
);

CREATE TABLE products (
    sku         TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    category    TEXT NOT NULL,
    unit_price  REAL NOT NULL,
    weight_kg   REAL NOT NULL
);

CREATE TABLE inventory (
    warehouse_city  TEXT NOT NULL,
    sku             TEXT NOT NULL REFERENCES products(sku),
    qty_on_hand     INTEGER NOT NULL,
    qty_reserved    INTEGER NOT NULL DEFAULT 0,
    last_restocked  TEXT NOT NULL,
    PRIMARY KEY (warehouse_city, sku)
);

CREATE TABLE orders (
    order_id     INTEGER PRIMARY KEY,
    customer_id  INTEGER NOT NULL REFERENCES customers(customer_id),
    sku          TEXT NOT NULL REFERENCES products(sku),
    quantity     INTEGER NOT NULL,
    unit_price   REAL NOT NULL,
    order_total  REAL NOT NULL,
    ship_city    TEXT NOT NULL,
    status       TEXT NOT NULL,
    order_date   TEXT NOT NULL
);
"""

CUSTOMERS = [
    (101, "Cascade Outfitters", "Seattle", "Gold"),
    (102, "Rainier Medical Supply", "Tacoma", "Platinum"),
    (103, "Puget Sound Robotics", "Seattle", "Standard"),
    (104, "Columbia River Foods", "Portland", "Gold"),
    (105, "Emerald City Clinics", "Seattle", "Platinum"),
    (106, "Inland Empire Hardware", "Spokane", "Standard"),
    (107, "Willamette Tech Partners", "Portland", "Standard"),
    (108, "Bay Area Fulfillment", "Oakland", "Gold"),
]

PRODUCTS = [
    ("SKU-90210", "Industrial Barcode Scanner X2", "Electronics", 249.99, 0.9),
    ("SKU-10045", "Thermal Label Printer", "Electronics", 389.00, 3.2),
    ("SKU-20877", "Heavy-Duty Pallet Wrap (case)", "Packaging", 64.50, 11.0),
    ("SKU-31002", "Cold-Chain Sensor Tag", "IoT", 18.75, 0.05),
    ("SKU-44110", "Rugged Tablet 10in", "Electronics", 719.00, 1.1),
    ("SKU-55023", "Corrugated Box 24x18x18 (bundle)", "Packaging", 42.00, 9.5),
    ("SKU-67340", "Forklift Battery Charger", "Equipment", 1299.00, 38.0),
    ("SKU-78901", "Safety Vest Hi-Vis (box of 25)", "Safety", 112.25, 4.0),
]

INVENTORY = [
    ("Seattle", "SKU-90210", 120, 30, "2026-11-28"),
    ("Seattle", "SKU-10045", 45, 12, "2026-11-20"),
    ("Seattle", "SKU-20877", 300, 40, "2026-11-30"),
    ("Seattle", "SKU-44110", 18, 15, "2026-11-15"),
    ("Seattle", "SKU-31002", 2500, 600, "2026-12-01"),
    ("Portland", "SKU-90210", 25, 20, "2026-11-18"),
    ("Portland", "SKU-55023", 410, 50, "2026-11-25"),
    ("Portland", "SKU-78901", 60, 5, "2026-11-22"),
    ("Spokane", "SKU-90210", 8, 0, "2026-10-30"),
    ("Spokane", "SKU-67340", 6, 2, "2026-11-10"),
    ("Oakland", "SKU-44110", 75, 10, "2026-11-27"),
    ("Oakland", "SKU-10045", 33, 3, "2026-11-19"),
]

# (order_id, customer_id, sku, quantity, ship_city, status, order_date)
_ORDERS_RAW = [
    (4481, 104, "SKU-55023", 30, "Portland", "Shipped", "2026-11-21"),
    (4482, 101, "SKU-20877", 12, "Seattle", "Delivered", "2026-11-22"),
    (4483, 102, "SKU-31002", 400, "Tacoma", "Shipped", "2026-11-23"),
    (4484, 108, "SKU-44110", 10, "Oakland", "Processing", "2026-11-24"),
    (4485, 103, "SKU-10045", 6, "Seattle", "Delivered", "2026-11-24"),
    (4486, 106, "SKU-67340", 2, "Spokane", "Processing", "2026-11-25"),
    (4487, 105, "SKU-78901", 4, "Seattle", "Shipped", "2026-11-26"),
    (4488, 107, "SKU-90210", 15, "Portland", "Pending", "2026-11-27"),
    (4489, 101, "SKU-44110", 3, "Seattle", "Pending", "2026-11-28"),
    (4490, 108, "SKU-10045", 8, "Oakland", "Shipped", "2026-11-29"),
    (4491, 102, "SKU-90210", 5, "Tacoma", "Delivered", "2026-11-30"),
    (4492, 105, "SKU-90210", 40, "Seattle", "Pending", "2026-12-04"),
    (4493, 103, "SKU-31002", 250, "Seattle", "Pending", "2026-12-05"),
    (4494, 104, "SKU-78901", 10, "Portland", "Processing", "2026-12-05"),
]

PRICE = {sku: price for sku, _, _, price, _ in PRODUCTS}
ORDERS = [
    (oid, cid, sku, qty, PRICE[sku], round(PRICE[sku] * qty, 2), city, status, date)
    for oid, cid, sku, qty, city, status, date in _ORDERS_RAW
]


def build(db_path: Path = DB_PATH) -> Path:
    """(Re)create the database file and insert all seed rows. Returns the path."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.executemany("INSERT INTO customers VALUES (?,?,?,?)", CUSTOMERS)
        conn.executemany("INSERT INTO products VALUES (?,?,?,?,?)", PRODUCTS)
        conn.executemany("INSERT INTO inventory VALUES (?,?,?,?,?)", INVENTORY)
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?)", ORDERS)
        conn.commit()
    finally:
        conn.close()
    return db_path


def ensure_db(db_path: Path = DB_PATH) -> Path:
    """Create the database only if it does not exist yet."""
    if not db_path.exists():
        build(db_path)
    return db_path


if __name__ == "__main__":
    path = build()
    total = len(CUSTOMERS) + len(PRODUCTS) + len(INVENTORY) + len(ORDERS)
    print(f"Seeded {path.name}: {total} records across 4 tables.")
