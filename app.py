#!/usr/bin/env python3
# BPS HOST v2 - Telegram Bot Hosting Panel
# Local: pip install -r requirements.txt && python app.py
import os, sys, json, time, shutil, sqlite3, zipfile, subprocess, threading, secrets, tempfile
from functools import wraps
from flask import Flask, request, session, redirect, render_template, jsonify, flash, abort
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
ACCESS_CODE = os.getenv('ACCESS_CODE', 'VPS-2026')      # website kholne ka admin code
ADMIN_USER = os.getenv('ADMIN_USER', 'admin')
ADMIN_PASS = os.getenv('ADMIN_PASS', 'admin123')
PANEL = os.getenv('PANEL_NAME', 'VPS HOST')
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
              "ALTER TABLE bots ADD COLUMN start_cmd TEXT DEFAULT ''", "ALTER TABLE bots ADD COLUMN want INT DEFAULT 0"):
        try: c.execute(q)
        except Exception: pass
    c.executescript('''CREATE TABLE IF NOT EXISTS plans(id INTEGER PRIMARY KEY, name TEXT, price REAL, days INT, max_bots INT,
      storage_mb INT, ram_mb INT, allow_cmd INT, descr TEXT); CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);''')
    if not c.execute('SELECT 1 FROM plans').fetchone():
        c.execute("INSERT INTO plans VALUES(1,'Free',0,0,1,50,256,0,'Basic free hosting')")
        c.execute("INSERT INTO plans VALUES(2,'Premium',99,30,5,500,512,1,'Priority hosting + commands')")
    c.commit(); c.close()

SET_DEF = {'site_name': PANEL, 'announcement': '', 'allow_register': '1', 'maintenance': '0', 'upi': '', 'support': '', 'currency': '₹'}
def S(k):
    c = db(); x = c.execute('SELECT v FROM settings WHERE k=?', (k,)).fetchone(); c.close()
    return x['v'] if x else SET_DEF.get(k, '')

def plan_of(u):
    c = db()
    if (u['plan_id'] or 1) != 1 and u['plan_exp'] and u['plan_exp'] < time.time():
        c.execute('UPDATE users SET plan_id=1,plan_exp=0 WHERE id=?', (u['id'],)); c.commit()
        p = c.execute('SELECT * FROM plans WHERE id=1').fetchone()
    else:
        p = c.execute('SELECT * FROM plans WHERE id=?', (u['plan_id'] or 1,)).fetchone() or c.execute('SELECT * FROM plans WHERE id=1').fetchone()
    c.close(); return p

def eff_plan(u):
    if u['role'] == 'admin': return {'name': 'Admin (Unlimited)', 'max_bots': '∞', 'storage_mb': '∞', 'ram_mb': '∞', 'allow_cmd': 1}
    return plan_of(u)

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
        if not session.get('gate'): return redirect('/gate')
        u = me()
        if not u or u['banned']: session.pop('uid', None); return redirect('/login')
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
                if p.poll() is None and psutil:
                    c = db(); x = c.execute('SELECT u.role,u.plan_id FROM bots b JOIN users u ON u.id=b.owner WHERE b.id=?', (bid,)).fetchone()
                    pl = c.execute('SELECT ram_mb FROM plans WHERE id=?', (x['plan_id'] or 1,)).fetchone() if x else None; c.close()
                    if x and x['role'] != 'admin' and pl and stats(bid)['mem'] > pl['ram_mb']:
                        stop_bot(bid); open(os.path.join(bdir(bid), 'bot.log'), 'a').write('[PANEL] RAM limit cross hui - bot band. Plan upgrade karo\n')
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
@app.route('/gate', methods=['GET', 'POST'])
def gate():
    if request.method == 'POST':
        if request.form.get('code') == ACCESS_CODE: session['gate'] = True; return redirect('/login')
        flash('Galat admin code!')
    return render_template('gate')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if not session.get('gate'): return redirect('/gate')
    if request.method == 'POST':
        c = db(); u = c.execute('SELECT * FROM users WHERE username=?', (request.form['username'].strip(),)).fetchone(); c.close()
        if u and not u['banned'] and check_password_hash(u['password'], request.form['password']):
            session['uid'] = u['id']; return redirect('/')
        flash('Username/Password galat ya account ban hai')
    return render_template('login')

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
@app.route('/admin', methods=['GET', 'POST'])
@admin_required
def admin():
    c = db()
    if request.method == 'POST':
        try:
            c.execute('INSERT INTO users(username,password,role,max_bots,created) VALUES(?,?,?,?,?)',
                      (request.form['username'].strip(), generate_password_hash(request.form['password']),
                       request.form.get('role', 'user'), int(request.form.get('max_bots') or 3), time.ctime()))
            c.commit(); flash('User ban gaya')
        except sqlite3.IntegrityError: flash('Username already hai')
    users = c.execute('SELECT u.*,(SELECT COUNT(*) FROM bots WHERE owner=u.id) n FROM users u').fetchall(); c.close()
    return render_template('admin', users=users, u=me(), panel=PANEL)

