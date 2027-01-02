from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file, abort
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
import csv
import io
import json
import secrets
import hmac
import re
from pathlib import Path
from sqlalchemy import case
from sqlalchemy.exc import SQLAlchemyError

app = Flask(__name__)
import os

# Explicit loopback-only operation; never claim ephemeral serverless state is durable.
secret = os.environ.get("SECRET_KEY", "")
configured_path = os.environ.get("TODO_DB_PATH", "")
db_path = Path(configured_path).expanduser().resolve() if configured_path else None
local_enabled = (
    os.environ.get("TODO_LOCAL_ONLY") == "1"
    and not os.environ.get("VERCEL")
    and len(secret) >= 32 and not secret.startswith(("your-secret-key", "change-this"))
    and db_path is not None and Path(configured_path).expanduser().is_absolute()
    and not db_path.is_relative_to(Path("/tmp")) and not db_path.is_relative_to(Path("/var/tmp"))
)
app.config.update(
    SECRET_KEY=secret if local_enabled else secrets.token_hex(32),
    SQLALCHEMY_DATABASE_URI="sqlite:///" + str(db_path) if local_enabled else "sqlite:///:memory:",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    MAX_CONTENT_LENGTH=16384,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
)
MAX_TASKS = 500
MAX_CATEGORIES = 50
PRIORITIES = {"low", "medium", "high", "urgent"}
STATUSES = {"pending", "working", "done"}


db = SQLAlchemy(app)

# Database Models
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    dark_mode = db.Column(db.Boolean, default=False)
    tasks = db.relationship('Task', backref='user', lazy=True, cascade='all, delete-orphan')
    categories = db.relationship('Category', backref='user', lazy=True, cascade='all, delete-orphan')

class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    color = db.Column(db.String(7), default='#667eea')
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    tasks = db.relationship('Task', backref='category', lazy=True)

class Task(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default='pending')  # pending, working, done
    priority = db.Column(db.String(20), default='medium')  # low, medium, high, urgent
    due_date = db.Column(db.DateTime, nullable=True)
    reminder_date = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=True)
    tags = db.Column(db.String(200), nullable=True)  # Comma-separated tags

# Create tables
if local_enabled:
    try:
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with app.app_context():
            db.create_all()
    except (OSError, SQLAlchemyError):
        local_enabled = False


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def guard_request():
    if (not local_enabled or request.remote_addr not in {"127.0.0.1", "::1"}
            or request.host.split(":")[0] not in {"localhost", "127.0.0.1"}):
        abort(503, "Local persistent storage is not configured or access is not local.")
    if request.method == "POST":
        token = request.form.get("csrf_token", "")
        expected = session.get("csrf", "")
        if not expected or not token.isascii() or len(token) > 100 or not hmac.compare_digest(token, expected):
            abort(403, "Invalid form token")
    if "user_id" in session and db.session.get(User, session["user_id"]) is None:
        session.clear()


@app.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.errorhandler(SQLAlchemyError)
def storage_failure(_error):
    db.session.rollback()
    return "Task storage unavailable; change was not confirmed.", 503


def text_field(name, limit, default="", required=False):
    value = request.form.get(name, default).strip()
    if len(value) > limit or (required and not value):
        abort(400, "Invalid " + name)
    return value


def date_field(name):
    value = request.form.get(name, "")
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError:
        abort(400, "Invalid " + name)


def owned_category(value, owner):
    if not value:
        return None
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        abort(400, "Invalid category")
    category = Category.query.filter_by(id=int(value), user_id=owner).first()
    if category is None:
        abort(400, "Invalid category")
    return category.id


def task_fields(owner):
    priority = request.form.get("priority", "medium")
    if priority not in PRIORITIES:
        abort(400, "Invalid priority")
    return dict(
        title=text_field("title", 200, required=True),
        description=text_field("description", 2000),
        priority=priority,
        tags=text_field("tags", 200),
        category_id=owned_category(request.form.get("category_id", ""), owner),
        due_date=date_field("due_date"),
        reminder_date=date_field("reminder_date"),
    )


def safe_category(task):
    return task.category if task.category and task.category.user_id == task.user_id else None


def category_color(category):
    return category.color if category.color and re.fullmatch(r"#[0-9a-fA-F]{6}", category.color) else "#667eea"


app.jinja_env.globals.update(safe_category=safe_category, category_color=category_color)


