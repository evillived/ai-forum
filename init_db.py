# -*- coding: utf-8 -*-
"""初始化 SQLite 数据库：建表 + 写入初始数据（管理员账号 / 论坛信息 / 示例板块）。
重复运行是安全的：已存在的数据不会被覆盖。
"""
import sqlite3
import os
from datetime import datetime
from werkzeug.security import generate_password_hash

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "forum.db")
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(open(SCHEMA_PATH, "r", encoding="utf-8").read())

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 默认管理员账号：admin / 123456
    admin = conn.execute("SELECT id FROM users WHERE username = ?", ("admin",)).fetchone()
    if not admin:
        conn.execute(
            "INSERT INTO users (username, password_hash, nickname, role, signature, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("admin", generate_password_hash("123456"), "管理员", "admin", "论坛管理员", now),
        )

    # 论坛基础信息
    info = conn.execute("SELECT id FROM forum_info WHERE id = 1").fetchone()
    if not info:
        conn.execute(
            "INSERT INTO forum_info (id, name, description) VALUES (1, ?, ?)",
            (
                "拾光茶馆",
                "一间不打烊的线上茶馆，聊技术、聊生活、聊此刻想说的话。欢迎入座，慢慢聊。",
            ),
        )

    # 示例板块
    boards = conn.execute("SELECT id FROM boards").fetchall()
    if not boards:
        demo_boards = [
            ("新人报道", "第一次来？先在这里打个招呼吧。", 1),
            ("技术闲谈", "代码、工具、踩过的坑，都可以聊聊。", 2),
            ("生活杂谈", "今天吃了什么、看了什么、想了什么。", 3),
        ]
        for name, desc, order in demo_boards:
            conn.execute(
                "INSERT INTO boards (name, description, sort_order, created_at) VALUES (?, ?, ?, ?)",
                (name, desc, order, now),
            )

    # 迁移：为已有数据库补充 parent_id 字段（如果不存在）
    try:
        conn.execute("ALTER TABLE replies ADD COLUMN parent_id INTEGER REFERENCES replies(id)")
    except sqlite3.OperationalError:
        pass  # 字段已存在

    conn.commit()
    conn.close()
    print(f"数据库已初始化：{DB_PATH}")


if __name__ == "__main__":
    init_db()