@app.route('/admin/<int:uid>/<act>')
@admin_required
def admin_act(uid, act):
    if uid == session['uid']: return redirect('/admin')
    c = db()
    if act == 'ban': c.execute('UPDATE users SET banned=1-banned WHERE id=?', (uid,))
    elif act == 'delete':
        for b in c.execute('SELECT id FROM bots WHERE owner=?', (uid,)).fetchall():
            stop_bot(b['id']); shutil.rmtree(bdir(b['id']), ignore_errors=True)
        c.execute('DELETE FROM bots WHERE owner=?', (uid,)); c.execute('DELETE FROM users WHERE id=?', (uid,))
    c.commit(); c.close(); return redirect('/admin')

@app.route('/bot/<int:bid>/cmd', methods=['POST'])
@login_required
def run_cmd(bid):
    getbot(bid); u = me()
    if u['role'] != 'admin' and not plan_of(u)['allow_cmd']: flash('Is plan me command allowed nahi, upgrade karo'); return redirect(f'/bot/{bid}')
    import shlex; bg(shlex.split(request.form['cmd']), bid, bdir(bid)); flash('Command chal gayi, Logs dekho'); return redirect(f'/bot/{bid}')

@app.route('/register', methods=['GET', 'POST'])
def register():
    if not session.get('gate'): return redirect('/gate')
    if S('allow_register') != '1': return 'Registration abhi band hai', 403
    if request.method == 'POST':
        try:
            c = db(); c.execute('INSERT INTO users(username,password,role,plan_id,created) VALUES(?,?,?,?,?)',
                (request.form['username'].strip(), generate_password_hash(request.form['password']), 'user', 1, time.ctime())); c.commit(); c.close()
            flash('Account ban gaya, ab login karo'); return redirect('/login')
        except sqlite3.IntegrityError: flash('Username pehle se hai')
    return render_template('register')

@app.route('/plans')
@login_required
def plans_page():
    u = me(); c = db(); ps = c.execute('SELECT * FROM plans ORDER BY price').fetchall(); c.close()
    return render_template('plans', u=u, plans=ps, cur=plan_of(u), used=used_mb(u['id']), exp=u['plan_exp'], upi=S('upi'), support=S('support'), sym=S('currency'), time=time)

@app.route('/admin/plans', methods=['GET', 'POST'])
@admin_required
def admin_plans():
    c = db(); f = request.form
    if request.method == 'POST':
        v = (f['name'], float(f.get('price') or 0), int(f.get('days') or 30), int(f.get('max_bots') or 1), int(f.get('storage_mb') or 50),
             int(f.get('ram_mb') or 256), 1 if f.get('allow_cmd') else 0, f.get('descr', ''))
        if f.get('id'): c.execute('UPDATE plans SET name=?,price=?,days=?,max_bots=?,storage_mb=?,ram_mb=?,allow_cmd=?,descr=? WHERE id=?', v + (int(f['id']),))
        else: c.execute('INSERT INTO plans(name,price,days,max_bots,storage_mb,ram_mb,allow_cmd,descr) VALUES(?,?,?,?,?,?,?,?)', v)
        c.commit(); flash('Plan save ho gaya')
    ps = c.execute('SELECT * FROM plans').fetchall(); c.close(); return render_template('aplans', u=me(), plans=ps)

@app.route('/admin/plan/<int:pid>/delete')
@admin_required
def plan_del(pid):
    if pid != 1:
        c = db(); c.execute('UPDATE users SET plan_id=1,plan_exp=0 WHERE plan_id=?', (pid,)); c.execute('DELETE FROM plans WHERE id=?', (pid,)); c.commit(); c.close()
    return redirect('/admin/plans')

@app.route('/admin/assign', methods=['POST'])
@admin_required
def assign():
    f = request.form; c = db(); p = c.execute('SELECT * FROM plans WHERE id=?', (int(f['plan_id']),)).fetchone()
    days = int(f.get('days') or 0) or p['days']
    exp = time.time() + days * 86400 if p['id'] != 1 and days > 0 else 0
    c.execute('UPDATE users SET plan_id=?,plan_exp=? WHERE username=?', (p['id'], exp, f['username'].strip())); c.commit(); c.close()
    flash('Plan assign ho gaya'); return redirect('/admin/plans')

@app.route('/admin/settings', methods=['GET', 'POST'])
@admin_required
def admin_settings():
    f = request.form
    if request.method == 'POST':
        c = db()
        if f.get('pw_form'): c.execute('UPDATE users SET password=? WHERE id=?', (generate_password_hash(f['newpass']), session['uid'])); flash('Password badal gaya')
        else:
            for k in SET_DEF:
                v = ('1' if f.get(k) else '0') if k in ('allow_register', 'maintenance') else f.get(k, '')
                c.execute('INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)', (k, v))
            flash('Settings save ho gayi')
        c.commit(); c.close()
    return render_template('asettings', u=me(), s={k: S(k) for k in SET_DEF})

