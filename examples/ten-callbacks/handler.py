"""A small webhook handler that passes the ten, to read next to the article. Not a library."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time

SCHEMA = """
create table orders (id text primary key, payment_id text, amount int, currency text, paid_at int);
create table events (id text primary key, received_at int, problem text);
create table ledger (order_id text, amount int);
"""

TOLERANCE = 300  # seconds


class Handler:
    def __init__(self, db: str, secret: str):
        self.db, self.secret = db, secret

    def handle(self, headers: dict[str, str], body: bytes) -> int:
        if not self.secret:
            return 500  # our fault, and loud: the provider keeps retrying until somebody sets the secret
        if not self.authentic(headers, body) or not self.fresh(headers):
            return 400  # nothing is stored, so a forged id cannot block the real message
        event = json.loads(body)

        con = sqlite3.connect(self.db, timeout=10, isolation_level=None)
        try:
            con.execute("begin immediate")  # the id, the order and the money change together or not at all
            if not self.first_time(con, headers["webhook-id"]):
                con.execute("rollback")
                return 200
            data = event["data"]
            if data["status"] == "paid":
                order = con.execute("select * from orders where id = ?", (data["order"],)).fetchone()
                problem = self.mismatch(order, data)
                if problem:
                    # authentic, so real money may have moved: keep it and tell a person, a retry changes nothing
                    con.execute("update events set problem = ? where id = ?", (problem, headers["webhook-id"]))
                elif not self.is_paid(order):  # providers send several events about one payment
                    self.book(con, data)
            con.execute("commit")
            return 200
        finally:
            con.close()

    # --- who sent it ---

    def authentic(self, headers: dict[str, str], body: bytes) -> bool:
        sent = headers.get("webhook-signature", "")
        return any(hmac.compare_digest(s.encode(), self.expected(headers, body)) for s in sent.split(" "))

    def expected(self, headers: dict[str, str], body: bytes) -> bytes:
        key = base64.b64decode(self.secret[len("whsec_") :])
        signed = f"{headers.get('webhook-id', '')}.{headers.get('webhook-timestamp', '')}.".encode() + body
        return b"v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest())

    def fresh(self, headers: dict[str, str]) -> bool:
        return abs(time.time() - int(headers["webhook-timestamp"])) <= TOLERANCE

    # --- what it is worth ---

    def first_time(self, con: sqlite3.Connection, event_id: str) -> bool:
        return con.execute("insert or ignore into events values (?, ?, null)", (event_id, int(time.time()))).rowcount == 1

    def is_paid(self, order: tuple) -> bool:
        return order[4] is not None

    def mismatch(self, order: tuple | None, data: dict) -> str | None:
        if order is None:
            return "unknown order"
        _, payment_id, amount, currency, _ = order
        if data["payment_id"] != payment_id:
            return "payment of another order"
        if data["currency"] != currency:
            return "another currency"
        if type(data["amount"]) is not int or data["amount"] != amount:
            return "another amount"
        return None

    def book(self, con: sqlite3.Connection, data: dict) -> None:
        con.execute("update orders set paid_at = ? where id = ?", (int(time.time()), data["order"]))
        con.execute("insert into ledger values (?, ?)", (data["order"], data["amount"]))
