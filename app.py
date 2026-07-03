# -*- coding: utf-8 -*-
"""拾光茶馆 —— 一个简易论坛系统
技术栈：Flask + SQLite3
"""
import os
import re
import sqlite3
import json
import random
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from datetime import datetime
from functools import wraps

from flask import (
    Flask, g, render_template, request, redirect,
    url_for, session, flash, abort
)
from werkzeug.security import generate_password_hash, check_password_hash

from init_db import init_db, DB_PATH

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
app.secret_key = os.environ.get("FORUM_SECRET_KEY", "dev-secret-key-change-me")

# ---------------------------------------------------------------- 数据库 ----

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def build_models_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/models"):
        return base
    if base.endswith("/v1"):
        return f"{base}/models"
    return f"{base}/v1/models"


def build_chat_completions_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def fetch_openai_models(base_url: str, api_key: str):
    url = build_models_url(base_url)
    req = Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise ValueError(f"模型接口返回 {exc.code}: {detail[:200]}") from exc
    except URLError as exc:
        raise ValueError(f"无法连接模型接口: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("模型接口返回的不是有效 JSON。") from exc

    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("模型接口响应中缺少 data 列表。")

    models = []
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            models.append(str(item["id"]))
    return sorted(set(models))


def call_chat_completion(config, messages, temperature=0.85):
    url = build_chat_completions_url(config["base_url"])
    body = {
        "model": config["model"],
        "messages": messages,
        "temperature": temperature,
    }
    req = Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise ValueError(f"模型生成接口返回 {exc.code}: {detail[:200]}") from exc
    except URLError as exc:
        raise ValueError(f"无法连接模型生成接口: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError("模型生成接口返回的不是有效 JSON。") from exc

    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("模型生成接口响应中缺少 message.content。") from exc
    if not isinstance(content, str) or not content.strip():
        raise ValueError("模型返回内容为空。")
    return content.strip()


def parse_ai_post_payload(raw: str):
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("模型没有返回有效的 JSON。") from exc

    title = str(payload.get("title", "")).strip()
    content = str(payload.get("content", "")).strip()
    if not title or len(title) > 100:
        raise ValueError("模型返回的标题为空或超过 100 字。")
    if not is_clean_text(content):
        raise ValueError("模型返回的正文为空、过长或包含 HTML 标签。")
    return title, content


def parse_ai_reply_payload(raw: str):
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
        try:
            payload = json.loads(text)
            content = str(payload.get("content", "")).strip()
        except json.JSONDecodeError as exc:
            raise ValueError("模型没有返回有效的回复 JSON。") from exc
    else:
        content = raw.strip()

    if not is_clean_text(content):
        raise ValueError("模型返回的回复为空、过长或包含 HTML 标签。")
    return content


def format_reply_context(replies, limit=4000):
    if not replies:
        return "暂无回复。"

    lines = []
    total = 0
    for index, reply in enumerate(replies, start=1):
        line = f"#{index} {reply['author_name']}：{reply['content']}"
        total += len(line)
        lines.append(line)
        if total >= limit:
            lines.append("（前面楼层较多，以上为截断后的上下文。）")
            break
    return "\n".join(lines)


def generate_ai_replies_for_post(db, post_id):
    config = db.execute("SELECT * FROM ai_model_config WHERE id = 1").fetchone()
    if config is None:
        return 0, "未配置 AI 模型，已跳过自动回帖。"

    post = db.execute(
        """SELECT p.*, u.nickname AS author_name, u.signature AS author_signature,
                  b.name AS board_name, b.description AS board_description
           FROM posts p
           JOIN users u ON u.id = p.user_id
           JOIN boards b ON b.id = p.board_id
           WHERE p.id = ?""",
        (post_id,),
    ).fetchone()
    if post is None:
        return 0, "帖子不存在，无法生成 AI 回复。"

    users = db.execute(
        "SELECT * FROM users WHERE role != 'admin' AND id != ? ORDER BY id ASC",
        (post["user_id"],),
    ).fetchall()
    if not users:
        return 0, "没有可用于 AI 回帖的普通用户。"

    users = list(users)
    random.shuffle(users)
    system_prompt = (config["system_prompt"] or "").strip()
    created = 0

    for user in users:
        replies = db.execute(
            """SELECT r.*, u.nickname AS author_name
               FROM replies r JOIN users u ON u.id = r.user_id
               WHERE r.post_id = ? ORDER BY r.created_at ASC""",
            (post_id,),
        ).fetchall()
        persona = user["signature"].strip() if user["signature"] else "没有额外人物设定，请根据昵称自然发挥。"
        reply_context = format_reply_context(replies)
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({
            "role": "system",
            "content": (
                "你正在为一个中文论坛生成一条回帖。必须严格遵循系统提示词、人物设定、"
                "人物设定中与发帖人的关系（如果有提到）、帖子标题正文以及前面楼层的回复。"
                "只允许输出纯文本内容，不要包含 HTML、Markdown 标题、代码块或脚本。"
                "最终只能返回一个 JSON 对象，格式为 {\"content\":\"...\"}。"
            ),
        })
        messages.append({
            "role": "user",
            "content": (
                f"当前回帖人昵称：{user['nickname']}\n"
                f"当前回帖人人物设定：{persona}\n"
                f"发帖人昵称：{post['author_name']}\n"
                f"发帖人人物设定：{post['author_signature'] or '未设置'}\n"
                f"板块名称：{post['board_name']}\n"
                f"板块介绍：{post['board_description']}\n"
                f"帖子标题：{post['title']}\n"
                f"帖子正文：{post['content']}\n\n"
                f"前面楼层的回复：\n{reply_context}\n\n"
                "请以当前回帖人的口吻写一条自然、有针对性的回复。"
                "如果人物设定中提到当前回帖人与发帖人的关系，请严格按这个关系说话。"
                "回复应参考前面楼层，不要重复别人已经说过的话。长度建议 40 到 220 字。"
                "只返回 JSON，不要输出任何额外说明。"
            ),
        })

        raw = call_chat_completion(config, messages, temperature=0.9)
        content = parse_ai_reply_payload(raw)
        db.execute(
            "INSERT INTO replies (post_id, user_id, parent_id, content, created_at) VALUES (?, ?, NULL, ?, ?)",
            (post_id, user["id"], content, now_str()),
        )
        db.commit()
        created += 1

    return created, ""


# ---------------------------------------------------------------- 内容校验 ----
# 帖子/回复只允许文字与 emoji：拒绝任何看起来像 HTML/脚本标签的输入。
# 显示时统一走 Jinja 自动转义，双重保险防止注入。
HTML_TAG_RE = re.compile(r"<\s*[a-zA-Z!/]")


def is_clean_text(text: str) -> bool:
    if not text or not text.strip():
        return False
    if len(text) > 5000:
        return False
    if HTML_TAG_RE.search(text):
        return False
    return True


@app.template_filter("nl2br")
def nl2br(value: str):
    """把纯文本中的换行转换为 <br>，内容本身已由 Jinja 自动转义，安全可用。"""
    from markupsafe import Markup, escape
    if value is None:
        return ""
    escaped = escape(value)
    return Markup(str(escaped).replace("\n", "<br>\n"))


# ---------------------------------------------------------------- 鉴权 ----

def current_user():
    if "user_id" not in session:
        return None
    if "_user_cache" not in g:
        g._user_cache = get_db().execute(
            "SELECT * FROM users WHERE id = ?", (session["user_id"],)
        ).fetchone()
    return g._user_cache


@app.context_processor
def inject_globals():
    return {
        "current_user": current_user(),
        "forum_info": get_db().execute("SELECT * FROM forum_info WHERE id = 1").fetchone(),
    }


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            flash("请先登录后再进行操作。", "error")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            flash("请先登录后再进行操作。", "error")
            return redirect(url_for("login", next=request.path))
        if user["role"] != "admin":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


# ---------------------------------------------------------------- 登录 / 登出 ----

@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user() is not None:
        return redirect(url_for("index"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("账号或密码不正确。", "error")
            return render_template("login.html", username=username)

        session.clear()
        session["user_id"] = user["id"]
        flash(f"欢迎回来，{user['nickname']}。", "success")
        next_url = request.args.get("next") or url_for("index")
        return redirect(next_url)

    return render_template("login.html", username="")


@app.route("/logout")
def logout():
    session.clear()
    flash("已退出登录。", "success")
    return redirect(url_for("login"))


# ---------------------------------------------------------------- 前台：首页 ----

@app.route("/")
@login_required
def index():
    db = get_db()
    boards = db.execute(
        """SELECT b.*,
                  (SELECT COUNT(*) FROM posts p WHERE p.board_id = b.id AND p.status = 'approved') AS post_count
           FROM boards b ORDER BY b.sort_order ASC, b.id ASC"""
    ).fetchall()
    return render_template("index.html", boards=boards)


# ---------------------------------------------------------------- 前台：板块 / 帖子 ----

@app.route("/board/<int:board_id>")
def board_detail(board_id):
    db = get_db()
    board = db.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone()
    if board is None:
        abort(404)

    user = current_user()
    # 已通过审核的帖子人人可见；待审核/未通过的帖子只有作者本人和管理员可见
    if user is not None:
        posts = db.execute(
            """SELECT p.*, u.nickname AS author_name,
                      (SELECT COUNT(*) FROM replies r WHERE r.post_id = p.id) AS reply_count
               FROM posts p JOIN users u ON u.id = p.user_id
               WHERE p.board_id = ? AND (p.status = 'approved' OR p.user_id = ? OR ? = 'admin')
               ORDER BY p.created_at DESC""",
            (board_id, user["id"], user["role"]),
        ).fetchall()
    else:
        posts = db.execute(
            """SELECT p.*, u.nickname AS author_name,
                      (SELECT COUNT(*) FROM replies r WHERE r.post_id = p.id) AS reply_count
               FROM posts p JOIN users u ON u.id = p.user_id
               WHERE p.board_id = ? AND p.status = 'approved'
               ORDER BY p.created_at DESC""",
            (board_id,),
        ).fetchall()

    return render_template("board.html", board=board, posts=posts)


@app.route("/board/<int:board_id>/new", methods=["GET", "POST"])
@login_required
def new_post(board_id):
    db = get_db()
    board = db.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone()
    if board is None:
        abort(404)

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        content = request.form.get("content", "").strip()

        errors = []
        if not title or len(title) > 100:
            errors.append("标题不能为空，且长度需在 100 字以内。")
        if not is_clean_text(content):
            errors.append("正文只支持文字与 emoji，且不能为空、不能包含 HTML 标签。")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("new_post.html", board=board, title=title, content=content)

        db.execute(
            "INSERT INTO posts (board_id, user_id, title, content, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (board_id, current_user()["id"], title, content, now_str()),
        )
        db.commit()
        flash("发帖成功，等待管理员审核后将展示在板块中。", "success")
        return redirect(url_for("board_detail", board_id=board_id))

    return render_template("new_post.html", board=board, title="", content="")


@app.route("/board/<int:board_id>/ai-post", methods=["POST"])
@admin_required
def ai_post(board_id):
    db = get_db()
    board = db.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone()
    if board is None:
        abort(404)

    config = db.execute("SELECT * FROM ai_model_config WHERE id = 1").fetchone()
    if config is None:
        flash("请先在后台模型管理中配置 AI 模型。", "error")
        return redirect(url_for("board_detail", board_id=board_id))

    users = db.execute(
        "SELECT * FROM users WHERE role != 'admin' ORDER BY id ASC"
    ).fetchall()
    if not users:
        flash("暂无可用于 AI 发帖的普通用户，请先创建非管理员用户。", "error")
        return redirect(url_for("board_detail", board_id=board_id))

    author = random.choice(users)
    persona = author["signature"].strip() if author["signature"] else "没有额外人物设定，请根据昵称自然发挥。"
    system_prompt = (config["system_prompt"] or "").strip()
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({
        "role": "system",
        "content": (
            "你正在为一个中文论坛生成一篇新帖。必须严格遵循系统提示词、人物设定和板块介绍；"
            "只允许输出纯文本内容，不要包含 HTML、Markdown 标题、代码块或脚本；"
            "最终只能返回一个 JSON 对象，格式为 {\"title\":\"...\",\"content\":\"...\"}。"
        ),
    })
    messages.append({
        "role": "user",
        "content": (
            f"发帖人昵称：{author['nickname']}\n"
            f"人物设定：{persona}\n"
            f"板块名称：{board['name']}\n"
            f"板块介绍：{board['description']}\n\n"
            "请以该发帖人的口吻写一篇适合该板块的新帖。"
            "标题不超过 100 字；正文自然、具体、有讨论感，长度建议 150 到 600 字。"
            "只返回 JSON，不要输出任何额外说明。"
        ),
    })

    try:
        raw = call_chat_completion(config, messages)
        title, content = parse_ai_post_payload(raw)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("board_detail", board_id=board_id))

    db.execute(
        "INSERT INTO posts (board_id, user_id, title, content, status, created_at) "
        "VALUES (?, ?, ?, ?, 'pending', ?)",
        (board_id, author["id"], title, content, now_str()),
    )
    db.commit()
    flash(f"AI 已以「{author['nickname']}」的身份生成帖子，当前为待审核状态。", "success")
    return redirect(url_for("admin_posts", status="pending"))


@app.route("/post/<int:post_id>")
def post_detail(post_id):
    db = get_db()
    post = db.execute(
        """SELECT p.*, u.nickname AS author_name
           FROM posts p JOIN users u ON u.id = p.user_id WHERE p.id = ?""",
        (post_id,),
    ).fetchone()
    if post is None:
        abort(404)

    user = current_user()
    can_view = (
        post["status"] == "approved"
        or (user is not None and (user["id"] == post["user_id"] or user["role"] == "admin"))
    )
    if not can_view:
        abort(404)

    replies = db.execute(
        """SELECT r.*, u.nickname AS author_name,
                  parent.nickname AS parent_author_name
           FROM replies r
           JOIN users u ON u.id = r.user_id
           LEFT JOIN replies pr ON pr.id = r.parent_id
           LEFT JOIN users parent ON parent.id = pr.user_id
           WHERE r.post_id = ? ORDER BY r.created_at ASC""",
        (post_id,),
    ).fetchall()
    board = db.execute("SELECT * FROM boards WHERE id = ?", (post["board_id"],)).fetchone()

    return render_template("post.html", post=post, replies=replies, board=board)


@app.route("/post/<int:post_id>/reply", methods=["POST"])
@login_required
def new_reply(post_id):
    db = get_db()
    post = db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    if post is None:
        abort(404)
    if post["status"] != "approved":
        flash("该帖子尚未通过审核，暂不能回复。", "error")
        return redirect(url_for("post_detail", post_id=post_id))

    content = request.form.get("content", "").strip()
    parent_id = request.form.get("parent_id", type=int)

    # 校验父回复是否存在
    if parent_id is not None:
        parent = db.execute(
            "SELECT id FROM replies WHERE id = ? AND post_id = ?", (parent_id, post_id)
        ).fetchone()
        if not parent:
            flash("要回复的楼层不存在。", "error")
            return redirect(url_for("post_detail", post_id=post_id))

    if not is_clean_text(content):
        flash("回复内容只支持文字与 emoji，且不能为空。", "error")
        return redirect(url_for("post_detail", post_id=post_id))

    db.execute(
        "INSERT INTO replies (post_id, user_id, parent_id, content, created_at) VALUES (?, ?, ?, ?, ?)",
        (post_id, current_user()["id"], parent_id, content, now_str()),
    )
    db.commit()
    flash("回复成功。", "success")
    return redirect(url_for("post_detail", post_id=post_id) + "#replies")


# ================================================================ 管理后台 ====

@app.route("/admin")
@admin_required
def admin_dashboard():
    db = get_db()
    stats = {
        "board_count": db.execute("SELECT COUNT(*) c FROM boards").fetchone()["c"],
        "post_count": db.execute("SELECT COUNT(*) c FROM posts").fetchone()["c"],
        "pending_count": db.execute("SELECT COUNT(*) c FROM posts WHERE status='pending'").fetchone()["c"],
        "user_count": db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"],
    }
    return render_template("admin/dashboard.html", stats=stats)


# ---- 论坛管理 ----

@app.route("/admin/forum", methods=["GET", "POST"])
@admin_required
def admin_forum():
    db = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        if not name:
            flash("论坛名称不能为空。", "error")
        else:
            db.execute(
                "UPDATE forum_info SET name = ?, description = ? WHERE id = 1",
                (name, description),
            )
            db.commit()
            flash("论坛信息已更新。", "success")
        return redirect(url_for("admin_forum"))

    info = db.execute("SELECT * FROM forum_info WHERE id = 1").fetchone()
    return render_template("admin/forum.html", info=info)


# ---- AI 模型管理 ----

@app.route("/admin/ai-model", methods=["GET", "POST"])
@admin_required
def admin_ai_model():
    db = get_db()
    config = db.execute("SELECT * FROM ai_model_config WHERE id = 1").fetchone()
    form = {
        "base_url": config["base_url"] if config else "",
        "api_key": config["api_key"] if config else "",
        "model": config["model"] if config else "",
        "system_prompt": config["system_prompt"] if config else "",
    }
    models = []

    if request.method == "POST":
        action = request.form.get("action", "save")
        form = {
            "base_url": request.form.get("base_url", "").strip(),
            "api_key": request.form.get("api_key", "").strip(),
            "model": request.form.get("model", "").strip(),
            "system_prompt": request.form.get("system_prompt", "").strip(),
        }

        if action == "fetch_models":
            if not form["base_url"] or not form["api_key"]:
                flash("请先填写 Base URL 和 API Key。", "error")
            else:
                try:
                    models = fetch_openai_models(form["base_url"], form["api_key"])
                    if models:
                        if form["model"] not in models:
                            form["model"] = models[0]
                        flash("模型列表获取成功，请选择模型后保存。", "success")
                    else:
                        flash("接口返回成功，但没有可选模型。", "error")
                except ValueError as exc:
                    flash(str(exc), "error")
        else:
            if not form["base_url"]:
                flash("Base URL 不能为空。", "error")
            elif not form["api_key"]:
                flash("API Key 不能为空。", "error")
            elif not form["model"]:
                flash("请先获取并选择模型。", "error")
            else:
                db.execute(
                    """INSERT INTO ai_model_config
                       (id, base_url, api_key, model, system_prompt, updated_at)
                       VALUES (1, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         base_url = excluded.base_url,
                         api_key = excluded.api_key,
                         model = excluded.model,
                         system_prompt = excluded.system_prompt,
                         updated_at = excluded.updated_at""",
                    (
                        form["base_url"],
                        form["api_key"],
                        form["model"],
                        form["system_prompt"],
                        now_str(),
                    ),
                )
                db.commit()
                flash("AI 模型配置已保存。", "success")
                return redirect(url_for("admin_ai_model"))

    return render_template("admin/ai_model.html", config=config, form=form, models=models)


# ---- 板块管理 ----

@app.route("/admin/boards")
@admin_required
def admin_boards():
    boards = get_db().execute(
        """SELECT b.*, (SELECT COUNT(*) FROM posts p WHERE p.board_id = b.id) AS post_count
           FROM boards b ORDER BY b.sort_order ASC, b.id ASC"""
    ).fetchall()
    return render_template("admin/boards.html", boards=boards)


@app.route("/admin/boards/create", methods=["POST"])
@admin_required
def admin_boards_create():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    sort_order = request.form.get("sort_order", "0").strip() or "0"
    if not name:
        flash("板块名不能为空。", "error")
    else:
        get_db().execute(
            "INSERT INTO boards (name, description, sort_order, created_at) VALUES (?, ?, ?, ?)",
            (name, description, int(sort_order), now_str()),
        )
        get_db().commit()
        flash("板块创建成功。", "success")
    return redirect(url_for("admin_boards"))


@app.route("/admin/boards/<int:board_id>/edit", methods=["POST"])
@admin_required
def admin_boards_edit(board_id):
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    sort_order = request.form.get("sort_order", "0").strip() or "0"
    if not name:
        flash("板块名不能为空。", "error")
    else:
        get_db().execute(
            "UPDATE boards SET name = ?, description = ?, sort_order = ? WHERE id = ?",
            (name, description, int(sort_order), board_id),
        )
        get_db().commit()
        flash("板块信息已更新。", "success")
    return redirect(url_for("admin_boards"))


@app.route("/admin/boards/<int:board_id>/delete", methods=["POST"])
@admin_required
def admin_boards_delete(board_id):
    get_db().execute("DELETE FROM boards WHERE id = ?", (board_id,))
    get_db().commit()
    flash("板块已删除（其下帖子与回复一并删除）。", "success")
    return redirect(url_for("admin_boards"))


# ---- 帖子管理 ----

@app.route("/admin/posts")
@admin_required
def admin_posts():
    db = get_db()
    board_id = request.args.get("board_id", type=int)
    status = request.args.get("status", "")

    query = """SELECT p.*, u.nickname AS author_name, b.name AS board_name
               FROM posts p JOIN users u ON u.id = p.user_id JOIN boards b ON b.id = p.board_id
               WHERE 1=1"""
    params = []
    if board_id:
        query += " AND p.board_id = ?"
        params.append(board_id)
    if status in ("pending", "approved", "rejected"):
        query += " AND p.status = ?"
        params.append(status)
    query += " ORDER BY p.created_at DESC"

    posts = db.execute(query, params).fetchall()
    boards = db.execute("SELECT * FROM boards ORDER BY sort_order ASC, id ASC").fetchall()
    return render_template(
        "admin/posts.html", posts=posts, boards=boards,
        selected_board=board_id, selected_status=status,
    )


@app.route("/admin/posts/<int:post_id>/approve", methods=["POST"])
@admin_required
def admin_posts_approve(post_id):
    db = get_db()
    post = db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    if post is None:
        abort(404)

    db.execute("UPDATE posts SET status = 'approved' WHERE id = ?", (post_id,))
    db.commit()

    if post["status"] == "approved":
        flash("帖子已是通过状态。", "success")
        return redirect(request.referrer or url_for("admin_posts"))

    try:
        reply_count, warning = generate_ai_replies_for_post(db, post_id)
    except ValueError as exc:
        flash(f"帖子已通过审核，但 AI 回帖失败：{exc}", "error")
    else:
        if warning:
            flash(f"帖子已通过审核。{warning}", "success")
        else:
            flash(f"帖子已通过审核，并生成 {reply_count} 条 AI 回复。", "success")
    return redirect(request.referrer or url_for("admin_posts"))


@app.route("/admin/posts/<int:post_id>/reject", methods=["POST"])
@admin_required
def admin_posts_reject(post_id):
    get_db().execute("UPDATE posts SET status = 'rejected' WHERE id = ?", (post_id,))
    get_db().commit()
    flash("帖子已驳回。", "success")
    return redirect(request.referrer or url_for("admin_posts"))


@app.route("/admin/posts/<int:post_id>/delete", methods=["POST"])
@admin_required
def admin_posts_delete(post_id):
    get_db().execute("DELETE FROM posts WHERE id = ?", (post_id,))
    get_db().commit()
    flash("帖子已删除。", "success")
    return redirect(request.referrer or url_for("admin_posts"))


# ---- 用户管理 ----

@app.route("/admin/users")
@admin_required
def admin_users():
    q = request.args.get("q", "").strip()
    db = get_db()
    if q:
        users = db.execute(
            "SELECT * FROM users WHERE username LIKE ? OR nickname LIKE ? ORDER BY id ASC",
            (f"%{q}%", f"%{q}%"),
        ).fetchall()
    else:
        users = db.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    # 下一个自动递增的账号
    row = db.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM users").fetchone()
    next_username = str(row["next_id"])
    return render_template("admin/users.html", users=users, q=q, next_username=next_username)


@app.route("/admin/users/create", methods=["POST"])
@admin_required
def admin_users_create():
    username = request.form.get("username", "").strip()
    nickname = request.form.get("nickname", "").strip()
    password = request.form.get("password", "123456")
    role = request.form.get("role", "user")
    signature = request.form.get("signature", "").strip()

    # 自动生成递增账号
    if not username:
        db = get_db()
        row = db.execute("SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM users").fetchone()
        username = str(row["next_id"])

    if not nickname:
        flash("用户名（昵称）不能为空。", "error")
    elif role not in ("admin", "user"):
        flash("角色不合法。", "error")
    else:
        db = get_db()
        exists = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if exists:
            flash("该账号已存在。", "error")
        else:
            db.execute(
                "INSERT INTO users (username, password_hash, nickname, role, signature, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (username, generate_password_hash(password), nickname, role, signature, now_str()),
            )
            db.commit()
            flash("用户创建成功（账号：%s，初始密码：123456）。" % username, "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/edit", methods=["POST"])
@admin_required
def admin_users_edit(user_id):
    nickname = request.form.get("nickname", "").strip()
    role = request.form.get("role", "user")
    signature = request.form.get("signature", "").strip()

    target = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if target is None:
        abort(404)
    if target["username"] == "admin" and role != "admin":
        flash("默认管理员账号的角色不可更改。", "error")
        return redirect(url_for("admin_users"))
    if not nickname:
        flash("用户名（昵称）不能为空。", "error")
    else:
        get_db().execute(
            "UPDATE users SET nickname = ?, role = ?, signature = ? WHERE id = ?",
            (nickname, role, signature, user_id),
        )
        get_db().commit()
        flash("用户信息已更新。", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/reset_password", methods=["POST"])
@admin_required
def admin_users_reset_password(user_id):
    new_password = request.form.get("new_password", "").strip()
    if not new_password or len(new_password) < 6:
        flash("新密码长度至少为 6 位。", "error")
    else:
        get_db().execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), user_id),
        )
        get_db().commit()
        flash("密码已重置。", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_users_delete(user_id):
    target = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if target is None:
        abort(404)
    if target["username"] == "admin":
        flash("默认管理员账号不可删除。", "error")
    elif target["id"] == current_user()["id"]:
        flash("不能删除当前登录账号。", "error")
    else:
        get_db().execute("DELETE FROM users WHERE id = ?", (user_id,))
        get_db().commit()
        flash("用户已删除。", "success")
    return redirect(url_for("admin_users"))


# ---------------------------------------------------------------- 错误页 ----

@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, message="没有权限访问该页面。"), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="页面不存在或内容已被移除。"), 404


if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        init_db()
    else:
        init_db()  # 幂等，确保表结构和默认数据存在
    app.run(host="0.0.0.0", port=5000, debug=True)
