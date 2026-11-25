"""Functional tests. Run from the project folder:  python -m unittest discover -s tests -v"""
import io
import os
import re
import sqlite3
import sys
import tempfile
import unittest

from flask.testing import FlaskClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(TMP, 'test.db'), UPLOAD_FOLDER=os.path.join(TMP, 'uploads'), SECRET_KEY='test-key')
sys.path.insert(0, ROOT)

# A database from before events existed must be set aside, not crash the app.
_legacy = sqlite3.connect(os.environ['DB_PATH'])
_legacy.execute("CREATE TABLE participants (id INTEGER PRIMARY KEY, name TEXT UNIQUE, secret_talent TEXT)")
_legacy.commit()
_legacy.close()

import app as A  # noqa: E402


class CsrfClient(FlaskClient):
    """Behaves like a browser: sends the session's CSRF token with every POST (unless no_csrf=True)."""

    def open(self, *args, **kw):
        skip = kw.pop('no_csrf', False)
        if kw.get('method', 'GET').upper() == 'POST' and not skip:
            with self.session_transaction() as sess:
                token = sess.setdefault('_csrf', 'tok')
            if 'json' in kw:
                kw['headers'] = dict(kw.get('headers') or {}, **{'X-CSRF-Token': token})
            else:
                kw['data'] = dict(kw.get('data') or {}, csrf_token=token)
        return super().open(*args, **kw)


A.app.config['TESTING'] = True
A.app.test_client_class = CsrfClient


def db(sql, *params):
    conn = sqlite3.connect(os.environ['DB_PATH'])
    rows = conn.execute(sql, params).fetchall()
    conn.commit()
    conn.close()
    return rows


def create(client, name, theme, features, password='abcd'):
    r = client.post('/create', data={'name': name, 'theme': theme, 'password': password, 'features': features})
    match = re.search(r'/e/([A-Z0-9]{6})/created', r.headers.get('Location', ''))
    return match.group(1) if match else None


def host_client(code, password='abcd'):
    c = A.app.test_client()
    c.post(f'/e/{code}/login', data={'password': password})
    return c


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_a = A.app.test_client()
        cls.A = create(cls.host_a, 'Halloween bash', 'halloween', ['missions', 'group_missions', 'secret_talent'])
        cls.host_b = A.app.test_client()
        cls.B = create(cls.host_b, 'Xmas dinner', 'christmas', ['missions'])


class TestEvents(Base):
    def test_legacy_db_moved_aside(self):
        self.assertTrue(any('.legacy-' in f for f in os.listdir(TMP)))

    def test_basics(self):
        c = A.app.test_client()
        self.assertEqual(c.get('/').status_code, 200)
        self.assertEqual(c.get('/e/ZZZZZZ/select').status_code, 404)
        self.assertTrue(c.post('/join', data={'code': 'nope'}).headers['Location'].endswith('/'))
        self.assertIsNotNone(self.A)
        self.assertNotEqual(self.A, self.B)
        self.assertIn(self.A.encode(), self.host_a.get(f'/e/{self.A}/created').data)

    def test_short_password_rejected(self):
        c = A.app.test_client()
        self.assertIsNone(create(c, 'x', 'party', ['missions'], password='ab'))

    def test_missions_follow_theme(self):
        a = [r[0] for r in db("SELECT name FROM missions WHERE event_code=?", self.A)]
        b = [r[0] for r in db("SELECT name FROM missions WHERE event_code=?", self.B)]
        self.assertTrue(any('scariest' in m for m in a) and not any('Christmas song' in m for m in a))
        self.assertTrue(any('Christmas song' in m for m in b) and not any('scariest' in m for m in b))

    def test_players_are_isolated_per_event(self):
        p = A.app.test_client()
        p.post(f'/e/{self.A}/select', data={'name': 'Iso'})
        self.assertIn(b'Iso', A.app.test_client().get(f'/e/{self.A}/select').data)
        self.assertNotIn(b'Iso', A.app.test_client().get(f'/e/{self.B}/select').data)

    def test_name_is_escaped(self):
        r = A.app.test_client().post(f'/e/{self.A}/select', data={'name': '<script>alert(1)</script>'}, follow_redirects=True)
        self.assertNotIn(b'<script>alert(1)</script>', r.data)

    def test_join_page_hides_talent_when_mode_off(self):
        self.assertNotIn(b'secret talent', A.app.test_client().get(f'/e/{self.B}/select').data.lower())
        self.assertIn(b'secret talent', A.app.test_client().get(f'/e/{self.A}/select').data.lower())


