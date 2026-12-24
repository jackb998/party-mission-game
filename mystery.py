"""Murder mystery night: ready-made game with roles, email invitations and personal pages.

The story (with every secret) is NOT part of the repository: it is read from a private file.
Guests only ever receive their own role. Links are signed with the app secret key.
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import smtplib
import sqlite3
import time
from email.message import EmailMessage
from functools import wraps

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
bp = Blueprint('mystery', __name__, url_prefix='/mystery')

MIN_PLAYERS = 6
MAX_PLAYERS = 20
ROUNDS = 3
KEEP_EMAIL_DAYS = 7
ID_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
# Stand-ins for a test run, where only the first guest is a real person.
TEST_NAMES = ['Alex', 'Sam', 'Robin', 'Charlie', 'Jamie', 'Noor', 'Luca', 'Mika', 'Sasha', 'Jules',
              'Toni', 'Nico', 'Ari', 'Dana', 'Kim', 'Remy', 'Sol', 'Vic', 'Yael']
EMAIL_RE = re.compile(r'^[^@\s<>,;:"]+@[^@\s<>,;:"]+\.[A-Za-z]{2,}$')

SETTINGS = {
    'chalet': {'label': 'Snowed-in mountain chalet', 'venue': 'Larkspur Lodge, a snowed-in mountain chalet',
               'bg': '#132238', 'accent': '#c0392b'},
    'villa': {'label': '1920s lakeside villa', 'venue': 'Villa Ombra, a lakeside villa in the 1920s',
              'bg': '#2b1d14', 'accent': '#b08d57'},
    'yacht': {'label': 'Private yacht at night', 'venue': 'the Silver Gull, a private yacht far from shore',
              'bg': '#0b2a3a', 'accent': '#1f8a8a'},
}


# ==================== STORY ====================

def story_path():
    candidates = [os.environ.get('MYSTERY_STORY'), '/etc/secrets/last_toast.json',
                  os.path.join(BASE_DIR, 'last_toast.json'), os.path.join(BASE_DIR, 'private', 'last_toast.json')]
    return next((p for p in candidates if p and os.path.isfile(p)), None)


def load_story():
    path = story_path()
    if not path:
        return None
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def require_story():
    story = load_story()
    if not story:
        abort(404)
    return story


def characters(story):
    return {c['id']: c for c in story['characters']}


def fill(text, game):
    return (text or '').replace('{venue}', SETTINGS[game['setting']]['venue'])


# ==================== DATABASE ====================

def db():
    conn = sqlite3.connect(current_app.config['DB_PATH'], timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mystery_games (
            id TEXT PRIMARY KEY, host_hash TEXT NOT NULL, setting TEXT NOT NULL,
            event_date TEXT NOT NULL, event_time TEXT NOT NULL, culprit TEXT NOT NULL,
            host_plays INTEGER NOT NULL, round INTEGER NOT NULL DEFAULT 0,
            revealed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, test INTEGER NOT NULL DEFAULT 0
        )""")
    if 'test' not in [r[1] for r in conn.execute("PRAGMA table_info(mystery_games)")]:
        conn.execute("ALTER TABLE mystery_games ADD COLUMN test INTEGER NOT NULL DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mystery_guests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, name TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '', character_id TEXT NOT NULL,
            link_version INTEGER NOT NULL DEFAULT 1, rsvp TEXT NOT NULL DEFAULT '',
            consent_at TEXT NOT NULL, sent_at TEXT NOT NULL DEFAULT '',
            send_error TEXT NOT NULL DEFAULT '', changed_at TEXT NOT NULL DEFAULT '',
            vote TEXT NOT NULL DEFAULT ''
        )""")
    conn.commit()
    conn.close()


def get_game(gid):
    conn = db()
    game = conn.execute("SELECT * FROM mystery_games WHERE id=?", (gid,)).fetchone()
    conn.close()
    if not game:
        abort(404)
    return game


def get_guests(gid):
    conn = db()
    rows = conn.execute("SELECT * FROM mystery_guests WHERE game_id=? ORDER BY id", (gid,)).fetchall()
    conn.close()
    return rows


def run(sql, params=()):
    conn = db()
    conn.execute(sql, params)
    conn.commit()
    conn.close()


# ==================== LINKS, ACCESS ====================

def sign(gid, guest_id, version):
    key = current_app.secret_key.encode()
    digest = hmac.new(key, f"mystery:{gid}:{guest_id}:{version}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip('=')


def invite_url(guest):
    token = f"{guest['game_id']}.{guest['id']}.{sign(guest['game_id'], guest['id'], guest['link_version'])}"
    return url_for('mystery.invite', token=token, _external=True)


def current_guest(gid):
    """The guest of this game opened on this device, only while their link is still valid."""
    saved = session.get(f"mystery_guest:{gid}")
    if not saved:
        return None
    conn = db()
    guest = conn.execute("SELECT * FROM mystery_guests WHERE id=? AND game_id=?", (saved[0], gid)).fetchone()
    conn.close()
    if not guest or not hmac.compare_digest(saved[1], sign(gid, guest['id'], guest['link_version'])):
        return None
    return guest


def is_host(gid):
    return session.get(f"mystery_host:{gid}") is True


def host_required(view):
    @wraps(view)
    def wrapper(gid, *args, **kwargs):
        if not is_host(gid):
            return redirect(url_for('mystery.login', gid=gid))
        return view(gid, *args, **kwargs)
    return wrapper


def guest_required(view):
    @wraps(view)
    def wrapper(gid, *args, **kwargs):
        guest = current_guest(gid)
        if not guest:
            return render_template('mystery/message.html', title="Open your invitation",
                                   text="Use the personal link in your invitation email."), 403
        return view(gid, guest, *args, **kwargs)
    return wrapper


_failed = {}


def throttled(key):
    now = time.time()
    _failed[key] = [t for t in _failed.get(key, []) if now - t < 600]
    return len(_failed[key]) >= 10


def fail(key):
    _failed.setdefault(key, []).append(time.time())


def clean(value, limit):
    return ' '.join((value or '').split())[:limit]


# ==================== HOSTING RULES ====================

def on_render():
    return bool(os.environ.get('RENDER'))


def storage_is_permanent():
    """On Render the data survives only on a disk: DB_PATH must point outside the app folder."""
    if not on_render():
        return True
    path = os.environ.get('DB_PATH', '')
    return bool(path) and not os.path.abspath(path).startswith(BASE_DIR + os.sep)


def mail_configured():
    return bool(os.environ.get('MAIL_USER') and os.environ.get('MAIL_APP_PASSWORD'))


def send_blocker():
    """Why invitations cannot be sent now, or '' if they can."""
    if not storage_is_permanent():
        return "Add a permanent disk on Render first: without it every link would stop working."
    if on_render() and not mail_configured():
        return "Email is not set up yet (MAIL_USER and MAIL_APP_PASSWORD)."
    return ''


def creation_key_needed():
    """A public site must not let strangers send email from the owner's account."""
    return on_render() or bool(os.environ.get('MYSTERY_ADMIN_KEY'))


