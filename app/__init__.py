from flask import Flask, abort, request
from flask_login import LoginManager
from flask_migrate import Migrate
from app.models import (db, User, ensure_schema, ensure_bootstrap_admin,
                        disable_weak_password_accounts)
from urllib.parse import urlsplit
import os
import secrets
from datetime import timedelta

login_manager = LoginManager()


def _origin_allowed(origin, host, trusted):
    """判断 Origin/Referer 是否与本站同源。"""
    try:
        u = urlsplit(origin)
    except Exception:
        return False
    if u.scheme not in ('http', 'https') or not u.netloc:
        return False
    netloc = u.netloc.lower()
    return netloc == host.lower() or netloc in trusted


def _resolve_secret_key(instance_path):
    """解析会话签名密钥。

    绝不回落到固定的默认字符串：公开发布的镜像里写一个人尽皆知的常量，
    等于允许任何人伪造 session cookie 直接拿到管理员身份。
    默认行为改为首次运行时随机生成并持久化到 instance/secret.key，
    这样既保证重启后登录状态不失效，又不会产生通用后门。
    """
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    key_file = os.path.join(instance_path, 'secret.key')
    try:
        with open(key_file, 'r', encoding='utf-8') as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        with open(key_file, 'w', encoding='utf-8') as f:
            f.write(key)
        os.chmod(key_file, 0o600)
        print('[security] 已生成随机 SECRET_KEY 并保存至 %s' % key_file, flush=True)
    except OSError as e:
        print('[security] 无法持久化 SECRET_KEY（重启后需重新登录）：%s' % e, flush=True)
    return key

def create_app():
    app = Flask(__name__, template_folder='../templates', static_folder='../static')
    instance_path = os.environ.get('INSTANCE_DIR', '/app/instance')
    os.makedirs(instance_path, exist_ok=True)

    app.config['SECRET_KEY'] = _resolve_secret_key(instance_path)
    app.config['BOOKS_DIR'] = os.environ.get('BOOKS_DIR', '/app/books')
    app.config['LOGS_DIR'] = os.environ.get('LOGS_DIR', '/app/logs')

    app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
        'DATABASE_URI',
        f"sqlite:///{os.path.join(instance_path, 'sweetreader.db')}"
    )
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    # 请求体上限：16GB。原 200MB 会在 Werkzeug 层直接掐断连接（浏览器表现为
    # 「网络错误」而非可读报错），大压缩包批量导入根本到不了业务层；
    # 配套：run.py 的 waitress max_request_body_size 放宽到 18GB；
    # 单文件 512MB 的业务上限由导入逻辑自行把控，超大包建议用 RAR 分卷上传
    # （服务端已支持分卷暂存、凑齐自动合并导入）。
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 * 1024
    # 会话与“记住我”时长：避免 cookie 总失效（用户诉求 #8）
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
    app.config['SESSION_COOKIE_NAME'] = 'sweetreader_session'
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=30)
    app.config['REMEMBER_COOKIE_HTTPONLY'] = True

    db.init_app(app)
    migrate = Migrate(app, db)

    login_manager.init_app(app)
    login_manager.login_view = 'main.login'
    login_manager.login_message = '请先登录'

    @login_manager.user_loader
    def load_user(user_id):
        try:
            return User.query.get(int(user_id))
        except (TypeError, ValueError):
            return None

    # CSRF 防护：所有写操作要求同源 Origin/Referer；
    # 无来源头的请求仅放行 Basic 认证客户端（OPDS/Legado）与未携带会话 Cookie 的调用。
    @app.before_request
    def _csrf_origin_guard():
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            return None
        trusted = {h.strip().lower() for h in
                   os.environ.get('TRUSTED_ORIGINS', '').split(',') if h.strip()}
        host = request.host.lower()
        if os.environ.get('TRUST_PROXY_HEADERS') == '1' and request.headers.get('X-Forwarded-Host'):
            host = request.headers['X-Forwarded-Host'].split(',')[0].strip().lower()
        origin = request.headers.get('Origin')
        referer = request.headers.get('Referer')
        if origin:
            if not _origin_allowed(origin, host, trusted):
                abort(403, description='跨站请求被拒绝')
            return None
        if referer:
            if not _origin_allowed(referer, host, trusted):
                abort(403, description='跨站请求被拒绝')
            return None
        if request.headers.get('Authorization', '').startswith('Basic '):
            return None
        if any(c in request.cookies for c in
               ('sweetreader_session', 'remember_token', 'session')):
            abort(403, description='缺少来源校验，请刷新页面后重试')
        return None

    from app import routes
    app.register_blueprint(routes.bp)

    # 注册已启用的插件蓝图（用户插件可拥有独立页面/路由/模板）
    from app.plugins import registry
    registry.load()
    for _bp in registry.blueprints() + registry.settings_blueprints():
        try:
            if _bp.name not in app.blueprints:
                app.register_blueprint(_bp)
        except Exception as e:
            print('[plugins] 注册蓝图失败 %s: %s' % (getattr(_bp, 'name', '?'), e), flush=True)

    with app.app_context():
        db.create_all()
        ensure_schema()
        ensure_bootstrap_admin()
        disable_weak_password_accounts()

    return app
