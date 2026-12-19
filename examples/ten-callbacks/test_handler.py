"""The ten against handler.py, and against ten copies of it with one check removed each.

python3 -m unittest -q        run everything
python3 test_handler.py       print which missing check lets which callback in
"""

from __future__ import annotations

import hmac
import json
import os
import sqlite3
import tempfile
import threading
import unittest

from handler import SCHEMA, Handler
from hostile import Shop, TenCallbacks, standard_webhooks, stripe


class HandlerShop(Shop):
    def __init__(self, secret, handler=Handler):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        con = sqlite3.connect(self.db)
        con.executescript(SCHEMA)
        con.execute("insert into orders values (?, ?, ?, ?, null)", (self.ORDER, self.PAYMENT, self.AMOUNT, self.CURRENCY))
        con.execute("insert into orders values ('order-2', 'pay-2', 4990, 'EUR', null)")
        con.commit()
        con.close()
        self.handler = handler(self.db, secret)

    def deliver(self, d):
        try:
            return self.handler.handle(d.headers, d.body)
        except Exception:
            return 500  # what a web framework does

    def credits(self):
        con = sqlite3.connect(self.db)
        rows = con.execute("select amount from ledger where order_id = ?", (self.ORDER,)).fetchall()
        con.close()
        return [r[0] for r in rows]

    def close(self):
        os.unlink(self.db)


