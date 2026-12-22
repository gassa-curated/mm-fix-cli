# Legacy standalone maker

This guide covers `all_markets.py` and `./curated maker`. The browser's
every-tick maker is a separate scheduler described in [GUI usage](gui.md).

## Offline simulation

From the repository root:

```sh
./curated demo
./curated maker --mode demo --apps Maple
python all_markets.py --mode list
```

Demo balances, prices and identifiers are synthetic. They are not a trading
configuration or an external price source.

## Connected configuration

Use a separate local configuration copied from `config.example.json`:

```sh
cp config.example.json config.legacy.local.json
```

Configure your registered FIX credentials and a **positive**
`max_application_messages_per_second` no greater than 100. This older maker's
send gate does not support the zero-rate/unpaced setting used by the current
CLI and GUI. Choose an appropriate explicit rate for your account.

The older maker has at most one bid and one ask per market and uses its own
`max_open_orders`, inventory limits and quote budgets. Those settings do not
limit the GUI every-tick maker. Read-only discovery still uses this older send
gate:

```sh
./curated --config config.legacy.local.json maker --mode discover --apps Maple
```

Live mode requires a dedicated account, `exclusive_account=true`, no pre-existing
account orders, actual asset balances and finite base-asset inventory limits.
Set `initial_state.asof_utc` to a current timezone-aware UTC timestamp and
`initial_state.exec_seq` to the account execution cursor matching the balances.
The cursor is not FIX MsgSeqNum (34), and an arbitrary zero is not reconciliation.
Example null values must be replaced. Startup rejects stale or incomplete state.

Quote budgets and loss limits are in each market's quote currency, not a
universal USD value. The legacy maker normally quotes from a fresh two-sided
book. `references.example.json` describes the external-reference file format;
references require a correct market ID, source and current timestamp. Empty-book
seeding also requires the explicit legacy `allow_empty_book` setting.

After preparing and checking that configuration, the following command actually
trades on the testnet:

```sh
./curated --config config.legacy.local.json maker --mode live --apps Maple
```

Legacy live mode enables account-wide CancelOnDisconnect, unlike manual CLI
orders. It is unsuitable for sharing an account with other strategies or manual
orders. Disconnection is not proof that cleanup completed; inspect the journal
and reconcile before another run. There is no automatic restart or blind retry
of uncertain mutations.

See [the main README](../README.md), [CLI usage](cli.md), and the bundled
[FIX specification](../upstream/docs/fix44-spec.html) for the current terminal.
