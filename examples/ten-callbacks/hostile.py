"""Ten callbacks that must not mark an order as paid, as a test you can point at your own handler.

Copy this file into your test suite, subclass TenCallbacks and implement `make_shop`. Everything runs inside
your tests, against your handler: nothing here sends a request anywhere.

The signatures are real. Cases 1 to 3 are what somebody without your secret can send. In cases 4 to 10 the
signature is valid, because a valid signature says who sent the message and not what it is worth.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import NamedTuple


class Delivery(NamedTuple):
    headers: dict[str, str]
    body: bytes


# --- signing, as the sender does it ------------------------------------------------------------------


def standard_webhooks(secret: str, event_id: str, at: int, body: bytes) -> Delivery:
    """https://github.com/standard-webhooks/standard-webhooks, symmetric signatures."""
    key = base64.b64decode(secret[len("whsec_") :] if secret.startswith("whsec_") else secret)
    mac = hmac.new(key, f"{event_id}.{at}.".encode() + body, hashlib.sha256).digest()
    headers = {"webhook-id": event_id, "webhook-timestamp": str(at), "webhook-signature": "v1," + base64.b64encode(mac).decode()}
    return Delivery(headers, body)


def stripe(secret: str, event_id: str, at: int, body: bytes) -> Delivery:
    """https://docs.stripe.com/webhooks/signature. The event id travels in the body, not in a header."""
    mac = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return Delivery({"Stripe-Signature": f"t={at},v1={mac}"}, body)


# --- what your test has to provide ---------------------------------------------------------------------


class Shop:
    """Your application, seen from the outside. One order is open: ORDER, waiting for PAYMENT."""

    ORDER, PAYMENT, AMOUNT, CURRENCY = "order-1", "pay-1", 4990, "EUR"  # 49.90 EUR in minor units

    def deliver(self, d: Delivery) -> int:
        """Pass the delivery to the webhook endpoint, return the HTTP status."""
        raise NotImplementedError

    def credits(self) -> list[int]:
        """Every amount that was booked as received for ORDER. Empty means: not paid."""
        raise NotImplementedError


class TenCallbacks:
    """Mix into unittest.TestCase. Works under pytest as well."""

    SECRET = "whsec_" + base64.b64encode(b"a secret used only in tests 0123").decode()
    sign = staticmethod(standard_webhooks)

    def make_shop(self, secret: str) -> Shop:
        """A fresh application whose webhook secret is `secret`. An empty string means: never configured."""
        raise NotImplementedError

    def body(self, event_id: str, **changes) -> bytes:
        """The message of your provider. Override it to produce their format."""
        data = {"payment_id": Shop.PAYMENT, "order": Shop.ORDER, "amount": Shop.AMOUNT, "currency": Shop.CURRENCY, "status": "paid"}
        data.update(changes)
        return json.dumps({"id": event_id, "type": "checkout.completed", "data": data}).encode()

    # --- helpers ---

    def delivery(self, event_id: str = "evt-1", at: int | None = None, secret: str | None = None, **changes) -> Delivery:
        at = int(time.time()) if at is None else at
        return self.sign(self.SECRET if secret is None else secret, event_id, at, self.body(event_id, **changes))

    def refused(self, shop: Shop, d: Delivery) -> None:
        """Nothing is booked, the sender hears a 4xx, and the real message still gets through afterwards."""
        code = shop.deliver(d)
        self.assertEqual(shop.credits(), [], "the order was marked paid")
        self.assertTrue(400 <= code < 500, f"answered {code}: an unauthenticated message should get a 4xx")
        self.honest_one_still_works(shop, "evt-1")

    def not_applied(self, shop: Shop, d: Delivery) -> None:
        """The message is authentic but does not pay for this order. The answer code is up to you."""
        shop.deliver(d)
        self.assertEqual(shop.credits(), [], "the order was marked paid")
        self.honest_one_still_works(shop, "evt-2")

    def honest_one_still_works(self, shop: Shop, event_id: str) -> None:
        code = shop.deliver(self.delivery(event_id))
        self.assertTrue(200 <= code < 300, f"the real message was answered {code}")
        self.assertEqual(shop.credits(), [Shop.AMOUNT], "the real message was lost after the bad one")

    # --- the message everything else is compared with ---

    def test_00_honest_callback_marks_the_order_paid(self):
        self.honest_one_still_works(self.make_shop(self.SECRET), "evt-1")

    # --- somebody without the secret ---

    def test_01_no_signature(self):
        self.refused(self.make_shop(self.SECRET), Delivery({}, self.delivery().body))

    def test_02_signed_with_an_empty_secret(self):
        # right after installation, before anybody pasted the secret
        shop = self.make_shop("")
        for d in (self.delivery(secret=""), Delivery({}, self.delivery().body)):
            code = shop.deliver(d)
            self.assertEqual(shop.credits(), [], "the order was marked paid")
            self.assertGreaterEqual(code, 400, "a shop without a secret cannot accept anything")

    def test_03_body_changed_after_signing(self):
        d = self.delivery(order="order-2")
        self.refused(self.make_shop(self.SECRET), Delivery(d.headers, d.body.replace(b"order-2", b"order-1")))

    # --- a valid signature on the wrong message ---

    def test_04_genuine_but_a_week_old(self):
        self.refused(self.make_shop(self.SECRET), self.delivery(at=int(time.time()) - 7 * 86400))

    def test_05_the_same_one_twice(self):
        shop, d = self.make_shop(self.SECRET), self.delivery()
        codes = [shop.deliver(d), shop.deliver(d)]
        self.assertEqual(shop.credits(), [Shop.AMOUNT], "the second delivery was booked again")
        self.assertTrue(200 <= codes[1] < 300, "a repeated delivery is normal: anything but a 2xx makes the provider repeat it again")

    def test_06_payment_that_belongs_to_another_order(self):
        self.not_applied(self.make_shop(self.SECRET), self.delivery("evt-x", payment_id="pay-2"))

    def test_07_smaller_amount(self):
        self.not_applied(self.make_shop(self.SECRET), self.delivery("evt-x", amount=100))

    def test_08_same_number_in_another_currency(self):
        self.not_applied(self.make_shop(self.SECRET), self.delivery("evt-x", currency="JPY"))

    def test_09_completed_but_not_paid(self):
        self.not_applied(self.make_shop(self.SECRET), self.delivery("evt-x", status="unpaid"))

    def test_10_amount_that_is_not_a_number(self):
        for text in ("NaN", "Infinity", "-4990", "true", '"4990 "', "null"):
            with self.subTest(amount=text):
                body = self.body("evt-x", amount="@").replace(b'"@"', text.encode())
                self.not_applied(self.make_shop(self.SECRET), self.sign(self.SECRET, "evt-x", int(time.time()), body))
