"""Murder mystery tests. A fake story with unique markers is generated: the real one is private."""
import datetime
import email
import json
import os
import re
import unittest
from email import policy

from test_app import A, TMP, db  # sets the temporary database and the test client

SUSPECTS = [f's{i}' for i in range(1, 7)]
WITNESSES = [f'w{i}' for i in range(1, 15)]


def fake_story():
    chars = [{'id': c, 'suspect': c in SUSPECTS, 'name': f'Name-{c};', 'title': f'title {c}', 'dress': f'DRESS-{c};',
              'public': f'PUBLIC-{c}; at {{venue}}', 'secret': f'SECRET-{c};', 'goal': f'GOAL-{c};', 'alibi': f'ALIBI-{c};'}
             for c in SUSPECTS + WITNESSES]
    return {'title': 'Test Toast', 'intro': 'INTRO at {venue}', 'how_to_play': 'rules',
            'rounds': [{'title': f'R{i}', 'narration': f'narration {i}', 'host_tip': 'tip'} for i in range(1, 4)],
            'characters': chars,
            'variants': {s: {'culprit_note': f'NOTE-{s};', 'solution': f'SOLUTION-{s};',
                             'clues': [f'CLUE-{s}-{i};' for i in range(1, 4)],
                             'whispers': [f'WHISPER-{s}-{i};' for i in range(1, 4)]} for s in SUSPECTS}}


STORY = os.path.join(TMP, 'story.json')
OUTBOX = os.path.join(TMP, 'outbox')
with open(STORY, 'w', encoding='utf-8') as f:
    json.dump(fake_story(), f)
os.environ.update(MYSTERY_STORY=STORY, MYSTERY_OUTBOX=OUTBOX)
for _name in ('MYSTERY_ADMIN_KEY', 'MAIL_USER', 'MAIL_APP_PASSWORD', 'RENDER'):
    os.environ.pop(_name, None)

SECRET_MARKS = re.compile(rb'(SECRET|GOAL|ALIBI|NOTE|SOLUTION|WHISPER)-[sw]\d+')


def form(players=8, **extra):
    data = {'setting': 'chalet', 'date': (datetime.date.today() + datetime.timedelta(days=10)).isoformat(),
            'time': '19:30', 'players': str(players), 'password': 'hostpass', 'consent': '1'}
    for i in range(players):
        data[f'name{i}'] = f'Guest {i}'
        data[f'email{i}'] = f'guest{i}@example.com'
    data.update(extra)
    return data


def new_game(players=8, **extra):
    host = A.app.test_client()
    r = host.post('/mystery/new', data=form(players, **extra))
    match = re.search(r'/mystery/([A-Z0-9]{6})/host', r.headers.get('Location', ''))
    return host, (match.group(1) if match else None)


def mail_for(guest_id):
    with open(os.path.join(OUTBOX, f'guest{guest_id}.eml'), 'rb') as f:
        msg = email.message_from_binary_file(f, policy=policy.default)
    text = msg.get_body(('plain',)).get_content()
    html = msg.get_body(('html',)).get_content()
    return msg, text, html


def open_link(guest_id):
    link = re.search(r'http://localhost(/mystery/invite/\S+)', mail_for(guest_id)[1]).group(1)
    client = A.app.test_client()
    response = client.get(link, follow_redirects=True)
    return client, response, link


def game_row(gid):
    culprit = db("SELECT culprit FROM mystery_games WHERE id=?", gid)[0][0]
    guests = db("SELECT id, character_id FROM mystery_guests WHERE game_id=? ORDER BY id", gid)
    return culprit, {c: i for i, c in guests}