# ---------------- templates ----------------
CSS = '''<style>
:root{--bg:#070b16;--card:rgba(255,255,255,.05);--bd:rgba(255,255,255,.1);--a:#00e5ff;--b:#8b5cf6;--ok:#22c55e;--bad:#ef4444;--t:#e6ebff;--m:#8a94b8}
*{box-sizing:border-box;margin:0}body{font-family:system-ui,Segoe UI,Roboto,sans-serif;color:var(--t);min-height:100vh;
background:radial-gradient(900px 500px at 10% -10%,#1b2a6b55,transparent),radial-gradient(800px 500px at 100% 0,#6d28d955,transparent),var(--bg)}
a{color:var(--a);text-decoration:none}nav{display:flex;justify-content:space-between;align-items:center;padding:14px 22px;border-bottom:1px solid var(--bd);
backdrop-filter:blur(12px);position:sticky;top:0;z-index:5;background:#070b16cc}
.logo{font-weight:800;font-size:20px;letter-spacing:1px;background:linear-gradient(90deg,var(--a),var(--b));-webkit-background-clip:text;color:transparent}
.logo i{font-style:normal;margin-right:6px;-webkit-text-fill-color:initial}nav div a{margin-left:16px;font-size:14px}
main{max-width:1100px;margin:auto;padding:22px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:16px;padding:18px;backdrop-filter:blur(10px);margin-bottom:14px}
.card:hover.hv{border-color:var(--a);transform:translateY(-2px);transition:.2s}h2{margin:6px 0 14px;font-size:18px}h3{font-size:16px}
input,textarea,select{width:100%;padding:11px 13px;margin:5px 0 10px;background:#0c1226;border:1px solid var(--bd);border-radius:10px;color:var(--t);font:inherit}
textarea{font-family:ui-monospace,Consolas,monospace;font-size:13px}label{font-size:12px;color:var(--m)}
.btn{display:inline-block;padding:9px 16px;border-radius:10px;border:0;cursor:pointer;font-weight:600;font-size:13px;color:#fff;
background:linear-gradient(135deg,var(--a),var(--b));margin:3px 3px 3px 0}.btn.g{background:var(--ok)}.btn.r{background:var(--bad)}.btn.d{background:#1c2547}
.badge{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:700}.on{background:#22c55e33;color:var(--ok)}.off{background:#ef444433;color:var(--bad)}
pre{background:#03060f;border:1px solid var(--bd);border-radius:12px;padding:12px;height:340px;overflow:auto;font-size:12px;color:#9ef0b0;white-space:pre-wrap}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:9px 6px;border-bottom:1px solid var(--bd);text-align:left}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}.tabs button{background:#111936;border:1px solid var(--bd);color:var(--t);padding:9px 16px;border-radius:10px;cursor:pointer}
.tabs button.act{background:linear-gradient(135deg,var(--a),var(--b));border:0}.tab{display:none}.tab.show{display:block}
.msg{background:#8b5cf633;border:1px solid var(--b);padding:10px 14px;border-radius:10px;margin-bottom:12px}
.center{max-width:380px;margin:12vh auto;text-align:center}.stat{font-size:24px;font-weight:800;color:var(--a)}.m{color:var(--m);font-size:12px}
.bar{height:6px;background:#1c2547;border-radius:9px;overflow:hidden;margin-top:6px}.bar b{display:block;height:100%;background:linear-gradient(90deg,var(--a),var(--b))}
</style>'''
FL = '''{% with m=get_flashed_messages() %}{% for x in m %}<div class="msg">{{x}}</div>{% endfor %}{% endwith %}'''
NAV = '''<nav><span class="logo"><i>⚡</i>{{panel}}</span><div><a href="/">Dashboard</a><a href="/plans">💎 Plans</a>{% if u.role=='admin' %}<a href="/admin">Users</a><a href="/admin/plans">Plan Admin</a><a href="/admin/settings">Settings</a>{% endif %}<a href="/logout">Logout ({{u.username}})</a></div></nav>'''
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
app.jinja_loader = DictLoader({k: v for k, v in T.items()})
_orig = render_template
def render_template(name, **kw):  # noqa
    kw['panel'] = S('site_name'); kw['ann'] = S('announcement')
    return _orig(name, **kw)

init()
threading.Thread(target=watchdog, daemon=True).start()
_c = db(); _rows = _c.execute('SELECT * FROM bots WHERE want=1').fetchall(); _c.close()
for _b in _rows: start_bot(_b)   # server restart ke baad bots wapas chalu
if __name__ == '__main__':
    print(f'{PANEL} chal raha hai (port {os.getenv("PORT", 8080)})')
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', 8080)), threaded=True)
