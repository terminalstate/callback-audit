# Ten callbacks that must not mark an order as paid

A shop trusts one message more than any other: "this order is paid". [Seven places a webhook dies](lost-callbacks.md) is about that message getting lost. This page is about the opposite. The message arrives, the order is marked paid, and nobody paid.

There are ten of them. Three can be sent by anybody who knows the address of your endpoint. The other seven carry a valid signature, because a signature tells you who sent the message and not what it is worth.

Each one is also a test. [`hostile.py`](../examples/ten-callbacks/hostile.py) has all ten, with real signatures, ready to point at your own handler.

## From somebody without your secret

### 1. No signature at all

The header is missing, and the code says "if the header is there, verify it". Or there are two branches, an old format and a new one, and only the new one checks. That was [CVE-2026-87978](https://nvd.nist.gov/vuln/detail/CVE-2026-87978) in Paymob for WooCommerce, fixed in 4.1.14.

A missing header is a failed check, not a reason to skip it.

### 2. Signed with an empty secret

The plugin is installed, the field for the webhook secret is still empty, and the endpoint is already public. An HMAC with an empty key is a perfectly valid HMAC that anybody can compute. The other version of the same hole is `if (secret) { verify() }`.

Both reached public code in 2026. In Super Payments for WooCommerce the key was empty by default ([CVE-2026-103329](https://nvd.nist.gov/vuln/detail/CVE-2026-103329), fixed in 1.43.1). In Payment Gateway of Stripe for WooCommerce the check was inside an "if the secret is not empty" ([CVE-2026-9832](https://nvd.nist.gov/vuln/detail/CVE-2026-9832), a secret is required since 5.0.9). I have met it in several other payment plugins.

The current Python libraries of Stripe, Adyen and Standard Webhooks all refuse an empty key. The hole is usually in the code around them. Without a secret the endpoint should answer 5xx and do nothing.

### 3. Changed after signing

The signature is there and it is wrong. This one should be impossible to miss, but the result of the check has to be used. In CorvusPay for WooCommerce it was computed, written to the debug log, and the order was completed either way ([CVE-2026-9027](https://nvd.nist.gov/vuln/detail/CVE-2026-9027), the check was added in 2.7.5).

There is a quieter mistake next to it. If you store the event id before you check the signature, a forged message with a guessed id makes you drop the real one as a duplicate. Check first, store second.

## From your provider, and still not a payment

### 4. Genuine, but a week old

Somebody found a copy of a real delivery in a log or a support ticket and sent it again. The signature is valid forever unless you look at the timestamp it covers. Stripe's libraries allow [five minutes](https://docs.stripe.com/webhooks).

Before you set a limit, check that your provider signs every retry again. Stripe does, and Standard Webhooks defines the timestamp as the time of the attempt. If yours signs once, a short limit refuses honest retries.

### 5. The same one twice

Not an attack at all. Stripe says an endpoint ["might occasionally receive the same event more than once"](https://docs.stripe.com/webhooks), and the two copies can arrive in the same second. A check that reads "already handled?" and writes the answer later lets both through. Let the database decide: a unique event id, inserted in the same transaction that books the money.

### 6. A payment for another order

The customer pays for a cheap order and the message names an expensive one. This works wherever the order number comes from a field the customer can influence: metadata, a reference, a parameter of the return page. Remember which payment you created for which order, and compare.

Mind providers that give every attempt a new id. If the first card was refused, the payment that succeeds has an id you have never seen. Tie it to the order by something you set yourself and the signature covers, and let a new attempt replace a failed one.

### 7. The right order, a smaller amount

Compare the amount with the order, not with zero. A mismatch is not always fraud. Carts get edited in a second tab while the payment page is open.

### 8. The right number in another currency

4990 yen is not 49.90 euros. If amounts are compared as bare integers, both are 4990.

### 9. Completed, but not paid

The event is called "completed" and the payment status inside says "unpaid". That is normal for bank debits and other slow methods, and Stripe's guide tells you to [check `payment_status`](https://docs.stripe.com/checkout/fulfillment) before handing anything over. Answer 2xx and wait for the event that says the money arrived.

### 10. An amount that is not a number

`if amount < order_total: refuse` looks safe. Every comparison with NaN is false, so NaN is not less than the total and the order is paid. Python's `json.loads` accepts a bare `NaN`, and both Python and JavaScript read `1e400` as infinity.

Check that the amount is an integer in minor units, then check that it is equal. "Not less than" is the wrong question.

## What to answer

| Callback | Change in your data | Answer |
|---|---|---|
| 1, 3, 4 | none, not even the event id | 4xx |
| 2 | none | 5xx, and an alert: the secret is missing |
| 5 | none, it is booked already | 2xx |
| 6, 7, 8, 10 | keep the message, do not mark the order paid, tell a person | 2xx once it is stored |
| 9 | none, wait | 2xx |

The fourth row is the one people get wrong. The message is authentic, so real money may have moved. Refusing it with a 4xx only brings the same message back, and answering 200 without keeping it loses the trace.

## Try them on your handler

```python
from hostile import Shop, TenCallbacks

class MyShop(Shop):
    def deliver(self, d):
        return client.post("/webhooks/pay", data=d.body, headers=d.headers).status_code

    def credits(self):
        return list(Payment.objects.filter(order="order-1").values_list("amount", flat=True))

class TestMyWebhook(TenCallbacks, TestCase):
    def make_shop(self, secret):
        ...  # store the secret, create order-1 for 49.90 EUR waiting for payment pay-1
        return MyShop()
```

Override `body()` to produce your provider's format. Set `sign = staticmethod(stripe)` for Stripe's header, or pass your own function. Never replace the check itself with a mock: then you test the mock.

After most of the ten, the test sends the honest callback as well. A handler that refuses everything fails too.

[`handler.py`](../examples/ten-callbacks/handler.py) is a small handler that passes. [`test_handler.py`](../examples/ten-callbacks/test_handler.py) breaks it in twelve ways, one missing check at a time, and prints which callback gets through.

## What the ten do not cover

- A test-mode event that reaches the live shop, and on platforms an event of another merchant.
- Fields outside the signature. In Adyen's standard webhooks the [HMAC covers eight fields](https://docs.adyen.com/development-resources/webhooks/secure-webhooks/verify-hmac-signatures), so anything else in the message is only a hint.
- The page the customer returns to. If opening it marks the order paid, none of the checks above ever run.
