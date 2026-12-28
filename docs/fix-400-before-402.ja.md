# 修正ガイド：課金は動いているのに、カタログからは 400 に見える

[English](fix-400-before-402.md) · [简体中文](fix-400-before-402.zh-CN.md) · **日本語**

**症状。** `x402check --openapi` が `bare: 400, with example: 402` を表示する。または Coinbase のバリデーターが `returns_402: Endpoint returned HTTP 400 instead of 402` を返す。

**原因。** ルートが支払いチェックの前に入力をバリデーションしています。カタログのクローラーやバリデーター（CDP Bazaar、PayAI、402index、x402scan）は、入力なし・支払いなしのリクエストを送ります。その結果 400 を受け取り、価格を見ることができず、そのルートを「支払い不可」と判断します。

**目標。** 入力のない未払いリクエストには 402 を返すこと。入力があっても不正な場合は、支払いの*前に*引き続き 400 を返します。失敗が確定しているリクエストに誰かが支払ってしまうことを防ぐためです。

## 方法 A：マニフェストだけで対応（約 10 分）

`/.well-known/x402` に、各リソースを動作する入力付きで掲載します：

```json
{ "resources": ["https://api.example.com/v1/fx/rate?base_currency=EUR&quote_currency=USD"] }
```

クエリパラメータで入力を受け取る GET ルートに有効です。パステンプレートは具体的な例にしてください（`/{companyNumber}/profile` ではなく `/v1/company/00445790/profile`）。POST ルートには効果がありません。クローラーはボディなしで POST を送るためです。

## 方法 B：空の未払いプローブだけを支払いミドルウェアへ通す

リクエストが**未払いで、かつ入力が一切ない**場合に限り、バリデーションをスキップします。それ以外のリクエストは、これまで通り最初にバリデーションされます。

### Express

```js
const hasPayment = (req) => req.get("PAYMENT-SIGNATURE") || req.get("X-PAYMENT");
const isEmpty = (req) => !Object.keys(req.query).length && (!req.body || !Object.keys(req.body).length);

// 既存のバリデーターをラップする。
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

バリデーターは支払いミドルウェアの**前**に置いたままです。したがって、どの支払いフローでも、不正な入力のリクエストは verify や settle の前に拒否されます。

## 次に：バリデーターが再生できるサンプルを用意する

402 レスポンスの bazaar 拡張に、動作するサンプル入力を入れてください。バリデーターはそれを未払いのまま再送します。サンプルはバリデーションを通過して 402 に到達しさえすれば十分です：

```json
"extensions": { "bazaar": { "info": { "input": {
  "type": "http", "method": "POST", "bodyType": "json",
  "body": { "url": "https://example.com/", "checks": [{ "type": "status_equals", "value": 200 }] }
} } } }
```

値は変わらないものを使ってください。期限切れになる ID、トークン、銘柄コードを使うと、後日のクロールでそのルートが再び 400 になります。

## 確認

```bash
python3 x402check.py --openapi https://api.example.com/openapi.json   # 期待値：bare 402, with example 402
python3 x402check.py --manifest https://api.example.com/.well-known/x402 --cdp all
```

> **JPYC / Polygon をお使いの方へ：** バリデーターは主に USDC を前提にしています。JPYC だけの accepts エントリは CDP の Bazaar で拒否されることがあるため、USDC（Base など）のエントリを併記すると、カタログへの掲載とバリデーションの両方が通りやすくなります。

公開前の確認項目（JPYC の decimals、`extra.name`/`version`、Bazaar 拡張など）は [x402 販売者向けチェックリスト](ja/x402-seller-checklist.md) にまとめています。

このルールの仕様提案：[x402-foundation/x402#4940](https://github.com/x402-foundation/x402/pull/4940)。