# ==================== EMAIL ====================

def build_email(story, game, guest, reminder=False):
    character = characters(story)[guest['character_id']]
    context = {
        'story': story, 'game': game, 'guest': guest, 'character': character,
        'setting': SETTINGS[game['setting']], 'public': fill(character['public'], game),
        'intro': fill(story['intro'], game), 'link': invite_url(guest), 'reminder': reminder,
        'keep_days': KEEP_EMAIL_DAYS,
    }
    msg = EmailMessage()
    prefix = "Reminder: " if reminder else ""
    msg['Subject'] = f"{prefix}You are {character['name']} — {story['title']}, {game['event_date']}"
    msg['From'] = os.environ.get('MAIL_USER', 'game@localhost')
    msg['To'] = guest['email']
    msg.set_content(render_template('mystery/email.txt', **context))
    msg.add_alternative(render_template('mystery/email.html', **context), subtype='html')
    return msg


def deliver(messages):
    """Send [(guest_id, message)]; returns {guest_id: error or ''}."""
    results = {}
    if not mail_configured():
        # Local testing only (send_blocker stops this on Render): write the emails to a folder.
        folder = os.environ.get('MYSTERY_OUTBOX', os.path.join(BASE_DIR, 'outbox'))
        os.makedirs(folder, exist_ok=True)
        for guest_id, msg in messages:
            with open(os.path.join(folder, f"guest{guest_id}.eml"), 'wb') as f:
                f.write(bytes(msg))
            results[guest_id] = ''
        return results
    try:
        with smtplib.SMTP_SSL(os.environ.get('MAIL_HOST', 'smtp.gmail.com'),
                              int(os.environ.get('MAIL_PORT', 465)), timeout=20) as smtp:
            smtp.login(os.environ['MAIL_USER'], os.environ['MAIL_APP_PASSWORD'].replace(' ', ''))
            for guest_id, msg in messages:
                try:
                    smtp.send_message(msg)
                    results[guest_id] = ''
                except smtplib.SMTPException as e:
                    results[guest_id] = type(e).__name__
    except (OSError, smtplib.SMTPException) as e:
        for guest_id, _ in messages:
            results.setdefault(guest_id, type(e).__name__)
    return results


