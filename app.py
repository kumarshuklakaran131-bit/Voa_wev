#!/usr/bin/env python3
# BPS HOST v2 - Telegram Bot Hosting Panel
# Local: pip install -r requirements.txt && python app.py
import os, sys, json, time, shutil, sqlite3, zipfile, subprocess, threading, secrets, tempfile
from functools import wraps
from flask import Flask, request, session, redirect, render_template, jsonify, flash, abort, send_file
from jinja2 import DictLoader
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
try:
    import psutil
except Exception:
    psutil = None

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.getenv('DATA_DIR', os.path.join(BASE, 'data')); BOTS = os.path.join(DATA, 'bots'); DB = os.path.join(DATA, 'panel.db')
os.makedirs(BOTS, exist_ok=True)
ACCESS_CODE = os.getenv('ACCESS_CODE', 'BPS-2026')      # website kholne ka admin code
ADMIN_USER = os.getenv('ADMIN_USER', 'admin')
ADMIN_PASS = os.getenv('ADMIN_PASS', 'admin123')
PANEL = os.getenv('PANEL_NAME', 'BPS HOST')
ADMIN_EMAIL = os.getenv('ADMIN_EMAIL', 'deepakkumarshukla15@gmail.com').strip()   # admin ka Gmail
HIDE = {'__pycache__', '.git', 'venv', 'node_modules'}

app = Flask(__name__)
kf = os.path.join(DATA, 'secret.key')
if not os.path.exists(kf):
    open(kf, 'w').write(secrets.token_hex(32))
app.secret_key = open(kf).read()
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024
PROCS, WANT = {}, set()