class TestGameplay(Base):
    def test_secret_talent_flow(self):
        p1, p2 = A.app.test_client(), A.app.test_client()
        r = p1.post(f'/e/{self.A}/select', data={'name': 'Anna', 'talent': 'I can whistle'}, follow_redirects=True)
        self.assertIn(b'Mark as Completed', r.data)
        p2.post(f'/e/{self.A}/select', data={'name': 'Bob', 'talent': 'Juggling'}, follow_redirects=True)
        page = p1.get(f'/e/{self.A}/secret_talent').data
        self.assertIn(b'Player 1', page)
        self.assertNotIn(b'Player 3', page)
        bob = db("SELECT id FROM participants WHERE event_code=? AND name='Bob'", self.A)[0][0]
        for _ in range(2):
            p1.post(f'/e/{self.A}/secret_talent', data={'player_id': bob, 'guessed_person': 'Bob'})
        self.assertEqual(db("SELECT COUNT(*) FROM talent_guesses WHERE event_code=? AND guesser='Anna'", self.A)[0][0], 1)
        self.assertEqual(self.host_b.get(f'/e/{self.B}/secret_talent').status_code, 302)

    def test_group_missions_follow_theme(self):
        halloween, xmas = A.app.test_client(), A.app.test_client()
        code_x = create(A.app.test_client(), 'x', 'christmas', ['group_missions'])
        halloween.post(f'/e/{self.A}/select', data={'name': 'Zed'})
        xmas.post(f'/e/{code_x}/select', data={'name': 'Zed'})
        page_h = halloween.post(f'/e/{self.A}/group_missions', data={'name': 'Zed', 'table': 'Table 4'}, follow_redirects=True).data
        page_x = xmas.post(f'/e/{code_x}/group_missions', data={'name': 'Zed', 'table': 'Table 4'}, follow_redirects=True).data
        self.assertNotIn(b'full of cheer', page_h)
        self.assertIn(b'full of cheer', page_x)
        self.assertEqual(self.host_b.get(f'/e/{self.B}/group_missions').status_code, 302)

    def test_photo_upload_and_autosave_keep_photo(self):
        p = A.app.test_client()
        p.post(f'/e/{self.A}/select', data={'name': 'Pho'}, follow_redirects=True)
        mid = db("SELECT mission_id FROM submissions WHERE event_code=? AND participant='Pho' LIMIT 1", self.A)[0][0]
        png = io.BytesIO(b'\x89PNG\r\n\x1a\n' + b'0' * 20)
        p.post(f'/e/{self.A}/submit_all', data={'participant': 'Pho', f'mission_{mid}': '1', f'completed_{mid}': 'on',
                                                 f'photo_{mid}': (png, 'pic.png')}, content_type='multipart/form-data')
        photo = db("SELECT filename FROM submissions WHERE event_code=? AND participant='Pho' AND mission_id=?", self.A, mid)[0][0]
        self.assertTrue(photo.startswith(self.A) and photo.endswith('.png'))
        res = p.post(f'/e/{self.A}/autosave_mission', json={'participant': 'Pho', 'mission_id': mid, 'completed': True, 'people': ['Bob']})
        self.assertTrue(res.get_json()['success'])
        self.assertEqual(db("SELECT filename FROM submissions WHERE event_code=? AND participant='Pho' AND mission_id=?", self.A, mid)[0][0], photo)
        self.assertIn(photo.encode(), host_client(self.A).get(f'/e/{self.A}/pictures').data)

    def test_autosave_rejects_other_event_mission(self):
        mid = db("SELECT id FROM missions WHERE event_code=? LIMIT 1", self.A)[0][0]
        q = A.app.test_client()
        q.post(f'/e/{self.B}/select', data={'name': 'Carla'}, follow_redirects=True)
        res = q.post(f'/e/{self.B}/autosave_mission', json={'participant': 'Carla', 'mission_id': mid, 'completed': True})
        self.assertIn(res.status_code, (400, 404))