def send_to(gid, guests, reminder=False):
    blocker = send_blocker()
    if blocker:
        flash(blocker)
        return
    story, game = require_story(), get_game(gid)
    guests = [g for g in guests if g['email']]
    if not guests:
        flash("Nobody to write to.")
        return
    results = deliver([(g['id'], build_email(story, game, g, reminder)) for g in guests])
    now = datetime.datetime.now().isoformat(timespec='minutes')
    for guest_id, error in results.items():
        if error:
            run("UPDATE mystery_guests SET send_error=? WHERE id=?", (error, guest_id))
        else:
            run("UPDATE mystery_guests SET send_error='', sent_at=? WHERE id=?", (now, guest_id))
    failed = sum(1 for e in results.values() if e)
    flash(f"Sent {len(results) - failed} email(s)." + (f" {failed} failed." if failed else ''))
    if not mail_configured():
        flash("Test mode: the emails were saved in the outbox folder, not sent.")


# ==================== REQUEST HOOKS ====================

@bp.before_request
def purge_old_emails():
    limit = (datetime.date.today() - datetime.timedelta(days=KEEP_EMAIL_DAYS)).isoformat()
    run("UPDATE mystery_guests SET email='' WHERE email!='' AND game_id IN "
        "(SELECT id FROM mystery_games WHERE event_date < ?)", (limit,))


@bp.after_request
def private_headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


# ==================== HOST: CREATE AND LOGIN ====================

@bp.route('/', methods=['GET', 'POST'])
def home():
    if request.method == 'POST':
        gid = clean(request.form.get('gid', ''), 12).upper()
        conn = db()
        found = conn.execute("SELECT 1 FROM mystery_games WHERE id=?", (gid,)).fetchone()
        conn.close()
        if found:
            return redirect(url_for('mystery.host', gid=gid))
        flash("No murder mystery with that code.")
    return render_template('mystery/home.html', story=load_story())


