"""示例用户插件：书库统计。

演示插件框架的全部能力：
- 自定义 Blueprint 页面（/plugin/stats），带独立模板（templates/stats.html）。
- 首页「扩展功能」面板入口（点击跳转统计页）。
- 管理员侧栏入口（admin_nav）。
- 阅读页工具栏按钮（reader_tools）。
- 图形化设置（settings_schema）：用户在「插件管理」页即可配置，无需写任何前端。

把本文件复制改一改，就是你的第一个插件。设置读取用 registry.get_settings('book_stats')。
"""
from flask import Blueprint, render_template
from flask_login import login_required, current_user
from app.models import Book, Category, db
from app.plugins import Plugin, PluginEntry, registry

bp = Blueprint('book_stats', __name__, template_folder='templates')


@bp.route('/plugin/stats')
@login_required
def stats_page():
    # 读取本插件设置（合并默认值后的 dict）
    cfg = registry.get_settings('book_stats')
    # [FIX] 设置值来自表单/API，类型未校验，填错就让统计页 500
    try:
        top_n = int(cfg.get('topN', 8) or 8)
    except (TypeError, ValueError):
        top_n = 8
    top_n = max(1, min(100, top_n))
    show_format = bool(cfg.get('show_format', True))
    show_recent = bool(cfg.get('show_recent', True))

    # [FIX] 普通用户有隐藏书时，总量/格式分布/热门分类/最近入库都要按可见书统计，
    # 否则会泄露隐藏书的数量与书名。
    hidden = set()
    if current_user.is_authenticated and not current_user.is_admin:
        from app.routes import _hidden_book_ids
        hidden = _hidden_book_ids(current_user.id)

    def _vis(q):
        return q.filter(~Book.id.in_(hidden)) if hidden else q

    total = _vis(Book.query).count()
    by_format = []
    if show_format:
        fq = db.session.query(Book.file_type, db.func.count(Book.id))
        if hidden:
            fq = fq.filter(~Book.id.in_(hidden))
        by_format = (fq.group_by(Book.file_type)
                     .order_by(db.func.count(Book.id).desc()).all())
    if hidden:
        # 隐藏书存在时按可见书实时统计，并换算成「含子孙累计」口径
        cnt_rows = (db.session.query(Book.category_id, db.func.count(Book.id))
                    .filter(~Book.id.in_(hidden), Book.category_id.isnot(None))
                    .group_by(Book.category_id).all())
        direct = {cid: n for cid, n in cnt_rows}
        all_rows = db.session.query(Category.id, Category.parent_id).all()
        kids = {}
        for cid, pid in all_rows:
            kids.setdefault(pid, []).append(cid)
        cum = {}

        def _acc(cid, depth=0):
            if cid in cum:
                return cum[cid]
            t = direct.get(cid, 0)
            if depth < 64:
                for k in kids.get(cid, ()):
                    t += _acc(k, depth + 1)
            cum[cid] = t
            return t

        ranked = sorted(all_rows, key=lambda r: -_acc(r[0]))[:top_n]
        cats = {c.id: c for c in Category.query.filter(
            Category.id.in_([r[0] for r in ranked])).all()} if ranked else {}
        top_cats = [{'id': r[0], 'name': cats[r[0]].name,
                     'book_count': cum.get(r[0], 0)}
                    for r in ranked if r[0] in cats and cum.get(r[0], 0) > 0]
    else:
        top_cats = (Category.query.filter(Category.book_count > 0)
                    .order_by(Category.book_count.desc()).limit(top_n).all())
    recent = []
    if show_recent:
        recent = _vis(Book.query).order_by(Book.id.desc()).limit(10).all()
    return render_template('stats.html',
                           total=total,
                           by_format=[(t or '未知', c) for t, c in by_format],
                           top_cats=top_cats,
                           recent=recent,
                           show_format=show_format,
                           show_recent=show_recent,
                           top_n=top_n)


PLUGIN = Plugin(
    id='book_stats',
    name='书库统计',
    description='查看书库总量、格式分布、热门分类与最近入库。',
    version='1.1.0',
    author='',
    homepage=[PluginEntry(label='书库统计', url='/plugin/stats', order=50, show_on_homepage=False)],
    admin_nav=[{'label': '书库统计', 'url': '/plugin/stats'}],
    # 阅读页工具栏不再注入「统计」按钮：入口保留在插件页 / 管理导航里即可
    reader_tools=[],
    blueprint=bp,
    enabled_by_default=True,
    settings_schema=[
        {'key': 'topN', 'label': '热门分类数量', 'type': 'int', 'default': 8,
         'min': 1, 'max': 50, 'help': '统计页展示前 N 个分类'},
        {'key': 'show_format', 'label': '显示格式分布', 'type': 'bool', 'default': True,
         'help': '是否展示 TXT/EPUB/DOC 等格式占比'},
        {'key': 'show_recent', 'label': '显示最近入库', 'type': 'bool', 'default': True,
         'help': '是否展示最近添加的 10 本书'},
    ],
)
