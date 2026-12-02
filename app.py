import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import json
import zipfile
import hashlib
import os
import re
import secrets
import shutil
import sqlite3
import time
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from flask import Flask, request, jsonify, send_file, send_from_directory, make_response, abort
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError
from io import BytesIO
from intelligenza_ordine import init_intelligence, Worker, provider_status, search_archive, ensure_local_provider
from indice_multimediale import init_visual, VisualWorker, SourceWorker, choose_local_folder, safe_local_file, thumbnail, search_local, IMAGE_TYPES
from conversazione_ordine import converse

BASE = Path(__file__).resolve().parent
STORAGE_CONFIG = BASE / 'storage-config.json'
external_storage = None
# An explicit environment override remains useful for isolated tests and backups.
if not os.environ.get('ORDINE_DATA_DIR') and STORAGE_CONFIG.exists():
    try:
        external_storage = json.loads(STORAGE_CONFIG.read_text(encoding='utf-8'))
        if (not isinstance(external_storage, dict) or external_storage.get('kind') != 'usb'
                or not isinstance(external_storage.get('data_dir'), str)
                or not isinstance(external_storage.get('marker'), str)):
            raise ValueError('Configurazione archivio non valida')
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError('Configurazione archivio USB non leggibile.') from exc
DATA = Path(os.environ.get('ORDINE_DATA_DIR') or (external_storage['data_dir'] if external_storage else BASE / 'dati')).resolve()
DB = DATA / 'ordine.sqlite3'

class StorageUnavailable(Exception):
    pass

def check_storage():
    if external_storage:
        try:
            valid=(DATA.is_dir() and (DATA / '.ordine-storage').read_text(encoding='utf-8').strip() == external_storage['marker'] and DB.is_file())
        except OSError:
            valid=False
        if not valid:
            raise StorageUnavailable('Archivio USB non disponibile. Collega la chiavetta Kingston e riprova.')

if external_storage:
    check_storage()
else:
    DATA.mkdir(parents=True, exist_ok=True)
PERSIST_DAYS = int(os.environ.get('ORDINE_SESSION_DAYS', '30'))
SESSION_SECONDS = 12 * 60 * 60
COOKIE = 'ordine_session'
app = Flask(__name__, static_folder=None)
MAX_FILE_BYTES = 50 * 1024 * 1024
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_BYTES + 2 * 1024 * 1024
hasher = PasswordHasher()

def connect():
    check_storage()
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    return con