# Helper Functions
def get_priority_tasks(user_id):
    """Get tasks by priority"""
    return {
        'urgent': Task.query.filter_by(user_id=user_id, priority='urgent', status='pending').count(),
        'high': Task.query.filter_by(user_id=user_id, priority='high', status='pending').count(),
        'medium': Task.query.filter_by(user_id=user_id, priority='medium', status='pending').count(),
        'low': Task.query.filter_by(user_id=user_id, priority='low', status='pending').count(),
    }

def get_overdue_tasks(user_id):
    """Get overdue tasks"""
    now = datetime.utcnow()
    return Task.query.filter(
        Task.user_id == user_id,
        Task.status != 'done',
        Task.due_date < now
    ).count()

def get_upcoming_tasks(user_id, days=7):
    """Get tasks due in the next N days"""
    now = datetime.utcnow()
    future = now + timedelta(days=days)
    return Task.query.filter(
        Task.user_id == user_id,
        Task.status != 'done',
        Task.due_date.between(now, future)
    ).count()

# Routes
@app.route('/')
def index():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    user = User.query.get(session['user_id'])
    
    # Get filter parameters
    search = request.args.get('search', '')
    category_filter = request.args.get('category', '')
    if len(search) > 200 or (category_filter and (not category_filter.isdecimal() or len(category_filter) > 10)):
        abort(400, 'Invalid filter')
    priority_filter = request.args.get('priority', '')
    status_filter = request.args.get('status', '')
    tag_filter = request.args.get('tag', '')
    sort_by = request.args.get('sort', 'created_desc')
    
    # Base query
    query = Task.query.filter_by(user_id=user.id)
    
    # Apply filters
    if search:
        query = query.filter(Task.title.contains(search, autoescape=True) | Task.description.contains(search, autoescape=True))
    if category_filter:
        query = query.filter_by(category_id=owned_category(category_filter, user.id))
    if priority_filter:
        if priority_filter not in PRIORITIES: abort(400, 'Invalid priority')
        query = query.filter_by(priority=priority_filter)
    if status_filter:
        if status_filter not in STATUSES: abort(400, 'Invalid status')
        query = query.filter_by(status=status_filter)
    if tag_filter:
        if len(tag_filter) > 200: abort(400, 'Invalid tag')
        query = query.filter(Task.tags.contains(tag_filter, autoescape=True))
    
    # Apply sorting
    if sort_by == 'created_desc':
        query = query.order_by(Task.created_at.desc())
    elif sort_by == 'created_asc':
        query = query.order_by(Task.created_at.asc())
    elif sort_by == 'due_date':
        query = query.order_by(Task.due_date.asc().nullslast())
    elif sort_by == 'priority':
        query = query.order_by(case({'urgent': 1, 'high': 2, 'medium': 3, 'low': 4}, value=Task.priority, else_=5))
    elif sort_by == 'title':
        query = query.order_by(Task.title.asc())
    else:
        abort(400, 'Invalid sort')
    
    tasks = query.limit(MAX_TASKS + 1).all()
    if len(tasks) > MAX_TASKS: abort(409, 'Task limit exceeded; review local database')
    
    # Count tasks by status
    pending = Task.query.filter_by(user_id=user.id, status='pending').count()
    working = Task.query.filter_by(user_id=user.id, status='working').count()
    done = Task.query.filter_by(user_id=user.id, status='done').count()
    
    # Get categories
    categories = Category.query.filter_by(user_id=user.id).limit(MAX_CATEGORIES).all()
    
    # Get priority counts
    priority_counts = get_priority_tasks(user.id)
    
    # Get overdue and upcoming
    overdue = get_overdue_tasks(user.id)
    upcoming = get_upcoming_tasks(user.id)
    
    # Get all unique tags
    all_tasks = Task.query.filter_by(user_id=user.id).limit(MAX_TASKS).all()
    tags_set = set()
    for task in all_tasks:
        if task.tags:
            tags_set.update([tag.strip() for tag in task.tags.split(',')])
    all_tags = sorted(list(tags_set))
    
    return render_template('index.html', 
                         tasks=tasks, 
                         username=user.username,
                         pending=pending,
                         working=working,
                         done=done,
                         categories=categories,
                         priority_counts=priority_counts,
                         overdue=overdue,
                         upcoming=upcoming,
                         all_tags=all_tags,
                         dark_mode=user.dark_mode,
                         current_filters={
                             'search': search,
                             'category': category_filter,
                             'priority': priority_filter,
                             'status': status_filter,
                             'tag': tag_filter,
                             'sort': sort_by
                         })

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = text_field('username', 80, required=True)
        password = request.form.get('password', '')
        if len(password) < 12 or len(password) > 128: abort(400, 'Password must contain 12-128 characters')
        
        if User.query.filter_by(username=username).first():
            flash('Username already exists!', 'error')
            return redirect(url_for('register'))
        
        hashed_password = generate_password_hash(password, method='pbkdf2:sha256')
        new_user = User(username=username, password=hashed_password)
        
        db.session.add(new_user)
        db.session.flush()
        
        # Create default categories
        default_categories = [
            {'name': 'Work', 'color': '#667eea'},
            {'name': 'Personal', 'color': '#28a745'},
            {'name': 'Shopping', 'color': '#ffc107'},
            {'name': 'Health', 'color': '#dc3545'},
        ]
        
        for cat in default_categories:
            category = Category(name=cat['name'], color=cat['color'], user_id=new_user.id)
            db.session.add(category)
        
        db.session.commit()
        
        flash('Registration successful! Please login.', 'success')
        return redirect(url_for('login'))
    
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = text_field('username', 80, required=True)
        password = request.form.get('password', '')
        if not password or len(password) > 128: abort(400, 'Invalid password')
        
        user = User.query.filter_by(username=username).first()
        
        if user and check_password_hash(user.password, password):
            session.clear()
            session['user_id'] = user.id
            csrf_token()
            flash('Login successful!', 'success')
            return redirect(url_for('index'))
        else:
            flash('Invalid username or password!', 'error')
    
    return render_template('login.html')