class TestCreation(unittest.TestCase):
    def test_pages(self):
        c = A.app.test_client()
        self.assertIn(b'Murder mystery night', c.get('/').data)
        self.assertEqual(c.get('/mystery/').status_code, 200)
        self.assertEqual(c.get('/mystery/new').status_code, 200)

    def test_player_limits_and_validation(self):
        for players in (5, 21):
            self.assertIsNone(new_game(players)[1], players)
        self.assertIsNone(new_game(consent='')[1])
        self.assertIsNone(new_game(email1='guest0@example.com')[1])
        self.assertIsNone(new_game(email0='not an email')[1])
        self.assertIsNone(new_game(date='2000-01-01')[1])
        self.assertIsNone(new_game(setting='moon')[1])

    def test_twenty_players_get_distinct_roles(self):
        gid = new_game(20)[1]
        culprit, roles = game_row(gid)
        self.assertEqual(len(roles), 20)
        self.assertIn(culprit, SUSPECTS)
        gid = new_game(6)[1]
        self.assertEqual(sorted(game_row(gid)[1]), SUSPECTS)

    def test_creator_key(self):
        os.environ['MYSTERY_ADMIN_KEY'] = 'owner-key'
        try:
            self.assertIsNone(new_game()[1])
            self.assertIsNone(new_game(admin_key='wrong')[1])
            self.assertIsNotNone(new_game(admin_key='owner-key')[1])
        finally:
            del os.environ['MYSTERY_ADMIN_KEY']

    def test_on_render_without_disk_nothing_is_sent(self):
        host, gid = new_game()
        saved = os.environ['DB_PATH']
        os.environ['RENDER'] = 'true'
        os.environ['DB_PATH'] = os.path.join(A.BASE_DIR, 'data.db')  # inside the app folder: not a disk
        try:
            self.assertIsNone(new_game()[1])  # no creator key configured: creation is off
            r = host.post(f'/mystery/{gid}/send', follow_redirects=True)
            self.assertIn(b'permanent disk', r.data)
        finally:
            del os.environ['RENDER']
            os.environ['DB_PATH'] = saved
        self.assertEqual(db("SELECT COUNT(*) FROM mystery_guests WHERE game_id=? AND sent_at!=''", gid)[0][0], 0)

    def test_csrf(self):
        host, gid = new_game()
        self.assertEqual(host.post(f'/mystery/{gid}/send', no_csrf=True).status_code, 400)
        self.assertEqual(host.post(f'/mystery/{gid}/reveal', no_csrf=True).status_code, 400)