@bp.route('/new', methods=['GET', 'POST'])
def new():
    story = require_story()
    max_players = min(MAX_PLAYERS, len(story['characters']))
    page = lambda: render_template('mystery/new.html', story=story, settings=SETTINGS,
                                   min_players=MIN_PLAYERS, max_players=max_players,
                                   key_needed=creation_key_needed(), form=request.form,
                                   today=datetime.date.today().isoformat(), keep_days=KEEP_EMAIL_DAYS)
    if request.method == 'GET':
        return page()

    if creation_key_needed():
        key = os.environ.get('MYSTERY_ADMIN_KEY', '')
        who = ('create', request.remote_addr)
        if not key:
            flash("Creating a murder mystery is switched off: MYSTERY_ADMIN_KEY is not set.")
            return page()
        if throttled(who) or not hmac.compare_digest(request.form.get('admin_key', '').encode(), key.encode()):
            fail(who)
            flash("Wrong creator key.")
            return page()

    errors = []
    setting = request.form.get('setting', '')
    if setting not in SETTINGS:
        errors.append("Choose a setting.")
    try:
        date = datetime.date.fromisoformat(request.form.get('date', ''))
        if date < datetime.date.today():
            errors.append("The date is in the past.")
    except ValueError:
        date = None
        errors.append("Choose a date.")
    event_time = request.form.get('time', '')
    if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', event_time):
        errors.append("Choose a time.")
    try:
        players = int(request.form.get('players', ''))
    except ValueError:
        players = 0
    if not MIN_PLAYERS <= players <= max_players:
        errors.append(f"Players must be between {MIN_PLAYERS} and {max_players}.")
        players = 0
    password = request.form.get('password', '')
    if len(password) < 6:
        errors.append("Host password: at least 6 characters.")
    if not request.form.get('consent'):
        errors.append("Confirm that your guests agreed to receive the invitation.")

    test_run = bool(request.form.get('test_run'))
    guests = []
    for i in range(players):
        if test_run and i > 0:
            guests.append((f"{TEST_NAMES[i - 1]} (test)", ''))
            continue
        name = clean(request.form.get(f'name{i}', ''), 40)
        email = clean(request.form.get(f'email{i}', ''), 120).lower()
        if not name or not EMAIL_RE.match(email):
            errors.append(f"Guest {i + 1}: write a name and a valid email.")
        guests.append((name, email))
    if len({e for _, e in guests if e}) != len([e for _, e in guests if e]):
        errors.append("Each guest needs their own email address.")

    if errors:
        for e in errors[:6]:
            flash(e)
        return page()

    suspects = [c['id'] for c in story['characters'] if c.get('suspect')]
    roles = [c['id'] for c in story['characters']][:players]  # the suspects come first in the file
    random.SystemRandom().shuffle(roles)
    now = datetime.datetime.now().isoformat(timespec='seconds')

    conn = db()
    while True:
        gid = ''.join(secrets.choice(ID_ALPHABET) for _ in range(6))
        if not conn.execute("SELECT 1 FROM mystery_games WHERE id=?", (gid,)).fetchone():
            break
    conn.execute("INSERT INTO mystery_games (id, host_hash, setting, event_date, event_time, culprit, host_plays, created_at, test) "
                 "VALUES (?,?,?,?,?,?,?,?,?)",
                 (gid, generate_password_hash(password), setting, date.isoformat(), event_time,
                  secrets.choice(suspects), 1 if request.form.get('host_plays') else 0, now, 1 if test_run else 0))
    conn.executemany("INSERT INTO mystery_guests (game_id, name, email, character_id, consent_at) VALUES (?,?,?,?,?)",
                     [(gid, n, e, role, now) for (n, e), role in zip(guests, roles)])
    conn.commit()
    conn.close()
    session[f"mystery_host:{gid}"] = True
    session.permanent = True
    flash("Your mystery is ready. Check the list, then send the invitations.")
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/login', methods=['GET', 'POST'])
def login(gid):
    game = get_game(gid)
    if request.method == 'POST':
        who = (gid, request.remote_addr)
        if throttled(who):
            flash("Too many attempts. Try again in a few minutes.")
        elif check_password_hash(game['host_hash'], request.form.get('password', '')):
            session[f"mystery_host:{gid}"] = True
            session.permanent = True
            return redirect(url_for('mystery.host', gid=gid))
        else:
            fail(who)
            flash("Wrong password.")
    return render_template('mystery/login.html', game=game, setting=SETTINGS[game['setting']])


# ==================== HOST: DASHBOARD AND SCRIPT ====================

@bp.route('/<gid>/host')
@host_required
def host(gid):
    story, game = require_story(), get_game(gid)
    guests = get_guests(gid)
    chars = characters(story)
    votes = {}
    if game['revealed']:
        for g in guests:
            if g['vote']:
                votes[chars[g['vote']]['name']] = votes.get(chars[g['vote']]['name'], 0) + 1
    return render_template('mystery/host.html', story=story, game=game, setting=SETTINGS[game['setting']],
                           guests=guests, names={k: c['name'] for k, c in chars.items()},
                           rounds=ROUNDS, blocker=send_blocker(), votes=votes,
                           culprit=chars[game['culprit']]['name'] if game['revealed'] else None,
                           voted=sum(1 for g in guests if g['vote']))


