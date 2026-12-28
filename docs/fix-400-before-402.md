# Fix: your paywall works, but catalogs see a 400

**English** · [简体中文](fix-400-before-402.zh-CN.md) · [日本語](fix-400-before-402.ja.md)

**Symptom.** `x402check --openapi` prints `bare: 400, with example: 402`, or Coinbase's validator says `returns_402: Endpoint returned HTTP 400 instead of 402`.

**Cause.** Your route validates input before the payment check. Catalog crawlers and validators (CDP Bazaar, PayAI, 402index, x402scan) send an unpaid request with no input. They get your 400, never see the price, and treat the route as not payable.

**Goal.** An unpaid request with no input gets the 402. Input that is present but invalid still gets a 400 *before* any payment, so nobody pays for a request that will fail.

## Option A: manifest only (10 minutes)

List each resource in `/.well-known/x402` with input that works:

```json
{ "resources": ["https://api.example.com/v1/fx/rate?base_currency=EUR&quote_currency=USD"] }
```

This works for GET routes with query input. Path templates need a concrete example (`/v1/company/00445790/profile`, not `/{companyNumber}/profile`). It does not help POST routes, because crawlers send them without a body.

## Option B: let the empty unpaid probe through to the payment middleware

Skip validation only when the request is unpaid **and** carries no input. Everything else is validated first, as before.

### Express

```js
const hasPayment = (req) => req.get("PAYMENT-SIGNATURE") || req.get("X-PAYMENT");
const isEmpty = (req) => !Object.keys(req.query).length && (!req.body || !Object.keys(req.body).length);

// Wrap the validator you already have.
const unlessEmptyProbe = (validate) => (req, res, next) =>
  !hasPayment(req) && isEmpty(req) ? next() : validate(req, res, next);

app.post("/v1/observe", express.json(), unlessEmptyProbe(validateBody), payment, handler);
```

### Hono / Cloudflare Workers

```ts
const unlessEmptyProbe = (validate: MiddlewareHandler): MiddlewareHandler => async (c, next) => {
  const paid = c.req.header("PAYMENT-SIGNATURE") || c.req.header("X-PAYMENT");
  const raw = c.req.method === "GET" ? "" : await c.req.raw.clone().text();
  const empty = !Object.keys(c.req.query()).length && (!raw || raw === "{}");
  return !paid && empty ? next() : validate(c, next);
};

app.post("/v1/observe", unlessEmptyProbe(validator("json", schema)), payment, handler);
```

The validator stays **in front of** the payment middleware, so a request with bad input is rejected before verify or settle in every payment flow.

## Then: give validators an example to replay

Put working example input in the 402's bazaar extension. Validators replay it unpaid, and it only has to pass validation and reach the 402:

```json
"extensions": { "bazaar": { "info": { "input": {
  "type": "http", "method": "POST", "bodyType": "json",
  "body": { "url": "https://example.com/", "checks": [{ "type": "status_equals", "value": 200 }] }
} } } }
```

Use stable values. An id, token or market symbol that expires will turn the route back into a 400 on a later crawl.

## Verify

```bash
python3 x402check.py --openapi https://api.example.com/openapi.json   # want: bare 402, with example 402
python3 x402check.py --manifest https://api.example.com/.well-known/x402 --cdp all
```

Spec proposal for this rule: [x402-foundation/x402#4940](https://github.com/x402-foundation/x402/pull/4940).
