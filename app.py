from flask import Flask, render_template, redirect, url_for, request, flash
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, current_user, login_user, logout_user
from flask_wtf.csrf import CSRFProtect
from flask_admin import Admin, AdminIndexView, expose
from flask_admin.actions import action
from flask_admin.contrib.sqla import ModelView, tools
from sqlalchemy import inspect as sa_inspect
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from wtforms.validators import ValidationError
from markupsafe import Markup, escape
from urllib.parse import urlparse, parse_qs
import os
import re
import uuid

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-this-secret-in-production')
app.config['MAX_CONTENT_LENGTH'] = 250 * 1024 * 1024  # 250 MB per video e immagini ad alta risoluzione
basedir = os.path.abspath(os.path.dirname(__file__))
app.config['UPLOAD_FOLDER'] = os.path.join(basedir, 'static', 'images', 'projects')
app.config['VIDEO_FOLDER'] = os.path.join(basedir, 'static', 'videos')
csrf = CSRFProtect(app)
db_path = os.environ.get('NEXUS_DB_PATH') or os.path.join(basedir, 'nexus.db')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.abspath(db_path)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

HEX_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$')
YOUTUBE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')

STATUS_COLOR_MAP = {
    'cyan': '#00f0ff',
    'yellow': '#fbbf24',
    'magenta': '#ff6eb4',
    'green': '#34d399',
    'blue': '#60a5fa',
    'red': '#ff80b5',
    'orange': '#fb923c',
    'purple': '#c084fc',
    'pink': '#ff80b5',
    'teal': '#2dd4bf',
    'lime': '#a3e635',
    'aqua': '#00f0ff',
    'white': '#f0f6fc',
    'silver': '#cbd5e1',
    'gold': '#fbbf24',
}

FILTER_OP_TRANSLATIONS = {
    'equals': 'uguale a',
    'not equal': 'diverso da',
    'contains': 'contiene',
    'not contains': 'non contiene',
    'empty': 'vuoto',
    'in list': 'nella lista',
    'not in list': 'non nella lista',
    'greater than': 'maggiore di',
    'smaller than': 'minore di',
}


def is_safe_redirect_url(target):
    if not target or not isinstance(target, str):
        return False
    target = target.strip()
    if not target or target.startswith('//') or '\\' in target:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return False
    if not target.startswith('/') or target[1:2] in ('/', '\\'):
        return False
    if parsed.path.startswith('/logout'):
        return False
    return True


def is_safe_media_url(url):
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if not url or '\\' in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    if url.startswith('/'):
        if url.startswith('//'):
            return False
        return url.startswith('/static/')
    parsed = urlparse(url)
    return parsed.scheme.lower() in ('http', 'https') and bool(parsed.netloc)


def extract_youtube_embed_url(url):
    if not is_safe_media_url(url):
        return None
    parsed = urlparse(url.strip())
    host = (parsed.hostname or '').lower()
    video_id = None
    if host == 'youtu.be':
        candidate = parsed.path.strip('/').split('/')[0]
        if YOUTUBE_ID_RE.match(candidate):
            video_id = candidate
    elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtube-nocookie.com', 'www.youtube-nocookie.com'):
        path = parsed.path.rstrip('/')
        if path == '/watch':
            candidate = parse_qs(parsed.query).get('v', [''])[0]
            if YOUTUBE_ID_RE.match(candidate):
                video_id = candidate
        else:
            parts = [p for p in path.split('/') if p]
            if len(parts) >= 2 and parts[0] in ('embed', 'shorts', 'live', 'v'):
                candidate = parts[1]
                if YOUTUBE_ID_RE.match(candidate):
                    video_id = candidate
    if video_id:
        return f"https://www.youtube-nocookie.com/embed/{video_id}"
    return None


def sanitize_status_color(raw_color):
    if not raw_color or not isinstance(raw_color, str):
        return '#7ce7ff'
    val = raw_color.strip()
    if not val:
        return '#7ce7ff'
    low = val.lower()
    if low in STATUS_COLOR_MAP:
        return STATUS_COLOR_MAP[low]
    if HEX_COLOR_RE.match(val):
        return val
    return '#7ce7ff'


def parse_image_paths(raw_paths):
    if not raw_paths:
        return []
    return [p.strip() for p in raw_paths.split(',') if p and p.strip()]


def build_safe_upload_filename(original_filename, allowed_exts, prefix=""):
    if not original_filename:
        return None
    basename = original_filename.replace('\\', '/').rsplit('/', 1)[-1].strip()
    if not basename or '.' not in basename:
        return None
    stem, ext_raw = basename.rsplit('.', 1)
    ext = ext_raw.strip().lower()
    if ext not in allowed_exts:
        return None
    safe_stem = secure_filename(stem).strip('._-')
    if not safe_stem:
        safe_stem = f"media_{uuid.uuid4().hex[:10]}"
    safe_prefix = re.sub(r'[^A-Za-z0-9_-]', '', prefix) if prefix else ""
    return f"{safe_prefix}{safe_stem}.{ext}"


