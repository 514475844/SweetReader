"""OPDS 书库订阅插件：让 KOReader / Readest / Koodo / 静读天下等阅读 App 直接浏览、搜索、下载书库，
同时提供 Legado（阅读 3.0）专用书源地址，一键导入即可搜索并在线阅读全文 TXT。

放在 instance/plugins/ 下即被自动加载（持久卷，重部署不丢）。
认证同时支持：网页登录会话 Cookie、OPDS 客户端常用的 HTTP Basic（用户名 + 密码）。
沿用主程序的可见性过滤与路径校验，不绕过任何权限。
"""
import base64
import json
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
IMAGE_REL = 'http://opds-spec.org/image'
THUMB_REL = 'http://opds-spec.org/image/thumbnail'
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

TEXT_EXTS = {'txt', 'md', 'html', 'htm', 'text'}
MAX_LEGADO_TEXT = 4 * 1024 * 1024  # 单本 TXT 在线正文上限，超出提示下载


def _app_token(user):
    """由 SECRET_KEY 与用户凭据派生的阅读 App 专用令牌（不暴露明文密码）。"""
    import hashlib
    import hmac
    secret = str(current_app.config.get('SECRET_KEY', '')).encode('utf-8')
    msg = ('opds:%s:%s:%s' % (user.id, user.username, user.password_hash)).encode('utf-8')
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _opds_auth(fn):
    """已登录会话或 HTTP Basic（密码或派生令牌）均可访问；否则 401。"""
    import hmac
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
                if u and u.is_active and (u.check_password(password)
                                          or hmac.compare_digest(str(password), _app_token(u))):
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
        '<feed xmlns="%s" xmlns:opds="%s" xmlns:dc="http://purl.org/dc/elements/1.1/">' % (ATOM_NS, OPDS_NS),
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


def _book_ext(book):
    return (book.file_type or os.path.splitext(book.filename or '')[1].lstrip('.') or '').lower()


def _cover_url(book):
    """有封面时返回可访问地址；cover_path 可能是相对 static 的路径或绝对路径。"""
    cp = (getattr(book, 'cover_path', '') or '').strip()
    if not cp:
        return ''
    if cp.startswith(('http://', 'https://')):
        return cp
    return _abs('/opds/cover/%d' % book.id)


def _book_entry(book, updated=None, link_prefix='/opds/download'):
    ext = _book_ext(book)
    mime = MIME.get(ext, 'application/octet-stream')
    href = _abs('%s/%d' % (link_prefix, book.id))
    length = (' length="%d"' % book.file_size) if book.file_size else ''
    cat = book.category.name if book.category else ''
    cov = _cover_url(book)
    cover_links = ''
    if cov:
        cover_links = (
            '<link rel="%s" href="%s" type="image/jpeg"/>'
            '<link rel="%s" href="%s" type="image/jpeg"/>'
        ) % (IMAGE_REL, _xesc(cov), THUMB_REL, _xesc(cov))
    return (
        '<entry><title>%s</title><id>tag:sweetreader,book:%d</id>'
        '<updated>%s</updated><author><name>%s</name></author>'
        '<dc:language>zh</dc:language>'
        '<link rel="%s" href="%s" type="%s"%s/>'
        '%s'
        '%s%s</entry>'
    ) % (
        _xesc(book.title or book.filename or ('Book %d' % book.id)),
        book.id,
        _iso(updated or book.modified_time or book.upload_date),
        _xesc(book.author or '未知作者'),
        _xesc(ACQ_REL), _xesc(href), _xesc(mime), length,
        cover_links,
        ('<summary>%s</summary>' % _xesc(book.description)) if book.description else '',
        ('<category term="%s" label="%s"/>' % (_xesc(cat), _xesc(cat))) if cat else '',
    )


