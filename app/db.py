"""Хранилище диалогов: SQLite локально, Postgres на Render. Синхронный SQLAlchemy, вызывается через asyncio.to_thread."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import (Boolean, Column, DateTime, Integer, MetaData, String, Table, Text, create_engine,
                        func, insert, select, update)
from sqlalchemy.exc import IntegrityError

metadata = MetaData()

conversations = Table(
    "conversations", metadata,
    Column("user_id", String(64), primary_key=True),
    Column("state", Text, nullable=False, default="{}"),
    Column("paused_until", DateTime, nullable=True),
    Column("manual_mode", Boolean, nullable=False, default=False),
    Column("opted_out", Boolean, nullable=False, default=False),
    Column("followup_sent", Boolean, nullable=False, default=False),
    Column("last_user_at", DateTime, nullable=True),
    Column("last_bot_at", DateTime, nullable=True),
    Column("last_manager_at", DateTime, nullable=True),
    Column("created_at", DateTime, nullable=False, default=lambda: utcnow()),
)

messages = Table(
    "messages", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", String(64), nullable=False, index=True),
    Column("role", String(16), nullable=False),  # user | assistant | manager
    Column("content", Text, nullable=False, default=""),
    Column("mid", String(255), nullable=True, unique=True),
    Column("processed", Boolean, nullable=False, default=True),
    Column("created_at", DateTime, nullable=False, default=lambda: utcnow()),
)


# Блокировка отправки после ошибки 401 (токен отклонён). Переживает перезапуск сервера.
auth_blocks = Table(
    "auth_blocks", metadata,
    Column("scope", String(64), primary_key=True),   # ig:<филиал> | ai
    Column("reason", Text, nullable=False, default=""),
    Column("token_fp", String(64), nullable=False, default=""),
    Column("since", DateTime, nullable=False, default=lambda: utcnow()),
)


FALLBACK_PREFIX = "Извините, сейчас не получается ответить автоматически"


def _is_noise(content: str | None) -> bool:
    """Пустое «исходящее» без текста: служебная карточка Instagram, а не ответ менеджера."""
    c = (content or "").strip()
    return c in ("", "[вложение]") or bool(re.fullmatch(r"(\[вложение: [^\]]+\]\s*)+", c))


def utcnow() -> datetime:
    """Наивное UTC-время (одинаково ведёт себя в SQLite и Postgres)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Store:
    def __init__(self, url: str):
        kwargs: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        self.engine = create_engine(url, **kwargs)
        metadata.create_all(self.engine)

    # ------------------------------------------------------------- блокировка после 401
    def auth_blocks(self) -> dict[str, dict]:
        with self.engine.connect() as c:
            return {r.scope: dict(r._mapping) for r in c.execute(select(auth_blocks))}

    def set_auth_block(self, scope: str, reason: str, token_fp: str) -> bool:
        """True — блокировка поставлена сейчас (не стояла раньше)."""
        with self.engine.begin() as c:
            if c.execute(select(auth_blocks.c.scope).where(auth_blocks.c.scope == scope)).first():
                return False
            c.execute(insert(auth_blocks).values(scope=scope, reason=reason[:500], token_fp=token_fp, since=utcnow()))
            return True

    def clear_auth_block(self, scope: str) -> None:
        with self.engine.begin() as c:
            c.execute(auth_blocks.delete().where(auth_blocks.c.scope == scope))

    def unprocessed_before(self, before: datetime) -> list[tuple[int, str]]:
        with self.engine.connect() as c:
            rows = c.execute(select(messages.c.id, messages.c.user_id).where(
                messages.c.processed.is_(False), messages.c.role == "user", messages.c.created_at < before))
            return [(r.id, r.user_id) for r in rows]

    # ------------------------------------------------------------- диалоги
    def get_conv(self, user_id: str) -> dict:
        with self.engine.begin() as c:
            row = c.execute(select(conversations).where(conversations.c.user_id == user_id)).mappings().first()
            if row is None:
                try:
                    c.execute(insert(conversations).values(user_id=user_id, state="{}", manual_mode=False,
                                                           opted_out=False, followup_sent=False,
                                                           created_at=utcnow()))
                except IntegrityError:
                    pass
                row = c.execute(select(conversations).where(conversations.c.user_id == user_id)).mappings().first()
            d = dict(row)
            d["state"] = json.loads(d["state"] or "{}")
            return d

    def update_conv(self, user_id: str, **fields) -> None:
        if "state" in fields:
            fields["state"] = json.dumps(fields["state"], ensure_ascii=False)
        with self.engine.begin() as c:
            c.execute(update(conversations).where(conversations.c.user_id == user_id).values(**fields))

    # ------------------------------------------------------------- сообщения
    def add_message(self, user_id: str, role: str, content: str, mid: str | None = None,
                    processed: bool = True, at: datetime | None = None) -> int | None:
        """id новой строки; None — если сообщение с таким mid уже есть (повтор вебхука)."""
        try:
            with self.engine.begin() as c:
                res = c.execute(insert(messages).values(user_id=user_id, role=role, content=content, mid=mid,
                                                        processed=processed, created_at=at or utcnow()))
            return int(res.inserted_primary_key[0])
        except IntegrityError:
            return None

    def history_by_ids(self, ids: list[int]) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(messages).where(messages.c.id.in_(ids))).mappings().all()
            return [dict(r) for r in rows]

    def delete_conversation(self, user_id: str) -> None:
        with self.engine.begin() as c:
            c.execute(messages.delete().where(messages.c.user_id == user_id))
            c.execute(conversations.delete().where(conversations.c.user_id == user_id))

    def update_message_content(self, message_id: int, content: str) -> None:
        with self.engine.begin() as c:
            c.execute(update(messages).where(messages.c.id == message_id).values(content=content))

    def has_mid(self, mid: str) -> bool:
        with self.engine.begin() as c:
            return c.execute(select(messages.c.id).where(messages.c.mid == mid)).first() is not None

    def message_owner_by_mid(self, mid: str) -> str | None:
        with self.engine.begin() as c:
            r = c.execute(select(messages.c.user_id).where(messages.c.mid == mid)).first()
            return r[0] if r else None

    def copy_comment_context(self, src: str, dst: str, reply_mid: str) -> bool:
        """Ответ на комментарий ушёл в директ, а у директа клиента другой ID: добавляем в конец его переписки
        комментарий и ответ бота (даже если там уже есть история), без дублей. True — если что-то добавили."""
        with self.engine.begin() as c:
            reply = c.execute(select(messages.c.id, messages.c.content, messages.c.created_at)
                              .where(messages.c.mid == reply_mid, messages.c.user_id == src)).first()
            if not reply:
                return False
            comment = c.execute(select(messages.c.content, messages.c.created_at)
                                .where(messages.c.user_id == src, messages.c.id < reply[0],
                                       messages.c.role == "user", messages.c.mid.like("c:%"))
                                .order_by(messages.c.id.desc()).limit(1)).first()
            pair = ([("user", comment[0], comment[1])] if comment else []) + [("assistant", reply[1], reply[2])]
            recent = {(r[0], r[1]) for r in c.execute(
                select(messages.c.role, messages.c.content).where(messages.c.user_id == dst)
                .order_by(messages.c.id.desc()).limit(30)).all()}
            new = [p for p in pair if (p[0], p[1]) not in recent]
            if not new:
                return False
        self.get_conv(dst)
        with self.engine.begin() as c:
            for role, content, at in new:
                c.execute(insert(messages).values(user_id=dst, role=role, content=content, mid=None,
                                                  processed=True, created_at=at))
        return True

    def message_role_by_mid(self, mid: str) -> str | None:
        with self.engine.begin() as c:
            r = c.execute(select(messages.c.role).where(messages.c.mid == mid)).first()
            return r[0] if r else None

    def unprocessed(self, user_id: str) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(messages).where(messages.c.user_id == user_id, messages.c.role == "user",
                                                    messages.c.processed.is_(False))
                             .order_by(messages.c.id)).mappings().all()
            return [dict(r) for r in rows]

    def mark_processed(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.engine.begin() as c:
            c.execute(update(messages).where(messages.c.id.in_(ids)).values(processed=True))

    def mark_all_processed_before(self, user_id: str, before: datetime) -> None:
        with self.engine.begin() as c:
            c.execute(update(messages).where(messages.c.user_id == user_id, messages.c.role == "user",
                                             messages.c.processed.is_(False), messages.c.created_at <= before)
                      .values(processed=True))

    def history(self, user_id: str, limit: int) -> list[dict]:
        with self.engine.begin() as c:
            # по времени, а не по id: сообщения, догруженные из Instagram позже, встают на своё место
            rows = c.execute(select(messages).where(messages.c.user_id == user_id)
                             .order_by(messages.c.created_at.desc(), messages.c.id.desc())
                             .limit(limit)).mappings().all()
            return [dict(r) for r in reversed(rows)]

    def last_message(self, user_id: str) -> dict | None:
        h = self.history(user_id, 1)
        return h[0] if h else None

    # ------------------------------------------------------------- планировщик
    def convs_to_resume(self, now: datetime) -> list[str]:
        """Пауза менеджера закончилась, а от клиента есть необработанные сообщения."""
        with self.engine.begin() as c:
            pending = select(messages.c.user_id).where(messages.c.role == "user",
                                                       messages.c.processed.is_(False)).distinct()
            rows = c.execute(select(conversations.c.user_id).where(
                conversations.c.paused_until.is_not(None), conversations.c.paused_until <= now,
                conversations.c.manual_mode.is_(False), conversations.c.user_id.in_(pending))).all()
            return [r[0] for r in rows]

    def clear_expired_pauses(self, now: datetime) -> None:
        with self.engine.begin() as c:
            c.execute(update(conversations).where(conversations.c.paused_until.is_not(None),
                                                  conversations.c.paused_until <= now)
                      .values(paused_until=None))

    def convs_for_followup(self, now: datetime, after: timedelta, window: timedelta,
                           automation_texts: list[str] | None = None) -> list[str]:
        """Клиент не ответил на последнее сообщение магазина (бота или автоответа рекламы) дольше `after`,
        и 23-часовое окно Instagram ещё открыто. Если последним писал живой менеджер — не трогаем."""
        autos = [t.lower() for t in (automation_texts or [])]
        out = []
        with self.engine.begin() as c:
            rows = c.execute(select(conversations.c.user_id, conversations.c.followup_sent).where(
                conversations.c.opted_out.is_(False),
                conversations.c.manual_mode.is_(False),
                (conversations.c.paused_until.is_(None)) | (conversations.c.paused_until <= now),
                conversations.c.last_user_at.is_not(None),
                conversations.c.last_user_at >= now - window,
            )).all()
            for uid, sent in rows:
                hist = c.execute(select(messages.c.role, messages.c.content, messages.c.created_at)
                                 .where(messages.c.user_id == uid).order_by(messages.c.id.desc()).limit(8)).all()
                hist = [h for h in hist if not (h[0] == "manager" and _is_noise(h[1]))
                        and not (h[0] == "assistant" and not (h[1] or "").strip())]
                if not hist:
                    continue
                role, content, created = hist[0]
                if role == "user" or created > now - after:
                    continue
                text = (content or "").strip().lower()
                if role == "manager":
                    is_auto = text.startswith("[автоответ]") or any(text.startswith(t) for t in autos)
                    if not is_auto:
                        continue  # живой менеджер ведёт разговор
                    out.append(uid)  # автоответ рекламы: клиент так и не написал — будим
                elif not sent:
                    out.append(uid)
        return out

    def mark_unprocessed(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.engine.begin() as c:
            c.execute(update(messages).where(messages.c.id.in_(ids)).values(processed=False))

    def convs_stuck(self, now: datetime, window: timedelta) -> list[tuple[str, list[int]]]:
        """Диалоги, где последним по сути писал клиент (после него — только пустые служебные «ответы»),
        а бот не ответил."""
        out = []
        with self.engine.begin() as c:
            rows = c.execute(select(conversations.c.user_id).where(
                conversations.c.manual_mode.is_(False), conversations.c.opted_out.is_(False),
                conversations.c.last_user_at.is_not(None), conversations.c.last_user_at >= now - window)).all()
            for (uid,) in rows:
                hist = c.execute(select(messages.c.id, messages.c.role, messages.c.content, messages.c.processed)
                                 .where(messages.c.user_id == uid).order_by(messages.c.id.desc()).limit(10)).all()
                i = 0
                while i < len(hist) and ((hist[i][1] == "manager" and _is_noise(hist[i][2])) or
                                         (hist[i][1] in ("assistant", "manager") and
                                          (hist[i][2] or "").startswith(FALLBACK_PREFIX))):
                    i += 1
                if i == 0 or i >= len(hist) or hist[i][1] != "user":
                    continue  # после клиента нет пустых «ответов» — это не наш случай
                ids = []
                while i < len(hist) and hist[i][1] == "user":
                    ids.append(hist[i][0])
                    i += 1
                out.append((uid, ids))
        return out

    def convs_unanswered(self, now: datetime, older_than: timedelta, window: timedelta) -> list[str]:
        """Есть необработанные сообщения клиента старше older_than, бот не на паузе и не в ручном режиме."""
        with self.engine.begin() as c:
            pending = select(messages.c.user_id).where(
                messages.c.role == "user", messages.c.processed.is_(False),
                messages.c.created_at <= now - older_than, messages.c.created_at >= now - window).distinct()
            rows = c.execute(select(conversations.c.user_id).where(
                conversations.c.manual_mode.is_(False), conversations.c.opted_out.is_(False),
                (conversations.c.paused_until.is_(None)) | (conversations.c.paused_until <= now),
                conversations.c.user_id.in_(pending))).all()
            return [r[0] for r in rows]

    def convs_to_reconcile(self, now: datetime, since: timedelta, window: timedelta) -> list[str]:
        """Диалоги, где последним писал не клиент, но недавно (клиент мог написать, а вебхук не дошёл)."""
        with self.engine.begin() as c:
            rows = c.execute(select(conversations.c.user_id).where(
                conversations.c.manual_mode.is_(False),
                conversations.c.opted_out.is_(False),
                conversations.c.last_user_at.is_not(None),
                conversations.c.last_user_at >= now - window,
            )).all()
            out = []
            for (uid,) in rows:
                last = c.execute(select(messages.c.role, messages.c.created_at).where(messages.c.user_id == uid)
                                 .order_by(messages.c.id.desc()).limit(1)).first()
                if last and last[0] != "user" and last[1] >= now - since:
                    out.append(uid)
            return out

    def daily_stats(self, now: datetime, since: timedelta) -> dict:
        """Сводка за период для отчёта владельцу; ключи диалогов Шымкента начинаются с «shymkent:»."""
        start = now - since
        out = {"astana": {"clients": 0, "messages": 0, "bot": 0, "manager": 0}, "shymkent": None,
               "unanswered": []}
        with self.engine.begin() as c:
            rows = c.execute(select(messages.c.user_id, messages.c.role, messages.c.content)
                             .where(messages.c.created_at >= start)).all()
            branches: dict[str, dict] = {}
            clients: dict[str, set] = {}
            for uid, role, content in rows:
                if uid.startswith("web-test:"):
                    continue
                b = uid.split(":", 1)[0] if ":" in uid else "astana"
                d = branches.setdefault(b, {"clients": 0, "messages": 0, "bot": 0, "manager": 0})
                text = (content or "").strip()
                if role == "user":
                    d["messages"] += 1
                    clients.setdefault(b, set()).add(uid)
                elif role == "assistant" and text:
                    d["bot"] += 1
                elif role == "manager" and not _is_noise(text) and not text.startswith("[автоответ]"):
                    d["manager"] += 1
            for b, d in branches.items():
                d["clients"] = len(clients.get(b, ()))
            out.update(branches)
            out["total_clients"] = sum(len(v) for v in clients.values())
            # кто сейчас без ответа: последнее содержательное сообщение — от клиента, старше 10 минут
            convs = c.execute(select(conversations.c.user_id).where(
                conversations.c.manual_mode.is_(False), conversations.c.last_user_at >= start)).all()
            for (uid,) in convs:
                if uid.startswith("web-test:"):
                    continue
                hist = c.execute(select(messages.c.role, messages.c.content, messages.c.created_at)
                                 .where(messages.c.user_id == uid).order_by(messages.c.id.desc()).limit(8)).all()
                hist = [h for h in hist if not (h[0] == "manager" and _is_noise(h[1]))]
                if hist and hist[0][0] == "user" and hist[0][2] <= now - timedelta(minutes=10):
                    out["unanswered"].append((uid, (hist[0][1] or "")[:60], hist[0][2]))
        out["answered_clients"] = max(0, out["total_clients"] - len(out["unanswered"]))
        return out

    def stats(self) -> dict:
        with self.engine.begin() as c:
            return {
                "conversations": c.execute(select(func.count()).select_from(conversations)).scalar(),
                "messages": c.execute(select(func.count()).select_from(messages)).scalar(),
            }
