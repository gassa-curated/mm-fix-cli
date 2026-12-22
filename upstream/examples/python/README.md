# FIX 4.4 example client (Python)

> **中文简介**：这是做市商通过 FIX 4.4 接入 Curated Exchange 的 Python 示例客户端，基于 QuickFIX。
> 它和正式使用时的做法一样：TLS 连接网关、用 API key 的 Ed25519 私钥签名 Logon（与 Binance 现货 FIX 相同）、
> 加载网关的数据字典 `FIX44-desk.xml`、下单 / 查询 / 改单 / 撤单、止损单、OCO、TP/SL、断线撤单，并把每条
> ExecutionReport 按字段名打印出来；`market_data.py` 在行情（MD）会话上订阅订单簿与逐笔成交。先请交易所运营为你的 API key 登记 SenderCompID 和来源 IP，
> 然后 `pip install -r requirements.txt`，复制 `config.example.ini` 为 `config.ini`，运行 `examples/` 下的脚本。
> 接口定义见 `docs/fix44-spec.html`（0.18）。0.18 起买卖双方的手续费都以 quote 代币支付（`CommCurrency (479)`）。0.17 起每个市场有市场 ID（market id，链上的 pair id，`0x` + 64 位
> 小写 hex），交易所发出的每条带 `Symbol` 的消息都带 `SecurityID (48)` = 市场 ID、`SecurityIDSource (22) = 8`；
> 示例按市场 ID 区分市场，`Symbol` 只用于显示。`[market] market_id` 可选：设置后请求也带 48 / 22（不设置时与 0.16
> 相同）；`examples/list_markets.py` 列出各市场的市场 ID。三种会话都连接同一个地址 `fix.testnet.curated.finance:39410`，
> 会话类型由 Logon 的 `TargetSubID (57)` 指明：下单 `OE`、行情 `MD`、回报抄送 `DC`（由 `[session] session_kind`
> 决定）；`TargetCompID` 一律为 `CURATED`。0.15 的 `fix-oe` / `fix-md` / `fix-dc` 地址已撤销。市场类型为自定义 tag
> `MarketType (21009)`（0 = 现货），取代 0.15 的 `SecurityType (167)`。TLS 使用固定的自签名证书
> `testnet-fix-gateway.crt`（与 0.15 相同，见下文 Access）。用 IP 连接时设置 `server_name`（见 Configure）。

A small, runnable FIX 4.4 client for market makers on Curated Exchange, built on
[QuickFIX](https://github.com/quickfix/quickfix) (the C++ engine, through its Python bindings). It does what a
production client does:

- connects over TLS 1.2+ and verifies the gateway's certificate (a pinned self-signed one on testnet);
- signs the Logon with your API key's Ed25519 key, exactly as spec 3.4 says (Binance's spot FIX format);
- connects every session kind (order entry OE, market data MD, drop copy DC) to the one endpoint and names the
  kind in the Logon's `TargetSubID` (57): `OE`, `MD` or `DC`, which is how the gateway tells the kinds apart
  (spec 3.1);
- validates every message against the gateway's data dictionary, `FIX44-desk.xml` (FIX 4.4 plus the custom tags
  21000-21049, among them `MarketType` (21009), and 1109, 1385, 1386);
- keeps heartbeats, sequence numbers (across restarts) and reconnects;
- sends limit (GTC / IOC / FOK / post-only), stop, stop-limit, market-if-touched, OCO and TP/SL orders, cancels,
  replaces, status and mass-status requests, mass cancels, asset-list requests;
- subscribes to market data (the aggregated order book and every trade) on the market data session and keeps a
  local copy of each book;
- prints every message as one readable line (ExecType, OrdStatus, ClOrdID, OrderID, LastQty, LastPx, CumQty,
  LeavesQty, AvgPx and the custom tags by name), and logs the raw messages (the Logon signature hidden);
- tells markets apart by their market id, `SecurityID` (48) (spec 4.1, rev 0.17): the gateway sends it, with
  `SecurityIDSource` (22) = 8, on every message that names a market; a line shows it next to the Symbol
  (`Symbol=btc_usdt (market 0xb67f…f121)`), and the local books are keyed by it. The Symbol is a readable label.

