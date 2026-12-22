"""A small FIX 4.4 client for Curated Exchange market makers, on QuickFIX.

- :mod:`curated_fix.messages`: builders for orders, cancels, replaces, status, OCO, TP/SL, market data requests.
- :mod:`curated_fix.session`: one QuickFIX session (Logon signing, TLS, transcript, waiting for answers).
- :mod:`curated_fix.book`: a local order book kept from market data (W replaces it, X changes it).
- :mod:`curated_fix.logon`: the Ed25519 Logon signature (spec 3.4).
- :mod:`curated_fix.report`, :mod:`curated_fix.dictionary`: readable lines from the data dictionary.

Only :mod:`curated_fix.session` needs QuickFIX; the rest is plain Python.
"""

__all__ = ["book", "config", "dictionary", "logon", "messages", "report", "session", "tls_bridge"]