class TestSecrets(unittest.TestCase):
    def setUp(self):
        self.host, self.gid = new_game(10)
        self.host.post(f'/mystery/{self.gid}/send')
        self.culprit, self.roles = game_row(self.gid)

    def test_email_has_public_role_only(self):
        for role, guest_id in self.roles.items():
            msg, text, html = mail_for(guest_id)
            for body in (text, html):
                self.assertIn(f'PUBLIC-{role};', body)
                self.assertIn(f'DRESS-{role};', body)
                self.assertIn('/mystery/invite/', body)
                self.assertIsNone(SECRET_MARKS.search(body.encode()), role)
            self.assertIn(f'Name-{role};', msg['Subject'])

    def test_each_guest_sees_only_their_own_secrets(self):
        for role, guest_id in self.roles.items():
            client, page, _ = open_link(guest_id)
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'SECRET-{role};'.encode(), page.data)
            found = {m.group(0).decode() for m in SECRET_MARKS.finditer(page.data)}
            allowed = {f'SECRET-{role}', f'GOAL-{role}', f'ALIBI-{role}'}
            if role == self.culprit:
                allowed.add(f'NOTE-{role}')
            self.assertEqual(found, allowed)
            self.assertNotIn(b'CLUE-', page.data)
            self.assertEqual(page.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.get(f'/mystery/{self.gid}/state').get_json(), {'round': 0, 'revealed': False})

    def test_bad_links_and_strangers(self):
        _, _, link = open_link(next(iter(self.roles.values())))
        self.assertEqual(A.app.test_client().get(link[:-3] + 'aaa').status_code, 404)
        parts = link.split('.')
        self.assertEqual(A.app.test_client().get(f'{parts[0]}.999999.{parts[2]}').status_code, 404)
        stranger = A.app.test_client()
        self.assertEqual(stranger.get(f'/mystery/{self.gid}/me').status_code, 403)
        self.assertEqual(stranger.get(f'/mystery/{self.gid}/state').status_code, 403)
        self.assertEqual(stranger.get(f'/mystery/{self.gid}/host').status_code, 302)
        self.assertEqual(stranger.post(f'/mystery/{self.gid}/reveal').status_code, 302)

    def test_link_of_one_game_does_not_open_another(self):
        other = new_game(6)[1]
        client = open_link(next(iter(self.roles.values())))[0]
        self.assertEqual(client.get(f'/mystery/{other}/me').status_code, 403)

    def test_host_sees_no_secrets_unless_asking(self):
        for url in (f'/mystery/{self.gid}/host', f'/mystery/{self.gid}/script'):
            page = self.host.get(url).data
            self.assertIsNone(SECRET_MARKS.search(page), url)
            self.assertNotIn(b'/mystery/invite/', page)
        shown = self.host.post(f'/mystery/{self.gid}/script', data={'show': '1'}).data
        self.assertIn(f'SOLUTION-{self.culprit};'.encode(), shown)

    def test_playing_host_cannot_see_the_solution_before_the_reveal(self):
        host, gid = new_game(6, host_plays='1')
        page = host.post(f'/mystery/{gid}/script', data={'show': '1'}).data
        self.assertIsNone(SECRET_MARKS.search(page))
        host.post(f'/mystery/{gid}/reveal')
        page = host.post(f'/mystery/{gid}/script', data={'show': '1'}).data
        self.assertIn(b'SOLUTION-', page)

    def test_rounds_clues_vote_and_reveal(self):
        witnesses = [r for r in WITNESSES if r in self.roles][:3]
        clients = {role: open_link(gid)[0] for role, gid in self.roles.items()}
        anyone = clients['s1']
        self.host.post(f'/mystery/{self.gid}/round', data={'step': 'next'})
        page = anyone.get(f'/mystery/{self.gid}/me').data
        self.assertIn(f'CLUE-{self.culprit}-1;'.encode(), page)
        self.assertNotIn(f'CLUE-{self.culprit}-2;'.encode(), page)
        self.assertNotIn(b'Your accusation', page)
        anyone.post(f'/mystery/{self.gid}/vote', data={'suspect': 's2'})  # too early
        self.assertEqual(db("SELECT vote FROM mystery_guests WHERE id=?", self.roles['s1'])[0][0], '')
        for _ in range(5):
            self.host.post(f'/mystery/{self.gid}/round', data={'step': 'next'})
        self.assertEqual(anyone.get(f'/mystery/{self.gid}/state').get_json()['round'], 3)
        for role, client in clients.items():
            page = client.get(f'/mystery/{self.gid}/me').data
            clue_owners = set(re.findall(rb'CLUE-(s\d)-', page))
            self.assertEqual(clue_owners, {self.culprit.encode()})
            self.assertEqual(b'WHISPER-' in page, role in witnesses, role)
            self.assertNotIn(b'SOLUTION-', page)
        anyone.post(f'/mystery/{self.gid}/vote', data={'suspect': 'w1'})  # witnesses cannot be accused
        self.assertEqual(db("SELECT vote FROM mystery_guests WHERE id=?", self.roles['s1'])[0][0], '')
        anyone.post(f'/mystery/{self.gid}/vote', data={'suspect': 's2'})
        self.assertEqual(db("SELECT vote FROM mystery_guests WHERE id=?", self.roles['s1'])[0][0], 's2')
        self.host.post(f'/mystery/{self.gid}/reveal')
        self.assertIn(f'SOLUTION-{self.culprit};'.encode(), anyone.get(f'/mystery/{self.gid}/me').data)
        self.assertIn(b'accusation(s)', self.host.get(f'/mystery/{self.gid}/host').data)

    def test_rsvp_reminder_and_replace(self):
        role, guest_id = next(iter(self.roles.items()))
        client, _, old_link = open_link(guest_id)
        client.post(f'/mystery/{self.gid}/rsvp', data={'answer': 'yes'})
        self.assertEqual(db("SELECT rsvp FROM mystery_guests WHERE id=?", guest_id)[0][0], 'yes')
        self.host.post(f'/mystery/{self.gid}/remind')
        msg, text, _ = mail_for(guest_id)
        self.assertTrue(msg['Subject'].startswith('Reminder'))
        self.assertIn(old_link, text)  # a reminder does not break the first link
        self.host.post(f'/mystery/{self.gid}/guest/{guest_id}/replace',
                       data={'name': 'Substitute', 'email': 'sub@example.com', 'consent': '1'})
        self.assertEqual(client.get(f'/mystery/{self.gid}/me').status_code, 403)
        self.assertEqual(A.app.test_client().get(old_link).status_code, 404)
        self.host.post(f'/mystery/{self.gid}/send')
        self.assertIn('Dear Substitute', mail_for(guest_id)[1])
        self.assertEqual(open_link(guest_id)[1].status_code, 200)

    def test_data_deletion(self):
        self.host.post(f'/mystery/{self.gid}/delete-emails')
        self.assertEqual(db("SELECT COUNT(*) FROM mystery_guests WHERE game_id=? AND email!=''", self.gid)[0][0], 0)
        host, gid = new_game(6)
        db("UPDATE mystery_games SET event_date=? WHERE id=?",
           (datetime.date.today() - datetime.timedelta(days=8)).isoformat(), gid)
        host.get(f'/mystery/{gid}/host')
        self.assertEqual(db("SELECT COUNT(*) FROM mystery_guests WHERE game_id=? AND email!=''", gid)[0][0], 0)
        self.host.post(f'/mystery/{self.gid}/delete')
        self.assertEqual(db("SELECT COUNT(*) FROM mystery_guests WHERE game_id=?", self.gid)[0][0], 0)
        self.assertEqual(self.host.get(f'/mystery/{self.gid}/me').status_code, 403)