def _cleanup_orphan_image(rel_path):
    if not rel_path:
        return
    clean_rel = rel_path.strip()
    if not clean_rel:
        return
    all_projects = Project.query.all()
    for proj in all_projects:
        if clean_rel in parse_image_paths(proj.image_paths):
            return
        if proj.video_url and proj.video_url.strip() == f"/static/images/projects/{clean_rel}":
            return
    upload_root = os.path.realpath(app.config['UPLOAD_FOLDER'])
    candidate = os.path.realpath(os.path.join(upload_root, clean_rel))
    if not candidate.startswith(upload_root + os.sep):
        return
    if os.path.isfile(candidate):
        try:
            os.remove(candidate)
            parent = os.path.dirname(candidate)
            if parent != upload_root and os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
        except OSError:
            pass


def _cleanup_orphan_video(video_url):
    if not video_url or not isinstance(video_url, str):
        return
    clean_url = video_url.strip()
    if not clean_url:
        return
    for proj in Project.query.all():
        if proj.video_url and proj.video_url.strip() == clean_url:
            return
    if clean_url.startswith('/static/videos/'):
        rel_name = clean_url[len('/static/videos/'):]
        if re.fullmatch(r'carousel\d*\.mp4', os.path.basename(rel_name)):
            return
        video_root = os.path.realpath(app.config['VIDEO_FOLDER'])
        candidate = os.path.realpath(os.path.join(video_root, rel_name))
        if candidate.startswith(video_root + os.sep) and os.path.isfile(candidate):
            try:
                os.remove(candidate)
            except OSError:
                pass
    elif clean_url.startswith('/static/images/projects/'):
        rel_img = clean_url[len('/static/images/projects/'):]
        _cleanup_orphan_image(rel_img)


@app.template_filter('image_list')
def image_list_filter(raw_paths):
    return parse_image_paths(raw_paths)


@app.template_filter('youtube_embed')
def youtube_embed_filter(url):
    return extract_youtube_embed_url(url)


@app.template_filter('safe_media_url')
def safe_media_url_filter(url):
    return url.strip() if is_safe_media_url(url) else ''


