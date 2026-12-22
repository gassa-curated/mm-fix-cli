"""Transaction interoperability with testnet blowbomb 51d3ee150544e4939.

The deployed UnsignedTransaction adds Option<u64> timestamp before gas_limit in
postcard, and signs its presence byte after gas_limit in the transaction hash.
Only the unconstrained (None) form is needed for these deposits. Signatures use
the existing SDK's coincurve/libsecp256k1 implementation unchanged.
"""
import hashlib
import chain_protocol

LegacyTransaction = chain_protocol.Transaction


class CurrentTransaction(LegacyTransaction):
    def hash(self):
        h = hashlib.sha3_256()
        h.update(self.gas_limit.to_bytes(8, 'big'))
        h.update(b'\x00')  # timestamp: None
        for address in self.inputs + self.input_ro:
            h.update(address)
        for leaf in self.outputs:
            h.update(leaf.address())
        return h.digest()

    def postcard(self):
        return b'\x00' + super().postcard()

    def to_json(self):
        result = super().to_json()
        result['unsigned']['timestamp'] = None
        return result

    @classmethod
    def from_json(cls, value):
        if value['unsigned'].get('timestamp') is not None:
            raise ValueError('This deposit adapter supports timestamp=None only')
        return super().from_json(value)


def install():
    # Process-local adapter: the upstream checkout is never modified.
    chain_protocol.Transaction = CurrentTransaction