class TestTestRun(unittest.TestCase):
    """A rehearsal with one real guest and made-up others."""

    def test_only_the_first_guest_needs_an_email(self):
        host = A.app.test_client()
        data = {k: v for k, v in form(8).items() if not (k.startswith(('name', 'email')) and k[-1] != '0')}
        r = host.post('/mystery/new', data=dict(data, test_run='1'))
        gid = re.search(r'/mystery/([A-Z0-9]{6})/host', r.headers['Location']).group(1)
        rows = db("SELECT id, email, character_id FROM mystery_guests WHERE game_id=? ORDER BY id", gid)
        self.assertEqual([bool(e) for _, e, _ in rows], [True] + [False] * 7)
        host.post(f'/mystery/{gid}/send')
        sent = [i for i, _, _ in rows if os.path.exists(os.path.join(OUTBOX, f'guest{i}.eml'))]
        self.assertEqual(sent, [rows[0][0]])
        real, fake, fake_role = rows[0][0], rows[1][0], rows[1][2]
        page = host.post(f'/mystery/{gid}/guest/{fake}/open', follow_redirects=True).data
        self.assertIn(f'SECRET-{fake_role};'.encode(), page)
        self.assertEqual(host.post(f'/mystery/{gid}/guest/{real}/open').status_code, 403)
        self.assertEqual(A.app.test_client().post(f'/mystery/{gid}/guest/{fake}/open').status_code, 302)

    def test_real_games_have_no_shortcut(self):
        host, gid = new_game(6)
        guest = db("SELECT id FROM mystery_guests WHERE game_id=?", gid)[0][0]
        self.assertEqual(host.post(f'/mystery/{gid}/guest/{guest}/open').status_code, 403)
        host.post(f'/mystery/{gid}/delete-emails')  # no email left, still not a test game
        self.assertEqual(host.post(f'/mystery/{gid}/guest/{guest}/open').status_code, 403)
        self.assertNotIn(b"Open this guest", host.get(f'/mystery/{gid}/host').data)


class TestRealStory(unittest.TestCase):
    PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'private', 'last_toast.json')

    @unittest.skipUnless(os.path.isfile(PATH), 'private story not on this machine')
    def test_shape(self):
        with open(self.PATH, encoding='utf-8') as f:
            story = json.load(f)
        chars = story['characters']
        self.assertEqual(len(chars), 20)
        self.assertEqual([c['id'] for c in chars if c.get('suspect')], [c['id'] for c in chars[:6]])
        self.assertEqual(set(story['variants']), {c['id'] for c in chars[:6]})
        for c in chars:
            for key in ('name', 'title', 'dress', 'public', 'secret', 'goal', 'alibi'):
                self.assertTrue(c.get(key), (c['id'], key))
        for v in story['variants'].values():
            self.assertEqual((len(v['clues']), len(v['whispers'])), (3, 3))


if __name__ == '__main__':
    unittest.main()
