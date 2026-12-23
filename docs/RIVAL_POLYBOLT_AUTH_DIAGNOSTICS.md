# Verify access to the PolyBolt price feed

Open the private `.env` file beside `main.py` on the Discloud **RivaL** app. Keep the existing `POLYMARKET_CLOB_API_KEY`, `POLYMARKET_CLOB_API_SECRET` and `POLYMARKET_CLOB_API_PASSPHRASE` settings. Set `CHAINLINK_API_KEY` to the **Data Streams Username** from [Chainlink Data Streams](https://docs.chain.link/data-streams/sign-up). Keep the HMAC secret and Candlestick API key out of this configuration. Store credentials only on the host. Never paste them into logs, chat or GitHub.

The worker defaults to enabled. It sends the username in the first [PolyBolt authentication frame](https://docs.polymarket.com/api-reference/live-data/overview) and requests the Chainlink 60-second TWAP for each of BTC, ETH, SOL and XRP on one connection. Load the configuration by starting the updated bot. If a credential is missing or the username has an invalid UUID format, the price worker stays off and book-based research continues.

After the updated bot starts, run `/rival-tools status` and select **Runtime diagnostics**. Read **Polymarket oracle research** to check access.

- **credentials needed** indicates missing credentials or an incorrectly formatted username. Provider state identifies the setting to check.
- **feed access blocked** shows the rejection under Provider state. For `chainlink_key_required` (4010), verify the username on the host. For `provider_required` (4011), confirm the deployed filters specify Chainlink. For `chainlink_not_entitled` (4012), confirm access for that feed with the provider. Restart after correcting access.
- **Chainlink access denied (4012)** lists the affected assets. A refusal with a matching request ID leaves other approved feeds running. All four refusals or an unattributed refusal stop the worker.
- **not authenticated**: settings are present but no authenticated server acknowledgement has arrived; review the safe provider-state field
- **authenticated, awaiting subscription**: server accepted credentials but has not acknowledged `price.crypto.twap`
- **authenticated, awaiting fresh TWAP**: subscription acknowledged, but no currently fresh, source-verified Chainlink TWAP data has been received
- **LIVE verified oracle samples**: real source-aligned prices have been accepted within the eight-second freshness window. The status gives asset names, count, last accepted timestamp and connection attempts, **never raw credentials or sensitive values**

The bot logs one read-only worker-start event, source connection attempts, authenticated and subscribed acknowledgements, and the first real accepted batch. It does not log tick prices, auth frames or account details. Temporary `auth_unavailable` responses trigger bounded retries. Invalid credentials stop the worker.

After a main release, the read-only Discloud performance report includes `twap_assets_120s`. It counts distinct Polymarket assets with both source and receipt timestamps in the last two minutes. Zero means there were no recent stored samples. A disabled recorder can also cause this. A null value means the count was unavailable. Use the private live status for the stricter eight-second freshness check. A feed receipt alone cannot establish a new call.

Important: publicly accessible `gamma-api.polymarket.com` and `clob.polymarket.com/book` HTTP 200 responses are **not** evidence of authenticated PolyBolt access. `RivaL silent Polymarket research studied=N` is existing book-based research; oracle v2 needs a valid Chainlink source reference for each contract, as well as actual verification of exact settlement rules and future terminal receipts. Successful login cannot demonstrate a profitable model, calibrate it instantly, or approve trades.

If the source confirms valid samples but the experimental oracle ledger stays empty, inspect whether each market actually carries a verified price-to-beat, same-source settlement rule, nonstale book quote, sufficient volatility history and a valid remaining window. Do **not** weaken these checks to generate artificial observations.