# ---------------- database ----------------
def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init():
    c = db()
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password TEXT,
      role TEXT DEFAULT 'user', max_bots INT DEFAULT 3, banned INT DEFAULT 0, created TEXT);
      CREATE TABLE IF NOT EXISTS bots(id INTEGER PRIMARY KEY, owner INT, name TEXT, token TEXT, admin_id TEXT,
      main_file TEXT DEFAULT 'main.py', env TEXT DEFAULT '', auto_restart INT DEFAULT 1, created TEXT);''')
    if not c.execute('SELECT 1 FROM users WHERE username=?', (ADMIN_USER,)).fetchone():
        c.execute('INSERT INTO users(username,password,role,max_bots,created) VALUES(?,?,?,?,?)',
                  (ADMIN_USER, generate_password_hash(ADMIN_PASS), 'admin', 999, time.ctime()))
    for q in ("ALTER TABLE users ADD COLUMN plan_id INT DEFAULT 1", "ALTER TABLE users ADD COLUMN plan_exp REAL DEFAULT 0",
              "ALTER TABLE bots ADD COLUMN start_cmd TEXT DEFAULT ''", "ALTER TABLE bots ADD COLUMN want INT DEFAULT 0", "ALTER TABLE users ADD COLUMN email TEXT", "ALTER TABLE users ADD COLUMN label TEXT DEFAULT ''", "ALTER TABLE users ADD COLUMN expires REAL",
              "ALTER TABLE users ADD COLUMN days INT DEFAULT 0", "ALTER TABLE users ADD COLUMN storage_mb INT DEFAULT 50", "ALTER TABLE users ADD COLUMN ram_mb INT DEFAULT 256", "ALTER TABLE users ADD COLUMN allow_cmd INT DEFAULT 0"):
        try: c.execute(q)
        except Exception: pass
    c.executescript('''CREATE TABLE IF NOT EXISTS plans(id INTEGER PRIMARY KEY, name TEXT, price REAL, days INT, max_bots INT,
      storage_mb INT, ram_mb INT, allow_cmd INT, descr TEXT); CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT); CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, uid INT, plan_id INT, amount REAL, utr TEXT, status TEXT DEFAULT 'pending', created REAL);''')
    if not c.execute('SELECT 1 FROM plans').fetchone():
        c.execute("INSERT INTO plans VALUES(1,'Free',0,0,1,50,256,0,'Basic free hosting')")
        c.execute("INSERT INTO plans VALUES(2,'Premium',99,30,5,500,512,1,'Priority hosting + commands')")
    c.execute("DELETE FROM users WHERE role='admin'")   # ab koi password/admin user nahi, sirf KEY
    c.commit(); c.close()

SET_DEF = {'site_name': PANEL, 'announcement': '', 'allow_register': '1', 'maintenance': '0', 'upi': '', 'support': '', 'currency': '₹'}
def S(k):
    c = db(); x = c.execute('SELECT v FROM settings WHERE k=?', (k,)).fetchone(); c.close()
    return x['v'] if x else SET_DEF.get(k, '')



def used_mb(uid):
    c = db(); ids = [x['id'] for x in c.execute('SELECT id FROM bots WHERE owner=?', (uid,))]; c.close(); t = 0
    for i in ids:
        for dp, _, fn in os.walk(bdir(i)):
            for f in fn:
                try: t += os.path.getsize(os.path.join(dp, f))
                except Exception: pass
    return round(t / 1048576, 2)

def setwant(bid, v):
    c = db(); c.execute('UPDATE bots SET want=? WHERE id=?', (v, bid)); c.commit(); c.close()

# ---------------- helpers ----------------
def me():
    if 'uid' not in session: return None
    c = db(); u = c.execute('SELECT * FROM users WHERE id=?', (session['uid'],)).fetchone(); c.close()
    return u

def login_required(f):
    @wraps(f)
    def w(*a, **k):
        u = me()
        if not u or u['banned'] or (u['expires'] or 0) < time.time(): session.pop('uid', None); flash('Key expire ya block ho gayi'); return redirect('/gate')
        if S('maintenance') == '1' and u['role'] != 'admin': return 'Maintenance chal raha hai, thodi der baad aao 🛠', 503
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    @login_required
    def w(*a, **k):
        if me()['role'] != 'admin': abort(403)
        return f(*a, **k)
    return w

def getbot(bid):
    c = db(); b = c.execute('SELECT * FROM bots WHERE id=?', (bid,)).fetchone(); c.close()
    u = me()
    if not b or (u['role'] != 'admin' and b['owner'] != u['id']): abort(404)
    return b

def bdir(bid):
    p = os.path.join(BOTS, str(bid)); os.makedirs(p, exist_ok=True); return p

def safe(bid, rel):
    root = os.path.realpath(bdir(bid)); p = os.path.realpath(os.path.join(root, rel or ''))
    if p != root and not p.startswith(root + os.sep): abort(400)
    return p

def running(bid):
    p = PROCS.get(bid); return bool(p and p.poll() is None)

def start_bot(b):
    stop_bot(b['id'], keep=True)
    d = bdir(b['id']); main = os.path.join(d, b['main_file'])
    log = open(os.path.join(d, 'bot.log'), 'a')
    if not os.path.exists(main):
        log.write(f"[PANEL] {b['main_file']} nahi mila, pehle file upload karo\n"); log.close(); return False
    env = os.environ.copy()
    env.update({'BOT_TOKEN': b['token'] or '', 'TOKEN': b['token'] or '', 'API_TOKEN': b['token'] or '',
                'ADMIN_ID': b['admin_id'] or '', 'OWNER_ID': b['admin_id'] or '', 'PYTHONUNBUFFERED': '1'})
    for line in (b['env'] or '').splitlines():
        if '=' in line and not line.strip().startswith('#'):
            k, v = line.split('=', 1); env[k.strip()] = v.strip()
    log.write(f"\n[PANEL] ===== START {time.ctime()} =====\n"); log.flush()
    import shlex
    cmd = shlex.split(b['start_cmd']) if b['start_cmd'] else (['node', main] if main.endswith('.js') else [sys.executable, '-u', main])
    PROCS[b['id']] = subprocess.Popen(cmd, cwd=d, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    WANT.add(b['id']); setwant(b['id'], 1); return True

def stop_bot(bid, keep=False):
    p = PROCS.get(bid)
    if p and p.poll() is None:
        try:
            if psutil:
                for ch in psutil.Process(p.pid).children(recursive=True): ch.kill()
            p.terminate(); p.wait(5)
        except Exception:
            try: p.kill()
            except Exception: pass
    if not keep: WANT.discard(bid); setwant(bid, 0)

def watchdog():
    while True:
        time.sleep(10)
        try:
            c = db(); rows = c.execute('SELECT * FROM bots WHERE auto_restart=1').fetchall(); c.close()
            for b in rows:
                if b['id'] in WANT and not running(b['id']): start_bot(b)
            for bid, p in list(PROCS.items()):
                if p.poll() is not None: continue
                c = db(); x = c.execute('SELECT u.ram_mb,u.expires,u.banned FROM bots b JOIN users u ON u.id=b.owner WHERE b.id=?', (bid,)).fetchone(); c.close()
                if not x: continue
                why = 'Key expire/block ho gayi' if (x['banned'] or (x['expires'] or 0) < time.time()) else ('RAM limit cross hui' if psutil and stats(bid)['mem'] > (x['ram_mb'] or 256) else '')
                if why: stop_bot(bid); open(os.path.join(bdir(bid), 'bot.log'), 'a').write(f'[PANEL] {why} - bot band\n')
        except Exception: pass

def stats(bid):
    p = PROCS.get(bid)
    if psutil and p and p.poll() is None:
        try:
            pr = psutil.Process(p.pid)
            return {'mem': round(pr.memory_info().rss / 1048576, 1), 'cpu': pr.cpu_percent(0.1),
                    'up': int(time.time() - pr.create_time())}
        except Exception: pass
    return {'mem': 0, 'cpu': 0, 'up': 0}

def tree(bid):
    root = bdir(bid); out = []
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in HIDE]
        for f in fn:
            p = os.path.join(dp, f); out.append((os.path.relpath(p, root), os.path.getsize(p)))
    return sorted(out)

def extract_zip(path, dest):
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if not n.startswith('__MACOSX')]
        tops = {n.split('/')[0] for n in names}
        strip = len(tops) == 1 and all('/' in n for n in names if n.strip('/') != list(tops)[0])
        for n in names:
            rel = n.split('/', 1)[1] if strip and '/' in n else n
            if not rel or rel.endswith('/'): continue
            t = os.path.realpath(os.path.join(dest, rel))
            if not t.startswith(os.path.realpath(dest) + os.sep): continue
            os.makedirs(os.path.dirname(t), exist_ok=True)
            with z.open(n) as s, open(t, 'wb') as o: shutil.copyfileobj(s, o)

def bg(cmd, bid, cwd):
    def run():
        with open(os.path.join(bdir(bid), 'bot.log'), 'a') as l:
            l.write(f"\n[PANEL] $ {' '.join(cmd)}\n"); l.flush()
            subprocess.run(cmd, cwd=cwd, stdout=l, stderr=subprocess.STDOUT)
            l.write("[PANEL] done\n")
    threading.Thread(target=run, daemon=True).start()

# ---------------- auth routes ----------------


@app.route('/logout')
def logout(): session.clear(); return redirect('/gate')

# ---------------- dashboard ----------------
@app.route('/')
@login_required
def home():
    u = me(); c = db()
    rows = c.execute('SELECT * FROM bots' if u['role'] == 'admin' else 'SELECT * FROM bots WHERE owner=?',
                     () if u['role'] == 'admin' else (u['id'],)).fetchall(); c.close()
    bots = [dict(b, run=running(b['id']), **stats(b['id'])) for b in rows]
    sysinfo = {}
    if psutil:
        sysinfo = {'cpu': psutil.cpu_percent(), 'ram': psutil.virtual_memory().percent, 'disk': psutil.disk_usage('/').percent}
    return render_template('home', u=u, bots=bots, sys=sysinfo, plan=eff_plan(u), used=used_mb(u['id']))

@app.route('/bot/new', methods=['POST'])
@login_required
def bot_new():
    u = me(); c = db()
    n = c.execute('SELECT COUNT(*) FROM bots WHERE owner=?', (u['id'],)).fetchone()[0]
    if u['role'] != 'admin' and n >= plan_of(u)['max_bots']: flash('Plan ki bot limit poori ho gayi, upgrade karo'); return redirect('/')
    cur = c.execute('INSERT INTO bots(owner,name,token,admin_id,main_file,created) VALUES(?,?,?,?,?,?)',
                    (u['id'], request.form['name'] or 'My Bot', request.form.get('token', ''),
                     request.form.get('admin_id', ''), request.form.get('main_file') or 'main.py', time.ctime()))
    c.commit(); bid = cur.lastrowid; c.close(); bdir(bid); return redirect(f'/bot/{bid}')

@app.route('/bot/<int:bid>')
@login_required
def bot_page(bid):
    b = getbot(bid); return render_template('bot', u=me(), b=b, run=running(bid), files=tree(bid), st=stats(bid), panel=PANEL)

@app.route('/bot/<int:bid>/settings', methods=['POST'])
@login_required
def bot_settings(bid):
    getbot(bid); f = request.form; c = db()
    c.execute('UPDATE bots SET name=?,token=?,admin_id=?,main_file=?,env=?,auto_restart=?,start_cmd=? WHERE id=?',
              (f['name'], f['token'].strip(), f['admin_id'].strip(), f['main_file'].strip() or 'main.py',
               f['env'], 1 if f.get('auto') else 0, f.get('start_cmd', '').strip(), bid))
    c.commit(); c.close(); flash('Settings save ho gayi'); return redirect(f'/bot/{bid}')

@app.route('/bot/<int:bid>/do/<act>')
@login_required
def bot_do(bid, act):
    b = getbot(bid); d = bdir(bid)
    if act == 'start': start_bot(b)
    elif act == 'stop': stop_bot(bid)
    elif act == 'restart': start_bot(b)
    elif act == 'install':
        if os.path.exists(os.path.join(d, 'requirements.txt')):
            bg([sys.executable, '-m', 'pip', 'install', '-r', 'requirements.txt'], bid, d)
        else: flash('requirements.txt nahi mili')
    elif act == 'clearlog': open(os.path.join(d, 'bot.log'), 'w').close()
    elif act == 'delete':
        stop_bot(bid); shutil.rmtree(d, ignore_errors=True)
        c = db(); c.execute('DELETE FROM bots WHERE id=?', (bid,)); c.commit(); c.close(); return redirect('/')
    return redirect(f'/bot/{bid}')

@app.route('/bot/<int:bid>/logs')
@login_required
def bot_logs(bid):
    getbot(bid); p = os.path.join(bdir(bid), 'bot.log'); t = ''
    if os.path.exists(p):
        with open(p, 'rb') as f:
            f.seek(0, 2); s = f.tell(); f.seek(max(0, s - 30000)); t = f.read().decode('utf-8', 'replace')
    return jsonify(log=t, run=running(bid), **stats(bid))

# ---------------- files / deploy ----------------
@app.route('/bot/<int:bid>/upload', methods=['POST'])
@login_required
def upload(bid):
    b = getbot(bid); d = bdir(bid); u = me()
    if u['role'] != 'admin':
        rem = (plan_of(u)['storage_mb'] - used_mb(b['owner'])) * 1048576
        if rem <= 0 or (request.content_length or 0) > rem: flash('Storage quota poori ho gayi, plan upgrade karo'); return redirect(f'/bot/{bid}')
    for f in request.files.getlist('files'):
        if not f.filename: continue
        name = secure_filename(f.filename)
        if name.lower().endswith('.zip'):
            tmp = os.path.join(tempfile.gettempdir(), secrets.token_hex(6) + '.zip'); f.save(tmp)
            try: extract_zip(tmp, d)
            except Exception as e: flash(f'ZIP error: {e}')
            os.remove(tmp)
        else: f.save(os.path.join(d, name))
    flash('Upload / Deploy ho gaya'); return redirect(f'/bot/{bid}')

@app.route('/bot/<int:bid>/git', methods=['POST'])
@login_required
def git_deploy(bid):
    getbot(bid); url = request.form['url'].strip()
    if not url.startswith(('https://', 'http://')): flash('Sirf http(s) git URL'); return redirect(f'/bot/{bid}')
    tmp = tempfile.mkdtemp()
    r = subprocess.run(['git', 'clone', '--depth', '1', url, tmp], capture_output=True, text=True)
    if r.returncode: flash('Git error: ' + r.stderr[-200:])
    else:
        shutil.rmtree(os.path.join(tmp, '.git'), ignore_errors=True)
        shutil.copytree(tmp, bdir(bid), dirs_exist_ok=True); flash('GitHub se deploy ho gaya')
    shutil.rmtree(tmp, ignore_errors=True); return redirect(f'/bot/{bid}')

@app.route('/bot/<int:bid>/file', methods=['GET', 'POST'])
@login_required
def file_edit(bid):
    b = getbot(bid); rel = request.values.get('path', ''); p = safe(bid, rel)
    if request.method == 'POST':
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, 'w', encoding='utf-8').write(request.form['content'].replace('\r\n', '\n')); flash('File save ho gayi')
        return redirect(f'/bot/{bid}')
    txt = open(p, encoding='utf-8', errors='replace').read() if os.path.isfile(p) else ''
    return render_template('edit', b=b, rel=rel, txt=txt, panel=PANEL, u=me())

@app.route('/bot/<int:bid>/filedel')
@login_required
def file_del(bid):
    getbot(bid); p = safe(bid, request.args.get('path', ''))
    if os.path.isfile(p): os.remove(p)
    return redirect(f'/bot/{bid}')

# ---------------- admin ----------------


@app.route('/bot/<int:bid>/cmd', methods=['POST'])
@login_required
def run_cmd(bid):
    getbot(bid); u = me()
    if u['role'] != 'admin' and not plan_of(u)['allow_cmd']: flash('Is plan me command allowed nahi, upgrade karo'); return redirect(f'/bot/{bid}')
    import shlex; bg(shlex.split(request.form['cmd']), bid, bdir(bid)); flash('Command chal gayi, Logs dekho'); return redirect(f'/bot/{bid}')







def keepalive():   # Render service ko jagaye rakhta hai
    import urllib.request
    url = os.getenv('RENDER_EXTERNAL_URL')
    while url:
        time.sleep(540)
        try: urllib.request.urlopen(url + '/ping', timeout=15)
        except Exception: pass

@app.route('/ping')
def ping(): return 'ok'

def mypays(uid):
    c = db(); x = c.execute('SELECT y.*,p.name pname FROM payments y JOIN plans p ON p.id=y.plan_id WHERE uid=? ORDER BY y.id DESC LIMIT 10', (uid,)).fetchall(); c.close(); return x


def plan_of(u):   # har KEY ki limits
    left = max(0, int(((u['expires'] or 0) - time.time()) // 86400) + 1)
    return {'name': u['label'] or 'Active Key', 'max_bots': u['max_bots'] or 1, 'storage_mb': u['storage_mb'] or 50, 'ram_mb': u['ram_mb'] or 256,
            'allow_cmd': u['allow_cmd'], 'days_left': left}
eff_plan = plan_of

@app.route('/gate', methods=['GET', 'POST'])
def gate():
    if request.method == 'POST':
        k = request.form.get('key', '').strip().upper(); c = db(); u = c.execute("SELECT * FROM users WHERE username=? AND role!='admin'", (k,)).fetchone()
        if u and not u['banned'] and not u['expires'] and (u['days'] or 0) > 0:   # pehli baar use = timer shuru
            c.execute('UPDATE users SET expires=? WHERE id=?', (time.time() + u['days'] * 86400, u['id'])); c.commit()
            u = c.execute('SELECT * FROM users WHERE id=?', (u['id'],)).fetchone()
        c.close()
        if u and not u['banned'] and (u['expires'] or 0) > time.time(): session['uid'] = u['id']; return redirect('/')
        flash('Key galat, expire ya block hai')
    return render_template('gate')

# ================= ADMIN API (admin.html app isse control karta hai) =================
ADMIN_KEY = os.getenv('ADMIN_KEY', '')

def adm(f):
    @wraps(f)
    def w(*a, **k):
        h = request.headers.get('X-Admin-Key', '')
        if not ADMIN_KEY or not secrets.compare_digest(h.encode(), ADMIN_KEY.encode()): time.sleep(1); return jsonify(error='Admin key galat hai'), 401
        return f(*a, **k)
    return w

@app.after_request
def cors(r):
    if request.path.startswith('/api/'):
        r.headers['Access-Control-Allow-Origin'] = '*'; r.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-Admin-Key'
    return r

def newkey():
    a = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return 'BPS-' + '-'.join(''.join(secrets.choice(a) for _ in range(4)) for _ in range(3))

def kstat(u):
    now = time.time(); e = u['expires']; c = db(); bots = c.execute('SELECT id FROM bots WHERE owner=?', (u['id'],)).fetchall(); c.close()
    st = 'revoked' if u['banned'] else ('unused' if not e else ('expired' if e < now else 'active'))
    return dict(id=u['id'], key=u['username'], label=u['label'] or '', status=st, days=u['days'] or 0, expires=e,
                days_left=(max(0, int((e - now) // 86400) + 1) if e else (u['days'] or 0)), max_bots=u['max_bots'], storage_mb=u['storage_mb'],
                ram_mb=u['ram_mb'], allow_cmd=bool(u['allow_cmd']), bots=len(bots), running=sum(bool(running(b['id'])) for b in bots), used_mb=used_mb(u['id']))

@app.route('/api/admin/check')
@adm
def a_check(): return jsonify(ok=True, site=S('site_name'))

@app.route('/api/admin/stats')
@adm
def a_stats():
    c = db(); ks = [kstat(u) for u in c.execute("SELECT * FROM users WHERE role!='admin'").fetchall()]; nb = c.execute('SELECT id FROM bots').fetchall(); c.close()
    sysi = {'cpu': psutil.cpu_percent(), 'ram': psutil.virtual_memory().percent, 'disk': psutil.disk_usage('/').percent} if psutil else {}
    cnt = lambda t: sum(k['status'] == t for k in ks)
    return jsonify(keys=len(ks), active=cnt('active'), unused=cnt('unused'), expired=cnt('expired'), revoked=cnt('revoked'),
                   bots=len(nb), running=sum(bool(running(b['id'])) for b in nb), sys=sysi)

@app.route('/api/admin/keys', methods=['GET', 'POST'])
@adm
def a_keys():
    c = db(); out = []
    if request.method == 'POST':
        d = request.get_json(force=True, silent=True) or {}; cnt = min(50, max(1, int(d.get('count') or 1)))
        for _ in range(cnt):
            k = (d.get('custom') or '').strip().upper() if cnt == 1 and d.get('custom') else newkey()
            try:
                c.execute('INSERT INTO users(username,password,role,max_bots,created,days,label,storage_mb,ram_mb,allow_cmd,plan_id) VALUES(?,?,?,?,?,?,?,?,?,?,1)',
                          (k, '', 'user', int(d.get('max_bots') or 1), time.ctime(), max(1, int(d.get('days') or 30)), str(d.get('label', ''))[:40],
                           int(d.get('storage_mb') or 50), int(d.get('ram_mb') or 256), 1 if d.get('allow_cmd') else 0)); out.append(k)
            except sqlite3.IntegrityError: c.close(); return jsonify(error='Ye key pehle se hai'), 400
        c.commit()
    rows = c.execute("SELECT * FROM users WHERE role!='admin' ORDER BY id DESC").fetchall(); c.close()
    return jsonify(keys=[kstat(u) for u in rows], created=out)

@app.route('/api/admin/keys/<int:kid>/<act>', methods=['POST'])
@adm
def a_key_act(kid, act):
    d = request.get_json(force=True, silent=True) or {}; c = db(); u = c.execute('SELECT * FROM users WHERE id=?', (kid,)).fetchone()
    if not u: c.close(); return jsonify(error='Key nahi mili'), 404
    if act == 'extend':
        n = int(d.get('days') or 1)
        if u['expires']: c.execute('UPDATE users SET expires=? WHERE id=?', (max(time.time(), u['expires']) + n * 86400, kid))
        else: c.execute('UPDATE users SET days=days+? WHERE id=?', (n, kid))
    elif act == 'revoke': c.execute('UPDATE users SET banned=1 WHERE id=?', (kid,))
    elif act == 'restore': c.execute('UPDATE users SET banned=0 WHERE id=?', (kid,))
    elif act == 'limits': c.execute('UPDATE users SET max_bots=?,storage_mb=?,ram_mb=?,allow_cmd=? WHERE id=?',
                                    (int(d.get('max_bots') or 1), int(d.get('storage_mb') or 50), int(d.get('ram_mb') or 256), 1 if d.get('allow_cmd') else 0, kid))
    elif act == 'delete':
        for b in c.execute('SELECT id FROM bots WHERE owner=?', (kid,)).fetchall(): stop_bot(b['id']); shutil.rmtree(bdir(b['id']), ignore_errors=True)
        c.execute('DELETE FROM bots WHERE owner=?', (kid,)); c.execute('DELETE FROM users WHERE id=?', (kid,))
    c.commit(); c.close(); return jsonify(ok=True)

@app.route('/api/admin/bots')
@adm
def a_bots():
    c = db(); rows = c.execute('SELECT b.*,u.username k,u.label l FROM bots b JOIN users u ON u.id=b.owner ORDER BY b.id DESC').fetchall(); c.close()
    return jsonify(bots=[dict(id=b['id'], name=b['name'], key=b['k'], label=b['l'], running=bool(running(b['id'])), main=b['main_file'], **stats(b['id'])) for b in rows])

@app.route('/api/admin/bots/<int:bid>/<act>', methods=['POST'])
@adm
def a_bot_act(bid, act):
    c = db(); b = c.execute('SELECT * FROM bots WHERE id=?', (bid,)).fetchone(); c.close()
    if not b: return jsonify(error='Bot nahi mila'), 404
    if act == 'stop': stop_bot(bid)
    elif act == 'start': start_bot(b)
    elif act == 'delete':
        stop_bot(bid); shutil.rmtree(bdir(bid), ignore_errors=True); c = db(); c.execute('DELETE FROM bots WHERE id=?', (bid,)); c.commit(); c.close()
    return jsonify(ok=True)

@app.route('/api/admin/settings', methods=['GET', 'POST'])
@adm
def a_settings():
    ks = ('site_name', 'announcement', 'support', 'maintenance')
    if request.method == 'POST':
        d = request.get_json(force=True, silent=True) or {}; c = db()
        for k in ks:
            if k in d: c.execute('INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)', (k, '1' if d[k] is True else '0' if d[k] is False else str(d[k])[:200]))
        c.commit(); c.close()
    return jsonify({k: S(k) for k in ks})

# ---------------- templates ----------------
CSS = '''<style>
:root{--card:rgba(255,255,255,.07);--bd:rgba(255,255,255,.15);--a:#00e5ff;--b:#a855f7;--p:#ff3d9a;--y:#ffc400;--ok:#22e07a;--bad:#ff4d6d;--t:#f4f2ff;--m:#b0abd8}
*{box-sizing:border-box;margin:0}body{font-family:system-ui,Segoe UI,Roboto,sans-serif;color:var(--t);min-height:100vh;overflow-x:hidden;
background:linear-gradient(135deg,#0b0720,#1b0b44,#06213f,#2d0a3d);background-size:400% 400%;animation:bg 18s ease infinite}
body:before,body:after{content:"";position:fixed;width:420px;height:420px;border-radius:50%;filter:blur(90px);opacity:.38;z-index:-1;animation:fl 14s ease-in-out infinite alternate}
body:before{background:var(--p);top:-120px;left:-100px}body:after{background:var(--a);bottom:-140px;right:-100px;animation-delay:-7s}
@keyframes bg{50%{background-position:100% 50%}}@keyframes fl{to{transform:translate(90px,60px) scale(1.25)}}
a{color:var(--a);text-decoration:none}nav{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;padding:12px 20px;border-bottom:1px solid var(--bd);
backdrop-filter:blur(14px);position:sticky;top:0;z-index:5;background:#0b0720cc}
.logo{font-weight:900;font-size:22px;letter-spacing:1px;background:linear-gradient(90deg,var(--p),var(--y),var(--a),var(--b),var(--p));background-size:300%;-webkit-background-clip:text;color:transparent;animation:bg 6s linear infinite}
.logo i{font-style:normal;margin-right:6px;-webkit-text-fill-color:initial}nav div{display:flex;flex-wrap:wrap;gap:6px}nav div a{font-size:13px;padding:6px 11px;border-radius:9px;background:#ffffff14}nav div a:hover{background:#ffffff2a}
main{max-width:1100px;margin:auto;padding:20px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:18px;padding:18px;backdrop-filter:blur(14px);margin-bottom:14px;box-shadow:0 8px 30px #0006}
.grid>*:nth-child(5n+1) .card,.grid>.card:nth-child(5n+1){border-top:3px solid var(--p)}.grid>*:nth-child(5n+2) .card,.grid>.card:nth-child(5n+2){border-top:3px solid var(--a)}
.grid>*:nth-child(5n+3) .card,.grid>.card:nth-child(5n+3){border-top:3px solid var(--y)}.grid>*:nth-child(5n+4) .card,.grid>.card:nth-child(5n+4){border-top:3px solid var(--ok)}
.grid>*:nth-child(5n) .card,.grid>.card:nth-child(5n){border-top:3px solid var(--b)}
.hv{transition:.25s}.hv:hover{transform:translateY(-5px);box-shadow:0 14px 38px #a855f77a}h2{margin:6px 0 14px;font-size:19px}h3{font-size:16px}
input,textarea,select{width:100%;padding:12px 14px;margin:5px 0 10px;background:#120c2e;border:1px solid var(--bd);border-radius:12px;color:var(--t);font:inherit}
input:focus,textarea:focus,select:focus{outline:0;border-color:var(--a);box-shadow:0 0 0 3px #00e5ff33}textarea{font-family:ui-monospace,Consolas,monospace;font-size:13px}label{font-size:12px;color:var(--m)}
.btn{display:inline-block;padding:10px 17px;border-radius:12px;border:0;cursor:pointer;font-weight:700;font-size:13px;color:#fff!important;background:linear-gradient(135deg,var(--p),var(--b));margin:3px 3px 3px 0;box-shadow:0 4px 14px #a855f755;transition:.2s}
.btn:hover{filter:brightness(1.15);transform:translateY(-1px)}.btn.g{background:linear-gradient(135deg,#00c853,#00e5ff)}.btn.r{background:linear-gradient(135deg,#ff1744,#ff8a3d)}.btn.d{background:linear-gradient(135deg,#3b3566,#5b4fa0)}
.badge{padding:3px 11px;border-radius:99px;font-size:12px;font-weight:800}.on{background:#22e07a30;color:var(--ok)}.off{background:#ff4d6d30;color:var(--bad)}
pre{background:#05030f;border:1px solid var(--bd);border-radius:14px;padding:12px;height:340px;overflow:auto;font-size:12px;color:#7dffb0;white-space:pre-wrap}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:9px 6px;border-bottom:1px solid var(--bd);text-align:left}th{color:var(--y)}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}.tabs button{background:#ffffff14;border:1px solid var(--bd);color:var(--t);padding:10px 16px;border-radius:12px;cursor:pointer;font-weight:600}
.tabs button.act{background:linear-gradient(135deg,var(--a),var(--b));border:0}.tab{display:none}.tab.show{display:block}
.msg{background:linear-gradient(90deg,#ff3d9a40,#a855f740);border:1px solid var(--b);padding:11px 15px;border-radius:12px;margin-bottom:12px}
.center{max-width:390px;margin:9vh auto;text-align:center}.stat{font-size:26px;font-weight:900;background:linear-gradient(90deg,var(--y),var(--p));-webkit-background-clip:text;color:transparent}.m{color:var(--m);font-size:12px}
.bar{height:7px;background:#ffffff1a;border-radius:9px;overflow:hidden;margin-top:6px}.bar b{display:block;height:100%;background:linear-gradient(90deg,var(--a),var(--p),var(--y))}
</style>'''
FL = '''{% with m=get_flashed_messages() %}{% for x in m %}<div class="msg">{{x}}</div>{% endfor %}{% endwith %}'''
NAV = '''<nav><span class="logo"><i>⚡</i>{{panel}}</span><div><a href="/">🏠 Dashboard</a><span class="badge on" style="padding:7px 12px">⏳ {{plan.days_left}} din baaki</span><a href="/logout">Logout</a></div></nav>'''
T = {
'gate': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Access</title>' + CSS + '''<div class="center card"><div class="logo" style="font-size:34px"><i>⚡</i>{{panel}}</div>
<p class="m" style="margin:8px 0 18px">Website kholne ke liye Admin Code daalo</p>''' + FL + '''<form method=post><input name=code type=password placeholder="🔑 Admin Code" required autofocus>
<button class=btn style="width:100%">Unlock</button></form></div>''',
'login': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Login</title>' + CSS + '''<div class="center card"><div class="logo" style="font-size:30px"><i>⚡</i>Login</div><br>''' + FL + '''
<form method=post><input name=username placeholder="👤 Username" required><input name=password type=password placeholder="🔒 Password" required>
<button class=btn style="width:100%">Login</button></form><p class=m style="margin-top:12px"><a href="/register">Naya account banao</a></p></div>''',
'home': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>{{panel}}</title>' + CSS + NAV + '''<main>''' + FL + '''
{% if ann %}<div class="msg">📢 {{ann}}</div>{% endif %}<div class="card"><b>📦 {{plan.name}}</b> · Bots {{bots|length}}/{{plan.max_bots}} · Storage {{used}}/{{plan.storage_mb}} MB · RAM {{plan.ram_mb}} MB
<a class=btn href="/plans" style="float:right">⬆ Upgrade</a></div>{% if sys %}<div class="grid">{% for k,v in sys.items() %}<div class="card"><span class="m">{{k|upper}}</span><div class="stat">{{v}}%</div><div class="bar"><b style="width:{{v}}%"></b></div></div>{% endfor %}</div>{% endif %}
<h2>🤖 Mere Bots ({{bots|length}})</h2><div class="grid">{% for b in bots %}<a href="/bot/{{b.id}}"><div class="card hv"><h3>{{b.name}}</h3>
<span class="badge {{'on' if b.run else 'off'}}">{{'● RUNNING' if b.run else '● STOPPED'}}</span>
<p class="m" style="margin-top:8px">{{b.main_file}} · RAM {{b.mem}}MB · CPU {{b.cpu}}%</p></div></a>{% endfor %}</div>
<div class="card"><h2>➕ Naya Bot Banao</h2><form method=post action="/bot/new"><div class=grid><div><label>Bot Name</label><input name=name required></div>
<div><label>Bot Token</label><input name=token placeholder="123456:ABC..."></div><div><label>Admin ID</label><input name=admin_id></div>
<div><label>Main File</label><input name=main_file value="main.py"></div></div><button class=btn>Create Bot</button></form></div></main>''',
'bot': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>{{b.name}}</title>' + CSS + NAV + '''<main>''' + FL + '''
<div class="card"><h2>🤖 {{b.name}} <span id=st class="badge {{'on' if run else 'off'}}">{{'● RUNNING' if run else '● STOPPED'}}</span></h2>
<a class="btn g" href="/bot/{{b.id}}/do/start">▶ Start</a><a class="btn r" href="/bot/{{b.id}}/do/stop">■ Stop</a><a class="btn" href="/bot/{{b.id}}/do/restart">↻ Restart</a>
<a class="btn d" href="/bot/{{b.id}}/do/install">📦 Install requirements</a><a class="btn r" href="/bot/{{b.id}}/do/delete" onclick="return confirm('Bot delete karna hai?')">🗑 Delete</a>
<p class="m" id=info style="margin-top:8px">RAM {{st.mem}}MB · CPU {{st.cpu}}%</p></div>
<div class=tabs><button class=act onclick="tb(0,this)">📜 Logs</button><button onclick="tb(1,this)">📁 Files</button><button onclick="tb(2,this)">🚀 Deploy</button><button onclick="tb(3,this)">⚙ Settings & Env</button></div>
<div class="tab show"><pre id=log>loading...</pre><a class="btn d" href="/bot/{{b.id}}/do/clearlog">Clear logs</a></div>
<div class=tab><div class=card><table><tr><th>File</th><th>Size</th><th></th></tr>{% for f,s in files %}<tr><td>{{f}}</td><td>{{(s/1024)|round(1)}} KB</td>
<td><a href="/bot/{{b.id}}/file?path={{f|urlencode}}">Edit</a> · <a href="/bot/{{b.id}}/filedel?path={{f|urlencode}}" onclick="return confirm('Delete?')">Del</a></td></tr>{% endfor %}</table>
<form action="/bot/{{b.id}}/file" style="margin-top:12px"><label>Nayi file</label><input name=path placeholder="config.py"><button class=btn>Create / Open</button></form></div></div>
<div class=tab><div class=card><h3>📤 File / ZIP Upload</h3><p class=m>ZIP upload karoge to auto extract hoga</p><form method=post action="/bot/{{b.id}}/upload" enctype="multipart/form-data">
<input type=file name=files multiple><button class=btn>Upload</button></form></div>
<div class="card"><h3>⌨ Command Run</h3><p class=m>Jaise: pip install aiogram — output Logs me aayega</p><form method=post action="/bot/{{b.id}}/cmd"><input name=cmd placeholder="pip install aiogram"><button class=btn>Run</button></form></div>
<div class=card><h3>🐙 GitHub se Deploy</h3><form method=post action="/bot/{{b.id}}/git"><input name=url placeholder="https://github.com/user/repo.git"><button class=btn>Clone & Deploy</button></form></div></div>
<div class=tab><div class=card><form method=post action="/bot/{{b.id}}/settings"><div class=grid><div><label>Name</label><input name=name value="{{b.name}}"></div>
<div><label>Bot Token</label><input name=token value="{{b.token}}"></div><div><label>Admin ID</label><input name=admin_id value="{{b.admin_id}}"></div>
<div><label>Main File</label><input name=main_file value="{{b.main_file}}"></div><div><label>Start Command (optional)</label><input name=start_cmd value="{{b.start_cmd or ''}}" placeholder="python main.py"></div></div><label>Extra ENV (KEY=VALUE, har line me ek)</label><textarea name=env rows=6>{{b.env}}</textarea>
<label><input type=checkbox name=auto value=1 {{'checked' if b.auto_restart}} style="width:auto"> Auto-restart (crash hone par 24/7 chalta rahe)</label><br>
<button class=btn>💾 Save</button></form><p class=m>Bot me ye ENV milte hain: BOT_TOKEN, TOKEN, ADMIN_ID</p></div></div></main>
<script>function tb(i,e){document.querySelectorAll('.tab').forEach((t,j)=>t.classList.toggle('show',i==j));document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('act'));e.classList.add('act')}
async function poll(){try{let r=await (await fetch('/bot/{{b.id}}/logs')).json();let l=document.getElementById('log');let bot=l.scrollTop+l.clientHeight>=l.scrollHeight-30;
l.textContent=r.log||'(log khali hai)';if(bot)l.scrollTop=l.scrollHeight;let s=document.getElementById('st');s.className='badge '+(r.run?'on':'off');s.textContent=r.run?'● RUNNING':'● STOPPED';
document.getElementById('info').textContent='RAM '+r.mem+'MB · CPU '+r.cpu+'% · Uptime '+r.up+'s'}catch(e){}}poll();setInterval(poll,3000)</script>''',
'edit': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Edit</title>' + CSS + NAV + '''<main><div class=card><h2>✏ {{rel or 'new file'}}</h2>
<form method=post>{% if not rel %}<input name=path placeholder="filename.py">{% else %}<input type=hidden name=path value="{{rel}}">{% endif %}
<textarea name=content rows=26>{{txt}}</textarea><button class=btn>💾 Save</button><a class="btn d" href="/bot/{{b.id}}">Back</a></form></div></main>''',
'admin': '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Admin</title>' + CSS + NAV + '''<main>''' + FL + '''<div class=card><h2>👑 Users</h2>
<table><tr><th>User</th><th>Role</th><th>Bots</th><th>Limit</th><th></th></tr>{% for x in users %}<tr><td>{{x.username}}{% if x.banned %} 🚫{% endif %}</td><td>{{x.role}}</td><td>{{x.n}}</td><td>{{x.max_bots}}</td>
<td><a href="/admin/{{x.id}}/ban">Ban/Unban</a> · <a href="/admin/{{x.id}}/delete" onclick="return confirm('Delete user + bots?')">Delete</a></td></tr>{% endfor %}</table></div>
<div class=card><h2>➕ Naya User</h2><form method=post><div class=grid><div><label>Username</label><input name=username required></div><div><label>Password</label><input name=password required></div>
<div><label>Bot limit</label><input name=max_bots type=number value=3></div><div><label>Role</label><select name=role><option>user</option><option>admin</option></select></div></div><button class=btn>Create User</button></form></div></main>''',
}

T['register'] = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Register</title>' + CSS + '<div class="center card"><div class="logo" style="font-size:28px"><i>⚡</i>Create Account</div><br>' + FL + '<form method=post><input name=username placeholder="👤 Username" required><input name=password type=password placeholder="🔒 Password" required><button class=btn style="width:100%">Register (Free Plan)</button></form><p class=m style="margin-top:12px"><a href="/login">Login</a></p></div>'
T['plans'] = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Panel</title>'+CSS+NAV+'<main>'+FL+'''<h2>💎 Hosting Plans</h2><div class=grid>{% for p in plans %}<div class="card hv" {% if p.id==cur.id %}style="border-color:var(--ok)"{% endif %}><h3>{{p.name}}{% if p.id==cur.id %} ✅{% endif %}</h3>
<div class=stat>{{sym}}{{p.price|int}}<span class=m> / {{p.days}} din</span></div><p class=m style="margin:10px 0">🤖 {{p.max_bots}} Bots<br>💾 {{p.storage_mb}} MB Storage<br>🧠 {{p.ram_mb}} MB RAM<br>⌨ Command: {{'Haan' if p.allow_cmd else 'Nahi'}}<br>{{p.descr}}</p></div>{% endfor %}</div>
<div class=card><b>Aapka usage:</b> {{used}} MB{% if exp %} · Expiry: {{time.strftime('%d %b %Y',time.localtime(exp))}}{% endif %}<br><br>💳 Premium ke liye payment karo: <b>{{upi or 'Admin se contact karo'}}</b><br>Payment ke baad screenshot bhejo: <b>{{support}}</b></div></main>'''
T['aplans'] = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Panel</title>'+CSS+NAV+'<main>'+FL+'''<div class=card><h2>💎 Plans</h2><table><tr><th>ID</th><th>Plan</th><th>Price</th><th>Din</th><th>Bots</th><th>MB</th><th>RAM</th><th>Cmd</th><th></th></tr>{% for p in plans %}<tr><td>{{p.id}}</td><td>{{p.name}}</td><td>{{p.price|int}}</td><td>{{p.days}}</td><td>{{p.max_bots}}</td><td>{{p.storage_mb}}</td><td>{{p.ram_mb}}</td><td>{{'✔' if p.allow_cmd}}</td><td>{% if p.id!=1 %}<a href="/admin/plan/{{p.id}}/delete" onclick="return confirm('Delete?')">Del</a>{% endif %}</td></tr>{% endfor %}</table></div>
<div class=card><h2>➕ Plan Banao / Edit</h2><form method=post><div class=grid><div><label>Plan ID (edit ke liye; naya ho to khali)</label><input name=id type=number></div><div><label>Name</label><input name=name required></div><div><label>Price</label><input name=price type=number step=any value=0></div><div><label>Validity (din)</label><input name=days type=number value=30></div><div><label>Max Bots</label><input name=max_bots type=number value=1></div><div><label>Storage (MB)</label><input name=storage_mb type=number value=50></div><div><label>RAM (MB)</label><input name=ram_mb type=number value=256></div></div>
<label>Description</label><input name=descr><label><input type=checkbox name=allow_cmd value=1 style="width:auto"> Command run allow</label><br><button class=btn>Save Plan</button></form></div>
<div class=card><h2>🎁 User ko Plan Do</h2><form method=post action="/admin/assign"><div class=grid><div><label>Username</label><input name=username required></div><div><label>Plan</label><select name=plan_id>{% for p in plans %}<option value={{p.id}}>{{p.name}}</option>{% endfor %}</select></div><div><label>Din (0 = plan ki default)</label><input name=days type=number value=0></div></div><button class=btn>Assign</button></form></div></main>'''
T['asettings'] = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Panel</title>'+CSS+NAV+'<main>'+FL+'''<div class=card><h2>⚙ Site Settings</h2><form method=post><div class=grid><div><label>Site Name</label><input name=site_name value="{{s.site_name}}"></div><div><label>UPI ID / Payment Info</label><input name=upi value="{{s.upi}}"></div><div><label>Support (Telegram/WhatsApp)</label><input name=support value="{{s.support}}"></div><div><label>Currency</label><input name=currency value="{{s.currency}}"></div></div>
<label>📢 Announcement (sabko dikhega)</label><input name=announcement value="{{s.announcement}}"><label><input type=checkbox name=allow_register value=1 {{'checked' if s.allow_register=='1'}} style="width:auto"> Naye users ka Registration open</label><br><label><input type=checkbox name=maintenance value=1 {{'checked' if s.maintenance=='1'}} style="width:auto"> 🛠 Maintenance mode (sirf admin)</label><br><button class=btn>Save</button></form></div>
<div class=card><h2>🔑 Admin Password Badlo</h2><form method=post><input type=hidden name=pw_form value=1><input name=newpass type=password placeholder="Naya password" required><button class=btn>Update</button></form></div></main>'''

_H = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Panel</title>' + CSS + NAV + '<main>' + FL
for _k in T: T[_k] = T[_k].replace('<a href="/admin/plans">Plan Admin</a>', '<a href="/admin/plans">Plan Admin</a><a href="/admin/payments">💰 Payments</a>')
T['login'] = T['login'].replace('👤 Username', '📧 Username ya Gmail', 1)
T['register'] = T['register'].replace('<input name=password', '<input name=email type=email placeholder="📧 Gmail / Email" required><input name=password', 1)
T['plans'] = T['plans'].replace('{{p.descr}}</p></div>', '{{p.descr}}</p>{% if p.price>0 %}<a class="btn g" href="/pay/{{p.id}}">💳 Buy Now</a>{% endif %}</div>').replace('</main>',
  '{% if pays %}<div class=card><h3>🧾 Meri Payments</h3><table>{% for y in pays %}<tr><td>{{y.pname}}</td><td>{{y.utr}}</td><td><span class="badge {{\'on\' if y.status==\'approved\' else \'off\'}}">{{y.status}}</span></td></tr>{% endfor %}</table></div>{% endif %}</main>')
T['asettings'] = T['asettings'].replace('<form method=post><div class=grid><div><label>Site Name', '<form method=post enctype="multipart/form-data"><div class=grid><div><label>Site Name', 1).replace(
  '<label>📢 Announcement', '<label>📷 Payment QR Image (optional - na daalo to UPI ID se auto QR banega)</label><input type=file name=qr accept="image/*"><label>📢 Announcement', 1)
T['pay'] = _H + '''<div class="card" style="max-width:460px;margin:auto;text-align:center"><h2>💳 {{p.name}} Plan</h2><div class=stat style="font-size:40px">{{sym}}{{p.price|int}}</div>
<p class=m>{{p.days}} din · {{p.max_bots}} bots · {{p.storage_mb}} MB · {{p.ram_mb}} MB RAM</p>
<div style="background:#fff;border-radius:18px;padding:14px;display:inline-block;margin:16px 0">{% if hasqr %}<img src="/qr.png" width=230>{% else %}<div id=qr></div>{% endif %}</div>
<p>UPI ID: <b>{{upi or 'Admin ne set nahi kiya'}}</b></p>{% if not hasqr and upi %}<a class="btn g" href="upi://pay?pa={{upi|urlencode}}&pn={{panel|urlencode}}&am={{p.price|int}}&cu=INR">📱 UPI App se Pay karo</a>{% endif %}
<form method=post style="margin-top:14px;text-align:left"><label>Payment ke baad UTR / Transaction ID daalo</label><input name=utr placeholder="12 digit UTR" required><button class=btn style="width:100%">✅ Maine Payment Kar Diya</button></form></div></main>
{% if not hasqr and upi %}<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script><script>new QRCode(document.getElementById('qr'),{text:'upi://pay?pa={{upi|urlencode}}&pn={{panel|urlencode}}&am={{p.price|int}}&cu=INR',width:230,height:230})</script>{% endif %}'''
T['apay'] = _H + '''<div class=card><h2>💰 Payments</h2><div style="overflow-x:auto"><table><tr><th>User</th><th>Plan</th><th>Amt</th><th>UTR</th><th>Status</th><th></th></tr>{% for y in rows %}<tr><td>{{y.username}}<br><span class=m>{{y.email}}</span></td><td>{{y.pname}}</td><td>{{y.amount|int}}</td><td>{{y.utr}}</td>
<td><span class="badge {{'on' if y.status=='approved' else 'off'}}">{{y.status}}</span></td><td>{% if y.status=='pending' %}<a class="btn g" href="/admin/payment/{{y.id}}/ok">✔ Approve</a><a class="btn r" href="/admin/payment/{{y.id}}/no">✖</a>{% endif %}</td></tr>{% endfor %}</table></div></div></main>'''
import re
for _k in ('login', 'register', 'plans', 'aplans', 'asettings', 'pay', 'apay', 'admin'): T.pop(_k, None)
_NC = """<div class="card"><b>🔑 {{plan.name}}</b> <span class="badge on">⏳ {{plan.days_left}} din baaki</span><p class=m style="margin-top:8px">🤖 Bots {{bots|length}}/{{plan.max_bots}} · 💾 {{used}}/{{plan.storage_mb}} MB · 🧠 {{plan.ram_mb}} MB RAM · ⌨ Command {{'ON' if plan.allow_cmd else 'OFF'}}</p></div>"""
T['home'] = re.sub(r'<div class="card"><b>📦.*?</div>', lambda m: _NC, T['home'], count=1, flags=re.S)
T['gate'] = '<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>{{panel}}</title>' + CSS + '''<div class="center card" style="max-width:430px"><div class="logo" style="font-size:38px"><i>⚡</i>{{panel}}</div>
<p class=m style="margin:8px 0 18px">Telegram Bot Hosting · Premium Panel</p>''' + FL + '''<div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:center;margin-bottom:16px"><span class="badge on">🤖 Bot Hosting</span><span class="badge" style="background:#a855f730;color:#d8b4fe">📁 File Upload</span>
<span class="badge" style="background:#ffc40030;color:#ffc400">📜 Live Logs</span><span class="badge" style="background:#00e5ff30;color:#00e5ff">⚡ 24/7</span></div>
<form method=post><input name=key placeholder="🔑 Apni Key yahan paste karo" required autofocus autocomplete=off style="text-align:center;letter-spacing:2px;font-weight:700"><button class=btn style="width:100%;padding:13px">🚀 Unlock Panel</button></form>
<p class=m style="margin-top:14px">Key nahi hai? {% if support %}Contact: <b>{{support}}</b>{% else %}Admin se kharido{% endif %}</p></div>'''
app.jinja_loader = DictLoader({k: v for k, v in T.items()})
app.jinja_env.autoescape = True   # XSS se bachav
_orig = render_template
def render_template(name, **kw):  # noqa
    kw['panel'] = S('site_name'); kw['ann'] = S('announcement'); kw['support'] = S('support')
    if kw.get('u') is not None: kw.setdefault('plan', plan_of(kw['u']))
    return _orig(name, **kw)

init()
threading.Thread(target=watchdog, daemon=True).start(); threading.Thread(target=keepalive, daemon=True).start()
_c = db(); _rows = _c.execute('SELECT * FROM bots WHERE want=1').fetchall(); _c.close()
for _b in _rows: start_bot(_b)   # server restart ke baad bots wapas chalu
if __name__ == '__main__':
    print(f'{PANEL} chal raha hai (port {os.getenv("PORT", 8080)})')
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 8080)), threaded=True)
