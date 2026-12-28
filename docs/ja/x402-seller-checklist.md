# x402 販売者向けチェックリスト：カタログに正しく載るために（JPYC / USDC）

[English README](../../README.md) · **日本語**

x402 で API を販売していても、**カタログ（CDP Bazaar、PayAI、GoPlausible、x402scan、402index など）に見つけてもらえなければ、エージェントからの購入は増えません**。カタログのクローラーは、あなたのエンドポイントに**支払いなし・入力なし**のリクエストを送り、返ってきた 402 だけを見て判断します。

このチェックリストは、その「最初の 402」を正しく返すためのものです。各項目は [`x402check`](https://github.com/pnelycrI/x402-conformance-check)（MIT、Python 標準ライブラリのみ）でそのまま確認できます。

---

## 1. 未払いリクエストに 402 を返す

- [ ] **入力なしの GET（または空の POST）に 402** を返す。400 や 404、405 を返すと、クローラーは「支払い不可」と記録します。
- [ ] 入力のバリデーションは、**入力が存在するときだけ**支払いの前に行う。入力がまったくない未払いリクエストは 402 へ通す。
  → 詳しい修正方法：[修正ガイド：課金は動いているのに 400 に見える](../fix-400-before-402.ja.md)
- [ ] ルートが POST のみの場合は、GET/HEAD でも同じ 402 を返すか、マニフェストに `method` を明記する。

## 2. 402 の形（x402 v2）

- [ ] `PAYMENT-REQUIRED` レスポンスヘッダーに、**base64 エンコードした JSON** を入れる（v2）。
- [ ] `x402Version: 2` を含める。
- [ ] `accepts[]` の各エントリに `scheme`、`network`、`asset`、`amount`、`payTo` がそろっている。
- [ ] `network` は **CAIP-2 形式**にする。`base` や `polygon` という v1 の別名は、v2 のクライアントやバリデーターでは通りません。

| チェーン | CAIP-2 |
|---|---|
| Base | `eip155:8453` |
| Polygon | `eip155:137` |
| Solana | `solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp` |

### JPYC と USDC の accepts 例

公開されている実例（[osd.x402jp.com](https://osd.x402jp.com/.well-known/x402.json) の EDINET エンドポイント、2026-12-28 時点）と同じ形です：

```json
"accepts": [
  { "scheme": "exact", "network": "eip155:8453",
    "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "amount": "5000",
    "payTo": "0x…", "extra": { "name": "USD Coin", "version": "2" } },
  { "scheme": "exact", "network": "eip155:137",
    "asset": "0xE7C3D8C9a439feDe00D2600032D5dB0Be71C3c29", "amount": "750000000000000000",
    "payTo": "0x…", "extra": { "name": "JPY Coin", "version": "1", "assetTransferMethod": "eip3009" } }
]
```

- [ ] **桁数（decimals）に注意。** USDC は 6 桁、JPYC は 18 桁です。0.005 USDC は `5000` ですが、0.75 JPYC は `750000000000000000` になります。JPYC に 6 桁で計算した値を入れると、価格が 10¹² 分の 1 になってしまいます。
- [ ] `extra.name` / `extra.version` は、トークンの EIP-712 ドメインと完全に一致させる（USDC は `"USD Coin"` / `"2"`、JPYC は `"JPY Coin"` / `"1"`）。一致しないと署名検証に失敗します。
- [ ] **USDC のエントリも併記する。** カタログやバリデーターの多くは USDC を前提にしています。JPYC だけの accepts は、Coinbase のバリデーターで拒否されることがあります（2026-12 時点の観測）。

## 3. Bazaar 拡張（エージェントが「呼び方」を知るための情報）

402 に `extensions.bazaar` を入れると、エージェントは価格だけでなく呼び出し方も分かります。

- [ ] `info.input` に `method` と、**実際に動く**入力例（`queryParams` / `pathParams` / `body`）を書く。
- [ ] **`schema` で `required` にしたキーは、すべて入力例に含める。** 1 つでも欠けていると、Coinbase のバリデーターはそのルートを `valid: false` とし、Bazaar に載りません（実際に、ある販売者の 181 ルートがこの理由で未掲載でした）。
- [ ] 入力例には**変わらない値**を使う。期限切れになる ID や銘柄コードを使うと、後日のクロールで 400 に戻ります。
- [ ] `info.output.example` を入れる。スキーマで必須にした出力フィールドもすべて含める。
- [ ] `schema` は JSON Schema 2020-12 で書く（`"$schema": "https://json-schema.org/draft/2020-12/schema"`）。

## 4. 説明文とテンプレート URL

- [ ] `resource.description` は **500 文字以内**にする。超えると Coinbase のバリデーターで拒否されます。
- [ ] **説明文には英語のキーワードも入れる。** 2026-12 の調査では、説明文のある CDP カタログ掲載の約 99.7% が英語でした。日本語だけの説明文は、英語で検索するエージェントにヒットしません。日本語と英語を併記するのが安全です（例：`Japanese listed company filings (EDINET) / 有価証券報告書…`）。
- [ ] テンプレート URL（`/company/:code`、`/{code}`）をそのまま掲載しない。`resource.url` には具体例（`/company/7203`）を入れ、パターンは `routeTemplate` に書く。

## 5. マニフェスト（`/.well-known/x402`）

- [ ] `/.well-known/x402` に、各リソースを**そのまま呼べる具体的な URL**で掲載する。
- [ ] POST ルートの場合は、メソッドと入力例が 402 の bazaar 拡張に入っていることを確認する。クローラーはボディなしで POST するためです。

## 6. 確認コマンド

```bash
# 1 つの URL
python3 x402check.py --url https://api.example.jp/v1/company/7203

# マニフェスト全体 + Coinbase バリデーターとの照合
python3 x402check.py --manifest https://api.example.jp/.well-known/x402 --cdp all

# OpenAPI に書いた入力例で再生（バリデーション先行型の API 向け）
python3 x402check.py --openapi https://api.example.jp/openapi.json

# カタログ上の自分の掲載だけをチェック（GoPlausible / PayAI / B402）
python3 x402check.py --discovery https://facilitator.goplausible.xyz/discovery/resources --payto 0xあなたのアドレス
python3 x402check.py --b402-payto 0xあなたのアドレス
```

`PASS` と表示され、`WARN bazaar:` の行がなければ、クローラーから見た状態は正常です。

## よくある失敗

| 症状 | 原因 | 対処 |
|---|---|---|
| カタログで「402 なし」と表示される | 入力なしのリクエストに 400 を返している | 第 1 章、[修正ガイド](../fix-400-before-402.ja.md) |
| 支払いはできるのに Bazaar に載らない | 入力例に必須パラメータが欠けている、または初回決済がまだ | 第 3 章。Bazaar への掲載には初回の決済も必要 |
| JPYC の価格が極端に安い | 18 桁ではなく 6 桁で計算している | 第 2 章 |
| 署名検証に失敗する | `extra.name` / `version` がトークンのドメインと違う | 第 2 章 |
| v2 クライアントが支払えない | `network: "polygon"` などの v1 の別名を使っている | CAIP-2（`eip155:137`）に変更 |

---

仕様への提案（未払い・入力なしのリクエストには 402 を返す）：[x402-foundation/x402#4940](https://github.com/x402-foundation/x402/pull/4940)

問題を見つけた場合や、ツールの判定がおかしい場合は [Issue](https://github.com/pnelycrI/x402-conformance-check/issues) でお知らせください。