class TestHostArea(Base):
    def test_login_rules(self):
        self.assertEqual(A.app.test_client().get(f'/e/{self.A}/dashboard').status_code, 302)
        bad = A.app.test_client()
        bad.post(f'/e/{self.A}/login', data={'password': 'nope'})
        self.assertEqual(bad.get(f'/e/{self.A}/dashboard').status_code, 302)
        old = A.app.test_client()
        old.post(f'/e/{self.A}/login', data={'username': 'JBH', 'password': '12345'})
        self.assertEqual(old.get(f'/e/{self.A}/dashboard').status_code, 302)

    def test_host_pages_and_event_scope(self):
        for page in ('dashboard', 'leaderboard', 'pictures', 'host'):
            self.assertEqual(self.host_a.get(f'/e/{self.A}/{page}').status_code, 200, page)
        self.assertEqual(self.host_a.get(f'/e/{self.B}/dashboard').status_code, 302)
        self.assertNotIn(b'llseas', self.host_a.get(f'/e/{self.A}/leaderboard').data)

    def test_csrf(self):
        fresh = A.app.test_client()
        fresh.get('/')
        self.assertEqual(fresh.post('/join', data={'code': self.A}, no_csrf=True).status_code, 400)
        with fresh.session_transaction() as sess:
            sess['_csrf'] = 'real'
        self.assertEqual(fresh.post('/join', data={'code': self.A, 'csrf_token': 'fake'}, no_csrf=True).status_code, 400)
        self.assertEqual(fresh.post(f'/e/{self.A}/autosave_mission', json={}, no_csrf=True).status_code, 400)

    def test_erase_is_post_only_and_scoped(self):
        host = host_client(self.A)
        p = A.app.test_client()
        p.post(f'/e/{self.A}/select', data={'name': 'Eve'}, follow_redirects=True)
        before = db("SELECT COUNT(*) FROM submissions WHERE event_code=? AND participant='Eve'", self.A)[0][0]
        self.assertGreater(before, 0)
        self.assertEqual(host.get(f'/e/{self.A}/admin/erase_individual/Eve').status_code, 405)
        self.assertEqual(host.post(f'/e/{self.A}/admin/erase_individual/Eve', no_csrf=True).status_code, 400)
        self.assertEqual(db("SELECT COUNT(*) FROM submissions WHERE event_code=? AND participant='Eve'", self.A)[0][0], before)
        self.assertEqual(A.app.test_client().post(f'/e/{self.A}/admin/erase_all_data').status_code, 302)  # not a host
        self.assertEqual(db("SELECT COUNT(*) FROM submissions WHERE event_code=? AND participant='Eve'", self.A)[0][0], before)
        self.assertEqual(host.post(f'/e/{self.A}/admin/erase_individual/Eve').status_code, 302)
        self.assertEqual(db("SELECT COUNT(*) FROM submissions WHERE event_code=? AND participant='Eve'", self.A)[0][0], 0)
        self.assertEqual(host.get(f'/e/{self.A}/mark_winner/Bob').status_code, 405)
        self.assertEqual(host.post(f'/e/{self.A}/mark_winner/Bob').status_code, 302)