def _page_links(path, page, per_page, total, kind=ACQ_TYPE):
    def link(rel, p, extra=''):
        sep = '&' if '?' in path else '?'
        return (rel, _abs('%s%spage=%d&per_page=%d' % (path, sep, p, per_page)), kind, extra)

    links = [('self', _abs('%s?page=%d&per_page=%d' % (
        path, page, per_page)), kind, ''),
        ('start', _abs('%s?page=1&per_page=%d' % (path, per_page)), kind, '')]
    pages = max(1, (total + per_page - 1) // per_page)
    if page > 1:
        links.append(link('previous', page - 1))
    if page < pages:
        links.append(link('next', page + 1))
    return links


def _page_args():
    try:
        page = max(1, min(100000, int(request.args.get('page', 1))))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = max(1, min(200, int(request.args.get('per_page', 50))))
    except (TypeError, ValueError):
        per_page = 50
    return page, per_page


def _paged_books(query, path, title, feed_id, link_prefix='/opds/download'):
    page, per_page = _page_args()
    query = _visibility_filter(query, g.opds_user)
    total = query.count()
    books = query.order_by(Book.title.asc(), Book.id.asc()).offset((page - 1) * per_page).limit(per_page).all()
    entries = ''.join(_book_entry(b, link_prefix=link_prefix) for b in books)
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


def _resolve_book_file(book):
    base = str(current_app.config['BOOKS_DIR'])
    path = _safe_join(base, book.relative_path) or _safe_join(base, book.filename)
    if not path or not os.path.exists(path) or not os.path.isfile(path):
        return None
    return path


@bp.route('/opds/cover/<int:book_id>')
@_opds_auth
def opds_cover(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    cp = (book.cover_path or '').strip()
    if not cp:
        return Response('Not Found', 404)
    if os.path.isabs(cp):
        # 绝对路径也必须落在 static 或书库目录内，防止 DB 路径污染读取任意文件
        roots = [os.path.abspath(str(current_app.static_folder or 'static')),
                 os.path.abspath(str(current_app.config['BOOKS_DIR']))]
        try:
            real = os.path.realpath(cp)
            p = real if any(real == r or real.startswith(r + os.sep) for r in roots) else None
        except Exception:
            p = None
    else:
        static_base = os.path.abspath(str(current_app.static_folder or 'static'))
        p = _safe_join(static_base, cp.lstrip('/'))
        if p and not os.path.exists(p):
            p = _safe_join(str(current_app.config['BOOKS_DIR']), cp.lstrip('/'))
    if not p or not os.path.exists(p) or not os.path.isfile(p):
        return Response('Not Found', 404)
    return send_file(p, mimetype='image/jpeg')


@bp.route('/opds/download/<int:book_id>')
@_opds_auth
def opds_download(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    path = _resolve_book_file(book)
    if not path:
        return Response('Not Found', 404)
    ext = _book_ext(book)
    safe_title = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', (book.title or book.filename or 'book').strip())
    dl_name = ('%s.%s' % (safe_title, ext)) if ext else safe_title
    return send_file(path, as_attachment=True, download_name=dl_name,
                     mimetype=MIME.get(ext, 'application/octet-stream'))


# ── Legado（阅读 3.0）兼容层 ──────────────────────────────────────────
# Legado 用 Jsoup 按 HTML 解析书源页面，直接喂 Atom XML 会丢 <title>/<link> 节点，
# 因此单独输出结构清晰、CSS 选择器稳定的 HTML 视图，书源 JSON 由 /opds/legado/booksource.json 下发。

def _html_page(title, body):
    return Response(
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s</title></head>'
        '<body>%s</body></html>' % (_xesc(title), body),
        mimetype='text/html',
    )


def _legado_books_html(books):
    items = []
    for b in books:
        cov = _cover_url(b)
        cat = b.category.name if b.category else ''
        items.append(
            '<div class="book-item">'
            '<a class="book-link" href="%s"><span class="book-name">%s</span></a>'
            '<span class="book-author">%s</span>'
            '<span class="book-intro">%s</span>'
            '%s'
            '</div>' % (
                _xesc(_abs('/opds/legado/book/%d' % b.id)),
                _xesc(b.title or b.filename or ('Book %d' % b.id)),
                _xesc(b.author or '未知作者'),
                _xesc(cat),
                ('<img class="book-cover" src="%s"/>' % _xesc(cov)) if cov else '',
            )
        )
    return '<div class="book-list">%s</div>' % ''.join(items)


def _legado_query(query, title):
    page, per_page = _page_args()
    query = _visibility_filter(query, g.opds_user)
    books = query.order_by(Book.title.asc(), Book.id.asc()).offset((page - 1) * per_page).limit(per_page).all()
    return _html_page(title, _legado_books_html(books))


@bp.route('/opds/legado/booksource.json')
@_opds_auth
def legado_booksource():
    """Legado「书源管理 → 网络导入」填此地址；自动把可用认证凭据写入书源 header。
    Basic 访问沿用原凭据；会话 Cookie 访问则写入派生的只读令牌，避免明文密码外泄。"""
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Basic '):
        u = getattr(g, 'opds_user', None)
        if u is not None:
            cred = base64.b64encode(('%s:%s' % (u.username, _app_token(u))).encode('utf-8')).decode('ascii')
            auth = 'Basic ' + cred
        else:
            auth = ''
    base = request.url_root.rstrip('/')
    # 发现页把有书分类做成「书单」入口，前 12 个分类按藏书量排序
    cats = (Category.query.filter(Category.book_count > 0)
            .order_by(Category.book_count.desc(), Category.name.asc()).limit(12).all())
    explore_parts = ['全部书籍::' + base + '/opds/legado/catalog?page={{page}}',
                     '最近添加::' + base + '/opds/legado/recent']
    for c in cats:
        explore_parts.append('%s::%s/opds/legado/category/%d?page={{page}}' % (
            c.name.replace('::', ' ').replace('\n', ' '), base, c.id))
    source = {
        'bookSourceName': 'SweetReader 我的书库',
        'bookSourceGroup': '自托管',
        'bookSourceUrl': base,
        'bookSourceType': 0,
        'enabled': True,
        'enabledExplore': True,
        'header': json.dumps({'Authorization': auth}, ensure_ascii=False) if auth else '{}',
        'searchUrl': base + '/opds/legado/search?q={{key}}',
        'exploreUrl': '\n'.join(explore_parts),
        'ruleSearch': json.dumps({
            'bookList': '@css:.book-item',
            'name': '@css:.book-name@text',
            'author': '@css:.book-author@text',
            'bookUrl': '@css:.book-link@href',
            'intro': '@css:.book-intro@text',
            'coverUrl': '@css:.book-cover@src',
        }, ensure_ascii=False),
        'ruleExplore': json.dumps({
            'bookList': '@css:.book-item',
            'name': '@css:.book-name@text',
            'author': '@css:.book-author@text',
            'bookUrl': '@css:.book-link@href',
            'intro': '@css:.book-intro@text',
            'coverUrl': '@css:.book-cover@src',
        }, ensure_ascii=False),
        'ruleBookInfo': json.dumps({
            'name': '@css:h1@text',
            'author': '@css:#author@text',
            'intro': '@css:#intro@text',
            'coverUrl': '@css:#cover@src',
            'tocUrl': '@css:#toc@href',
        }, ensure_ascii=False),
        'ruleToc': json.dumps({
            'chapterList': '@css:a.chapter',
            'chapterName': '@css:text',
            'chapterUrl': '@css:href',
        }, ensure_ascii=False),
        'ruleContent': json.dumps({
            'content': '@css:#content@text',
        }, ensure_ascii=False),
        'weight': 0,
        'customOrder': 0,
        'lastUpdateTime': 0,
        'bookSourceComment': 'SweetReader OPDS 兼容书源；TXT 在线全文，EPUB/PDF 等请下载后阅读',
    }
    return Response(json.dumps([source], ensure_ascii=False, indent=2),
                    mimetype='application/json')


@bp.route('/opds/legado/search')
@_opds_auth
def legado_search():
    kw = (request.args.get('q') or '').strip()[:100]
    books = []
    if kw:
        like = '%' + kw.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        q = Book.query.filter(
            db.or_(Book.title.ilike(like, escape='\\'), Book.author.ilike(like, escape='\\'))
        )
        books = _visibility_filter(q, g.opds_user).order_by(Book.title.asc()).limit(100).all()
    return _html_page('搜索：%s' % kw, _legado_books_html(books))


@bp.route('/opds/legado/catalog')
@_opds_auth
def legado_catalog():
    return _legado_query(Book.query, '全部书籍')


@bp.route('/opds/legado/recent')
@_opds_auth
def legado_recent():
    q = _visibility_filter(Book.query, g.opds_user)
    books = q.order_by(Book.id.desc()).limit(50).all()
    return _html_page('最近添加', _legado_books_html(books))


@bp.route('/opds/legado/category/<int:cat_id>')
@_opds_auth
def legado_category(cat_id):
    cat = Category.query.get_or_404(cat_id)
    return _legado_query(Book.query.filter_by(category_id=cat.id), '分类：%s' % cat.name)


@bp.route('/opds/legado/book/<int:book_id>')
@_opds_auth
def legado_book(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    title = book.title or book.filename or ('Book %d' % book.id)
    cov = _cover_url(book)
    cat = book.category.name if book.category else ''
    body = (
        '<h1>%s</h1>'
        '<p id="author">%s</p>'
        '<p id="intro">%s%s</p>'
        '%s'
        '<a id="toc" href="%s">目录</a>'
        '<a id="download" href="%s">下载原文件</a>'
    ) % (
        _xesc(title),
        _xesc(book.author or '未知作者'),
        _xesc(cat + ' · ' if cat else ''),
        _xesc(book.description or ''),
        ('<img id="cover" src="%s"/>' % _xesc(cov)) if cov else '',
        _xesc(_abs('/opds/legado/toc/%d' % book.id)),
        _xesc(_abs('/opds/download/%d' % book.id)),
    )
    return _html_page(title, body)


@bp.route('/opds/legado/toc/<int:book_id>')
@_opds_auth
def legado_toc(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    body = '<div class="chapter-list"><a class="chapter" href="%s">全文</a></div>' % _xesc(
        _abs('/opds/legado/content/%d' % book.id))
    return _html_page('目录', body)


def _decode_text(raw):
    for enc in ('utf-8-sig', 'gb18030', 'utf-8'):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode('utf-8', 'replace')


@bp.route('/opds/legado/content/<int:book_id>')
@_opds_auth
def legado_content(book_id):
    book = Book.query.get_or_404(book_id)
    if not _book_visible(book, g.opds_user):
        return Response('Not Found', 404)
    ext = _book_ext(book)
    dl = _abs('/opds/download/%d' % book.id)
    if ext not in TEXT_EXTS:
        msg = ('本书为 %s 格式，Legado 不支持在线渲染此类正文。'
               '请点下方链接下载后，用 Readest / KOReader 等阅读器打开。') % (ext.upper() or '未知')
        body = '<div id="content">%s\n<a href="%s">下载原文件</a></div>' % (_xesc(msg), _xesc(dl))
        return _html_page('正文', body)
    path = _resolve_book_file(book)
    if not path:
        return _html_page('正文', '<div id="content">文件不存在或已移动</div>')
    size = os.path.getsize(path)
    if size > MAX_LEGADO_TEXT:
        msg = '本书 %d 字节，超过在线全文上限，请下载后本地阅读。' % size
        body = '<div id="content">%s\n<a href="%s">下载原文件</a></div>' % (_xesc(msg), _xesc(dl))
        return _html_page('正文', body)
    with open(path, 'rb') as f:
        text = _decode_text(f.read())
    body = '<div id="content">%s</div>' % _xesc(text)
    return _html_page('正文', body)


PLUGIN = Plugin(
    id='opds_catalog',
    name='OPDS 书库订阅',
    description=('提供 OPDS 目录（/opds/）与 Legado 书源（/opds/legado/booksource.json），'
                 '兼容 KOReader、Readest、Koodo、静读天下、阅读 3.0 等阅读 App；'
                 '支持网页登录或用户名密码认证。'),
    version='1.1.0',
    author='',
    homepage=[
        PluginEntry(label='OPDS 订阅', url='/opds/', order=90, show_on_homepage=False),
        PluginEntry(label='Legado 书源', url='/opds/legado/booksource.json', order=91, show_on_homepage=False),
    ],
    admin_nav=[
        {'label': 'OPDS 订阅', 'url': '/opds/'},
        {'label': 'Legado 书源', 'url': '/opds/legado/booksource.json'},
    ],
    blueprint=bp,
    enabled_by_default=True,
)
