#!/usr/bin/env python3
"""Stay logged on and print every report: the drop-copy view of the account.

    python examples/listen.py --config config.ini [--cancel-on-disconnect] [--duration 600]

After each Logon (the first and every reconnect) it asks for the live orders
(OrderMassStatusRequest), as spec 3.1 asks a client to do after reconnecting:
the gateway does not resend missed messages in v1. Then it prints every
ExecutionReport, ListStatus and reject as they come, until Ctrl-C or
--duration seconds, and logs out.

--cancel-on-disconnect sends CancelOnDisconnect (21000) = Y in the Logon: when
the session ends (Logout, lost connection, missed heartbeats) the exchange
cancels every live order of this API key, stop orders included.
--drop-after N aborts the TCP connection after N seconds (no Logout) to see
that happen; QuickFIX then reconnects.
"""

import threading
import time

from _common import FixSession, load_config, m, market_label, parser, run, step


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("--cancel-on-disconnect", action="store_true", help="Logon with 21000=Y")
    p.add_argument("--duration", type=float, default=0, help="seconds to listen (default: until Ctrl-C)")
    p.add_argument("--drop-after", type=float, default=0, help="abort the connection after N seconds (test)")
    args = p.parse_args()
    cfg = load_config(args.config)

    def reconcile(s: FixSession) -> None:
        req = m.mass_status()
        since = s.mark()
        s.send(req)
        s.wait(lambda x: x.msg_type == "8" and x[584] == req.get(584) and x[912] == "Y", timeout=15,
               since=since, what="last mass-status report")
        live = [x for x in s.collect(lambda x: x.msg_type == "8" and x[584] == req.get(584), since)
                if x[37] != "NONE"]
        s.say(f"reconciled: {len(live)} live order(s)")
        for x in live:
            s.say(f"   {x[11]} {market_label(x[55], x[48])} side {x[54]} type {x[40]} {x[38]} @ {x[44] or x[99]} "
                  f"OrdStatus {x[39]} Leaves {x[151]}")

    session = FixSession(cfg, cancel_on_disconnect=args.cancel_on_disconnect or None, verbose=args.verbose)
    session.on_logon(reconcile)
    stop = threading.Event()
    with session as s:
        step("listening; Ctrl-C to log out")
        started = time.monotonic()
        dropped = False
        try:
            while not stop.wait(0.5):
                elapsed = time.monotonic() - started
                if args.drop_after and not dropped and elapsed >= args.drop_after:
                    s.say("dropping the TCP connection without a Logout")
                    s.drop_connection()
                    dropped = True
                if args.duration and elapsed >= args.duration:
                    break
        except KeyboardInterrupt:
            pass
        step("Logout")
    return 0


if __name__ == "__main__":
    run(main)
