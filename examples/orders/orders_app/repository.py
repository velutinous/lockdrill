"""Data access for both app versions. Each version is a set of SQL the app really sends."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg


@dataclass(frozen=True)
class Version:
    name: str
    name_column: str


VERSIONS = {"v1": Version("v1", "name"), "v2": Version("v2", "full_name")}


class Repository:
    def __init__(self, conn: psycopg.Connection, version: str):
        self.conn = conn
        self.v = VERSIONS[version]

    def sign_up(self, name: str, email: str) -> int:
        q = f"INSERT INTO customers ({self.v.name_column}, email) VALUES (%s, %s) RETURNING id"
        return self.conn.execute(q, (name, email)).fetchone()[0]

    def customer(self, customer_id: int) -> dict | None:
        q = f"SELECT id, {self.v.name_column}, email FROM customers WHERE id = %s"
        row = self.conn.execute(q, (customer_id,)).fetchone()
        return None if row is None else {"id": row[0], "name": row[1], "email": row[2]}

    def rename(self, customer_id: int, name: str) -> None:
        self.conn.execute(f"UPDATE customers SET {self.v.name_column} = %s WHERE id = %s", (name, customer_id))

    def place_order(self, customer_id: int, total_cents: int, external_ref: str | None = None) -> int:
        q = "INSERT INTO orders (customer_id, status, total_cents, external_ref) VALUES (%s, 'pending', %s, %s) RETURNING id"
        return self.conn.execute(q, (customer_id, total_cents, external_ref)).fetchone()[0]

    def order(self, order_id: int) -> dict | None:
        q = (
            f"SELECT o.id, o.status, o.total_cents, c.{self.v.name_column} "
            "FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = %s"
        )
        row = self.conn.execute(q, (order_id,)).fetchone()
        return None if row is None else {"id": row[0], "status": row[1], "total_cents": row[2], "customer": row[3]}

    def mark_paid(self, order_id: int) -> None:
        self.conn.execute("UPDATE orders SET status = 'paid', updated_at = now() WHERE id = %s", (order_id,))

    def recent_orders(self, customer_id: int) -> list[dict]:
        q = (
            f"SELECT o.id, o.status, o.total_cents, c.{self.v.name_column} FROM orders o "
            "JOIN customers c ON c.id = o.customer_id WHERE o.customer_id = %s ORDER BY o.created_at DESC LIMIT 20"
        )
        return [{"id": r[0], "status": r[1], "total_cents": r[2], "customer": r[3]} for r in self.conn.execute(q, (customer_id,))]