@bp.route('/<gid>/script', methods=['GET', 'POST'])
@host_required
def script(gid):
    """The evening's script. Secrets are loaded only if the host asks, and never for a host who plays."""
    story, game = require_story(), get_game(gid)
    may_see = bool(game['revealed']) or not game['host_plays']
    show = may_see and request.method == 'POST' and request.form.get('show') == '1'
    chars = characters(story)
    variant = story['variants'][game['culprit']]
    rounds = []
    for i, r in enumerate(story['rounds'][:ROUNDS]):
        rounds.append({'title': r['title'], 'narration': fill(r['narration'], game), 'tip': fill(r.get('host_tip'), game),
                       'clue': fill(variant['clues'][i], game) if (i < game['round'] or show) else None})
    secret = None
    if show:
        secret = {'culprit': chars[game['culprit']]['name'], 'solution': fill(variant['solution'], game),
                  'roles': [(g['name'], chars[g['character_id']]) for g in get_guests(gid)]}
    return render_template('mystery/script.html', story=story, game=game, setting=SETTINGS[game['setting']],
                           intro=fill(story['intro'], game), rounds=rounds, secret=secret, may_see=may_see, fill=fill)


@bp.route('/<gid>/send', methods=['POST'])
@host_required
def send(gid):
    send_to(gid, [g for g in get_guests(gid) if not g['sent_at']])
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/remind', methods=['POST'])
@host_required
def remind(gid):
    send_to(gid, [g for g in get_guests(gid) if g['sent_at'] and g['rsvp'] != 'no'], reminder=True)
    return redirect(url_for('mystery.host', gid=gid))


def guest_of(gid, guest_id):
    conn = db()
    guest = conn.execute("SELECT * FROM mystery_guests WHERE id=? AND game_id=?", (guest_id, gid)).fetchone()
    conn.close()
    if not guest:
        abort(404)
    return guest


@bp.route('/<gid>/guest/<int:guest_id>/resend', methods=['POST'])
@host_required
def resend(gid, guest_id):
    send_to(gid, [guest_of(gid, guest_id)])
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/guest/<int:guest_id>/open', methods=['POST'])
@host_required
def open_as(gid, guest_id):
    """Test runs only: the host looks at the page of a made-up guest (never of a real one)."""
    game, guest = get_game(gid), guest_of(gid, guest_id)
    if not game['test'] or guest['email']:
        abort(403)
    session[f"mystery_guest:{gid}"] = [guest['id'], sign(gid, guest['id'], guest['link_version'])]
    return redirect(url_for('mystery.me', gid=gid))


@bp.route('/<gid>/guest/<int:guest_id>/replace', methods=['POST'])
@host_required
def replace(gid, guest_id):
    """Another person takes this role: the previous link stops working."""
    guest_of(gid, guest_id)
    name = clean(request.form.get('name', ''), 40)
    email = clean(request.form.get('email', ''), 120).lower()
    if not name or not EMAIL_RE.match(email) or not request.form.get('consent'):
        flash("Write a name, a valid email and confirm their consent.")
    elif any(g['email'] == email and g['id'] != guest_id for g in get_guests(gid)):
        flash("That email is already on the list.")
    else:
        now = datetime.datetime.now().isoformat(timespec='minutes')
        run("UPDATE mystery_guests SET name=?, email=?, link_version=link_version+1, rsvp='', vote='', "
            "sent_at='', send_error='', consent_at=?, changed_at=? WHERE id=? AND game_id=?",
            (name, email, now, now, guest_id, gid))
        flash("Guest replaced. The old link no longer works: send the new invitation.")
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/round', methods=['POST'])
@host_required
def change_round(gid):
    step = 1 if request.form.get('step') == 'next' else -1
    run("UPDATE mystery_games SET round=MIN(?, MAX(0, round+?)) WHERE id=?", (ROUNDS, step, gid))
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/reveal', methods=['POST'])
@host_required
def reveal(gid):
    run("UPDATE mystery_games SET revealed=1, round=? WHERE id=?", (ROUNDS, gid))
    flash("The truth is out: every guest now sees the solution.")
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/delete-emails', methods=['POST'])
@host_required
def delete_emails(gid):
    run("UPDATE mystery_guests SET email='' WHERE game_id=?", (gid,))
    flash("All email addresses have been deleted.")
    return redirect(url_for('mystery.host', gid=gid))