The interface itself is defined in [`docs/fix44-spec.html`](../../docs/fix44-spec.html) (rev 0.18); section
numbers below refer to it. `place_and_cancel.py`, `stop_and_oco.py`, `cross.py` and `listen.py` were run
against the testnet2 gateway (2026-12-07; see [Sample output](#sample-output)), and `place_and_cancel.py`,
`stop_and_oco.py` and `cross.py` against the testnet gateway (2026-12-08, all passed), both before rev 0.15
(TargetCompID `CURATED-MD` / `CURATED-DC` then); rev 0.16 (one endpoint, `TargetSubID` 57, `MarketType`
21009) and rev 0.17 (`SecurityID` 48, `examples/list_markets.py`, `[market] market_id`) have so far run only
against the local stand-in gateway. `market_data.py` has so far run only against the local stand-in
gateway (`tests/fake_gateway.py`); see [Market data](#market-data).

Upgrading from rev 0.17: the client needs no change. A buy's `Commission` (12) is now in the quote token, as a
sell's always was, and `CommCurrency` (479) says so; a buy also holds its fee in quote on top of the notional
(spec 4.1).

Upgrading from rev 0.16: nothing is required. Every message from the gateway that names a market now also
carries `SecurityID` (48) and `SecurityIDSource` (22) after `MarketType` (21009), inside each X entry too: a
client that cuts a repeating-group entry at a field it does not expect loses the entry's price and size (this
client's rev 0.16 parser did, and its `market_data.py` stopped at the first X from a rev 0.17 gateway; rev
0.17's takes 55, 21009, 48, 22 and 167 inside an entry). Sending 48 is optional.

## Files

| Path | |
|---|---|
| `curated_fix/session.py` | `FixSession`: one QuickFIX session of one kind (order entry, market data, drop copy); Logon signing in `toAdmin`, TLS, transcript, waiting for answers |
| `curated_fix/messages.py` | builders for every request the examples send, checked against the spec's rules |
| `curated_fix/book.py` | `Book`: a local order book kept from market data (W replaces it, X changes it) |
| `curated_fix/logon.py` | the Logon signature (spec 3.4) and key loading |
| `curated_fix/tls_bridge.py` | local TCP-to-TLS bridge (see [TLS](#tls)) |
| `curated_fix/report.py`, `dictionary.py` | readable lines, names from the dictionary |
| `curated_fix/config.py` | reads `config.ini`; the session kinds and their `TargetSubID` (57) |
| `examples/*.py` | the six example programs |
| `FIX44-desk.xml` | the gateway's data dictionary, a byte copy of mm_pool_desk `crates/fix-gateway/dictionary/FIX44-desk.xml` (unchanged since ec6cee0, rev 0.16; rev 0.17 needs no change: its `Instrument` component already has `SecurityID` (48) and `SecurityIDSource` (22), FIX 4.4's own, after `Symbol` and `MarketType` (21009)). A copy older than rev 0.16 rejects the gateway's messages |
| `config.example.ini` | settings template (testnet); no keys |
| `testnet-fix-gateway.crt` | the testnet gateway's self-signed certificate (public; pin it with `ca_file`) |
| `tests/` | unit tests and a local stand-in gateway |

## Install

Python 3.10 or later. The `quickfix` package on PyPI is source only: `pip` compiles QuickFIX, which takes 5-8
minutes and needs a C++ compiler and the Python headers.

Ubuntu / Debian:

```sh
sudo apt-get install -y build-essential python3-dev python3-venv
cd examples/python
python3 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
python -c "import quickfix, cryptography; print('ok')"
```

macOS:

```sh
xcode-select --install            # the compiler, once
brew install python@3.12          # or a python.org installer; both include the headers
cd examples/python
python3.12 -m venv .venv
. .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
python -c "import quickfix, cryptography; print('ok')"
```

No root for `python3-dev`? Unpack the headers locally and point the compiler at them:

```sh
mkdir -p ~/pydev && cd ~/pydev
apt-get download python3.12-dev libpython3.12-dev
for f in *.deb; do dpkg -x "$f" root; done
CPATH=~/pydev/root/usr/include:~/pydev/root/usr/include/python3.12 pip install -r requirements.txt
```

## Access

1. **API key.** FIX uses your market-maker API key (the same Ed25519 key as the JSON-RPC API; no separate key).
   `Username` (553) carries its public key in hex; the private key stays on your machine. The key file can be PEM
   (PKCS#8, e.g. `openssl genpkey -algorithm ed25519`), the 32-byte seed in hex, or base64 PKCS#8 DER.
   Keep it `chmod 600`.
2. **CompID and source address.** An exchange operator registers a SenderCompID for your API key and the
   addresses your sessions may connect from, then reloads the gateway (this logs every FIX session out, so it
   is done in a maintenance window). Send the operator your API key (public, hex) and your source IP: the
   address the gateway sees. Until then the gateway refuses the Logon with `unknown SenderCompID` or
   `address not allowed`.
3. **The gateway's certificate.** Both test environments use a self-signed certificate, which the client pins
   with `ca_file`. testnet's is in this directory, `testnet-fix-gateway.crt` (the default `ca_file`); for
   testnet2, get the file from the operator and put it next to `config.ini` as `fix-gateway-cert.pem`. Check
   the fingerprint:

   ```sh
   openssl x509 -in testnet-fix-gateway.crt -noout -fingerprint -sha256
   # testnet:  53:63:95:52:BC:61:2B:81:82:0C:FD:F7:66:80:96:87:E6:FA:A2:49:8B:EB:F0:68:37:0D:1E:64:14:6B:6E:61
   openssl x509 -in fix-gateway-cert.pem -noout -fingerprint -sha256
   # testnet2: 68:B2:A7:72:39:3B:BF:50:39:94:32:AE:BB:76:96:5B:CD:FE:18:14:B1:FD:E5:C3:DF:BE:BB:70:06:42:6B:DA
   ```

   testnet's certificate changed with spec rev 0.15 (the one before, `59:63:BB:6D...`, named only
   `fix.testnet.curated.finance`) and is unchanged in rev 0.16: it names `fix.testnet.curated.finance` (and the
   withdrawn `fix-oe`, `fix-md`, `fix-dc` names) and is valid until 2030-03-12.
4. **One connection per SenderCompID and session kind.** Every session kind connects to the same endpoint; the
   Logon's `TargetSubID` (57) names the kind (spec 3.1): `OE` order entry, `MD` market data, `DC` drop copy
   (uppercase). A Logon without it, or with another value, is refused (`TargetSubID (57) must be OE, MD or DC`).
   The TLS server name chooses nothing. The Logon's TargetCompID is `CURATED` on every kind, and the gateway's
   SenderCompID is `CURATED` too; a Logon to another TargetCompID (e.g. `CURATED-MD` from before rev 0.15) is
   refused (`TargetCompID must be CURATED`). A SenderCompID can have one session of each kind logged on at
   once, over the same host, each with its own sequence numbers. While a session is
   logged on, a second connection with the same SenderCompID and kind is refused (`already logged on`) and the
   first one goes on. A JSON-RPC login with the same
   API key takes the key's desk session over: the gateway then logs the FIX session out (`desk connection
   lost`). Use a second key if you need both at once.

### testnet

The test environment for market makers (AWS). The gateway takes every session kind (OE, MD, DC) at
`fix.testnet.curated.finance:39410`, behind a load balancer with the public addresses `34.210.66.56`,
`44.224.0.107` and `52.40.55.130`. Spec rev 0.15's per-kind names `fix-oe`, `fix-md` and
`fix-dc.testnet.curated.finance` are withdrawn (their DNS records are deleted); the client refuses them in
`config.ini`. TLS with the pinned self-signed certificate `testnet-fix-gateway.crt`.

- **By address.** The name resolves to the load balancer. To connect by address instead, keep the name as the
  server name, checked in the certificate: `host = 34.210.66.56` (or either other address) and
  `server_name = fix.testnet.curated.finance`; every kind connects the same way (see [Session kinds](#session-kinds)).
- **Registration.** The load balancer keeps your source address: the gateway sees your public IP. Send the
  operator your API key (public, hex) and that address; the operator registers the key's SenderCompID and
  address on the desk (`POST /admin/keys/{key_id}/fix`) and reloads the gateway. CompIDs are short names; the
  exchange's own test makers use `MM1` and `MM2`.
- **Tested.** On 2026-12-08 `place_and_cancel.py`, `stop_and_oco.py` and `cross.py` (MM1 and MM2) ran against
  this gateway, through its load balancer with `server_name = fix.testnet.curated.finance` and the pinned
  certificate, and all passed (exit code 0; the cross filled 0.02 @ 101).

### testnet2

A secondary environment on a private tailnet (and LAN), for the exchange's own testing. The gateway is at
`t2-k3s.codlet-spica.ts.net:39410` (TLS, self-signed certificate: get `fix-gateway-cert.pem` from the
operator). Over the tailnet the gateway sees your tailnet IP (`tailscale ip -4`): give the operator your API
key and that address. The operator registers the key's SenderCompID with your address and reloads the
gateway; then log on. In `config.ini`: `host = t2-k3s.codlet-spica.ts.net`, `ca_file = fix-gateway-cert.pem`,
`server_name` empty; every session kind connects there (the Logon's `TargetSubID` names the kind).

## Configure

```sh
cp config.example.ini config.ini
$EDITOR config.ini     # sender_comp_id, key_file
```

| Setting | |
|---|---|
| `[gateway] host`, `port` | the gateway, for every session kind. testnet: `fix.testnet.curated.finance` (or an address: `34.210.66.56`, `44.224.0.107`, `52.40.55.130`), port `39410`; testnet2: `t2-k3s.codlet-spica.ts.net` (tailnet) or `192.168.8.133` (LAN), port `39410`. The withdrawn `fix-oe.` / `fix-md.` / `fix-dc.` names are refused |
| `[gateway] server_name` | the TLS server name (SNI) sent and checked in the certificate; default `host`. Needed when `host` is an address: testnet `fix.testnet.curated.finance`. The gateway chooses nothing by it. (Rev 0.15's `host_md`, `server_name_md`, ... are withdrawn and refused) |
| `[gateway] ca_file` | the gateway's certificate or its CA (PEM); testnet: `testnet-fix-gateway.crt`; empty: the system trust store |
| `[gateway] tls` | `bridge` (default) or `quickfix` (see [TLS](#tls)) |
| `[session] sender_comp_id` | your registered CompID |
| `[session] session_kind` | `order_entry` (the default), `market_data` or `drop_copy`: the session kind, sent as the Logon's `TargetSubID` (57) = `OE`, `MD` or `DC`. `market_data.py` uses `market_data` whatever this says. The TargetCompID is `CURATED` on every kind (`target_comp_id`; leave it out: any other value is refused, `CURATED-MD` and `CURATED-DC` with what to set instead) |
| `[session] key_file` | your API key's private key |
| `[session] heartbeat` | HeartBtInt, 5-60 s |
| `[session] reset_seq_num` | `true` sends ResetSeqNumFlag (141) = Y on each Logon; normally `false`: sequence numbers continue (spec 3.1) |
| `[session] cancel_on_disconnect` | `true` sends CancelOnDisconnect (21000) = Y: every live order of the key is cancelled when the session ends (order entry only) |
| `[session] store_dir`, `log_dir` | QuickFIX's sequence numbers (keep them); raw message logs. One subdirectory and one log per session kind: `MM01` for order entry, `MM01-MD`, `MM01-DC` (before rev 0.15 `MM01-CURATED-MD`, `MM01-CURATED-DC`: see [Session kinds](#session-kinds)) |
| `[market] symbol` | default market, e.g. `btc_usdt`: its Symbol (55), a readable label |
| `[market] market_id` | optional: that market's market id, its `SecurityID` (48), `0x` and 64 hex digits (print it with `examples/list_markets.py`). When set, the examples' orders, cancels, replaces, mass status / cancel, AssetList and market data requests for `[market] symbol` also send 48 = it and `SecurityIDSource` (22) = 8, and the gateway refuses them if it is not that symbol's market (spec 4.1). Unset: requests name the market by Symbol only, as in rev 0.16 |

### Session kinds

Every session kind connects to `[gateway] host` and `port`, with the same TLS server name (`server_name`, else
`host`; none for an IP address). The kind is the Logon's header field `TargetSubID` (57), from
`[session] session_kind`:

| `session_kind` | `TargetSubID` (57) | Store and log | QuickFIX SessionQualifier |
|---|---|---|---|
| `order_entry` (default) | `OE` | `MM01` | none |
| `market_data` | `MD` | `MM01-MD` | `MD` |
| `drop_copy` | `DC` | `MM01-DC` | `DC` |

QuickFIX C++ (the Python `quickfix` package) has no `TargetSubID` session setting, so `FixSession` sets 57 itself
in `toAdmin` on each Logon, next to the signature (553, 95, 96); 57 is not part of the signed payload. Only
the Logon needs it (the gateway does not check 57 on later messages). The three sessions of one SenderCompID have the
same CompIDs (`MM01 -> CURATED`), so QuickFIX tells them apart by the SessionQualifier.

Every session prints its kind when it connects, e.g.
`[MM01-MD] connecting to 10.30.50.55:39410 (MD: TargetSubID=MD; TLS via bridge, server name fix.testnet.curated.finance; ...)`,
and its Logon line shows `TargetSubID=MD`. In code: `cfg.with_kind(config.MARKET_DATA)` is the same config for
the MD session; `cfg.target_sub_id` is the 57 it sends.

Upgrading from rev 0.15: set `host` (and `server_name`, if set) to `fix.testnet.curated.finance` and remove
`host_md`, `server_name_md` and the like (the client refuses them, and the withdrawn `fix-oe.` / `fix-md.` /
`fix-dc.` names, with what to set instead). The client's stores stay as they are.

Each kind keeps its sequence numbers in `store/<SenderCompID>` (OE), `store/<SenderCompID>-MD`,
`store/<SenderCompID>-DC`. Upgrading from a client before rev 0.15: the MD and DC stores start anew (their
QuickFIX session is now `<SenderCompID> -> CURATED` with the qualifier `MD` / `DC`), while the gateway's numbers
for them carry on. Run `market_data.py` (and any DC client) once with `reset_seq_num = true`, or expect
`MsgSeqNum too low` (see [Troubleshooting](#troubleshooting)). OE is not affected.

## Run the examples

Every script takes `--config` (default `config.ini`) and `--verbose` (also print Heartbeats), and prints a
transcript: `->` for what it sends, `<-` for what it receives, one line per message. Exit code 0 is success, 1 a
failed step or timeout, 2 a refused Logon. Prices and quantities must sit on the market's tick and lot and
meet its minimum notional; every order script first asks the gateway for the market's terms (AssetList) and
prints them. On testnet2, BTC/USDT has tick 0.01, lot 0.0001, minimum notional 1 USDT, and has traded around
100-126 USDT; on testnet the commands below ran as written on 2026-12-08. Pick prices from the current book.

### `list_markets.py`: the markets and their market ids

```sh
python examples/list_markets.py --config config.ini [btc_usdt] [--market-id 0x...]
```

Logs on to the drop copy session (read only; it can run next to an order entry session), sends an
AssetListRequest (35=x, FIX's SecurityListRequest) for every market (559 = 4), or one by Symbol and / or
market id (559 = 0), and prints one line per market: Symbol, MarketType, market id (`SecurityID` 48, in full),
tick, lot, minimum notional and fees. Copy a market id to `[market] market_id` to have the other examples send
it. Exit code 1 when no market is found (`SecurityRequestResult` 560 = 2, as for a market id of another
symbol's market). From the stand-in gateway:

```
=== AssetList: every market
    symbol       type  market id (SecurityID 48)                                           tick, lot, min notional, fees
    btc_usdt        0  0xb67f7bc6d58d94ae2d3b11dc7adf52f8fc969ef59ca3a3aff04d57190041f121  tick 0.01, lot 0.0001, min notional 1 USDT, maker 0 / taker 10 bps
    eth_usdt        0  0x19a0da3499dc116b1a0b5f6162efe340d7bff345ba9086d756f3d0b1809500b9  tick 0.01, lot 0.001, min notional 1 USDT, maker 0 / taker 10 bps
```

### `place_and_cancel.py`: the order life cycle

```sh
python examples/place_and_cancel.py --config config.ini --side buy --qty 0.02 --price 90
```

Logon, AssetList, a GTC limit order (it must not cross, so it rests), OrderStatusRequest, a cancel/replace (one
tick further from the market and one lot more, or `--new-price` / `--new-qty`), a cancel, an
OrderMassStatusRequest, Logout. `--post-only` sends it with ExecInst 6. A refused order prints its
OrdRejReason and Text and exits 1. The output is under [Sample output](#sample-output).

### `cross.py`: a trade between two market makers

```sh
python examples/cross.py --maker-config mm1.ini --taker-config mm2.ini --maker-side sell --qty 0.02 --price 101
```

Two sessions (two API keys; the exchange rejects trading with yourself). The maker rests a post-only order at
`--price`; the taker sends an IOC (or `--fok`) order for the same quantity at the same price. Both sides print
their fills, then the maker cancels what is left:

```
    taker fill: LastQty 0.02 @ LastPx 101 (taker), Commission 0.00404 USDT; CumQty 0.02, LeavesQty 0, AvgPx 101, OrdStatus 2
    taker order over: OrdStatus 2, CumQty 0.02
    maker fill: LastQty 0.02 @ LastPx 101 (maker), Commission 0.00202 USDT; CumQty 0.02, LeavesQty 0, AvgPx 101, OrdStatus 2
```

The maker's price must not cross anything already on the book, or the post-only order is rejected. If better
orders than the maker's are on the book, the taker fills against them first. This trades real (testnet) funds
and the trades settle on chain.

### `stop_and_oco.py`: stops, OCO and TP/SL

```sh
python examples/stop_and_oco.py --config config.ini --qty 0.02 --ref-price 100 [--offset 10]
```

Places orders `--offset` percent away from `--ref-price` (a price near the market), so nothing triggers, and
cancels each one:

1. a stop-limit sell (40=4, StopPx below the market; TriggerPriceDirection inferred `D`), its StopPx replaced,
   then cancelled; reports show WorkingIndicator (636) = N (not triggered);
2. a market-if-touched buy (40=J; direction inferred `D`);
3. an OCO sell (NewOrderList, ContingencyType 1385 = 1): take-profit stop-limit above, stop-loss stop-market
   below; ListStatus 429=4, each leg with SiblingOrderID (21015) and GroupID (21016); then the pair cancelled
   with one OrderCancelRequest whose OrigClOrdID is the ListID (ListStatus 429=5);
4. a limit buy with TP/SL templates (21020-21027): the exchange places the TP/SL children only when it fills.

Stop orders lock funds from acceptance (spec 4.11): the sells lock `--qty` of the base token. If a step fails,
the script cancels what it placed before logging out.

### `listen.py`: watch the account

```sh
python examples/listen.py --config config.ini [--cancel-on-disconnect] [--duration 600] [--drop-after 20]
```

Stays logged on and prints every report until Ctrl-C (or `--duration` seconds). After every Logon, including
QuickFIX's automatic reconnects, it sends an OrderMassStatusRequest and lists the live orders. After a
reconnect the gateway also sends the ExecutionReports the session missed (it continues from the last one it
reported), but it does not resend FIX messages (a ResendRequest gets a GapFill), and a SenderCompID's first
Logon, or a gap the exchange has pruned, starts at the latest report: the mass status is how a client knows
where it stands (spec 3.1). `--cancel-on-disconnect` logs on with 21000=Y: when the session ends, every live
order of the API key is cancelled, including orders placed in earlier sessions. `--drop-after N` aborts the
TCP connection after N seconds without a Logout, to see the exchange cancel the orders (spec 4.7) and
QuickFIX reconnect.

## Market data

Market data comes on its own session (spec 3.1, 4.9), the MD session: the same SenderCompID and API key and
TargetCompID `CURATED`, at the same host and port, its Logon with `TargetSubID` (57) = `MD`. It is public data,
so any registered key can log on to it, next to its order entry session (one connection per SenderCompID and
kind). The MD session takes only MarketDataRequest (V); a V on the OE session, or an order on the MD session,
gets a BusinessMessageReject with 380 = 3 (`V is not taken on OE sessions; use MD`): a V refused that way means
the session logged on with another `TargetSubID`. Each kind has its own sequence numbers: the client keeps the
MD session's in `store/<SenderCompID>-MD` and logs it to `logs/<SenderCompID>-MD.messages.log`.

No extra configuration: `market_data.py` reads the same `config.ini` and logs on as MD itself
(see [Session kinds](#session-kinds); in your own code: `cfg.with_kind("market_data")`, or
`session_kind = market_data` in a config file of its own).

Every W, and every entry of an X, names its market by `Symbol` (55) and, right after it, `MarketType` (21009,
the desk's market type number: `0` = spot, the only one so far; spec 4.1), `SecurityID` (48, the market id)
and `SecurityIDSource` (22) = 8. The transcript shows the market id, shortened, after the Symbol
(`btc_usdt (market 0xb67f…f121)`), shows `MarketType=0` on a W and leaves it out of X entries while it is `0`.
A V may carry 21009 after each `Symbol` (absent = 0); a value with no market for that symbol gets a
MarketDataRequestReject with `Text` `no market btc_usdt with MarketType 1`. A V entry may also carry 48 (and
22 = 8) after its `Symbol`, which it still needs (the group starts with it); the gateway refuses an entry whose
48 is not that Symbol's market (`SecurityID 0x… is not btc_usdt with MarketType 0`), no market's
(`no market with SecurityID 0x…`), or whose 22 is not 8 (`SecurityIDSource (22) must be 8`), all with
MDReqRejReason 0.

### `market_data.py`: order books and trades

```sh
python examples/market_data.py --config config.ini [btc_usdt eth_usdt ...] [--depth 10] [--top 5] \
    [--types bid,offer,trade] [--seconds 60] [--snapshot]
```

Logs on to the market data session and subscribes (SubscriptionRequestType 263 = 1) to the symbols given
(default: `[market] symbol`), all in one subscription:

- `--depth`: MarketDepth (264), `0` for 500 levels (the most), `1` for the best bid and offer, `N` for the top N;
- `--types`: MDEntryType (269), any of `bid`, `offer`, `trade`. The session statistics (4 / 7 / 8 / B) are not
  provided: the builder refuses them before the Logon;
- `--top`: how many levels of each side to print.

The gateway answers with a snapshot (W) per symbol, then an incremental refresh (X) for every change of the
subscribed levels and one for every trade. The script keeps a local book per market, keyed by its market id
(`SecurityID` 48; `curated_fix.book.Book`), and sends `[market] market_id`, when set, in the entry of
`[market] symbol`. It prints each book's top levels after every W and X, with the book's BookSeq (21032, the match engine's book sequence
number), and every trade: price, size, the aggressor (AggressorSide 21001) and TradeID (21031). Within an X the
Deletes come first; when a level leaves the top N the gateway deletes it and adds the one coming in.

- **A later W for the same subscription replaces the book**: the gateway reloaded the market's book (a gap in its
  own feed). `Book` throws the old levels away.
- **A W with no bids or offers**: the market's book is empty or not available; a full W follows when it is back.
- **A refused request** prints MarketDataRequestReject (Y) with its MDReqRejReason (281, spec A.7: `0` unknown
  symbol, `1` MDReqID in use, `2` 20 live subscriptions already, `5` depth over 500, `8` an entry type not
  provided), or a BusinessMessageReject (j) with 380 = 3 (not a market data session) or 380 = 4 (the gateway's
  market data is not ready yet), and exits 1.
- **Reconnects**: a subscription ends with its session, and market data is not resent. After every Logon,
  including QuickFIX's automatic reconnects, the script subscribes again (a new MDReqID) and starts each book
  from its W.

On Ctrl-C or after `--seconds` it unsubscribes (263 = 2; the gateway answers nothing) and logs out.
`--snapshot` sends 263 = 0 instead: one W per symbol, printed, then Logout.

Sample output, **from the local stand-in gateway** (`tests/fake_gateway.py`, which plays a fixed script), not
yet from testnet; MDReqIDs shortened and long lines cut (`...`):

```
$ python examples/market_data.py --config config.ini --depth 3 --top 3 --seconds 2
21:58:16.673 [MM01-MD] logged on as MM01 (MD session; API key 13617ac6...; local clock - gateway SendingTime: +18 ms incl. latency)

=== MarketDataRequest: subscribe (263 = 1) btc_usdt, depth 3, types bid,offer,trade
21:58:16.676 [MM01-MD] -> MarketDataRequest (V)  MDReqID=01a257aa-1f64... SubscriptionRequestType=1 (SNAPSHOT_AND_UPDATES) MarketDepth=3 MDUpdateType=1 (INCREMENTAL_REFRESH) AggregatedBook=Y (YES) NoRelatedSym=1 Symbol=btc_usdt ...
21:58:16.677 [MM01-MD] <- MarketDataSnapshotFullRefresh (W)  MDReqID=01a257aa-1f64... Symbol=btc_usdt (market 0xb67f…f121) MarketType=0 BookSeq=841 NoMDEntries=7 [BID 64999.5 x 0.42] [BID 64999 x 1.2] [BID 64998.5 x 0.8] [OFFER 65000.25 x 0.13] ...
    btc_usdt (market 0xb67f…f121) snapshot (W), BookSeq 841
            bid size            bid | offer          offer size
                0.42        64999.5 | 65000.25       0.13
                 1.2          64999 | 65000.5        0.7
                 0.8        64998.5 | 65001          1.1
    btc_usdt (market 0xb67f…f121) last trade: 0.004 @ 65000, aggressor buyer, TradeID 7351-1-0
21:58:16.839 [MM01-MD] <- MarketDataIncrementalRefresh (X)  MDReqID=01a257aa-1f64... NoMDEntries=1 [CHANGE BID btc_usdt (market 0xb67f…f121) 64999.5 x 0.38 BookSeq=842]
    btc_usdt (market 0xb67f…f121) change (X), BookSeq 842
            bid size            bid | offer          offer size
                0.38        64999.5 | 65000.25       0.13
                 1.2          64999 | 65000.5        0.7
                 0.8        64998.5 | 65001          1.1
21:58:17.006 [MM01-MD] <- MarketDataIncrementalRefresh (X)  MDReqID=01a257aa-1f64... NoMDEntries=1 [NEW TRADE btc_usdt (market 0xb67f…f121) 65000.25 x 0.13 AggressorSide=1 (BUY) TradeID=7351-2-0 TickDirection=0 (PLUS_TICK) at 20261201 08:00:01.000]
    btc_usdt (market 0xb67f…f121) trade: 0.13 @ 65000.25, aggressor buyer, TradeID 7351-2-0
21:58:17.140 [MM01-MD] <- MarketDataIncrementalRefresh (X)  MDReqID=01a257aa-1f64... NoMDEntries=2 [DELETE OFFER btc_usdt (market 0xb67f…f121) 65000.25 BookSeq=843] [NEW OFFER btc_usdt (market 0xb67f…f121) 65002 x 3 BookSeq=843]
    btc_usdt (market 0xb67f…f121) change (X), BookSeq 843
            bid size            bid | offer          offer size
                0.38        64999.5 | 65000.5        0.7
                 1.2          64999 | 65001          1.1
                 0.8        64998.5 | 65002          3
21:58:17.290 [MM01-MD] <- MarketDataIncrementalRefresh (X)  MDReqID=01a257aa-1f64... NoMDEntries=2 [DELETE BID btc_usdt (market 0xb67f…f121) 64998.5 BookSeq=844] [NEW BID btc_usdt (market 0xb67f…f121) 64999.75 x 0.1 BookSeq=844]
    btc_usdt (market 0xb67f…f121) change (X), BookSeq 844
            bid size            bid | offer          offer size
                 0.1       64999.75 | 65000.5        0.7
                0.38        64999.5 | 65001          1.1
                 1.2          64999 | 65002          3
21:58:17.448 [MM01-MD] <- MarketDataSnapshotFullRefresh (W)  MDReqID=01a257aa-1f64... Symbol=btc_usdt (market 0xb67f…f121) MarketType=0 BookSeq=849 NoMDEntries=7 [BID 64999.6 x 0.5] [BID 64999.5 x 0.38] [BID 64999 x 1.2] ...
    btc_usdt (market 0xb67f…f121) snapshot (W) again: the book is replaced, BookSeq 849
            bid size            bid | offer          offer size
                 0.5        64999.6 | 65000.5        0.9
                0.38        64999.5 | 65001          1.1
                 1.2          64999 | 65002          3
21:58:17.599 [MM01-MD] <- MarketDataSnapshotFullRefresh (W)  MDReqID=01a257aa-1f64... Symbol=btc_usdt (market 0xb67f…f121) MarketType=0 NoMDEntries=1 (no bids or offers) [TRADE 65000.25 x 0.13 AggressorSide=1 (BUY) TradeID=7351-2-0 ...]
    btc_usdt (market 0xb67f…f121) snapshot (W) again: the book is replaced
      no bids or offers: the book is empty or not available (a full W follows when it is back)
21:58:17.747 [MM01-MD] <- MarketDataSnapshotFullRefresh (W)  MDReqID=01a257aa-1f64... Symbol=btc_usdt (market 0xb67f…f121) MarketType=0 BookSeq=850 NoMDEntries=7 [BID 64999.6 x 0.5] [BID 64999.5 x 0.38] [BID 64999 x 1.2] ...
    btc_usdt (market 0xb67f…f121) snapshot (W) again: the book is replaced, BookSeq 850
            bid size            bid | offer          offer size
                 0.5        64999.6 | 65000.5        0.9
                0.38        64999.5 | 65001          1.1
                 1.2          64999 | 65002          3

=== MarketDataRequest: unsubscribe (263 = 2)
21:58:18.751 [MM01-MD] -> MarketDataRequest (V)  MDReqID=01a257aa-1f64... SubscriptionRequestType=2 (DISABLE_PREVIOUS_SNAPSHOT) MarketDepth=3 ...

=== Logout
21:58:19.719 [MM01-MD] -> Logout (5)
21:58:19.721 [MM01-MD] <- Logout (5)
21:58:19.721 [MM01-MD] logged out
```

A refused request (stand-in gateway too; `xyz_usdt` is not a market, exit code 1):

```
$ python examples/market_data.py --config config.ini xyz_usdt
    request refused: MDReqRejReason 0 (UNKNOWN_SYMBOL), Text 'unknown symbol xyz_usdt'
```

In your own code:

```python
from curated_fix import config, messages as m
from curated_fix.book import Book
from curated_fix.session import FixSession

cfg = config.load("config.ini").with_kind(config.MARKET_DATA)
with FixSession(cfg) as s:
    sub = s.send(m.market_data_request(["btc_usdt"], depth=10, entry_types=["bid", "offer", "trade"]))
    book, pos = Book("btc_usdt", depth=10, market_id=cfg.market_id), 0   # no market id: taken from the first W
    for _ in range(100):
        batch, pos = s.receive(pos, timeout=1.0)              # every message, in order
        for msg in batch:
            if msg.msg_type in ("W", "X") and msg[262] == sub.get(262):
                for trade in book.apply(msg):                 # W replaces the book, X changes it
                    print(trade.price, trade.size, trade.aggressor, trade.trade_id)
                print(book.best_bid, book.best_offer, book.book_seq)
    s.send(m.market_data_unsubscribe(sub))
```

`market_data_request` refuses what the gateway would refuse: a depth over 500, entry types other than bid,
offer and trade, a repeated symbol or entry type; pass `live=` (the MDReqIDs of the session's live
subscriptions) to also refuse a reused MDReqID or a 21st subscription; `market_ids={"btc_usdt": "0x..."}` also
sends SecurityID (48) and 22 = 8 in those entries. MDUpdateType 265 = 1 and AggregatedBook
266 = Y are always sent: they are the only values the gateway takes.

## Sample output

From testnet2 on 2026-12-07 (gateway mm_pool_desk 24aa675), run on the LAN with the commands above. OrderIDs are shortened and long lines cut (`...`); the Logon signature is never printed.

`place_and_cancel.py` (MM1):

```
$ python examples/place_and_cancel.py --config config.ini --side buy --qty 0.02 --price 90
09:36:13.541 [MM1] tls: TLS TLSv1.3 TLS_AES_256_GCM_SHA384 to 192.168.8.133:39410 from 192.168.8.133; certificate sha256 68b2a772393bbf50...
09:36:13.689 [MM1] logged on as MM1 (API key 24ec0dd4...; local clock - gateway SendingTime: +7 ms incl. latency)

=== AssetList for btc_usdt

=== NewOrderSingle: limit buy 0.02 btc_usdt @ 90
09:36:13.692 [MM1] -> NewOrderSingle (D)  ClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf OrderQty=0.02 OrdType=2 (LIMIT) Price=90 Side=1 (BUY) Symbol=btc_usdt TimeInForce=1 (GOOD_TILL_CANCEL) Transa ...
09:36:13.718 [MM1] <- ExecutionReport (8)  ExecType=A (PENDING_NEW) OrdStatus=A (PENDING_NEW) ClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf OrderID=0xdc2c7c90... Symbol=btc_usdt Side=1 (BUY) OrdTyp ...
09:36:13.750 [MM1] <- ExecutionReport (8)  ExecType=0 (NEW) OrdStatus=0 (NEW) ClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf OrderID=0xdc2c7c90... Symbol=btc_usdt Side=1 (BUY) OrdType=2 (LIMIT) Orde ...
    accepted: OrderID 0xdc2c7c90..., OrdStatus 0

=== OrderStatusRequest
09:36:13.757 [MM1] <- ExecutionReport (8)  ExecType=I (ORDER_STATUS) OrdStatus=0 (NEW) ClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf OrderID=0xdc2c7c90... Symbol=btc_usdt Side=1 (BUY) OrdType=2 (LI ...

=== OrderCancelReplaceRequest
09:36:13.758 [MM1] -> OrderCancelReplaceRequest (G)  ClOrdID=01a24fdc-65bd-70bd-bee7-adbd2966bb4a OrderQty=0.0201 OrdType=2 (LIMIT) OrigClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf Price=89.99 Sid ...
09:36:13.814 [MM1] <- ExecutionReport (8)  ExecType=5 (REPLACED) OrdStatus=0 (NEW) ClOrdID=01a24fdc-65bd-70bd-bee7-adbd2966bb4a OrigClOrdID=01a24fdc-657c-7892-af4f-abd62a5bcfbf OrderID=0xdc2c7c90. ...
    replaced: Price 89.99, OrderQty 0.0201, same OrderID: True

=== OrderCancelRequest
09:36:13.814 [MM1] -> OrderCancelRequest (F)  ClOrdID=01a24fdc-65f6-7d16-9071-efcfd2389aa8 OrigClOrdID=01a24fdc-65bd-70bd-bee7-adbd2966bb4a Side=1 (BUY) Symbol=btc_usdt TransactTime=20261207-09:36 ...
09:36:13.872 [MM1] <- ExecutionReport (8)  ExecType=4 (CANCELED) OrdStatus=4 (CANCELED) ClOrdID=01a24fdc-65f6-7d16-9071-efcfd2389aa8 OrigClOrdID=01a24fdc-65bd-70bd-bee7-adbd2966bb4a OrderID=0xdc2c ...
    cancelled: OrdStatus 4, CloseReason cancel_intent

=== OrderMassStatusRequest: live orders now
09:36:13.878 [MM1] <- ExecutionReport (8)  ExecType=I (ORDER_STATUS) OrdStatus=8 (REJECTED) ClOrdID=NONE OrderID=NONE Symbol=btc_usdt Side=1 (BUY) OrderQty=0 TimeInForce=1 (GOOD_TILL_CANCEL) CumQt ...
    0 live order(s) on btc_usdt

=== Logout
```

A refused order: notional below the minimum:

```
$ python examples/place_and_cancel.py --config config.ini --side buy --qty 0.0001 --price 90
=== NewOrderSingle: limit buy 0.0001 btc_usdt @ 90
    rejected: OrdRejReason 13, Text 'invalid_terms: notional of 10000 at 9000 is below the minimum 1000000'
```

A refused Logon: an address that is not registered:

```
$ python examples/place_and_cancel.py --config refused.ini ...   # host = an address not on MM1's list
09:37:15.505 [MM1] tls: TLS TLSv1.3 TLS_AES_256_GCM_SHA384 to 100.91.110.40:39410 from 100.91.110.40; certificate sha256 68b2a772393bbf50...

LOGON REFUSED: the gateway answered the Logon with a Logout: 'address not allowed'; ask the operator to register your source address 100.91.110.40 for this SenderCompID
```

`cross.py` (maker MM2, taker MM1; the trade settled on chain). This run is from before rev 0.18, when a buy paid
its fee in base; the same buy now shows `Commission 0.00404 USDT`:

```
$ python examples/cross.py --maker-config mm2.ini --taker-config config.ini --maker-side sell --qty 0.02 --price 101
09:36:18.970 [maker] logged on as MM2 (API key 0abd9de2...; local clock - gateway SendingTime: +6 ms incl. latency)
09:36:19.036 [taker] logged on as MM1 (API key 24ec0dd4...; local clock - gateway SendingTime: +1 ms incl. latency)

=== AssetList for btc_usdt

=== maker: post-only sell 0.02 @ 101
    resting: OrderID 0x0f93596a...

=== taker: IOC buy 0.02 @ 101
    taker fill: LastQty 0.02 @ LastPx 101 (taker), Commission 0.00004 BTC; CumQty 0.02, LeavesQty 0, AvgPx 101, OrdStatus 2
    taker order over: OrdStatus 2, CumQty 0.02

=== maker: its side of the trade
    maker fill: LastQty 0.02 @ LastPx 101 (maker), Commission 0.00202 USDT; CumQty 0.02, LeavesQty 0, AvgPx 101, OrdStatus 2

=== Logout
```

`stop_and_oco.py` (MM1):

```
$ python examples/stop_and_oco.py --config config.ini --qty 0.02 --ref-price 101
=== AssetList for btc_usdt

=== 1. stop-limit sell 0.02: trigger 90.90, limit 89.99
    stop-limit accepted: OrderID 0x64af20b5..., WorkingIndicator N (N = not triggered), TriggerPriceDirection D

===    replace its StopPx 90.90 -> 80.80
    replaced: StopPx 80.8
    stop-limit: cancelled (CloseReason cancel_intent)

=== 2. market-if-touched buy 0.02: trigger 90.90
    MIT accepted: OrderID 0x46176682..., WorkingIndicator N (N = not triggered), TriggerPriceDirection D
    MIT: cancelled (CloseReason cancel_intent)

=== 3. OCO sell 0.02: take-profit stop-limit at 111.10, stop-loss stop-market at 90.90
09:36:23.612 [MM1] <- ListStatus (N)  ListID=01a24fdc-8c30-7087-8aa0-165e04d8dcbf ContingencyType=1 (ONE_CANCELS_THE_OTHER) GroupID=0x8e6ce6b3... ListStatusType=4 (EXEC_STARTED) ListOrderStatus=3  ...
    leg 01a24fdc-8c30-706a-9f92-d025217e510f: OrderID 0x8e6ce6b3..., StopPx 111.1, 1109 U, SiblingOrderID 0xb57004c8..., GroupID 0x8e6ce6b3...
    leg 01a24fdc-8c30-7907-a698-d49807161e6d: OrderID 0xb57004c8..., StopPx 90.9, 1109 D, SiblingOrderID 0x8e6ce6b3..., GroupID 0x8e6ce6b3...

===    cancel the pair through its ListID (OrderCancelRequest, OrigClOrdID = ListID)
09:36:23.693 [MM1] <- ListStatus (N)  ListID=01a24fdc-8c30-7087-8aa0-165e04d8dcbf ContingencyType=1 (ONE_CANCELS_THE_OTHER) GroupID=0x8e6ce6b3... ListStatusType=5 (ALL_DONE) ListOrderStatus=6 (ALL ...
    2 leg(s) cancelled; ListOrderStatus 6 (6 = all done)

=== 4. limit buy 0.02 @ 90.90 with TP (stop-market at 111.10) and SL (stop-limit at 80.80)
    limit with TP/SL accepted: OrderID 0xce9f0ee4...
    limit with TP/SL: cancelled (CloseReason cancel_intent)

=== Logout
```

`listen.py` (MM1, two orders resting from an earlier session):

```
$ python examples/listen.py --config config.ini --cancel-on-disconnect --duration 45 --drop-after 20
09:36:28.880 [MM1] connecting to 192.168.8.133:39410 (TLS via bridge; CancelOnDisconnect=Y, HeartBtInt=30s; store store/MM1)
09:36:28.883 [MM1] -> Logon (A)  EncryptMethod=0 HeartBtInt=30 CancelOnDisconnect=Y
09:36:28.901 [MM1] logged on as MM1 (API key 24ec0dd4...; local clock - gateway SendingTime: +5 ms incl. latency)

09:36:28.912 [MM1] reconciled: 2 live order(s)
09:36:28.912 [MM1]    01a24fdc-96b4-73a4-9459-94924934c090 btc_usdt side 1 type 2 0.02 @ 85 OrdStatus 0 Leaves 0.02
09:36:28.913 [MM1]    01a24fdc-96e8-7f9c-908e-6e11824a830f btc_usdt side 2 type 4 0.02 @ 79.5 OrdStatus 0 Leaves 0.02
09:36:48.909 [MM1] dropping the TCP connection without a Logout
09:36:48.930 [MM1] tls: connection to 192.168.8.133:39410 dropped (TCP reset, no Logout)
09:36:48.930 [MM1] logged out; reconnecting every 5s
09:36:53.793 [MM1] -> Logon (A)  EncryptMethod=0 HeartBtInt=30 CancelOnDisconnect=Y
09:36:53.891 [MM1] logged on as MM1 (API key 24ec0dd4...; local clock - gateway SendingTime: +2 ms incl. latency)
09:36:53.896 [MM1] <- ExecutionReport (8)  ExecType=4 (CANCELED) OrdStatus=4 (CANCELED) ClOrdID=01a24fdc-96b4-73a4-9459-94924934c090 OrderID=0xeccc88ae... Symbol=btc_usdt Side=1 (BUY) OrdType=2 (L ...
09:36:53.898 [MM1] <- ExecutionReport (8)  ExecType=4 (CANCELED) OrdStatus=4 (CANCELED) ClOrdID=01a24fdc-96e8-7f9c-908e-6e11824a830f OrderID=0x0929100c... Symbol=btc_usdt Side=2 (SELL) OrdType=4 ( ...
09:36:53.901 [MM1] reconciled: 0 live order(s)

09:37:13.978 [MM1] logged out
```

## Using it in your own code

```python
from curated_fix import config, messages as m
from curated_fix.session import FixSession

cfg = config.load("config.ini")
with FixSession(cfg) as s:                                   # connects, signs the Logon, waits for it
    order = s.send(m.post_only("btc_usdt", "buy", "0.02", "90"))
    new = s.wait_report(order.cl_ord_id, ("0", "8"))         # New or Rejected
    s.send(m.replace(order.cl_ord_id, "btc_usdt", "buy", "0.03", price="89.5"))
    s.send(m.cancel(order.cl_ord_id, "btc_usdt", "buy"))
    s.send(m.oco("btc_usdt", "sell", "0.02", take_profit=m.Leg(stop_px="120", price="120"),
                 stop_loss=m.Leg(stop_px="80")))
    s.send(m.limit("btc_usdt", "buy", "0.02", "90", tp=m.Template("110"), sl=m.Template("80", price="79.5")))
    s.send(m.mass_cancel("btc_usdt"))
    # Optional (spec 4.1): name the market by its market id too, SecurityID (48) with 22 = 8, or by it alone
    mid = cfg.market_id or "0x..."                           # examples/list_markets.py prints the ids
    s.send(m.limit("btc_usdt", "buy", "0.02", "90", market_id=mid))
    s.send(m.cancel(order.cl_ord_id, None, "buy", market_id=mid))
```

Key your own state by the market id: `report[48]` on an ExecutionReport, `w[48]` on a W, `entry[48]` in each X
entry (`curated_fix.report.md_entries`), each SecurityList entry's 48. The Symbol is a label, unique only within
the exchange's market list and one MarketType.

Every builder returns a `Request` (MsgType and ordered fields) and refuses what the spec rejects outright (a
Price on a stop-market order, GTC on a stop-market, TP/SL on a stop, a float price, ...). ClOrdIDs are fresh
UUID v7s unless you pass `cl_ord_id=`; they must never repeat for the account (spec 4.3). Received messages are
`report.Message` objects: `msg[150]`, `msg.all(11)`, `msg.groups(73, 11)`. `s.on_logon(hook)` runs a function
after every Logon. Prices and quantities are strings or `Decimal`s. For market data see
[Market data](#market-data).

## TLS

The PyPI `quickfix` build has no OpenSSL, so its initiator speaks plain TCP. With `tls = bridge` (the default),
`FixSession` starts a small bridge on `127.0.0.1:<random port>`; QuickFIX connects there and the bridge opens TLS
1.2+ to the gateway with Python's `ssl` module: it sends the server name (SNI: `server_name`, else `host`; it
chooses nothing at the gateway), and verifies the certificate chain against `ca_file` and that name against the
certificate. Each QuickFIX reconnect is a new TLS connection. The transcript shows it (here on testnet2):

```
[MM01] tls: TLS TLSv1.3 TLS_AES_256_GCM_SHA384 to t2-k3s.codlet-spica.ts.net:39410 from 100.x.y.z; certificate sha256 68b2a772393bbf50...
```

`from` is your source address as the gateway sees it, the one that must be registered.

`tls = quickfix` uses QuickFIX's own `SSLSocketInitiator`, for a QuickFIX built with OpenSSL. The script detects
a build without it and says so. QuickFIX's TLS checks the chain against `ca_file` but not the host name, and
sends `host` as the server name if at all (`server_name` is not used; no name for an address). The session
kind does not depend on it (57 is in the Logon either way).

## Troubleshooting

**`LOGON REFUSED: the gateway answered the Logon with a Logout: '<reason>'`.** The gateway refuses a Logon
with a Logout whose Text (58) says why, then closes the connection; the script adds what to do:

| Text (58) | What to do |
|---|---|
| `unknown SenderCompID` | the operator has not registered this SenderCompID (or not yet reloaded the gateway) |
| `address not allowed` | register the source address the script prints (testnet: your public IP; over the tailnet: your tailnet IP) |
| `already logged on` | another connection with this SenderCompID is logged on to the same session kind (one connection per SenderCompID and kind) |
| `TargetSubID (57) must be OE, MD or DC` | the Logon had no `TargetSubID` (57), or not one of `OE`, `MD`, `DC` (uppercase). `FixSession` sets it from `session_kind`; in your own client set header field 57 on the Logon (QuickFIX C++: in `toAdmin`, as `FixSession._sign_logon` does) |
| `TargetCompID must be CURATED` | a TargetCompID other than `CURATED` (e.g. `CURATED-MD` from before rev 0.15): send `CURATED` and name the kind in 57. QuickFIX drops this Logout (its SenderCompID `CURATED` is not the one it expects), so the client sees only the closed connection; `config.load` refuses such a `target_comp_id` first |
| `the signature does not verify` | `key_file` is not the private key of the API key sent in 553 |
| `SenderCompID is not the key's` | the SenderCompID is registered for another API key |
| `unknown or revoked key` | the API key is unknown or revoked |
| `sending_time is outside 5 s before to 1 s after the desk's clock` | your clock: keep `local clock - gateway SendingTime` (printed after every Logon answer) near zero with NTP (`timedatectl status`, `chronyc tracking`, macOS: System Settings > Date & Time > Set automatically) |
| `this Logon was already accepted` | the same signed Logon was sent twice (two clients with the same store at the same moment) |
| `HeartBtInt must be 5 to 60 s` and other Logon field checks | fix `heartbeat` in `config.ini` |
| `MsgSeqNum too low, expecting N but received M` | see below |

**`LOGON REFUSED: ... the gateway closed the connection without a Logout`.** TLS worked, but the gateway
closed the connection before any answer: the first message was not a FIX Logon or did not arrive within 10 s.

**`TLS: the gateway's certificate does not verify`.** `ca_file` is not the gateway's certificate (check the
fingerprint above; testnet's changed with rev 0.15), or the server name is not one of the certificate's names
(testnet: `fix.testnet.curated.finance`; testnet2: `t2-k3s`, `t2-k3s.codlet-spica.ts.net`, `localhost`,
`127.0.0.1`, `192.168.8.133`, `100.91.110.40`); set `server_name` to one of them if you connect by another name
or by an address.

**`cannot connect to host:port`, or TLS fails before any certificate.** Network or tailnet down (`tailscale
status`), wrong port, or the gateway is not running.

**Logout `MsgSeqNum too low, expecting N`.** Your sequence numbers are behind the gateway's (a new machine, a
deleted `store_dir`, or MD / DC after the upgrade to rev 0.15, see [Session kinds](#session-kinds)). Set
`reset_seq_num = true` for one run (both sides restart at 1), then back to `false`.

**A request refused with `SecurityID 0x… is not btc_usdt with MarketType 0`, `no market with SecurityID 0x…`
or `SecurityIDSource (22) must be 8`.** `[market] market_id` (or the `market_id` you passed) is another market's
id, no market's (check it with `examples/list_markets.py`), or the request's 22 is not 8. Orders get them as an
ExecutionReport `150 = 8`, `103 = 1`; cancels and replaces as an OrderCancelReject `102 = 99`; market data as a
MarketDataRequestReject `281 = 0`; an AssetListRequest as `560 = 2` without a Text (spec appendix A).

**Logged out out of the blue (`desk connection lost`).** The key went past its session limit (5 by default,
FIX and JSON-RPC together) and this was its oldest session (spec 3.4), or the exchange restarted; QuickFIX logs
on again after `reconnect_interval`.

**An order is rejected (`ExecType=8`).** `OrdRejReason` (103) and `Text` (58) say why (spec appendix A.1): 1
unknown market; 2 market paused; 3 a limit (e.g. active stop orders per market); 6 ClOrdID reused with other
terms; 8 TransactTime more than 5 s off (your clock); 11 unsupported combination or a price not on the tick;
13 quantity not a multiple of the lot or below the minimum notional; 15 `unknown_account` (the `account=` you
passed is not your session's account id, the account's 0x address); 0 `insufficient_balance`; 99 see `Text`
(e.g. `self_trade`). Cancels and replaces that fail come back as OrderCancelReject (35=9) with CxlRejReason (102).

**`BusinessMessageReject` (35=j).** 380=0 `rate_limited`; 380=3 a message this session kind does not take
(`Text` like `V is not taken on OE sessions; use MD`: MarketDataRequest only on the MD session, orders only on
OE; the kind is the Logon's `TargetSubID`, which the session printed when it connected), or one the gateway does not take in v1 (ListCancelRequest K and
ListStatusRequest M are v1.1; cancel an OCO pair with an OrderCancelRequest whose OrigClOrdID is the ListID);
380=4 the exchange is catching up after a restart, or, for a MarketDataRequest, the gateway's market data is
not ready yet. A NewOrderList without ContingencyType 1385=1 (a plain list, v1.1) gets ListStatus 431=7 instead.

**`pip install` fails with `Python.h: No such file or directory`.** Install `python3-dev` (or see the no-root
recipe above). `g++: not found`: install `build-essential` / the Xcode tools.

The raw messages are in `logs/<SenderCompID>.messages.log` (market data: `logs/<SenderCompID>-MD.messages.log`;
`|` for SOH; the signature replaced by `<signature>`): send that file with a support request.

## Tests

```sh
pip install pytest
python -m pytest tests
```

They need no exchange: the Logon signature against Binance's published Ed25519 example (byte for byte), the
builders against the spec's fields and against `FIX44-desk.xml` (QuickFIX's own validation), the readable
lines, the local order book (`tests/test_market_data.py`), and the whole client (TLS bridge, signed Logon,
requests, reconnect, refused Logons, wrong certificate, the OE, MD and DC sessions side by side on one port)
and every example script against a local stand-in gateway (`tests/fake_gateway.py`: like the gateway, it
chooses the kind by the Logon's `TargetSubID` (57) and refuses a Logon without a valid one, takes TargetCompID
`CURATED` only, and sends `MarketType` (21009) = 0, `SecurityID` (48) = the market id and `SecurityIDSource`
(22) = 8 with every `Symbol`; it takes a market named by 48 (with or without 55) and refuses one that does not
fit with the gateway's `Text`s: `SecurityIDSource (22) must be 8`, `no market with SecurityID 0x…`,
`SecurityID 0x… is not eth_usdt with MarketType 0`; its market data session plays a fixed
script of W, X and the cases above).