class AdminUser(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def __str__(self):
        return self.username

    def __repr__(self):
        return f"<AdminUser {self.username}>"


@login_manager.user_loader
def load_user(user_id):
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    return db.session.get(AdminUser, uid)


class TeamMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    persona = db.Column(db.String(100), nullable=True)
    role = db.Column(db.String(200), nullable=True)
    department = db.Column(db.String(100), nullable=True)
    order_num = db.Column(db.Integer, default=0)
    manager_id = db.Column(db.Integer, db.ForeignKey('team_member.id'), nullable=True)
    subordinates = db.relationship(
        'TeamMember',
        backref=db.backref('manager', remote_side=[id]),
        order_by='TeamMember.order_num, TeamMember.id'
    )

    def __str__(self):
        return self.name or f"Membro #{self.id}"

    def __repr__(self):
        return f"<TeamMember {self.name or self.id}>"


class Project(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    short_desc = db.Column(db.Text, nullable=False)
    long_desc = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(50))
    status_color = db.Column(db.String(50))
    order_num = db.Column(db.Integer, default=0)
    image_paths = db.Column(db.Text, nullable=True)
    video_url = db.Column(db.String(300), nullable=True)
    specs = db.Column(db.Text, nullable=True)

    def __str__(self):
        return self.title

    def __repr__(self):
        return f"<Project {self.title}>"


with app.app_context():
    db.create_all()
    if not AdminUser.query.first() and os.environ.get('ADMIN_PASSWORD'):
        db.session.add(AdminUser(
            username=os.environ.get('ADMIN_USERNAME', 'admin'),
            password_hash=generate_password_hash(os.environ['ADMIN_PASSWORD'])
        ))
        db.session.commit()
    if not TeamMember.query.first():
        # 1. Reparto Informatica
        denis = TeamMember(
            name="Denis Trokan",
            role="Capo Reparto Informatica",
            department="REPARTO INFORMATICA",
            order_num=1
        )
        # 2. Reparto Design e Struttura
        alessio = TeamMember(
            name="Alessio Tessaris",
            role="Capo Reparto & Direttore Tecnico",
            department="REPARTO DESIGN E STRUTTURA",
            order_num=2
        )
        # 3. Reparto Elettronica
        martina = TeamMember(
            name="Martina Anese",
            role="Capa Reparto & Direttrice Tecnica",
            department="REPARTO ELETTRONICA",
            order_num=3
        )
        # 4. Reparto Marketing e Amministrazione
        pietro = TeamMember(
            name="Pietro Dean",
            role="Presidente & Capo Reparto Marketing e Amministrazione",
            department="REPARTO MARKETING E AMMINISTRAZIONE",
            order_num=4
        )
        db.session.add_all([denis, alessio, martina, pietro])
        db.session.commit()

        # Membri Reparto Informatica
        elia = TeamMember(name="Elia Covi", role="Membro Reparto", department="REPARTO INFORMATICA", order_num=2, manager_id=denis.id)
        daniele_d = TeamMember(name="Daniele Deiana", role="Membro Reparto", department="REPARTO INFORMATICA", order_num=3, manager_id=denis.id)
        raoul = TeamMember(name="Raoul Merotto", role="Membro Reparto", department="REPARTO INFORMATICA", order_num=4, manager_id=denis.id)
        martucci = TeamMember(name="Alessio Martucci", role="Membro Reparto", department="REPARTO INFORMATICA", order_num=5, manager_id=denis.id)

        # Membri Reparto Design e Struttura
        enrico = TeamMember(name="Enrico Deiana", role="Membro Reparto", department="REPARTO DESIGN E STRUTTURA", order_num=3, manager_id=alessio.id)
        luca = TeamMember(name="Luca Dencic", role="Membro Reparto", department="REPARTO DESIGN E STRUTTURA", order_num=4, manager_id=alessio.id)
        daniele_t = TeamMember(name="Daniele Tessaris", role="Membro Reparto", department="REPARTO DESIGN E STRUTTURA", order_num=5, manager_id=alessio.id)

        db.session.add_all([elia, daniele_d, raoul, martucci, enrico, luca, daniele_t])
        db.session.commit()

    if not Project.query.first():
        p1 = Project(
            title='LINE FOLLOWING BOT',
            short_desc="Robot autonomo basato su sensori IR e motori indipendenti per tracciare percorsi. Correzione dinamica della traiettoria in tempo reale.",
            long_desc="Il robot è progettato per seguire autonomamente un percorso tracciato da una linea nera su sfondo bianco (o viceversa). Utilizza una serie di sensori a infrarossi (IR) posti sulla parte anteriore per rilevare il contrasto. La logica di controllo riceve i segnali dai sensori e corregge la traiettoria modulando la velocità dei due motori indipendenti per mantenere la linea al centro del robot.",
            status='COMPLETED',
            status_color='yellow',
            order_num=1,
            image_paths="line_following/img1.jpg,line_following/img2.png",
            video_url="/static/images/projects/line_following/Working_line_bot.mp4",
            specs="MICROCONTROLLORE:Arduino Uno|POWER:12V Li-Ion|SENSORI:Array IR"
        )
        p2 = Project(
            title='BALL BALANCING BOT',
            short_desc="Sistema di feedback a ciclo chiuso in tempo reale per stabilizzare dinamicamente una sfera su una Stewart Platform tramite PID.",
            long_desc="Un progetto di robotica avanzata progettato per dimostrare l'efficacia dei sistemi di feedback a ciclo chiuso in tempo reale. L'obiettivo del sistema è stabilizzare dinamicamente una sfera al centro di una piattaforma mobile (Stewart Platform).<br><br><strong>Componenti e Tecnologie Chiave:</strong><br>• <strong>Sensore (Input):</strong> Un pannello touchscreen resistivo legge la posizione esatta della pallina sull'asse X e Y.<br>• <strong>Elaborazione (Core):</strong> Un Raspberry Pi elabora i dati grezzi e utilizza due algoritmi PID separati per calcolare l'errore di posizionamento.<br>• <strong>Cinematica Inversa:</strong> Il software traduce matematicamente la correzione del PID nell'altezza esatta (Z) che ciascuno dei tre snodi deve raggiungere.<br>• <strong>Attuazione (Output):</strong> Un controller PWM (PCA9685) via I2C muove 3 servomotori ad alta velocità per inclinare il piano e annullare l'inerzia della sfera.<br><br>Un'applicazione pratica che unisce programmazione Python, calcolo matematico e calibrazione hardware.",
            status='IN PROGRESS',
            status_color='cyan',
            order_num=2,
            image_paths="ball_balancing/img1.jpg,ball_balancing/img2.jpg,ball_balancing/img3.jpg",
            video_url="",
            specs="INPUT:Touchscreen Resistivo|CORE:Raspberry Pi (PID)|KINEMATICS:Cinematica Inversa|OUTPUT:PWM I2C e 3 Servomotori"
        )
        p3 = Project(
            title='ROBOTIC ARM (PROTO V1)',
            short_desc="Prototipo di braccio robotico telecomandato via Wi-Fi. Realizzato per far testare la logica di controllo al reparto informatica mentre si progetta la versione finale.",
            long_desc="Questo braccio robotico è attualmente nella sua primissima fase di prototipazione (ispirato a piattaforme open-source come LeRobot SO-100). L'obiettivo di questa build iniziale è avere una base hardware pronta all'uso, permettendo al reparto informatica di iniziare a sviluppare il codice parallelamente alla progettazione 3D della versione finale.<br><br><strong>Direzione Tecnica Attuale:</strong><br>• <strong>Elaborazione (Core):</strong> Scheda con connettività Wi-Fi (es. Raspberry Pi 3B / MCU compatibili) per una gestione wireless.<br>• <strong>Interfaccia (Input):</strong> Pilotaggio remoto tramite 'Mini-me controller' e controlli analogici fisici (joystick) per movimenti fluidi.<br>• <strong>Meccanica (Output):</strong> Struttura base stampata in 3D azionata da un kit di servomotori standard.<br><br>Un approccio orientato all'iterazione rapida, che consente di portare avanti lo sviluppo software e gli algoritmi di controllo senza dover attendere la versione meccanica definitiva.",
            status='IN PROGRESS',
            status_color='magenta',
            order_num=3,
            image_paths="",
            video_url="",
            specs="CORE:Modulo Wi-Fi (Pi 3B)|INPUT:Joystick & Mini-me controller|STRUTTURA:Stampa 3D (Ref. SO-100)|MOTORI:Servo Kit"
        )
        db.session.add_all([p1, p2, p3])
        db.session.commit()


@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(error):
    flash('File troppo grande: max 250 MB.', 'error')
    if request.view_args and 'project_id' in request.view_args:
        return redirect(url_for('upload_project_media', project_id=request.view_args['project_id']))
    if request.referrer:
        parsed_ref = urlparse(request.referrer)
        if not parsed_ref.netloc or parsed_ref.netloc == request.host:
            local_ref = parsed_ref.path + (f"?{parsed_ref.query}" if parsed_ref.query else "")
            if is_safe_redirect_url(local_ref):
                return redirect(local_ref)
    if current_user.is_authenticated:
        return redirect(url_for('admin.index'))
    return redirect(url_for('index'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    next_url = request.args.get('next') or request.form.get('next') or ''
    if current_user.is_authenticated:
        if is_safe_redirect_url(next_url):
            return redirect(next_url.strip())
        return redirect(url_for('admin.index'))
    if request.method == 'POST':
        user = AdminUser.query.filter_by(username=request.form.get('username', '').strip()).first()
        if user and user.check_password(request.form.get('password', '')):
            login_user(user)
            if is_safe_redirect_url(next_url):
                return redirect(next_url.strip())
            return redirect(url_for('admin.index'))
        flash('Credenziali non valide.', 'error')
    return render_template('admin/login.html')


@app.route('/logout')
def logout():
    logout_user()
    return redirect(url_for('login'))


@app.route('/admin/change-password', methods=['GET', 'POST'])
def change_password():
    if not current_user.is_authenticated:
        return redirect(url_for('login', next=request.path))
    if request.method == 'POST':
        current = request.form.get('current_password', '')
        new = request.form.get('new_password', '')
        confirm = request.form.get('confirm_password', '')
        if not current_user.check_password(current):
            flash('La password attuale non è corretta.', 'error')
        elif len(new) < 12:
            flash('La nuova password deve contenere almeno 12 caratteri.', 'error')
        elif new != confirm:
            flash('Le due nuove password non coincidono.', 'error')
        else:
            current_user.password_hash = generate_password_hash(new)
            db.session.commit()
            flash('Password aggiornata con successo.', 'success')
            return redirect(url_for('admin.index'))
    return render_template('admin/change_password.html')


class SecureAdminIndexView(AdminIndexView):
    @expose('/')
    def index(self):
        if not current_user.is_authenticated:
            return redirect(url_for('login', next=request.path))
        members_count = TeamMember.query.count()
        projects_count = Project.query.count()
        leaders_count = TeamMember.query.filter_by(manager_id=None).count()
        return self.render('admin/index.html',
                           members_count=members_count,
                           projects_count=projects_count,
                           leaders_count=leaders_count)


class SecureModelView(ModelView):
    def is_accessible(self):
        return current_user.is_authenticated

    def inaccessible_callback(self, name, **kwargs):
        return redirect(url_for('login', next=request.path))

    def get_empty_list_message(self):
        return 'Nessun elemento presente nella tabella.'

    def get_invalid_value_msg(self, value, filter):
        return f'Valore filtro non valido: {value}'

    def _get_filter_groups(self):
        groups = super()._get_filter_groups()
        if not groups:
            return groups
        for items in groups.values():
            for item in items:
                op = item.get('operation')
                if op in FILTER_OP_TRANSLATIONS:
                    item['operation'] = FILTER_OP_TRANSLATIONS[op]
                opts = item.get('options')
                if opts:
                    item['options'] = [
                        (k, 'Sì' if str(v) == 'Yes' else str(v))
                        for k, v in opts
                    ]
        return groups

    @action(
        'delete',
        'Elimina selezionati',
        'Sei sicuro di voler eliminare definitivamente gli elementi selezionati?',
    )
    def action_delete(self, ids):
        try:
            query = tools.get_query_for_ids(self.get_query(), self.model, ids)
            count = 0
            for m in query.all():
                if self.delete_model(m):
                    count += 1
            self.session.commit()
            if count == 1:
                flash('1 elemento eliminato con successo.', 'success')
            elif count > 1:
                flash(f'{count} elementi eliminati con successo.', 'success')
        except Exception as ex:
            if not self.handle_view_exception(ex):
                raise
            flash(f'Impossibile completare l\'eliminazione: {ex}', 'error')


class TeamMemberAdminView(SecureModelView):
    column_list = ['order_num', 'department', 'name', 'role', 'manager']
    column_labels = {
        'order_num': '#',
        'department': 'Reparto',
        'name': 'Nome e Cognome',
        'role': 'Ruolo',
        'manager': 'Responsabile Diretto'
    }
    column_default_sort = [('department', False), ('order_num', False)]
    column_filters = ['department']
    column_searchable_list = ['name', 'role', 'department']

    form_columns = ['name', 'role', 'department', 'manager', 'order_num']
    form_args = {
        'name': {
            'label': 'Nome e Cognome',
            'description': 'Nome e cognome completo della persona.'
        },
        'role': {
            'label': 'Ruolo',
            'description': 'Ruolo all\'interno del team (es. Capo Reparto, Membro Reparto, Sviluppatore...).'
        },
        'department': {
            'label': 'Reparto',
            'description': 'Reparto del laboratorio (es. REPARTO INFORMATICA, REPARTO DESIGN E STRUTTURA...). Se lasciato vuoto, verrà ereditato dal Responsabile Diretto.'
        },
        'manager': {
            'label': 'Responsabile Diretto',
            'description': 'Seleziona il capo reparto o responsabile (lasciare vuoto se la persona è un capo reparto o al vertice).',
            'query_factory': lambda: TeamMember.query.order_by(TeamMember.name),
            'blank_text': '— Nessuno (Capo Reparto) —',
        },
        'order_num': {
            'label': 'Ordinamento (#)',
            'description': 'Numero d\'ordine per la visualizzazione nella pagina (1, 2, 3...).'
        }
    }

    def edit_form(self, obj=None):
        form = super().edit_form(obj)
        if obj and obj.id and hasattr(form, 'manager'):
            descendant_ids = set()
            visited = {obj.id}
            queue = list(obj.subordinates or [])
            while queue:
                sub = queue.pop(0)
                if sub.id and sub.id not in visited:
                    visited.add(sub.id)
                    descendant_ids.add(sub.id)
                    queue.extend(sub.subordinates or [])
            excluded_ids = descendant_ids | {obj.id}
            form.manager.query_factory = lambda: TeamMember.query.filter(
                ~TeamMember.id.in_(excluded_ids)
            ).order_by(TeamMember.name)
            form.manager._object_list = None
        return form

    def validate_form(self, form):
        valid = super().validate_form(form)
        if hasattr(form, 'manager'):
            raw = getattr(form.manager, 'raw_data', None) or []
            raw_val = raw[0].strip() if raw and isinstance(raw[0], str) else ''
            if raw_val and raw_val != '__None' and form.manager.data is None:
                form.manager.errors = list(form.manager.errors) + [
                    'Selezione del responsabile non valida: impossibile assegnare se stessi, un sottoposto o un membro inesistente.'
                ]
                valid = False
        return valid

    def on_model_change(self, form, model, is_created):
        if not (model.name and model.name.strip()):
            raise ValidationError("Il campo Nome e Cognome è obbligatorio.")
        model.name = model.name.strip()
        model.role = (model.role or '').strip() or None
        if model.order_num is None:
            model.order_num = 0

        mgr_hist = sa_inspect(model).attrs.manager.history
        mgrid_hist = sa_inspect(model).attrs.manager_id.history
        dept_hist = sa_inspect(model).attrs.department.history

        if mgr_hist.has_changes():
            effective_manager = model.manager
            effective_manager_id = effective_manager.id if effective_manager is not None else None
            prev_mgr = mgr_hist.deleted[0] if mgr_hist.deleted else None
            old_manager_id = prev_mgr.id if prev_mgr is not None else (
                mgrid_hist.deleted[0] if mgrid_hist.deleted else None
            )
            manager_changed = (effective_manager_id != old_manager_id)
        elif mgrid_hist.has_changes():
            effective_manager_id = model.manager_id
            effective_manager = db.session.get(TeamMember, effective_manager_id) if effective_manager_id is not None else None
            old_manager_id = mgrid_hist.deleted[0] if mgrid_hist.deleted else None
            manager_changed = (effective_manager_id != old_manager_id)
        else:
            effective_manager = model.manager
            if effective_manager is None and model.manager_id is not None:
                effective_manager = db.session.get(TeamMember, model.manager_id)
            effective_manager_id = effective_manager.id if effective_manager is not None else model.manager_id
            manager_changed = False

        if model.id is not None and effective_manager_id is not None and effective_manager_id == model.id:
            raise ValidationError("Una persona non può essere il responsabile diretto di se stessa.")

        if effective_manager is not None:
            visited = {model.id} if model.id is not None else set()
            curr = effective_manager
            while curr is not None:
                if curr.id is not None and curr.id in visited:
                    raise ValidationError("Gerarchia circolare non consentita: non è possibile assegnare un sottoposto come proprio responsabile.")
                if curr.id is not None:
                    visited.add(curr.id)
                curr_mgr_hist = sa_inspect(curr).attrs.manager.history
                if curr_mgr_hist.has_changes():
                    curr = curr.manager
                else:
                    curr = curr.manager if curr.manager is not None else (
                        db.session.get(TeamMember, curr.manager_id) if curr.manager_id is not None else None
                    )

        old_dept_raw = dept_hist.deleted[0] if dept_hist.deleted else model.department
        old_dept = (old_dept_raw or '').strip()
        raw_dept = (model.department or '').strip()
        mgr_dept = (effective_manager.department or '').strip() if effective_manager is not None else ''

        if not raw_dept:
            model.department = mgr_dept or None
        elif not is_created and manager_changed and raw_dept == old_dept and mgr_dept:
            model.department = mgr_dept
        else:
            model.department = raw_dept

        final_dept = (model.department or '').strip()
        if not is_created and final_dept and final_dept != old_dept:
            visited_subs = {model.id} if model.id is not None else set()
            queue = list(model.subordinates or [])
            while queue:
                sub = queue.pop(0)
                if sub.id and sub.id in visited_subs:
                    continue
                if sub.id:
                    visited_subs.add(sub.id)
                sub_dept = (sub.department or '').strip()
                if not sub_dept or (old_dept and sub_dept == old_dept):
                    sub.department = final_dept
                    queue.extend(sub.subordinates or [])

    def on_model_delete(self, model):
        has_subs = bool(model.subordinates)
        if not has_subs and model.id is not None:
            has_subs = db.session.query(TeamMember.id).filter(
                TeamMember.manager_id == model.id
            ).first() is not None
        if has_subs:
            raise ValidationError(
                f"Impossibile eliminare '{model.name}': ha ancora membri assegnati. Riassegna o rimuovi prima i sottoposti."
            )

    def _manager_formatter(view, context, model, name):
        if model.manager:
            safe_name = escape(model.manager.name)
            return Markup(f'<span class="member-manager-badge"><i class="fa fa-user mr-1" aria-hidden="true"></i>{safe_name}</span>')
        return Markup('<span class="member-leader-badge"><i class="fa fa-star mr-1" aria-hidden="true"></i>Capo Reparto</span>')

    def _dept_formatter(view, context, model, name):
        own_dept = (model.department or '').strip()
        if own_dept:
            return Markup(f'<span class="dept-badge">{escape(own_dept)}</span>')
        mgr_dept = (model.manager.department or '').strip() if model.manager else ''
        if mgr_dept:
            title = escape(f"Ereditato dal responsabile ({model.manager.name})")
            return Markup(
                f'<span class="dept-badge dept-badge-inherited" title="{title}">'
                f'<i class="fa fa-level-up fa-rotate-90 mr-1" aria-hidden="true"></i>{escape(mgr_dept)}</span>'
            )
        return Markup('<span class="text-muted">—</span>')

    def _name_formatter(view, context, model, name):
        return Markup(f'<span class="member-name-text">{escape(model.name or "")}</span>')

    column_formatters = {
        'manager': _manager_formatter,
        'department': _dept_formatter,
        'name': _name_formatter
    }


class ProjectAdminView(SecureModelView):
    column_list = ['order_num', 'title', 'status', 'video_url', 'media_manager']
    column_labels = {
        'order_num': '#',
        'title': 'Titolo Progetto',
        'short_desc': 'Descrizione Breve',
        'long_desc': 'Descrizione Dettagliata',
        'status': 'Stato',
        'status_color': 'Colore Stato',
        'specs': 'Specifiche Tecniche',
        'video_url': 'Video Demo',
        'media_manager': 'Media (Foto / Video)'
    }
    column_default_sort = ('order_num', False)
    column_searchable_list = ['title', 'short_desc']
    column_filters = ['status']

    form_columns = ['order_num', 'title', 'short_desc', 'long_desc', 'status', 'status_color', 'specs', 'video_url', 'image_paths']
    form_args = {
        'order_num': {'label': 'Ordine di visualizzazione (#)'},
        'title': {'label': 'Titolo Progetto'},
        'short_desc': {'label': 'Descrizione Breve (Homepage)'},
        'long_desc': {'label': 'Descrizione Dettagliata (Pagina Progetto)'},
        'status': {'label': 'Stato Progetto (es. COMPLETED, IN PROGRESS)'},
        'status_color': {
            'label': 'Colore Stato',
            'description': 'Usa cyan, yellow o magenta per i badge del sito pubblico (nella vista admin sono supportati anche codici hex es. #00f0ff).'
        },
        'specs': {'label': 'Specifiche Tecniche (formato: CHIAVE:Valore|CHIAVE2:Valore2)'},
        'video_url': {'label': 'URL Video Demo (http://, https:// o /static/)'},
        'image_paths': {'label': 'Path Immagini (separate da virgola, o usa Gestione Media)'}
    }
    form_widget_args = {
        'short_desc': {'rows': 3},
        'long_desc': {'rows': 8},
        'specs': {'rows': 2}
    }

    def on_model_change(self, form, model, is_created):
        if not (model.title and model.title.strip()):
            raise ValidationError("Il titolo del progetto è obbligatorio.")
        model.title = model.title.strip()
        model.status = (model.status or '').strip() or None
        model.status_color = (model.status_color or '').strip() or None
        model.specs = (model.specs or '').strip() or None
        model.image_paths = ','.join(parse_image_paths(model.image_paths))
        if model.order_num is None:
            model.order_num = 0
        raw_video = (model.video_url or '').strip()
        if raw_video:
            if not is_safe_media_url(raw_video):
                raise ValidationError("URL video non valido: sono consentiti solo link http://, https:// o percorsi locali /static/.")
            model.video_url = raw_video
        else:
            model.video_url = None

    def _video_formatter(view, context, model, name):
        raw_url = (model.video_url or '').strip()
        if not raw_url:
            return Markup('<span class="badge badge-video-none">Nessun video</span>')
        if is_safe_media_url(raw_url):
            safe_url = escape(raw_url)
            return Markup(
                f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" class="badge badge-video-active">'
                f'<i class="fa fa-play mr-1" aria-hidden="true"></i>Guarda Video</a>'
            )
        return Markup(
            '<span class="badge badge-video-invalid" title="Schema URL non consentito">'
            '<i class="fa fa-exclamation-triangle mr-1" aria-hidden="true"></i>URL non sicuro</span>'
        )

    def _status_formatter(view, context, model, name):
        raw_status = (model.status or '').strip()
        if not raw_status:
            return Markup('<span class="badge badge-status-pill badge-status-empty">—</span>')
        safe_color = sanitize_status_color(model.status_color)
        return Markup(
            f'<span class="badge badge-status-pill" style="border-color: {safe_color}; color: {safe_color};">'
            f'{escape(raw_status)}</span>'
        )

    def _media_manager_formatter(view, context, model, name):
        upload_url = url_for('upload_project_media', project_id=model.id)
        img_count = len(parse_image_paths(model.image_paths))
        icon_cls = 'fa-film' if (model.video_url and model.video_url.strip()) else 'fa-folder-open'
        return Markup(
            f'<a href="{upload_url}" class="btn btn-sm btn-media-manager">'
            f'<i class="fa {icon_cls} mr-1" aria-hidden="true"></i>Gestisci Media ({img_count})</a>'
        )

    def _title_formatter(view, context, model, name):
        return Markup(f'<span class="project-title-text">{escape(model.title or "")}</span>')

    column_formatters = {
        'title': _title_formatter,
        'video_url': _video_formatter,
        'status': _status_formatter,
        'media_manager': _media_manager_formatter
    }


admin = Admin(app, name='NEXUS Admin', index_view=SecureAdminIndexView(name='Dashboard'))
admin.add_view(TeamMemberAdminView(TeamMember, db.session, name='Membri Team'))
admin.add_view(ProjectAdminView(Project, db.session, name='Progetti'))


@app.route('/admin/upload/<int:project_id>', methods=['GET', 'POST'])
def upload_project_media(project_id):
    if not current_user.is_authenticated:
        return redirect(url_for('login', next=request.path))
    project = db.session.get(Project, project_id)
    if not project:
        return 'Progetto non trovato', 404

    if request.method == 'GET':
        images = parse_image_paths(project.image_paths)
        return render_template('admin/upload.html', project=project, images=images)

    action = request.form.get('action')

    # 1. Caricamento Video (il file caricato ha precedenza sul campo testuale URL)
    if action == 'upload_video':
        video_file = request.files.get('video_file')
        external_url = request.form.get('video_url', '').strip()

        if video_file and video_file.filename:
            allowed_videos = {'mp4', 'webm', 'mov', 'm4v'}
            fname = build_safe_upload_filename(
                video_file.filename,
                allowed_videos,
                prefix=f"project_{project.id}_"
            )
            if not fname:
                flash('Formato video non valido. Usa MP4, WebM, MOV o M4V.', 'error')
                return redirect(url_for('upload_project_media', project_id=project.id))

            os.makedirs(app.config['VIDEO_FOLDER'], exist_ok=True)
            old_video_url = project.video_url
            save_path = os.path.join(app.config['VIDEO_FOLDER'], fname)
            video_file.save(save_path)
            project.video_url = f"/static/videos/{fname}"
            db.session.commit()
            if old_video_url and old_video_url != project.video_url:
                _cleanup_orphan_video(old_video_url)
            flash('Video caricato e collegato al progetto!', 'success')
        elif external_url:
            if not is_safe_media_url(external_url):
                flash('URL video non valido. Usa un link http://, https:// o un percorso /static/.', 'error')
                return redirect(url_for('upload_project_media', project_id=project.id))
            old_video_url = project.video_url
            project.video_url = external_url
            db.session.commit()
            if old_video_url and old_video_url != project.video_url:
                _cleanup_orphan_video(old_video_url)
            flash('Link video esterno aggiornato con successo!', 'success')
        else:
            flash('Nessun file o URL video selezionato.', 'error')

    # 2. Rimozione Video
    elif action == 'remove_video':
        old_video_url = project.video_url
        project.video_url = None
        db.session.commit()
        if old_video_url:
            _cleanup_orphan_video(old_video_url)
        flash('Video rimosso dal progetto.', 'success')

    # 3. Caricamento Immagini (supporta upload multiplo e sovrascrittura pulita)
    elif action == 'upload_images':
        image_files = request.files.getlist('image_files')
        allowed_images = {'jpg', 'jpeg', 'png', 'webp', 'gif'}
        added_count = 0
        updated_count = 0
        invalid_count = 0

        project_folder = os.path.join(app.config['UPLOAD_FOLDER'], f'project_{project.id}')
        paths = parse_image_paths(project.image_paths)

        for img in image_files:
            if not img or not img.filename:
                continue
            fname = build_safe_upload_filename(img.filename, allowed_images)
            if not fname:
                invalid_count += 1
                continue
            os.makedirs(project_folder, exist_ok=True)
            save_path = os.path.join(project_folder, fname)
            img.save(save_path)
            rel_path = f'project_{project.id}/{fname}'
            if rel_path not in paths:
                paths.append(rel_path)
                added_count += 1
            else:
                updated_count += 1

        saved_count = added_count + updated_count
        if saved_count > 0:
            project.image_paths = ','.join(paths)
            db.session.commit()
            if added_count > 0 and updated_count > 0:
                add_word = 'aggiunta' if added_count == 1 else 'aggiunte'
                upd_word = 'aggiornata' if updated_count == 1 else 'aggiornate'
                flash(f'{added_count} foto {add_word} e {updated_count} {upd_word} con successo!', 'success')
            elif updated_count > 0 and added_count == 0:
                upd_word = 'aggiornata' if updated_count == 1 else 'aggiornate'
                flash(f'{updated_count} foto {upd_word} con successo!', 'success')
            else:
                car_word = 'caricata' if added_count == 1 else 'caricate'
                flash(f'{added_count} foto {car_word} con successo!', 'success')
            if invalid_count > 0:
                ign_word = 'ignorato' if invalid_count == 1 else 'ignorati'
                flash(f'{invalid_count} file {ign_word} perché non in formato immagine valido (JPG, PNG, WebP, GIF).', 'error')
        else:
            flash('Nessuna immagine valida caricata. Usa JPG, PNG, WebP o GIF.', 'error')

    # 4. Rimozione singola Immagine
    elif action == 'remove_image':
        img_to_remove = (request.form.get('image_path') or '').strip()
        paths = parse_image_paths(project.image_paths)
        if img_to_remove in paths:
            paths.remove(img_to_remove)
            project.image_paths = ','.join(paths)
            db.session.commit()
            _cleanup_orphan_image(img_to_remove)
            flash('Immagine rimossa dalla galleria.', 'success')

    return redirect(url_for('upload_project_media', project_id=project.id))


@app.route('/')
def index():
    leaders = TeamMember.query.filter_by(manager_id=None).order_by(TeamMember.order_num, TeamMember.id).all()
    projects = Project.query.order_by(Project.order_num, Project.id).all()
    return render_template('index.html', leaders=leaders, projects=projects)


@app.route('/project/<int:project_id>')
def project_detail(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return "Progetto non trovato", 404
    images = parse_image_paths(project.image_paths)
    return render_template('project.html', project=project, images=images)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8000))
    app.run(debug=True, port=port)