@bp.route('/<gid>/delete', methods=['POST'])
@host_required
def delete_game(gid):
    run("DELETE FROM mystery_guests WHERE game_id=?", (gid,))
    run("DELETE FROM mystery_games WHERE id=?", (gid,))
    session.pop(f"mystery_host:{gid}", None)
    flash("The game and all guest data have been deleted.")
    return redirect(url_for('mystery.home'))


# ==================== GUESTS ====================

@bp.route('/invite/<token>')
def invite(token):
    """Personal link from the email: remember the guest, then move to a clean address."""
    parts = token.split('.')
    if len(parts) == 3 and parts[1].isdigit() and len(parts[1]) < 10:
        gid, guest_id, signature = parts
        conn = db()
        guest = conn.execute("SELECT * FROM mystery_guests WHERE id=? AND game_id=?", (int(guest_id), gid)).fetchone()
        conn.close()
        if guest and hmac.compare_digest(signature.encode(), sign(gid, guest['id'], guest['link_version']).encode()):
            session[f"mystery_guest:{gid}"] = [guest['id'], signature]
            session.permanent = True
            return redirect(url_for('mystery.me', gid=gid))
    return render_template('mystery/message.html', title="This link is not valid",
                           text="It may have been replaced. Ask your host for a new invitation."), 404


@bp.route('/<gid>/me')
@guest_required
def me(gid, guest):
    story, game = require_story(), get_game(gid)
    chars = characters(story)
    mine = chars[guest['character_id']]
    variant = story['variants'][game['culprit']]
    is_culprit = guest['character_id'] == game['culprit']

    role = {k: fill(mine.get(k), game) for k in ('name', 'title', 'dress', 'public', 'secret', 'goal', 'alibi')}
    clues = [{'title': story['rounds'][i]['title'], 'text': fill(variant['clues'][i], game)}
             for i in range(game['round'])]
    # The first three witnesses present get a private observation from round 2.
    whisper = None
    if game['round'] >= 2:
        present = {g['character_id'] for g in get_guests(gid)}
        witnesses = [c['id'] for c in story['characters'] if not c.get('suspect') and c['id'] in present]
        if guest['character_id'] in witnesses[:3]:
            whisper = fill(variant['whispers'][witnesses.index(guest['character_id'])], game)
    solution = None
    if game['revealed']:
        solution = {'culprit': chars[game['culprit']]['name'], 'text': fill(variant['solution'], game)}
    suspects = [(c['id'], c['name'], c['title']) for c in story['characters'] if c.get('suspect')]
    cast = [(chars[g['character_id']]['name'], chars[g['character_id']]['title'], g['name']) for g in get_guests(gid)]
    return render_template('mystery/guest.html', story=story, game=game, setting=SETTINGS[game['setting']],
                           guest=guest, role=role, intro=fill(story['intro'], game), clues=clues,
                           culprit_note=fill(variant['culprit_note'], game) if is_culprit else None,
                           whisper=whisper, solution=solution, suspects=suspects, cast=cast,
                           can_vote=game['round'] >= ROUNDS and not game['revealed'],
                           keep_days=KEEP_EMAIL_DAYS, hosting=is_host(gid))


@bp.route('/<gid>/rsvp', methods=['POST'])
@guest_required
def rsvp(gid, guest):
    answer = request.form.get('answer')
    if answer in ('yes', 'no'):
        run("UPDATE mystery_guests SET rsvp=? WHERE id=?", (answer, guest['id']))
        flash("See you there!" if answer == 'yes' else "Thanks for telling us.")
    return redirect(url_for('mystery.me', gid=gid))


@bp.route('/<gid>/vote', methods=['POST'])
@guest_required
def vote(gid, guest):
    story, game = require_story(), get_game(gid)
    choice = request.form.get('suspect', '')
    if game['round'] >= ROUNDS and not game['revealed'] and \
            any(c['id'] == choice and c.get('suspect') for c in story['characters']):
        run("UPDATE mystery_guests SET vote=? WHERE id=?", (choice, guest['id']))
        flash("Your accusation is recorded.")
    return redirect(url_for('mystery.me', gid=gid))


@bp.route('/<gid>/state')
def state(gid):
    """Polled by guest pages: only the round number and whether the truth is out."""
    if not current_guest(gid) and not is_host(gid):
        abort(403)
    game = get_game(gid)
    return {'round': game['round'], 'revealed': bool(game['revealed'])}