class Correct(TenCallbacks, unittest.TestCase):
    handler = Handler

    def make_shop(self, secret):
        shop = HandlerShop(secret, self.handler)
        self.addCleanup(shop.close)
        return shop

    def test_the_same_one_twice_at_the_same_moment(self):
        for _ in range(10):
            shop = self.make_shop(self.SECRET)
            self.send_together(shop, self.delivery(), 4)
            self.assertEqual(shop.credits(), [Shop.AMOUNT])

    def send_together(self, shop, d, copies):
        gate = threading.Barrier(copies)

        def send():
            gate.wait()
            shop.deliver(d)

        threads = [threading.Thread(target=send) for _ in range(copies)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


class StripeHandler(Handler):
    """The same handler behind Stripe's header: the event id is in the body, so it is read after the check."""

    def handle(self, headers, body):
        fields = dict(part.split("=", 1) for part in headers.get("Stripe-Signature", "").split(",") if "=" in part)
        self.at, self.mac = fields.get("t", "0"), fields.get("v1", "")
        return super().handle({"webhook-id": json.loads(body)["id"]}, body)

    def authentic(self, headers, body):
        mac = hmac.new(self.secret.encode(), self.at.encode() + b"." + body, "sha256").hexdigest()
        return hmac.compare_digest(mac, self.mac)

    def fresh(self, headers):
        return super().fresh({"webhook-timestamp": self.at})


class CorrectBehindStripe(Correct):
    sign = staticmethod(stripe)
    handler = StripeHandler


# --- the same handler with one check missing ------------------------------------------------------------


class NoHeaderNoCheck(Handler):
    """if (signature header is present) verify it"""

    def authentic(self, headers, body):
        return "webhook-signature" not in headers or super().authentic(headers, body)

    def fresh(self, headers):
        return "webhook-timestamp" not in headers or super().fresh(headers)

    def handle(self, headers, body):
        return super().handle({"webhook-id": "none", **headers}, body)


class NoSecretNoCheck(Handler):
    """if (secret is set) verify it"""

    def handle(self, headers, body):
        if self.secret:
            return super().handle(headers, body)
        self.secret, self.authentic, self.fresh = "whsec_", lambda h, b: True, lambda h: True
        return super().handle({"webhook-id": "none", **headers}, body)


class EmptyKey(Handler):
    """the secret is empty and the HMAC is computed with it anyway"""

    def __init__(self, db, secret):
        super().__init__(db, secret or "whsec_")


class ResultIgnored(Handler):
    """the signature is verified, the answer goes to the log"""

    def authentic(self, headers, body):
        super().authentic(headers, body)
        return True


class AnyAge(Handler):
    def fresh(self, headers):
        return True


class NoMemory(Handler):
    """no event id stored, no look at whether the order is paid already"""

    def first_time(self, con, event_id):
        super().first_time(con, event_id)
        return True

    def is_paid(self, order):
        return False


def without(problem_text, doc):
    class Without(Handler):
        def mismatch(self, order, data):
            problem = super().mismatch(order, data)
            return None if problem == problem_text else problem

    Without.__doc__ = doc
    return Without


class CompletedMeansPaid(Handler):
    """the type of the event is read, the payment status is not"""

    def handle(self, headers, body):
        self.authentic = lambda h, b, real=body: Handler.authentic(self, h, real)
        try:
            return super().handle(headers, body.replace(b'"unpaid"', b'"paid"'))
        finally:
            del self.authentic


class AmountNotLess(Handler):
    """if (amount < order total) refuse"""

    def mismatch(self, order, data):
        problem = super().mismatch(order, data)
        if problem == "another amount" and isinstance(data["amount"], (int, float)) and not data["amount"] < Shop.AMOUNT:
            return None
        return problem


class IdBeforeSignature(Handler):
    """the event id is stored first, the signature is checked after that"""

    def handle(self, headers, body):
        con = sqlite3.connect(self.db)
        new = super().first_time(con, "seen-" + headers.get("webhook-id", "none"))
        con.commit()
        con.close()
        return super().handle(headers, body) if new else 200


# broken handler -> the numbers of the callbacks it must fail, and no others
BROKEN = {
    "signature checked only when the header is there": (NoHeaderNoCheck, {1}),
    "signature checked only when a secret is set": (NoSecretNoCheck, {2}),
    "HMAC computed with an empty secret": (EmptyKey, {2}),
    "result of the check not used": (ResultIgnored, {1, 3}),
    "no limit on age": (AnyAge, {4}),
    "no memory of handled events": (NoMemory, {5}),
    "payment not tied to the order": (without("payment of another order", "order id taken from the message"), {6}),
    "amount not compared": (without("another amount", "amount not compared"), {7, 10}),
    "currency not compared": (without("another currency", "currency not compared"), {8}),
    "'completed' taken for 'paid'": (CompletedMeansPaid, {9}),
    "amount compared with <": (AmountNotLess, {10}),
    "event id stored before the check": (IdBeforeSignature, {3, 4}),
}


def failures(handler):
    """Number of the callback -> what went wrong: the order was PAID, the real message was LOST, or the CODE was wrong."""
    case = type("Case", (Correct,), {"handler": handler})
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
    bad = {}
    for test, text in result.failures + result.errors:
        number = getattr(test, "test_case", test).id().rsplit(".", 1)[1].split("_")[1]
        kind = (
            "PAID"
            if "marked paid" in text or "booked again" in text or not number.isdigit()
            else "LOST"
            if "the real message" in text
            else "CODE"
        )
        key = int(number) if number.isdigit() else 5
        bad[key] = min(kind, bad.get(key, kind), key=("PAID", "LOST", "CODE").index)
    return bad


class EveryCheckIsNeeded(unittest.TestCase):
    def test_each_missing_check_is_noticed(self):
        for name, (handler, expected) in BROKEN.items():
            with self.subTest(missing=name):
                self.assertEqual(set(failures(handler)), expected)


class RealSignatures(unittest.TestCase):
    def test_known_answer_of_standard_webhooks(self):
        # the vector from test_sign_function in their Python library
        d = standard_webhooks("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
        self.assertEqual(d.headers["webhook-signature"], "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=")

    def test_stripe_signs_timestamp_dot_body(self):
        d = stripe("whsec_x", "evt_1", 1700000000, b"{}")
        mac = hmac.new(b"whsec_x", b"1700000000.{}", "sha256").hexdigest()
        self.assertEqual(d.headers, {"Stripe-Signature": "t=1700000000,v1=" + mac})


if __name__ == "__main__":
    print(f"{'missing check':52}" + "".join(f"{n:>5}" for n in range(1, 11)))
    for name, (handler, _) in {"(none, handler.py)": (Handler, set()), **BROKEN}.items():
        bad = failures(handler)
        print(f"{name:52}" + "".join(f"{bad.get(n, '.'):>5}" for n in range(1, 11)))
