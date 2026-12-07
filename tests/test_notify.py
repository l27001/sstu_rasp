"""Exercise the notification batch offline, including its delivery records."""
import ast
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


class RequestException(Exception):
    pass


class NotifyTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.create_function('CURDATE', 0, lambda: date.today().isoformat())
        db.row_factory = lambda cur, row: dict(zip((c[0] for c in cur.description), row))
        db.executescript("""
            CREATE TABLE groups (id INTEGER, name TEXT, sstu_id INTEGER);
            CREATE TABLE group_subs (user_id INTEGER, group_id INTEGER, subscribe INTEGER);
            CREATE TABLE notifies (user INTEGER, date TEXT);
            CREATE TABLE lessons (group_id INTEGER, date TEXT, time_start TEXT,
                                  time_end TEXT, lesson_num INTEGER, name TEXT, type TEXT);
            CREATE TABLE weather (date TEXT, temp INTEGER, weather TEXT);
            INSERT INTO groups VALUES (1, 'Group A', 123);
            INSERT INTO group_subs VALUES (10, 1, 1), (20, 1, 1);
        """)
        db.execute("INSERT INTO lessons VALUES (1, ?, '09:00:00', '10:30:00', 1, 'Math', 'Lecture')",
                   ((date.today() + timedelta(days=1)).isoformat(),))
        self.db = db

        def query(sql, params=(), fetchall=False):
            cursor = db.execute(sql.replace('%s', '?'), params)
            if fetchall:
                # PyMySQL's DictCursor returns () for an empty result.
                return cursor.fetchall() or ()
            return cursor.fetchone()

        self.bot = Mock()
        self.bot.sendMessage.return_value = {'ok': True}
        mysql = Mock(query=query)
        self.logger = Mock()
        path = Path(__file__).resolve().parents[1] / 'parse.py'
        tree = ast.parse(path.read_text())
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == 'notify_tomorrow']
        env = dict(methods=SimpleNamespace(Mysql=lambda: mysql, Tg=lambda: self.bot),
                   requests=SimpleNamespace(RequestException=RequestException),
                   date=date, datetime=datetime, timedelta=timedelta, logger=self.logger,
                   sleep=Mock())
        exec(compile(tree, str(path), 'exec'), env)
        self.notify = env['notify_tomorrow']

    def delivered(self):
        return {r['user'] for r in self.db.execute('SELECT user FROM notifies WHERE date=CURDATE()')}

    def test_completed_batch_is_not_sent_twice(self):
        self.notify()
        self.assertEqual(self.delivered(), {10, 20})
        self.bot.sendMessage.reset_mock()
        self.notify()
        self.bot.sendMessage.assert_not_called()

    def test_transport_failure_continues_and_retry_only_sends_missing_message(self):
        self.bot.sendMessage.side_effect = [RequestException('private request URL'), {'ok': True}]
        with self.assertRaisesRegex(RuntimeError, '1 notification'):
            self.notify()
        first, second = self.bot.sendMessage.call_args_list
        self.assertNotEqual(first.args[0], second.args[0])
        self.assertEqual(self.delivered(), {second.args[0]})
        self.assertNotIn('private request URL', str(self.logger.error.call_args_list))

        self.bot.sendMessage.reset_mock(side_effect=True)
        self.notify()
        self.bot.sendMessage.assert_called_once()
        self.assertEqual(self.bot.sendMessage.call_args.args[0], first.args[0])
        self.assertEqual(self.delivered(), {10, 20})

    def test_forbidden_recipient_is_unsubscribed_without_recording_delivery(self):
        def send(user, *args, **kwargs):
            return {'ok': False, 'error_code': 403} if user == 10 else {'ok': True}

        self.bot.sendMessage.side_effect = send
        self.notify()
        self.assertEqual(self.delivered(), {20})
        self.assertEqual(self.db.execute('SELECT user_id FROM group_subs WHERE subscribe=1').fetchall(),
                         [{'user_id': 20}])

    def test_api_rejection_is_retryable(self):
        self.bot.sendMessage.return_value = {'ok': False, 'error_code': 502, 'description': 'Bad Gateway'}
        with self.assertRaisesRegex(RuntimeError, '2 notification'):
            self.notify()
        self.assertFalse(self.delivered())
        self.assertEqual(self.db.execute('SELECT COUNT(*) AS n FROM group_subs WHERE subscribe=1')
                         .fetchone()['n'], 2)

    def test_no_lessons_tomorrow_skips_delivery(self):
        self.db.execute('UPDATE lessons SET date=CURDATE()')
        self.notify()
        self.bot.sendMessage.assert_not_called()
        self.assertFalse(self.delivered())
