"""OPDS 书库订阅插件：让 KOReader / Readest / Koodo 等阅读 App 直接浏览、搜索、下载书库。

放在 instance/plugins/ 下即被自动加载（持久卷，重部署不丢）。
认证同时支持：网页登录会话 Cookie、OPDS 客户端常用的 HTTP Basic（用户名 + 密码）。
沿用主程序的可见性过滤与路径校验，不绕过任何权限。
"""
import base64
import os
import re
from datetime import datetime
from functools import wraps
from urllib.parse import quote
from xml.sax.saxutils import escape as _xesc

from flask import Blueprint, Response, current_app, g, request, send_file
from flask_login import current_user

from app.models import Book, Category, BookPermission, User, db
from app.plugins import Plugin, PluginEntry


# 插件在 app.routes 初始化期间被加载，不能从 routes 导入，避免循环依赖。
# 以下三个助手与主程序保持同一口径。
def _safe_join(base, rel):
    try:
        base_abs = os.path.abspath(os.path.normpath(str(base)))
        rel = str(rel or '').replace('\\', '/').strip()
        if not rel or '\x00' in rel:
            return None
        if rel.startswith('/') or re.match(r'^[A-Za-z]:', rel):
            return None
        if '..' in rel.split('/'):
            return None
        target = os.path.abspath(os.path.normpath(os.path.join(base_abs, rel)))
        if os.path.commonpath([base_abs, target]) != base_abs:
            return None
        return target
    except (ValueError, OSError, TypeError):
        return None


def _visibility_filter(query, user):
    if user is not None and getattr(user, 'is_admin', False):
        return query
    uid = user.id if (user is not None and getattr(user, 'is_authenticated', False)) else None
    if uid:
        hidden = [r[0] for r in db.session.query(BookPermission.book_id)
                  .filter(BookPermission.user_id == uid, BookPermission.hidden == True).all()]
        if hidden:
            query = query.filter(~Book.id.in_(hidden))
    return query


def _book_visible(book, user):
    if book is None:
        return False
    if user is not None and getattr(user, 'is_admin', False):
        return True
    uid = user.id if (user is not None and getattr(user, 'is_authenticated', False)) else None
    if not uid:
        return True
    return BookPermission.query.filter_by(book_id=book.id, user_id=uid, hidden=True).first() is None

bp = Blueprint('opds_catalog', __name__)

ATOM_NS = 'http://www.w3.org/2005/Atom'
OPDS_NS = 'http://opds-spec.org/2010/catalog'
ACQ_REL = 'http://opds-spec.org/acquisition'
NAV_TYPE = 'application/atom+xml;profile=opds-catalog;kind=navigation'
ACQ_TYPE = 'application/atom+xml;profile=opds-catalog;kind=acquisition'

MIME = {
    'epub': 'application/epub+zip',
    'pdf': 'application/pdf',
    'txt': 'text/plain',
    'md': 'text/markdown',
    'mobi': 'application/x-mobipocket-ebook',
    'azw': 'application/vnd.amazon.ebook',
    'azw3': 'application/vnd.amazon.ebook',
    'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'fb2': 'application/x-fictionbook+xml',
    'rtf': 'application/rtf',
    'html': 'text/html',
    'htm': 'text/html',
    'djvu': 'image/vnd.djvu',
    'cbz': 'application/vnd.comicbook+zip',
    'cbr': 'application/vnd.comicbook-rar',
}