@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('Logged out successfully!', 'success')
    return redirect(url_for('login'))

@app.route('/add', methods=['POST'])
def add_task():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    owner = session['user_id']
    if Task.query.filter_by(user_id=owner).count() >= MAX_TASKS:
        abort(409, "Task limit exceeded")
    new_task = Task(user_id=owner, **task_fields(owner))
    db.session.add(new_task)
    db.session.commit()
    flash('Task added successfully!', 'success')
    return redirect(url_for('index'))

@app.route('/update/<int:task_id>/<status>', methods=['POST'])
def update_status(task_id, status):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    task = Task.query.filter_by(id=task_id, user_id=session['user_id']).first()
    
    if task is None: abort(404)
    if status not in STATUSES: abort(400, 'Invalid status')
    if task.status != status:
        task.status = status
        if status == 'done':
            task.completed_at = datetime.utcnow()
        else:
            task.completed_at = None
        db.session.commit()
        flash(f'Task status updated to {status}!', 'success')
    
    return redirect(url_for('index'))

@app.route('/delete/<int:task_id>', methods=['POST'])
def delete_task(task_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    task = Task.query.filter_by(id=task_id, user_id=session['user_id']).first()
    
    if task is None: abort(404)
    if task:
        db.session.delete(task)
        db.session.commit()
        flash('Task deleted successfully!', 'success')
    
    return redirect(url_for('index'))

@app.route('/edit/<int:task_id>', methods=['GET', 'POST'])
def edit_task(task_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    task = Task.query.filter_by(id=task_id, user_id=session['user_id']).first()
    if task is None: abort(404)
    categories = Category.query.filter_by(user_id=session['user_id']).limit(MAX_CATEGORIES).all()

    if request.method == 'POST':
        fields = task_fields(session['user_id'])
        for key, value in fields.items():
            setattr(task, key, value)
        db.session.commit()
        flash('Task updated successfully!', 'success')
        return redirect(url_for('index'))
    
    return render_template('edit.html', task=task, categories=categories)

@app.route('/categories', methods=['GET', 'POST'])
def manage_categories():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    if request.method == 'POST':
        name = text_field('name', 50, required=True)
        color = request.form.get('color', '#667eea')
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', color): abort(400, 'Invalid color')
        if Category.query.filter_by(user_id=session['user_id']).count() >= MAX_CATEGORIES: abort(409, 'Category limit exceeded')
        
        if name:
            category = Category(name=name, color=color, user_id=session['user_id'])
            db.session.add(category)
            db.session.commit()
            flash('Category created successfully!', 'success')
    
    categories = Category.query.filter_by(user_id=session['user_id']).limit(MAX_CATEGORIES).all()
    user = User.query.get(session['user_id'])
    return render_template('categories.html', categories=categories, dark_mode=user.dark_mode,
                           category_counts={c.id: Task.query.filter_by(user_id=user.id, category_id=c.id).count() for c in categories})

@app.route('/category/delete/<int:category_id>', methods=['POST'])
def delete_category(category_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    category = Category.query.filter_by(id=category_id, user_id=session['user_id']).first()
    
    if category is None: abort(404)
    if category:
        # Hold inconsistent legacy references rather than modifying another user's rows.
        if Task.query.filter(Task.category_id == category_id, Task.user_id != session['user_id']).first(): abort(409, 'Category requires local data review')
        tasks = Task.query.filter_by(category_id=category_id, user_id=session['user_id']).limit(MAX_TASKS + 1).all()
        if len(tasks) > MAX_TASKS: abort(409, 'Task limit exceeded')
        for task in tasks:
            task.category_id = None
        
        db.session.delete(category)
        db.session.commit()
        flash('Category deleted successfully!', 'success')
    
    return redirect(url_for('manage_categories'))

@app.route('/toggle-dark-mode', methods=['POST'])
def toggle_dark_mode():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    user = User.query.get(session['user_id'])
    user.dark_mode = not user.dark_mode
    db.session.commit()
    
    return redirect(url_for('index'))

def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    if isinstance(value, str) and value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


@app.route('/export/csv')
def export_csv():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    tasks = Task.query.filter_by(user_id=session['user_id']).limit(MAX_TASKS + 1).all()
    if len(tasks) > MAX_TASKS: abort(409, 'Export limit exceeded')
    
    # Create CSV in memory
    output = io.StringIO()
    writer = csv.writer(output)
    
    # Write header
    writer.writerow(['Title', 'Description', 'Status', 'Priority', 'Category', 'Tags', 
                     'Due Date', 'Created At', 'Completed At'])
    
    # Write data
    for task in tasks:
        category_name = safe_category(task).name if safe_category(task) else ''
        due_date = task.due_date.strftime('%Y-%m-%d %H:%M') if task.due_date else ''
        created = task.created_at.strftime('%Y-%m-%d %H:%M')
        completed = task.completed_at.strftime('%Y-%m-%d %H:%M') if task.completed_at else ''
        
        writer.writerow([csv_cell(value) for value in [
            task.title,
            task.description or '',
            task.status,
            task.priority,
            category_name,
            task.tags or '',
            due_date,
            created,
            completed
        ]])
    
    # Prepare response
    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'tasks_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv'
    )

@app.route('/export/json')
def export_json():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    tasks = Task.query.filter_by(user_id=session['user_id']).limit(MAX_TASKS + 1).all()
    if len(tasks) > MAX_TASKS: abort(409, 'Export limit exceeded')
    
    tasks_data = []
    for task in tasks:
        tasks_data.append({
            'id': task.id,
            'title': task.title,
            'description': task.description,
            'status': task.status,
            'priority': task.priority,
            'category': safe_category(task).name if safe_category(task) else None,
            'tags': task.tags.split(',') if task.tags else [],
            'due_date': task.due_date.isoformat() if task.due_date else None,
            'reminder_date': task.reminder_date.isoformat() if task.reminder_date else None,
            'created_at': task.created_at.isoformat(),
            'completed_at': task.completed_at.isoformat() if task.completed_at else None
        })
    
    return send_file(
        io.BytesIO(json.dumps(tasks_data, indent=2).encode('utf-8')),
        mimetype='application/json',
        as_attachment=True,
        download_name=f'tasks_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
    )

@app.route('/api/reminders')
def get_reminders():
    """API endpoint to get upcoming reminders"""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    now = datetime.utcnow()
    upcoming = now + timedelta(hours=24)
    
    tasks = Task.query.filter(
        Task.user_id == session['user_id'],
        Task.status != 'done',
        Task.reminder_date.between(now, upcoming)
    ).limit(MAX_TASKS + 1).all()
    if len(tasks) > MAX_TASKS: abort(409, 'Reminder limit exceeded')
    
    reminders = []
    for task in tasks:
        reminders.append({
            'id': task.id,
            'title': task.title,
            'reminder_date': task.reminder_date.isoformat(),
            'priority': task.priority
        })
    
    return jsonify(reminders)

if __name__ == '__main__':
    app.run(host='127.0.0.1', debug=False)