def init_db():
    with connect() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL, mime TEXT NOT NULL, content BLOB NOT NULL, text_content TEXT NOT NULL, path TEXT NOT NULL, created_at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS document_owner ON documents(user_id);
        CREATE TABLE IF NOT EXISTS folders(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, path TEXT NOT NULL, UNIQUE(user_id,path));
        CREATE TABLE IF NOT EXISTS upload_events(document_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at INTEGER NOT NULL);''')
        c.execute('INSERT OR IGNORE INTO upload_events(document_id,user_id,created_at) SELECT id,user_id,created_at FROM documents')
        c.execute("INSERT OR IGNORE INTO folders(user_id,path) SELECT user_id,path FROM documents WHERE path != 'Da controllare'")
def migrate_db():
    with connect() as c:
        for table, column, definition in [
            ('users','display_name',"TEXT NOT NULL DEFAULT ''"),
            ('users','settings',"TEXT NOT NULL DEFAULT '{}'"),
            ('documents','favorite','INTEGER NOT NULL DEFAULT 0'),
            ('documents','deleted_at','INTEGER')]:
            columns={r['name'] for r in c.execute('PRAGMA table_info('+table+')')}
            if column not in columns: c.execute('ALTER TABLE '+table+' ADD COLUMN '+column+' '+definition)
init_db()
migrate_db()
init_intelligence(connect)
init_visual(connect)
worker = Worker(connect)
visual_worker = VisualWorker(connect)
source_worker = SourceWorker(connect)

def session_hash(token): return hashlib.sha256(token.encode()).hexdigest()
def current_user():
    token=request.cookies.get(COOKIE, '')
    if not token or len(token)>200: return None
    with connect() as c:
        return c.execute('SELECT users.id, users.email FROM sessions JOIN users ON users.id=sessions.user_id WHERE token_hash=? AND expires>?', (session_hash(token), int(time.time()))).fetchone()
def require_user():
    user=current_user()
    if user is None: abort(401)
    return user

def same_origin():
    origin=request.headers.get('Origin')
    if not origin: return False
    parsed=urlsplit(origin)
    return parsed.scheme == request.scheme and parsed.netloc.lower() == request.host.lower()

@app.before_request
def protect_origin():
    # Loopback only: reject DNS rebinding and cross-origin mutations.
    if request.host.split(':')[0].lower() not in ('127.0.0.1','localhost','[::1]'):
        abort(403)
    if request.method in ('POST','PUT','PATCH','DELETE') and not same_origin(): abort(403)

@app.after_request
def headers(response):
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Cache-Control']='no-store'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['X-Frame-Options']='DENY'
    return response

@app.errorhandler(StorageUnavailable)
def storage_unavailable(error): return jsonify(error=str(error)),503
@app.errorhandler(sqlite3.Error)
def database_unavailable(error): return jsonify(error='Archivio non disponibile. Controlla la chiavetta e riprova.'),503
@app.errorhandler(413)
def too_big(e): return jsonify(error='File troppo grande. Limite: 50 MB.'), 413
@app.errorhandler(401)
def unauthorized(e): return jsonify(error='Sessione non valida. Accedi di nuovo.'), 401
@app.route('/')
def index(): return send_from_directory(BASE / 'static', 'index.html')
@app.route('/logo-ordine.png')
def logo(): return send_from_directory(BASE / 'static', 'logo-ordine.png')

def validate_credentials():
    data=request.get_json(silent=True) or {}
    email=str(data.get('email','')).strip().lower()
    password=data.get('password','')
    if not re.fullmatch(r'[^\s@]{1,64}@[^\s@]{1,190}\.[^\s@]{2,63}',email) or len(email)>254: return None,None,'Inserisci un indirizzo email valido.'
    if not isinstance(password,str) or len(password)<10 or len(password)>256: return None,None,'La password deve contenere da 10 a 256 caratteri.'
    return email,password,None

def new_session(user_id, remember):
    token=secrets.token_urlsafe(32)
    lifetime=PERSIST_DAYS*86400 if remember else SESSION_SECONDS
    with connect() as c:
        c.execute('DELETE FROM sessions WHERE expires<=?',(int(time.time()),))
        c.execute('INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)',(session_hash(token),user_id,int(time.time())+lifetime))
    response=make_response(jsonify(ok=True))
    response.set_cookie(COOKIE, token, max_age=lifetime if remember else None, httponly=True, secure=request.is_secure, samesite='Lax', path='/')
    return response

@app.post('/api/register')
def register():
    email,password,error=validate_credentials()
    if error: return jsonify(error=error),400
    if (request.get_json() or {}).get('confirm')!=password: return jsonify(error='Le password non coincidono.'),400
    try:
        encoded=hasher.hash(password)
        with connect() as c: uid=c.execute('INSERT INTO users(email,password_hash) VALUES(?,?)',(email,encoded)).lastrowid
    except sqlite3.IntegrityError: return jsonify(error='Impossibile registrare questo indirizzo.'),400
    return new_session(uid,False)

# Bound local brute-force attempts without making email existence observable.
failures={}
@app.post('/api/login')
def login():
    now=time.monotonic(); ip=request.remote_addr or ''
    failures[ip]=[t for t in failures.get(ip,[]) if now-t<60]
    if len(failures[ip])>=10: return jsonify(error='Troppi tentativi. Riprova tra un minuto.'),429
    data=request.get_json(silent=True) or {}; email=str(data.get('email','')).strip().lower(); password=data.get('password','')
    with connect() as c: row=c.execute('SELECT id,password_hash FROM users WHERE email=?',(email,)).fetchone()
    try: valid=bool(row and isinstance(password,str) and len(password)<=256 and hasher.verify(row['password_hash'],password))
    except (VerifyMismatchError,VerificationError,InvalidHashError): valid=False
    if not valid:
        failures[ip].append(now)
        return jsonify(error='Email o password non corrette.'),401
    failures.pop(ip,None)
    if hasher.check_needs_rehash(row['password_hash']):
        with connect() as c: c.execute('UPDATE users SET password_hash=? WHERE id=?',(hasher.hash(password),row['id']))
    return new_session(row['id'],data.get('remember') is True)

@app.get('/api/session')
def session():
    u=current_user()
    return jsonify(authenticated=bool(u),email=u['email'] if u else None)
@app.post('/api/logout')
def logout():
    token=request.cookies.get(COOKIE,'')
    if token:
        with connect() as c:
            c.execute('DELETE FROM assistant_context WHERE session_id=?',(session_hash(token),))
            c.execute('DELETE FROM sessions WHERE token_hash=?',(session_hash(token),))
    response=make_response(jsonify(ok=True));response.delete_cookie(COOKIE,path='/',secure=request.is_secure,httponly=True,samesite='Lax');return response

@app.get('/api/storage')
def storage_status():
    require_user()
    check_storage()
    try:
        capacity=shutil.disk_usage(DATA)
    except OSError:
        raise StorageUnavailable('Archivio non disponibile. Controlla il dispositivo e riprova.')
    return jsonify(kind='usb' if external_storage else 'local', availableBytes=capacity.free, totalBytes=capacity.total)

@app.get('/api/documents')
def list_documents():
    user=require_user()
    with connect() as c: rows=c.execute('SELECT d.id,d.name,d.original_name,d.mime,d.detected_mime,d.text_content,d.path,d.created_at,d.favorite,d.deleted_at,d.processing_state,d.processing_reason,d.visual_state,d.visual_description,d.file_modified_at,d.capture_date,length(d.content) AS size,EXISTS(SELECT 1 FROM document_history h WHERE h.document_id=d.id AND h.user_id=d.user_id AND h.undone=0) AS can_undo FROM documents d WHERE d.user_id=? ORDER BY d.created_at DESC',(user['id'],)).fetchall()
    return jsonify([dict(id=r['id'],name=r['name'],originalName=r['original_name'],type=r['detected_mime'],text=r['text_content'],path=r['path'].split('/'),createdAt=r['created_at'],favorite=bool(r['favorite']),deletedAt=r['deleted_at'],size=r['size'],processingState=r['processing_state'],processingReason=r['processing_reason'],visualState=r['visual_state'],visualDescription=r['visual_description'],fileModifiedAt=r['file_modified_at'],captureDate=r['capture_date'],canUndo=bool(r['can_undo'])) for r in rows])

@app.post('/api/documents')
def add_document():
    user=require_user(); files=request.files.getlist('file'); modified_values=request.form.getlist('modifiedAt')
    if not files or len(files)>10: return jsonify(error='Seleziona da uno a dieci file.'),400
    prepared=[]
    for index,f in enumerate(files):
        if not f or not f.filename: return jsonify(error='Seleziona un file.'),400
        data=f.stream.read(MAX_FILE_BYTES+1)
        if len(data)>MAX_FILE_BYTES: return jsonify(error='File troppo grande. Limite: 50 MB.'),413
        name=''.join(ch if ord(ch)>=32 else '_' for ch in f.filename.replace('\\','/').split('/')[-1])[:255]
        if not name: return jsonify(error='Nome file non valido.'),400
        modified=None
        if index<len(modified_values):
            try:
                n=int(modified_values[index])
                if 0<n<int(time.time()*1000)+86400000:modified=n
            except (TypeError,ValueError,OverflowError):pass
        prepared.append((name,(f.mimetype or 'application/octet-stream')[:120],data,modified))
    items=[]
    with connect() as c:
        for name,mime,data,modified in prepared:
            doc_id=secrets.token_urlsafe(24);created=int(time.time()*1000)
            c.execute("INSERT INTO documents(id,user_id,name,mime,content,text_content,path,created_at,processing_state,processing_reason,original_name,file_modified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",(doc_id,user['id'],name,mime,data,'','Da controllare',created,'queued','In attesa di analisi',name,modified))
            c.execute('INSERT INTO upload_events(document_id,user_id,created_at) VALUES(?,?,?)',(doc_id,user['id'],created))
            c.execute("INSERT INTO processing_jobs(document_id,user_id,status,updated_at) VALUES(?,?,?,?)",(doc_id,user['id'],'queued',created))
            items.append(dict(id=doc_id,name=name,originalName=name,type='application/octet-stream',text='',path=['Da controllare'],createdAt=created,favorite=False,deletedAt=None,size=len(data),processingState='queued',processingReason='In attesa di analisi',visualState='pending',fileModifiedAt=modified,captureDate=''))
    worker.notify()
    return jsonify(items[0] if len(items)==1 else {'documents':items}),201

@app.get('/api/ai/status')
def ai_status():
    require_user()
    return jsonify(provider_status())

@app.post('/api/documents/<doc_id>/retry')
def retry_document(doc_id):
    user=require_user()
    with connect() as c:
        row=c.execute('SELECT processing_state,deleted_at FROM documents WHERE id=? AND user_id=?',(doc_id,user['id'])).fetchone()
        if not row or row['deleted_at'] is not None: abort(404)
        if row['processing_state'] in ('queued','processing'): return jsonify(error='Elaborazione già in corso.'),409
        c.execute("UPDATE documents SET processing_state='queued',processing_reason='In attesa di analisi',manual_revision=manual_revision+1 WHERE id=? AND user_id=?",(doc_id,user['id']))
        c.execute("INSERT INTO processing_jobs(document_id,user_id,status,updated_at) VALUES(?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET status='queued',updated_at=excluded.updated_at",(doc_id,user['id'],'queued',int(time.time()*1000)))
    worker.notify()
    return jsonify(ok=True)

@app.post('/api/assistant/chat')
def assistant_chat():
    user=require_user();body=request.get_json(silent=True) or {};question=body.get('question','');zone=body.get('timeZone','UTC')
    if not isinstance(question,str) or not question.strip() or len(question)>500:return jsonify(error='Scrivi un messaggio (massimo 500 caratteri).'),400
    if not isinstance(zone,str) or len(zone)>80:return jsonify(error='Fuso orario non valido.'),400
    token=request.cookies.get(COOKIE,'')
    return jsonify(converse(connect,user['id'],session_hash(token),question,zone))

@app.post('/api/assistant/search')
def assistant_search():
    user=require_user();body=request.get_json(silent=True) or {};question=body.get('question','');previous=body.get('previous','');zone=body.get('timeZone','UTC')
    if not isinstance(question,str) or not question.strip() or len(question)>500: return jsonify(error='Scrivi una domanda (massimo 500 caratteri).'),400
    if not isinstance(previous,str) or len(previous)>500 or not isinstance(zone,str) or len(zone)>80: return jsonify(error='Richiesta non valida.'),400
    docs,intent=search_archive(connect,user['id'],question,previous,zone)
    answer=('Ho trovato '+('questo file:' if len(docs)==1 else 'questi file:')) if docs else 'Non ho trovato risultati. Prova con un nome, una parola del contenuto o un periodo diverso.'
    if intent['date_unavailable']: answer+=' Conosco la data di caricamento, non necessariamente quella di creazione.'
    return jsonify(answer=answer,documents=docs,usedAI=intent['ai'])

@app.post('/api/documents/<doc_id>/visual-retry')
def retry_visual(doc_id):
    user=require_user()
    with connect() as c:
        row=c.execute('SELECT detected_mime,visual_state FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
        if not row:abort(404)
        if row['detected_mime'] not in IMAGE_TYPES:return jsonify(error='Il file non è un’immagine supportata.'),400
        if row['visual_state']=='processing':return jsonify(error='Analisi già in corso.'),409
        c.execute("UPDATE documents SET visual_state='pending' WHERE id=? AND user_id=?",(doc_id,user['id']))
        c.execute("INSERT INTO image_jobs(document_id,user_id,status,updated_at) VALUES(?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET status='queued',updated_at=excluded.updated_at",(doc_id,user['id'],'queued',int(time.time()*1000)))
    visual_worker.notify()
    return jsonify(ok=True)

@app.get('/api/documents/<doc_id>/thumbnail')
def document_thumbnail(doc_id):
    user=require_user()
    with connect() as c:row=c.execute('SELECT detected_mime,content FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
    if not row or row['detected_mime'] not in IMAGE_TYPES:abort(404)
    try:return send_file(BytesIO(thumbnail(row['content'])),mimetype='image/jpeg')
    except Exception:abort(404)

@app.get('/api/local-sources')
def local_sources():
    user=require_user()
    with connect() as c:rows=c.execute('SELECT id,root,label,status,last_scan,error FROM local_sources WHERE user_id=? ORDER BY label',(user['id'],)).fetchall()
    return jsonify([dict(id=r['id'],path=r['root'],label=r['label'],status=r['status'],lastScan=r['last_scan'],error=r['error']) for r in rows])

@app.post('/api/local-sources/select')
def select_local_source():
    user=require_user()
    try: selected=choose_local_folder()
    except Exception:return jsonify(error='Selettore cartelle non disponibile sul computer che esegue Ordine.'),503
    if not selected:return jsonify(cancelled=True)
    try:
        root=Path(selected).resolve(strict=True)
        if not root.is_dir():raise ValueError()
    except (OSError,ValueError):return jsonify(error='Cartella non disponibile.'),400
    with connect() as c:
        existing=c.execute('SELECT id FROM local_sources WHERE user_id=? AND root=?',(user['id'],str(root))).fetchone()
        if existing:source_id=existing['id'];c.execute("UPDATE local_sources SET status='queued' WHERE id=? AND user_id=?",(source_id,user['id']))
        else:
            source_id=secrets.token_urlsafe(24)
            c.execute("INSERT INTO local_sources(id,user_id,root,label,status) VALUES(?,?,?,?,?)",(source_id,user['id'],str(root),root.name or str(root),'queued'))
    source_worker.notify()
    return jsonify(id=source_id,label=root.name or str(root),path=str(root)),201

@app.post('/api/local-sources/<source_id>/refresh')
def refresh_local_source(source_id):
    user=require_user()
    with connect() as c:
        row=c.execute('SELECT status FROM local_sources WHERE id=? AND user_id=?',(source_id,user['id'])).fetchone()
        if not row:abort(404)
        if row['status']=='indexing':return jsonify(error='Indicizzazione già in corso.'),409
        c.execute("UPDATE local_sources SET status='queued',error='' WHERE id=? AND user_id=?",(source_id,user['id']))
        # User requested a new scan; retry images previously unavailable.
        c.execute("UPDATE local_files SET mtime_ns=-1 WHERE source_id=? AND user_id=? AND visual_state='unavailable'",(source_id,user['id']))
    source_worker.notify();return jsonify(ok=True)

@app.delete('/api/local-sources/<source_id>')
def remove_local_source(source_id):
    user=require_user()
    with connect() as c:
        ids=[r['id'] for r in c.execute('SELECT id FROM local_files WHERE source_id=? AND user_id=?',(source_id,user['id']))]
        for fid in ids:c.execute('DELETE FROM local_search WHERE file_id=? AND owner=?',(fid,user['id']))
        if not c.execute('DELETE FROM local_sources WHERE id=? AND user_id=?',(source_id,user['id'])).rowcount:abort(404)
    return jsonify(ok=True)


def local_file_bytes(file_id,user_id):
    with connect() as c:row=c.execute('SELECT f.*,s.root FROM local_files f JOIN local_sources s ON s.id=f.source_id AND s.user_id=f.user_id WHERE f.id=? AND f.user_id=?',(file_id,user_id)).fetchone()
    if not row:abort(404)
    try:
        path=safe_local_file(row['root'],row['relative_path']);info=path.stat()
        if info.st_size!=row['size'] or info.st_mtime_ns!=row['mtime_ns'] or info.st_size>50*1024*1024:abort(409)
        with path.open('rb') as f:data=f.read(50*1024*1024+1)
        after=path.stat()
        if len(data)>50*1024*1024 or after.st_size!=info.st_size or after.st_mtime_ns!=info.st_mtime_ns:abort(409)
    except (OSError,ValueError):abort(404)
    return row,data

@app.get('/api/local-files/<file_id>/file')
def local_file(file_id):
    user=require_user();row,data=local_file_bytes(file_id,user['id'])
    return send_file(BytesIO(data),mimetype='application/octet-stream',as_attachment=True,download_name=row['name'])

@app.get('/api/local-files/<file_id>/thumbnail')
def local_thumbnail(file_id):
    user=require_user();row,data=local_file_bytes(file_id,user['id'])
    if row['detected_mime'] not in IMAGE_TYPES:abort(404)
    try:return send_file(BytesIO(thumbnail(data)),mimetype='image/jpeg')
    except Exception:abort(404)

@app.get('/api/documents/<doc_id>/file')
def get_document(doc_id):
    user=require_user()
    with connect() as c: row=c.execute('SELECT name,content FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
    if not row: abort(404)
    return send_file(BytesIO(row['content']),mimetype='application/octet-stream',as_attachment=True,download_name=row['name'])

@app.patch('/api/documents/<doc_id>/name')
def rename_document(doc_id):
    user=require_user();body=request.get_json(silent=True) or {};name=body.get('name')
    if not isinstance(name,str) or not name.strip() or len(name.strip())>255 or name.strip() in ('.','..') or any(ord(ch)<32 or ch in '/\\' for ch in name): return jsonify(error='Nome file non valido.'),400
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT name,processing_state,processing_reason FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
        if not row: abort(404)
        if row['name']==name.strip():
            can_undo=c.execute('SELECT EXISTS(SELECT 1 FROM document_history WHERE document_id=? AND user_id=? AND undone=0)',(doc_id,user['id'])).fetchone()[0]
            return jsonify(ok=True,name=row['name'],processingState=row['processing_state'],processingReason=row['processing_reason'],canUndo=bool(can_undo))
        busy=row['processing_state'] in ('queued','processing')
        if busy:
            c.execute("UPDATE documents SET name=?,manual_revision=manual_revision+1,processing_state='review',processing_reason='Nome modificato: riprova l’analisi.' WHERE id=? AND user_id=?",(name.strip(),doc_id,user['id']))
            c.execute('DELETE FROM processing_jobs WHERE document_id=? AND user_id=?',(doc_id,user['id']))
        else: c.execute('UPDATE documents SET name=?,manual_revision=manual_revision+1 WHERE id=? AND user_id=?',(name.strip(),doc_id,user['id']))
        if row['name']!=name.strip(): c.execute('INSERT INTO document_history(document_id,user_id,kind,old_value,new_value,created_at) VALUES(?,?,?,?,?,?)',(doc_id,user['id'],'rename',row['name'],name.strip(),int(time.time()*1000)))
    return jsonify(ok=True,name=name.strip(),processingState='review' if busy else row['processing_state'],processingReason='Nome modificato: riprova l’analisi.' if busy else row['processing_reason'],canUndo=True)

def valid_path(parts):
    return (isinstance(parts,list) and 1<=len(parts)<=8 and all(isinstance(x,str) and x.strip() and len(x.strip())<=80 and x.strip() not in ('.','..') and not any(ord(ch)<32 or ch in '/\\' for ch in x) for x in parts))

@app.get('/api/folders')
def list_folders():
    u=require_user()
    with connect() as c: rows=c.execute('SELECT path FROM folders WHERE user_id=? ORDER BY path',(u['id'],)).fetchall()
    return jsonify([r['path'].split('/') for r in rows])

@app.post('/api/folders')
def create_folder():
    u=require_user(); data=request.get_json(silent=True) or {}; parts=data.get('path')
    if not valid_path(parts) or parts[0].strip().casefold()=='da controllare': return jsonify(error='Nome della cartella non valido.'),400
    folder='/'.join(x.strip() for x in parts)
    with connect() as c: c.execute('INSERT OR IGNORE INTO folders(user_id,path) VALUES(?,?)',(u['id'],folder))
    return jsonify(path=folder.split('/')),201

@app.patch('/api/documents/<doc_id>')
def move_document(doc_id):
    user=require_user(); data=request.get_json(silent=True) or {}; parts=data.get('path')
    if not valid_path(parts): return jsonify(error='Destinazione non valida.'),400
    folder='/'.join(x.strip() for x in parts)
    with connect() as c:
        # Read the previous path only after acquiring the write transaction.
        c.execute('BEGIN IMMEDIATE')
        current=c.execute('SELECT path FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
        if not current: abort(404)
        if data.get('automatic') is True: return jsonify(error='Operazione non valida.'),400
        if folder==current['path']:
            can_undo=c.execute('SELECT EXISTS(SELECT 1 FROM document_history WHERE document_id=? AND user_id=? AND undone=0)',(doc_id,user['id'])).fetchone()[0]
            row=c.execute('SELECT processing_state,processing_reason FROM documents WHERE id=? AND user_id=?',(doc_id,user['id'])).fetchone()
            return jsonify(ok=True,path=folder.split('/'),processingState=row['processing_state'],processingReason=row['processing_reason'],canUndo=bool(can_undo))
        changed=c.execute("UPDATE documents SET path=?,manual_revision=manual_revision+1,processing_state='manual',processing_reason='Destinazione scelta manualmente' WHERE id=? AND user_id=? AND deleted_at IS NULL",(folder,doc_id,user['id'])).rowcount
        if not changed: abort(404)
        if folder!=current['path']: c.execute('INSERT INTO document_history(document_id,user_id,kind,old_value,new_value,created_at) VALUES(?,?,?,?,?,?)',(doc_id,user['id'],'move',current['path'],folder,int(time.time()*1000)))
        if folder.casefold()!='da controllare':
            c.execute('INSERT OR IGNORE INTO folders(user_id,path) VALUES(?,?)',(user['id'],folder))
            c.execute('INSERT INTO organization_choices(document_id,user_id,path,updated_at) VALUES(?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET path=excluded.path,updated_at=excluded.updated_at',(doc_id,user['id'],folder,int(time.time()*1000)))
        else: c.execute('DELETE FROM organization_choices WHERE document_id=? AND user_id=?',(doc_id,user['id']))
        c.execute('DELETE FROM processing_jobs WHERE document_id=? AND user_id=?',(doc_id,user['id']))
        can_undo=c.execute('SELECT EXISTS(SELECT 1 FROM document_history WHERE document_id=? AND user_id=? AND undone=0)',(doc_id,user['id'])).fetchone()[0]
    return jsonify(ok=True,path=folder.split('/'),processingState='manual',processingReason='Destinazione scelta manualmente',canUndo=bool(can_undo))

@app.post('/api/documents/<doc_id>/undo')
def undo_document_change(doc_id):
    user=require_user()
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT name,path,processing_state,processing_reason FROM documents WHERE id=? AND user_id=? AND deleted_at IS NULL',(doc_id,user['id'])).fetchone()
        if not row: abort(404)
        history=c.execute('SELECT id,kind,old_value,new_value FROM document_history WHERE document_id=? AND user_id=? AND undone=0 ORDER BY id DESC LIMIT 1',(doc_id,user['id'])).fetchone()
        if not history: return jsonify(error='Non ci sono modifiche da annullare.'),409
        field='path' if history['kind']=='move' else 'name' if history['kind']=='rename' else None
        if not field or row[field]!=history['new_value']: return jsonify(error='La modifica non può essere annullata automaticamente.'),409
        if field=='name':
            busy=row['processing_state'] in ('queued','processing')
            state='review' if busy else row['processing_state']
            reason='Analisi interrotta: riprova l’analisi.' if busy else row['processing_reason']
        else: state,reason='manual','Modifica annullata'
        c.execute('UPDATE documents SET '+field+'=?,manual_revision=manual_revision+1,processing_state=?,processing_reason=? WHERE id=? AND user_id=?',(history['old_value'],state,reason,doc_id,user['id']))
        c.execute('UPDATE document_history SET undone=1 WHERE id=? AND user_id=?',(history['id'],user['id']))
        c.execute('DELETE FROM processing_jobs WHERE document_id=? AND user_id=?',(doc_id,user['id']))
        if field=='path':
            if history['old_value'].casefold()=='da controllare': c.execute('DELETE FROM organization_choices WHERE document_id=? AND user_id=?',(doc_id,user['id']))
            else: c.execute('INSERT INTO organization_choices(document_id,user_id,path,updated_at) VALUES(?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET path=excluded.path,updated_at=excluded.updated_at',(doc_id,user['id'],history['old_value'],int(time.time()*1000)))
        can_undo=c.execute('SELECT EXISTS(SELECT 1 FROM document_history WHERE document_id=? AND user_id=? AND undone=0)',(doc_id,user['id'])).fetchone()[0]
    return jsonify(ok=True,name=history['old_value'] if field=='name' else row['name'],path=(history['old_value'] if field=='path' else row['path']).split('/'),processingState=state,processingReason=reason,canUndo=bool(can_undo))

DEFAULT_SETTINGS={'density':'normal','sort':'recent','notifications':True,'confirm_trash':True}
def user_settings(raw):
    try: saved=json.loads(raw or '{}')
    except (ValueError,TypeError): saved={}
    return {**DEFAULT_SETTINGS, **{k:v for k,v in saved.items() if k in DEFAULT_SETTINGS}}

@app.get('/api/activity')
def activity():
    u=require_user()
    cutoff=int((time.time()-9*86400)*1000)
    with connect() as c: rows=c.execute('SELECT created_at FROM upload_events WHERE user_id=? AND created_at>=?',(u['id'],cutoff)).fetchall()
    return jsonify([r['created_at'] for r in rows])

@app.get('/api/profile')
def profile():
    u=require_user()
    with connect() as c: row=c.execute('SELECT email,display_name,settings FROM users WHERE id=?',(u['id'],)).fetchone()
    return jsonify(email=row['email'],displayName=row['display_name'],settings=user_settings(row['settings']))

@app.patch('/api/profile')
def update_profile():
    u=require_user(); body=request.get_json(silent=True) or {}
    with connect() as c:
        row=c.execute('SELECT display_name,settings FROM users WHERE id=?',(u['id'],)).fetchone()
        name=body.get('displayName',row['display_name'])
        if not isinstance(name,str) or len(name.strip())>80: return jsonify(error='Nome non valido (massimo 80 caratteri).'),400
        settings=user_settings(row['settings']); update=body.get('settings',{})
        if not isinstance(update,dict): return jsonify(error='Impostazioni non valide.'),400
        for key,value in update.items():
            valid=(key=='density' and value in ('normal','compact')) or (key=='sort' and value in ('recent','name')) or (key in ('notifications','confirm_trash') and isinstance(value,bool))
            if not valid: return jsonify(error='Impostazione non valida.'),400
            settings[key]=value
        c.execute('UPDATE users SET display_name=?,settings=? WHERE id=?',(name.strip(),json.dumps(settings),u['id']))
    return jsonify(displayName=name.strip(),settings=settings)

@app.post('/api/documents/<doc_id>/action')
def document_action(doc_id):
    u=require_user(); body=request.get_json(silent=True) or {}; action=body.get('action')
    with connect() as c:
        row=c.execute('SELECT favorite,deleted_at FROM documents WHERE id=? AND user_id=?',(doc_id,u['id'])).fetchone()
        if not row: abort(404)
        if action=='favorite' and row['deleted_at'] is None: c.execute('UPDATE documents SET favorite=? WHERE id=? AND user_id=?',(0 if row['favorite'] else 1,doc_id,u['id']))
        elif action=='trash' and row['deleted_at'] is None:
            c.execute("UPDATE documents SET deleted_at=?,processing_state=CASE WHEN processing_state IN ('queued','processing') THEN 'review' ELSE processing_state END,processing_reason=CASE WHEN processing_state IN ('queued','processing') THEN 'Analisi interrotta; riprova dopo il ripristino.' ELSE processing_reason END WHERE id=? AND user_id=?",(int(time.time()*1000),doc_id,u['id']))
            c.execute('DELETE FROM processing_jobs WHERE document_id=? AND user_id=?',(doc_id,u['id']))
            c.execute('DELETE FROM image_jobs WHERE document_id=? AND user_id=?',(doc_id,u['id']))
            c.execute("UPDATE documents SET visual_state='unavailable' WHERE id=? AND user_id=? AND visual_state IN ('pending','processing')",(doc_id,u['id']))
        elif action=='restore' and row['deleted_at'] is not None: c.execute('UPDATE documents SET deleted_at=NULL WHERE id=? AND user_id=?',(doc_id,u['id']))
        elif action=='delete' and row['deleted_at'] is not None and body.get('confirm')=='ELIMINA': c.execute('DELETE FROM documents WHERE id=? AND user_id=?',(doc_id,u['id']))
        else: return jsonify(error='Operazione non valida.'),400
    return jsonify(ok=True)

@app.get('/api/export')
def export_documents():
    u=require_user(); output=tempfile.TemporaryFile(mode='w+b')
    try:
        with connect() as c, zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
            folders=[r['path'].split('/') for r in c.execute('SELECT path FROM folders WHERE user_id=? ORDER BY path',(u['id'],))]
            rows=c.execute('SELECT name,content,path,created_at,deleted_at FROM documents WHERE user_id=? ORDER BY created_at',(u['id'],))
            manifest=[]
            for i,row in enumerate(rows,1):
                safe=re.sub(r'[\\/:*?"<>|\x00-\x1f]','_',row['name']).strip(' .') or 'documento'
                archive_name=f'documenti/{i:05d}_{safe}'
                z.writestr(archive_name,row['content'])
                manifest.append({'file':archive_name,'nome':row['name'],'cartella':row['path'],'caricato':row['created_at'],'nel_cestino':row['deleted_at'] is not None})
            z.writestr('indice.json',json.dumps(manifest,ensure_ascii=False,indent=2))
            z.writestr('cartelle.json',json.dumps(folders,ensure_ascii=False,indent=2))
        output.seek(0)
        return send_file(output,mimetype='application/zip',as_attachment=True,download_name='ordine-documenti.zip')
    except Exception:
        output.close()
        raise

@app.post('/api/delete-account')
def delete_account():
    u=require_user(); body=request.get_json(silent=True) or {}
    if body.get('confirm')!='ELIMINA ACCOUNT' or not isinstance(body.get('password'),str): return jsonify(error='Conferma e password richieste.'),400
    with connect() as c:
        row=c.execute('SELECT password_hash FROM users WHERE id=?',(u['id'],)).fetchone()
        try: valid=hasher.verify(row['password_hash'],body['password'])
        except (VerifyMismatchError,VerificationError,InvalidHashError): valid=False
        if not valid: return jsonify(error='Password non corretta.'),403
        c.execute('DELETE FROM local_search WHERE owner=?',(u['id'],))
        c.execute('DELETE FROM users WHERE id=?',(u['id'],))
    response=make_response(jsonify(ok=True));response.delete_cookie(COOKIE,path='/',secure=request.is_secure,httponly=True,samesite='Lax');return response

if __name__=='__main__':
    from waitress import serve
    ensure_local_provider()
    worker.start()
    visual_worker.start()
    source_worker.start()
    print('Ordine: http://127.0.0.1:5000', flush=True)
    serve(app, host='127.0.0.1', port=5000, threads=4)