class TestHostEditor(unittest.TestCase):
    """Phase 2: the host customises settings, missions, group missions and tie-break questions."""

    def setUp(self):
        self.code = create(A.app.test_client(), 'Editor test', 'party', ['missions', 'group_missions'])
        self.host = host_client(self.code)

    def post(self, path, **data):
        return self.host.post(f'/e/{self.code}/host/{path}', data=data)

    def test_editor_needs_host_login(self):
        self.assertEqual(A.app.test_client().get(f'/e/{self.code}/host').status_code, 302)
        self.assertEqual(A.app.test_client().post(f'/e/{self.code}/host/missions/add', data={'name': 'x'}).status_code, 302)

    def test_defaults_are_seeded(self):
        page = self.host.get(f'/e/{self.code}/host').data
        self.assertIn(b'Table 1', page)
        self.assertGreater(db("SELECT COUNT(*) FROM tiebreak_questions WHERE event_code=?", self.code)[0][0], 0)

    def test_settings_change_theme_modes_and_name(self):
        self.post('settings', name='Sara 30', theme='halloween', features=['secret_talent'])
        ev = A.get_event(self.code)
        self.assertEqual((ev['name'], ev['theme'], ev['features']), ('Sara 30', 'halloween', ['secret_talent']))
        p = A.app.test_client()
        page = p.post(f'/e/{self.code}/select', data={'name': 'Ann', 'talent': 'x'}, follow_redirects=True).data
        self.assertIn(b'Sara 30', page)
        self.assertEqual(p.get(f'/e/{self.code}/group_missions').status_code, 302)  # mode now off
        self.assertEqual(A.get_event(self.code)['theme'], 'halloween')

    def test_settings_need_one_mode_and_valid_theme(self):
        self.post('settings', name='Keep', theme='nope', features=[])
        ev = A.get_event(self.code)
        self.assertEqual((ev['theme'], ev['features']), ('party', ['missions', 'group_missions']))

    def test_mission_add_edit_delete(self):
        self.post('missions/add', name='Dance on a chair', difficulty='hard')
        mid = db("SELECT id FROM missions WHERE event_code=? AND name='Dance on a chair'", self.code)[0][0]
        self.assertEqual(db("SELECT difficulty FROM missions WHERE id=?", mid)[0][0], 'hard')
        self.post('missions/add', name='Bad difficulty', difficulty='impossible')
        self.assertEqual(db("SELECT COUNT(*) FROM missions WHERE name='Bad difficulty'")[0][0], 0)
        self.post(f'missions/{mid}/update', name='Dance on a table', difficulty='easy')
        self.assertEqual(db("SELECT name, difficulty FROM missions WHERE id=?", mid)[0], ('Dance on a table', 'easy'))
        db("INSERT INTO submissions (event_code, participant, mission_id, filename, points) VALUES (?, 'Z', ?, 'x', 10)", self.code, mid)
        self.post(f'missions/{mid}/update', name='Dance on a table', difficulty='medium')
        self.assertEqual(db("SELECT points FROM submissions WHERE mission_id=?", mid)[0][0], 7)
        self.post(f'missions/{mid}/delete')
        self.assertEqual(db("SELECT COUNT(*) FROM missions WHERE id=?", mid)[0][0], 0)
        self.assertEqual(db("SELECT COUNT(*) FROM submissions WHERE mission_id=?", mid)[0][0], 0)

    def test_cannot_touch_other_event(self):
        other = create(A.app.test_client(), 'Other', 'party', ['missions'])
        mid = db("SELECT id FROM missions WHERE event_code=? LIMIT 1", other)[0][0]
        self.post(f'missions/{mid}/delete')
        self.assertEqual(db("SELECT COUNT(*) FROM missions WHERE id=?", mid)[0][0], 1)
        self.post(f'missions/{mid}/update', name='hijack', difficulty='easy')
        self.assertNotEqual(db("SELECT name FROM missions WHERE id=?", mid)[0][0], 'hijack')

    def test_default_missions_added_once(self):
        self.post('settings', name='T', theme='halloween', features=['missions'])
        self.post('missions/defaults')
        first = db("SELECT COUNT(*) FROM missions WHERE event_code=?", self.code)[0][0]
        self.assertTrue(db("SELECT 1 FROM missions WHERE event_code=? AND name LIKE '%scariest%'", self.code))
        self.post('missions/defaults')
        self.assertEqual(db("SELECT COUNT(*) FROM missions WHERE event_code=?", self.code)[0][0], first)

    def test_group_mission_with_riddle_scores_by_accepted_answers(self):
        self.post('group/add', table_name='Team Red', name='Solve it', points='12', riddle='What has keys but opens no door?',
                  accepted='Piano\nA keyboard')
        gid = db("SELECT id FROM group_missions WHERE event_code=? AND table_name='Team Red'", self.code)[0][0]
        p = A.app.test_client()
        p.post(f'/e/{self.code}/select', data={'name': 'Rita'}, follow_redirects=True)
        page = p.post(f'/e/{self.code}/group_missions', data={'name': 'Rita', 'table': 'Team Red'}, follow_redirects=True).data
        self.assertIn(b'What has keys but opens no door?', page)
        p.post(f'/e/{self.code}/autosave_group_mission',
               json={'participant': 'Rita', 'table': 'Team Red', 'mission_id': gid, 'completed': True, 'riddle_answer': 'a Keyboard!'})
        w = A.app.test_client()
        w.post(f'/e/{self.code}/select', data={'name': 'Wren'}, follow_redirects=True)
        w.post(f'/e/{self.code}/group_missions', data={'name': 'Wren', 'table': 'Team Red'}, follow_redirects=True)
        w.post(f'/e/{self.code}/autosave_group_mission',
               json={'participant': 'Wren', 'table': 'Team Red', 'mission_id': gid, 'completed': True, 'riddle_answer': 'guitar'})
        board = re.sub(r'<[^>]+>', ' ', self.host.get(f'/e/{self.code}/leaderboard').data.decode())
        self.assertRegex(board, r'Rita\s+12 pts')
        self.assertRegex(board, r'Wren\s+0 pts')
        self.assertTrue(A.check_riddle_answer('it is a PIANO', ['Piano']))
        self.assertFalse(A.check_riddle_answer('guitar', ['Piano', 'A keyboard']))
        self.assertFalse(A.check_riddle_answer('', ['Piano']))
        self.assertIsNotNone(db("SELECT 1 FROM group_submissions WHERE event_code=? AND mission_id=? AND completed=1", self.code, gid))

    def test_group_riddle_needs_answers(self):
        self.post('group/add', table_name='T', name='Riddle without answer', riddle='Why?', accepted='')
        self.assertEqual(db("SELECT COUNT(*) FROM group_missions WHERE event_code=? AND name='Riddle without answer'", self.code)[0][0], 0)

    def test_group_edit_rename_team_and_delete(self):
        self.post('group/add', table_name='Blue', name='Cheer', points='5')
        gid = db("SELECT id FROM group_missions WHERE event_code=? AND table_name='Blue'", self.code)[0][0]
        p = A.app.test_client()
        p.post(f'/e/{self.code}/select', data={'name': 'Bea'}, follow_redirects=True)
        p.post(f'/e/{self.code}/group_missions', data={'name': 'Bea', 'table': 'Blue'}, follow_redirects=True)
        self.post(f'group/{gid}/update', table_name='Navy', name='Big cheer', points='9')
        self.assertEqual(db("SELECT table_name, name, points FROM group_missions WHERE event_code=? AND id=?", self.code, gid)[0],
                         ('Navy', 'Big cheer', 9))
        self.assertEqual(db("SELECT table_name FROM group_submissions WHERE event_code=? AND mission_id=?", self.code, gid)[0][0], 'Navy')
        self.post(f'group/{gid}/delete')
        self.assertEqual(db("SELECT COUNT(*) FROM group_missions WHERE event_code=? AND id=?", self.code, gid)[0][0], 0)
        self.assertEqual(db("SELECT COUNT(*) FROM group_submissions WHERE event_code=? AND mission_id=?", self.code, gid)[0][0], 0)

    def test_tiebreak_questions(self):
        self.post('questions/add', question='Capital of Italy?', answer='Rome')
        qid = db("SELECT id FROM tiebreak_questions WHERE event_code=? AND question='Capital of Italy?'", self.code)[0][0]
        self.assertIn(b'Capital of Italy?', self.host.get(f'/e/{self.code}/leaderboard').data)
        self.post(f'questions/{qid}/delete')
        self.assertNotIn(b'Capital of Italy?', self.host.get(f'/e/{self.code}/leaderboard').data)

    def test_limits_and_text_cleaning(self):
        self.post('missions/add', name='x' * 500, difficulty='easy')
        self.assertEqual(max(len(r[0]) for r in db("SELECT name FROM missions WHERE event_code=?", self.code)), 200)
        for _ in range(A.MAX_QUESTIONS + 3):
            self.post('questions/add', question='q', answer='a')
        self.assertLessEqual(db("SELECT COUNT(*) FROM tiebreak_questions WHERE event_code=?", self.code)[0][0], A.MAX_QUESTIONS)

    def test_theme_colours_reach_player_pages(self):
        self.post('settings', name='T', theme='halloween', features=['missions'])
        page = A.app.test_client().get(f'/e/{self.code}/select').data
        self.assertIn(b'#2d1b4e', page)

    def test_legacy_event_gets_defaults_once(self):
        code = create(A.app.test_client(), 'Legacy', 'christmas', ['group_missions'])
        db("DELETE FROM group_missions WHERE event_code=?", code)
        db("DELETE FROM tiebreak_questions WHERE event_code=?", code)
        db("UPDATE events SET group_seeded=0, questions_seeded=0 WHERE code=?", code)
        A.init_db()
        self.assertGreater(db("SELECT COUNT(*) FROM group_missions WHERE event_code=?", code)[0][0], 0)
        db("DELETE FROM group_missions WHERE event_code=?", code)  # host emptied the list on purpose
        A.init_db()
        self.assertEqual(db("SELECT COUNT(*) FROM group_missions WHERE event_code=?", code)[0][0], 0)


if __name__ == '__main__':
    unittest.main()
