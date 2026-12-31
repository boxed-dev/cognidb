"""Ask a real database questions through a real model.

    pip install "cognidb[openai]"        # or cognidb[anthropic]
    export OPENAI_API_KEY=...            # or ANTHROPIC_API_KEY, with LLM_PROVIDER=anthropic
    python examples/basic_usage.py

It creates a small SQLite shop in a temporary folder, so there is nothing else to set up.
For a demo without any network access, see ``sqlite_offline_demo.py``.
"""

import sqlite3
import tempfile
from pathlib import Path

from cognidb import AccessController, CogniDB

SHOP = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, country TEXT, email TEXT);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id),
    total REAL, placed_at TEXT
);
INSERT INTO customers VALUES
    (1, 'Ada', 'UK', 'ada@example.com'), (2, 'Grace', 'US', 'grace@example.com');
INSERT INTO orders VALUES
    (1, 1, 10.5, '2026-01-05'), (2, 1, 20.0, '2026-02-10'), (3, 2, 5.25, '2026-02-11');
"""


def show(result: dict) -> None:
    if result["success"]:
        print(f"  SQL:  {result['sql']}\n  Rows: {result['results']}")
    else:
        print(f"  Failed: {result['error']}")


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "shop.db"
        connection = sqlite3.connect(path)
        connection.executescript(SHOP)
        connection.close()
        url = f"sqlite:///{path}"

        with CogniDB(database=url) as db:
            for question in ("Who are the top customers by revenue?", "Orders per month"):
                print(question)
                show(db.query(question))
            print("Cost so far today: $%.4f" % db.get_usage_stats()["daily_cost"])

        # The same database for someone who may not see email addresses.
        access = AccessController()
        access.create_restricted_user("ann", {
            "customers": {"columns": ["id", "name", "country"]},
            "orders": {},
        })
        with CogniDB(database=url, access_controller=access) as db:
            print("List all customers, as ann")
            show(db.query("List all customers", user_id="ann"))


if __name__ == "__main__":
    main()