def _opds_auth(fn):
    """已登录会话或 HTTP Basic 均可访问；否则 401 并提示 Basic 认证。"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if current_user.is_authenticated:
            g.opds_user = current_user._get_current_object()
            return fn(*args, **kwargs)
        hdr = request.headers.get('Authorization', '')
        if hdr.startswith('Basic '):
            try:
                raw = base64.b64decode(hdr[6:].strip(), validate=True).decode('utf-8', 'replace')
                username, password = raw.split(':', 1)
            except Exception:
                username = password = ''
            if username:
                u = User.query.filter_by(username=username).first()
                if u and u.is_active and u.check_password(password):
                    g.opds_user = u
                    return fn(*args, **kwargs)
        return Response('Unauthorized', 401, {
            'WWW-Authenticate': 'Basic realm="SweetReader OPDS"',
        })
    return wrapper


def _abs(path):
    return request.url_root.rstrip('/') + path


def _iso(dt):
    if dt is None:
        dt = datetime.utcnow()
    if isinstance(dt, datetime):
        return dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    return str(dt)


def _feed(title, feed_id, links, entries='', kind=NAV_TYPE):
    xml = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="%s" xmlns:opds="%s">' % (ATOM_NS, OPDS_NS),
        '<id>%s</id>' % _xesc(feed_id),
        '<title>%s</title>' % _xesc(title),
        '<updated>%s</updated>' % _iso(datetime.utcnow()),
        '<author><name>SweetReader</name></author>',
    ]
    for rel, href, typ, extra in links:
        attrs = 'rel="%s" href="%s" type="%s"' % (
            _xesc(rel), _xesc(href), _xesc(typ))
        if extra:
            attrs += ' ' + extra
        xml.append('<link %s/>' % attrs)
    xml.append(entries)
    xml.append('</feed>')
    return Response('\n'.join(xml), mimetype=kind)


def _nav_entry(title, href, uid, updated=None, summary=''):
    return (
        '<entry><title>%s</title><id>%s</id><updated>%s</updated>'
        '<link rel="subsection" href="%s" type="%s"/>'
        '%s</entry>'
    ) % (
        _xesc(title), _xesc(uid), _iso(updated),
        _xesc(href), _xesc(NAV_TYPE),
        ('<summary>%s</summary>' % _xesc(summary)) if summary else '',
    )


def _book_entry(book, updated=None):
    ext = (book.file_type or os.path.splitext(book.filename or '')[1].lstrip('.') or '').lower()
    mime = MIME.get(ext, 'application/octet-stream')
    href = _abs('/opds/download/%d' % book.id)
    length = (' length="%d"' % book.file_size) if book.file_size else ''
    cat = book.category.name if book.category else ''
    return (
        '<entry><title>%s</title><id>tag:sweetreader,book:%d</id>'
        '<updated>%s</updated><author><name>%s</name></author>'
        '<link rel="%s" href="%s" type="%s"%s/>'
        '%s%s</entry>'
    ) % (
        _xesc(book.title or book.filename or ('Book %d' % book.id)),
        book.id,
        _iso(updated or book.modified_time or book.upload_date),
        _xesc(book.author or '未知作者'),
        _xesc(ACQ_REL), _xesc(href), _xesc(mime), length,
        ('<summary>%s</summary>' % _xesc(book.description)) if book.description else '',
        ('<category term="%s" label="%s"/>' % (_xesc(cat), _xesc(cat))) if cat else '',
    )


def _page_links(path, page, per_page, total):
    def link(rel, p, extra=''):
        sep = '&' if '?' in path else '?'
        return (rel, _abs('%s%spage=%d&per_page=%d' % (path, sep, p, per_page)), ACQ_TYPE, extra)

    links = [('self', _abs('%s?page=%d&per_page=%d' % (
        path, page, per_page)), ACQ_TYPE, ''),
        ('start', _abs('%s?page=1&per_page=%d' % (path, per_page)), ACQ_TYPE, '')]
    pages = max(1, (total + per_page - 1) // per_page)
    if page > 1:
        links.append(link('previous', page - 1))
    if page < pages:
        links.append(link('next', page + 1))
    return links


def _paged_books(query, path, title, feed_id):
    try:
        page = max(1, min(100000, int(request.args.get('page', 1))))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = max(1, min(200, int(request.args.get('per_page', 50))))
    except (TypeError, ValueError):
        per_page = 50
    query = _visibility_filter(query, g.opds_user)
    total = query.count()
    books = query.order_by(Book.title.asc(), Book.id.asc()).offset((page - 1) * per_page).limit(per_page).all()
    entries = ''.join(_book_entry(b) for b in books)
    links = _page_links(path, page, per_page, total)
    links.append(('search', _abs('/opds/opensearch.xml'),
                  'application/opensearchdescription+xml', ''))
    return _feed(title, feed_id, links, entries, ACQ_TYPE)


@bp.route('/opds/')
@bp.route('/opds')
@_opds_auth
def opds_root():
    links = [
        ('self', _abs('/opds/'), NAV_TYPE, ''),
        ('search', _abs('/opds/opensearch.xml'), 'application/opensearchdescription+xml', ''),
    ]
    entries = ''.join([
        _nav_entry('全部书籍', _abs('/opds/catalog'), 'tag:sweetreader,catalog:all'),
        _nav_entry('按分类浏览', _abs('/opds/categories'), 'tag:sweetreader,catalog:categories'),
        _nav_entry('最近添加', _abs('/opds/recent'), 'tag:sweetreader,catalog:recent'),
    ])
    return _feed('SweetReader 书库', 'tag:sweetreader,catalog:root', links, entries, NAV_TYPE)


@bp.route('/opds/catalog')
@_opds_auth
def opds_catalog():
    return _paged_books(Book.query, '/opds/catalog', '全部书籍', 'tag:sweetreader,catalog:all')


@bp.route('/opds/categories')
@_opds_auth
def opds_categories():
    # 分类可能上千，限制数量避免单个 OPDS 导航页过大拖垮阅读 App
    cats = (Category.query.filter(Category.book_count > 0)
            .order_by(Category.book_count.desc(), Category.name.asc()).limit(200).all())
    entries = ''.join(
        _nav_entry(c.name, _abs('/opds/category/%d' % c.id),
                   'tag:sweetreader,category:%d' % c.id,
                   summary='%d 本' % (c.book_count or 0))
        for c in cats
    )
    links = [('self', _abs('/opds/categories'), NAV_TYPE, '')]
    return _feed('按分类浏览', 'tag:sweetreader,catalog:categories', links, entries, NAV_TYPE)


@bp.route('/opds/category/<int:cat_id>')
@_opds_auth
def opds_category(cat_id):
    cat = Category.query.get_or_404(cat_id)
    return _paged_books(Book.query.filter_by(category_id=cat.id),
                        '/opds/category/%d' % cat.id,
                        '分类：%s' % cat.name,
                        'tag:sweetreader,category:%d' % cat.id)


@bp.route('/opds/recent')
@_opds_auth
def opds_recent():
    q = _visibility_filter(Book.query, g.opds_user)
    books = q.order_by(Book.id.desc()).limit(50).all()
    entries = ''.join(_book_entry(b) for b in books)
    links = [('self', _abs('/opds/recent'), ACQ_TYPE, '')]
    return _feed('最近添加', 'tag:sweetreader,catalog:recent', links, entries, ACQ_TYPE)


@bp.route('/opds/search')
@_opds_auth
def opds_search():
    kw = (request.args.get('q') or '').strip()[:100]
    if not kw:
        entries = ''
    else:
        like = '%' + kw.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        q = Book.query.filter(
            db.or_(Book.title.ilike(like, escape='\\'), Book.author.ilike(like, escape='\\'))
        )
        entries = ''.join(_book_entry(b) for b in
                          _visibility_filter(q, g.opds_user).order_by(Book.title.asc()).limit(100).all())
    links = [('self', _abs('/opds/search?q=%s' % quote(kw)), ACQ_TYPE, '')]
    return _feed('搜索：%s' % kw, 'tag:sweetreader,search:%s' % kw, links, entries, ACQ_TYPE)


@bp.route('/opds/opensearch.xml')
@_opds_auth
def opds_opensearch():
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
        '<ShortName>SweetReader</ShortName>'
        '<Description>搜索 SweetReader 书库</Description>'
        '<InputEncoding>UTF-8</InputEncoding>'
        '<Url type="application/atom+xml;profile=opds-catalog;kind=acquisition" '
        'template="%s"/>'
        '</OpenSearchDescription>'
    ) % _xesc(_abs('/opds/search?q={searchTerms}'))
    return Response(xml, mimetype='application/opensearchdescription+xml')


@bp.route('/opds/download/<int:book_id>')
@_opds_auth
def opds_download(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    base = str(current_app.config['BOOKS_DIR'])
    path = _safe_join(base, book.relative_path) or _safe_join(base, book.filename)
    if not path or not os.path.exists(path):
        return Response('Not Found', 404)
    ext = (book.file_type or os.path.splitext(book.filename or '')[1].lstrip('.') or '').lower()
    safe_title = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', (book.title or book.filename or 'book').strip())
    dl_name = ('%s.%s' % (safe_title, ext)) if ext else safe_title
    return send_file(path, as_attachment=True, download_name=dl_name,
                     mimetype=MIME.get(ext, 'application/octet-stream'))


PLUGIN = Plugin(
    id='opds_catalog',
    name='OPDS 书库订阅',
    description='提供 OPDS 目录（/opds/），支持 KOReader、Readest、Koodo 等阅读 App 直接浏览、搜索和下载书库。支持网页登录或用户名密码认证。',
    version='1.0.0',
    author='',
    homepage=[PluginEntry(label='OPDS 订阅', url='/opds/', order=90, show_on_homepage=False)],
    admin_nav=[{'label': 'OPDS 订阅', 'url': '/opds/'}],
    blueprint=bp,
    enabled_by_default=True,
)
