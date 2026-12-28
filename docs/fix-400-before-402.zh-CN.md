# 修复：付费墙正常，但目录爬虫看到的是 400

[English](fix-400-before-402.md) · **简体中文** · [日本語](fix-400-before-402.ja.md)

**现象。** `x402check --openapi` 输出 `bare: 400, with example: 402`，或者 Coinbase 的验证器报告 `returns_402: Endpoint returned HTTP 400 instead of 402`。

**原因。** 你的路由在检查支付之前先校验了输入。目录爬虫和验证器（CDP Bazaar、PayAI、402index、x402scan）发送的是不带输入、也不带支付的请求。它们拿到的是 400，看不到价格，于是把这个路由当成"不可付费"。

**目标。** 不带输入的未付费请求应该拿到 402。带了输入但输入无效的请求，仍然要在付款*之前*返回 400，这样没有人会为一个注定失败的请求付钱。

## 方案 A：只改 manifest（约 10 分钟）

在 `/.well-known/x402` 中为每个资源列出一个可以正常工作的输入：

```json
{ "resources": ["https://api.example.com/v1/fx/rate?base_currency=EUR&quote_currency=USD"] }
```

这适用于通过查询参数传入输入的 GET 路由。路径模板需要写成具体示例（`/v1/company/00445790/profile`，而不是 `/{companyNumber}/profile`）。这个方案对 POST 路由无效，因为爬虫发送 POST 时不带请求体。

## 方案 B：让空的未付费探测请求直接到达支付中间件

只有当请求**既未付费、又没有任何输入**时才跳过校验。其他所有请求和以前一样，先校验。

### Express

```js
const hasPayment = (req) => req.get("PAYMENT-SIGNATURE") || req.get("X-PAYMENT");
const isEmpty = (req) => !Object.keys(req.query).length && (!req.body || !Object.keys(req.body).length);

// 包装你现有的校验器。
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

校验器依然放在支付中间件**之前**，因此在任何支付流程中，输入有误的请求都会在 verify 或 settle 之前被拒绝。

## 然后：给验证器一个可以重放的示例

在 402 响应的 bazaar 扩展里放入可用的示例输入。验证器会在不付费的情况下重放它，这个示例只需要通过校验并到达 402 即可：

```json
"extensions": { "bazaar": { "info": { "input": {
  "type": "http", "method": "POST", "bodyType": "json",
  "body": { "url": "https://example.com/", "checks": [{ "type": "status_equals", "value": 200 }] }
} } } }
```

请使用稳定的取值。会过期的 id、token 或交易对代码，会让这个路由在之后的某次爬取中重新变成 400。

## 验证

```bash
python3 x402check.py --openapi https://api.example.com/openapi.json   # 期望：bare 402, with example 402
python3 x402check.py --manifest https://api.example.com/.well-known/x402 --cdp all
```

> **BNB Chain / B402 卖家：** Coinbase 验证器不支持 eip155:56。请用 `python3 x402check.py --b402-payto 0x你的收款地址` 检查你在 B402 Bazaar 中的条目（描述、资产地址、live 402 是否与目录一致）。

该规则的规范提案：[x402-foundation/x402#4940](https://github.com/x402-foundation/x402/pull/4940)。
