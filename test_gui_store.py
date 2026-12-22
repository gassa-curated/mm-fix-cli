"""Durability and incremental-write checks without FIX or network access."""
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import gui_store
from gui_store import COLLECTIONS, Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'gui-state.sqlite3'
        self.legacy = self.root / 'gui-state.json'

    def open(self, legacy=True):
        store = Store(self.path, self.legacy if legacy else None)
        self.addCleanup(store.close)
        return store

    def test_empty_store_and_durable_pragmas(self):
        store = self.open()
        self.assertEqual(store.load(), {**{key: {} for key in COLLECTIONS}, 'logs': []})
        self.assertEqual(store._connection.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(store._connection.execute('PRAGMA synchronous').fetchone()[0], 2)
        store.close()
        store.close()  # Shutdown paths may close twice.

    def test_only_dirty_values_are_serialized_and_written(self):
        store = self.open()
        orders = {str(i): {'id': str(i), 'leaves': '100'} for i in range(1000)}
        store.save_changes({'orders': orders})
        changed = {'id': '500', 'leaves': '99'}
        statements = []
        store._connection.set_trace_callback(statements.append)
        with patch('gui_store._encode', wraps=gui_store._encode) as encode:
            store.save_changes({'orders': {'500': changed}})
        self.assertEqual(encode.call_count, 1, 'Saving one order must not serialize history')
        self.assertIs(encode.call_args.args[0], changed)
        writes = [sql for sql in statements if sql.startswith('INSERT INTO state_records')]
        self.assertEqual(len(writes), 1)
        self.assertFalse(any(sql.startswith(('SELECT', 'DELETE')) for sql in statements))
        saved = store.load()['orders']
        self.assertEqual(len(saved), 1000)
        self.assertEqual(saved['500']['leaves'], '99')
        self.assertEqual(saved['499']['leaves'], '100')
        statements.clear()
        store.save_changes({})
        self.assertEqual(statements, [], 'A clean save does not start a transaction')

    def test_nested_mutations_round_trip_without_replacing_references(self):
        store = self.open()
        details = {'tags': {'58': 'accepted'}, 'quantity': Decimal('0.0000000000001')}
        operation = {'id': 'op', 'status': 'running', 'reports': [details]}
        store.save_changes({'operations': {'op': operation}, 'ownership': {'client-id': 'job'}})
        operation['status'] = 'completed'
        details['tags']['58'] = '已确认'
        store.save_changes({'operations': {'op': operation}})
        self.assertIs(operation['reports'][0], details)
        self.assertIsInstance(details['quantity'], Decimal, 'Saving must not mutate caller values')
        store.close()
        loaded = self.open().load()
        self.assertEqual(loaded['operations']['op']['reports'][0],
                         {'tags': {'58': '已确认'}, 'quantity': str(details['quantity'])})
        self.assertEqual(loaded['operations']['op']['status'], 'completed')
        self.assertEqual(loaded['ownership']['client-id'], 'job')

    def test_order_is_preserved_on_upsert_and_restart(self):
        store = self.open()
        store.save_changes({'operations': {'z-last-alphabetically': {'id': 'first'},
                                           'a-first-alphabetically': {'id': 'second'}}})
        store.save_changes({'operations': {'z-last-alphabetically': {'id': 'first-updated'},
                                           'middle': {'id': 'third'}}})
        store.close()
        saved = self.open().load()['operations']
        self.assertEqual(list(saved), ['z-last-alphabetically', 'a-first-alphabetically', 'middle'])
        self.assertEqual(saved['z-last-alphabetically']['id'], 'first-updated')

    def test_atomic_multi_collection_upsert_delete_and_logs(self):
        store = self.open()
        store.save_changes({'operations': {'old': {'status': 'running'}},
                            'orders': {'old-order': {'leaves': '1'}}}, logs=[{'message': 'old'}])
        store.save_changes({'operations': {'new': {'status': 'queued'}},
                            'jobs': {'job': {'status': 'running'}},
                            'orders': {'new-order': {'leaves': '2'}}},
                           deleted={'operations': ['old'], 'orders': ['old-order']},
                           logs=[{'message': 'new'}])
        store.close()
        loaded = self.open().load()
        self.assertEqual(loaded['operations'], {'new': {'status': 'queued'}})
        self.assertEqual(loaded['orders'], {'new-order': {'leaves': '2'}})
        self.assertEqual(loaded['jobs'], {'job': {'status': 'running'}})
        self.assertEqual(loaded['logs'], [{'message': 'new'}])

    def test_database_failure_rolls_back_all_changes(self):
        store = self.open()
        before = {'operations': {'op': {'status': 'running'}}, 'orders': {'order': {'leaves': '1'}}}
        store.save_changes(before, logs=[{'message': 'old'}])
        store._connection.execute("""CREATE TRIGGER reject_test_log BEFORE UPDATE ON state_meta
            WHEN NEW.key='logs' AND NEW.value LIKE '%fail%'
            BEGIN SELECT RAISE(ABORT, 'injected write failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected write failure'):
            store.save_changes({'operations': {'op': {'status': 'completed'}},
                                'jobs': {'new': {'status': 'running'}}},
                               deleted={'orders': ['order']}, logs=[{'message': 'fail'}])
        store.close()
        restored = self.open().load()
        self.assertEqual(restored['operations'], before['operations'])
        self.assertEqual(restored['orders'], before['orders'])
        self.assertEqual(restored['jobs'], {})
        self.assertEqual(restored['logs'], [{'message': 'old'}])

    def test_serialization_failure_changes_nothing_and_can_be_retried(self):
        store = self.open()
        store.save_changes({'jobs': {'job': {'status': 'running'}}})
        circular = {}
        circular['self'] = circular
        with self.assertRaises(ValueError):
            store.save_changes({'jobs': {'job': {'status': 'stopped'}}, 'orders': {'bad': circular}})
        self.assertEqual(store.load()['jobs']['job']['status'], 'running')
        self.assertEqual(store.load()['orders'], {})
        store.save_changes({'jobs': {'job': {'status': 'stopped'}}})
        self.assertEqual(store.load()['jobs']['job']['status'], 'stopped')

    def test_legacy_migration_keeps_backup_and_never_reimports_stale_json(self):
        original = {'operations': {'request': {'status': 'completed'}},
                    'jobs': {'job': {'settings': {'bands': [{'percent': '0.1'}]}}},
                    'profiles': {'Main': {'symbols': ['aaa_usdt']}},
                    'ownership': {'client': 'job'}, 'orders': {'order': {'leaves': '10'}},
                    'logs': [{'message': 'legacy'}]}
        raw = json.dumps(original, indent=2).encode()
        self.legacy.write_bytes(raw)
        store = self.open()
        self.assertEqual(store.load(), original)
        backup = store.legacy_backup_path
        self.assertEqual(backup.read_bytes(), raw)
        self.assertEqual(self.legacy.read_bytes(), raw)
        # Empty every collection: emptiness is not a reason to reimport.
        store.save_changes({}, deleted={name: list(original[name]) for name in COLLECTIONS}, logs=[])
        store.close()
        self.legacy.write_text('{"orders":{"stale":{"leaves":"99"}}}')
        loaded = self.open().load()
        self.assertEqual(loaded, {**{key: {} for key in COLLECTIONS}, 'logs': []})
        self.assertEqual(backup.read_bytes(), raw)

    def test_new_database_ignores_legacy_file_created_later(self):
        store = self.open()
        store.save_logs([{'message': 'new database'}])
        store.close()
        self.legacy.write_text('{"orders":{"stale":{}}}')
        loaded = self.open().load()
        self.assertEqual(loaded['orders'], {})
        self.assertEqual(loaded['logs'], [{'message': 'new database'}])

    def test_invalid_legacy_is_not_marked_migrated(self):
        self.legacy.write_text('{"orders": []}')
        with self.assertRaises(TypeError):
            self.open()
        self.assertFalse(self.legacy.with_name(self.legacy.name + '.migrated.bak').exists())
        self.legacy.write_text('{"orders":{"good":{"leaves":"5"}}}')
        store = self.open()
        self.assertEqual(store.load()['orders'], {'good': {'leaves': '5'}})

    def test_explicit_new_value_wins_over_same_key_deletion(self):
        store = self.open()
        store.save_changes({'ownership': {'client': 'old-owner'}})
        store.save_changes({'ownership': {'client': 'new-owner'}}, deleted={'ownership': ['client']})
        self.assertEqual(store.load()['ownership'], {'client': 'new-owner'})


if __name__ == '__main__':
    unittest.main()
