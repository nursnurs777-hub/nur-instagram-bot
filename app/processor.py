"""Оркестрация: входящие → склейка (debounce) → Claude → отправка; пауза при ответе менеджера; планировщик."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dataclasses import dataclass, field

from .agent import IncomingImage, SalesAgent
from .branches import Branch, primary_from_settings
from .config import Settings
from .db import Store, utcnow
from .comments import COMMENT_SYSTEM, CommentEvent, classify, public_reply
from .instagram import Event, InstagramClient
from .media import describe, shrink
from .sheets import CatalogProvider

log = logging.getLogger(__name__)

# Instagram: получателя нет или он недоступен — повтор не поможет
_GONE_MARKERS = ('"error_subcode":1545137', '"error_subcode":1545041', '"error_subcode":2534014',
                 "requested resource does not exist", "isn't available", "is not available")


def _is_auth_error(e: Exception) -> bool:
    """Токен отклонён: Instagram 401 / OAuth code 190, или ключ ИИ недействителен (401)."""
    t = str(e).replace(" ", "")
    if "InstagramAPI401" in t or '"code":190' in t:
        return True
    return type(e).__name__ == "AuthenticationError" or getattr(e, "status_code", None) == 401


def _fp(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()[:16]


# После замены токена сообщения старше этого не отправляем автоматически — на них отвечает менеджер
AUTH_RESUME_MAX_AGE = timedelta(hours=float(os.environ.get("AUTH_RESUME_MAX_AGE_HOURS", "3")))


GONE_NOTE = "[служебно: Instagram не доставил ответ — клиент недоступен (удалил аккаунт, заблокировал или удалил чат)]"


def _recipient_gone(e: Exception) -> bool:
    t = str(e)
    return "Instagram API 400" in t and any(m in t for m in _GONE_MARKERS)


def _fallback_already_sent(history: list[dict]) -> bool:
    """После последнего нормального ответа магазина клиенту уже ушло «Извините…»."""
    from .db import FALLBACK_PREFIX
    for m in reversed(history or []):
        if m.get("role") == "user":
            continue
        content = m.get("content") or ""
        if m.get("role") == "assistant" and content.startswith(FALLBACK_PREFIX):
            return True
        if m.get("role") in ("assistant", "manager") and content.strip() and not content.startswith("[вложение"):
            return False
    return False


def fallback_text(b) -> str:
    """b — Branch (или Settings, для совместимости)."""
    base = "Извините, сейчас не получается ответить автоматически."
    wa = getattr(b, "whatsapp", None) or getattr(b, "store_whatsapp", "")
    if wa:
        return f"{base} Напишите, пожалуйста, менеджеру в WhatsApp: {wa}"
    return f"{base} Менеджер ответит вам здесь в ближайшее время."


def _parse_ig_time(value: str):
    """'2026-11-09T14:53:20+0000' → наивное UTC."""
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except (TypeError, ValueError):
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass
class BranchRuntime:
    """Всё, что нужно для ответа в Instagram конкретного филиала."""
    branch: Branch
    ig: InstagramClient
    agent: SalesAgent
    catalogs: CatalogProvider
    account_ids: set[str] = field(default_factory=set)  # ID аккаунта в вебхуках (из настроек или от Instagram)

    def __post_init__(self):
        if self.branch.account_id:
            self.account_ids.add(self.branch.account_id)

    async def resolve_account_ids(self) -> None:
        """Спрашивает у Instagram ID аккаунта по маркеру (на случай, если в настройках его нет или он другой)."""
        me = getattr(self.ig, "me", None)
        if not self.branch.active or me is None:
            return
        try:
            info = await me()
        except Exception as e:
            log.warning("Филиал %s: не удалось проверить маркер Instagram: %s", self.branch.key, e)
            return
        ids = {str(info.get(k)) for k in ("user_id", "id") if info.get(k)}
        self.account_ids |= ids
        if not self.branch.instagram and info.get("username"):
            self.branch.instagram = "@" + info["username"]
        log.info("Филиал %s (%s): Instagram @%s, ID %s", self.branch.key, self.branch.city,
                 info.get("username", "?"), ", ".join(sorted(ids)))

OPT_OUT_RX = re.compile(
    r"(не\s+пиш|больше\s+не\s+пиш|не\s+надо\s+пис|отпиш|жазба|жазбаңыз|хабарласпа|"
    r"stop\s+(texting|messaging|writing)|don'?t\s+(text|message|write))", re.I)

ATTACHMENT_NOTES = {
    "image": "[клиент отправил фото]",
    "audio": "[клиент отправил голосовое сообщение — расшифровка недоступна; вежливо попроси написать текстом]",
    "video": "[клиент отправил видео — просмотр недоступен]",
    "share": "[клиент переслал публикацию]",
    "ig_reel": "[клиент переслал Reels]",
    "story_mention": "[клиент упомянул магазин в истории]",
    "file": "[клиент отправил файл]",
}


def _render_user_text(ev: Event) -> str:
    parts = []
    if ev.reply_to_story:
        parts.append("[ответ на историю магазина]")
    for a in ev.attachments:
        parts.append(ATTACHMENT_NOTES.get(a.type, f"[вложение: {a.type}]"))
    if ev.text:
        parts.append(ev.text)
    return " ".join(parts).strip()


# Вложения, которые может отправить живой менеджер (остальное — служебные карточки Instagram)
REAL_ATTACHMENTS = {"image", "video", "audio", "file", "share", "ig_reel", "reel", "story_mention", "animated_image"}


CLOSING_RX = re.compile(r"\b(спасибо|спс|рахмет|рақмет|ок|окей|понял|поняла|хорошо|ясно|не надо|не нужно|"
                        r"до свидания|сау бол|сау болыңыз|жақсы|түсінікті)\b", re.I)


class Processor:
    def __init__(self, settings: Settings, store: Store, ig: InstagramClient, agent: SalesAgent,
                 catalogs: CatalogProvider, runtimes: list[BranchRuntime] | None = None):
        self.s = settings
        self.store = store
        if not runtimes:
            branch = getattr(agent, "branch", None) or primary_from_settings(settings)
            runtimes = [BranchRuntime(branch, ig, agent, catalogs)]
        self.runtimes: dict[str, BranchRuntime] = {rt.branch.key: rt for rt in runtimes}
        self.primary = next((rt for rt in runtimes if rt.branch.primary), runtimes[0])
        self._unknown_accounts: set[str] = set()
        self._own_accounts: dict[str, bool] = {}  # key -> собеседник это наш же филиал
        self._reply_times: dict[str, list] = {}
        self._last_reconcile = None
        self.notifier = None  # TelegramNotifier, если задан TELEGRAM_BOT_TOKEN
        self._last_report_day = None
        self._followup_tried: dict[str, object] = {}
        self._recovered: dict[str, object] = {}  # key -> когда последний раз чинили диалог
        self._debounce: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # фото ждут обработки: (id сообщения в БД, ссылка Instagram). Ссылки живут только в памяти.
        self._pending_images: dict[str, list[tuple[int, str]]] = {}
        self._img_sem = asyncio.Semaphore(max(1, settings.image_concurrency))
        self._bg: set[asyncio.Task] = set()
        self._auth: dict[str, dict] = {}   # действующие блокировки после 401: scope -> запись
        self._auth_resumed: list[str] = []  # что разблокировано при старте (для уведомления)
        self._load_auth_blocks()

    # ------------------------------------------------------------------ защита от 401
    def _token_for(self, scope: str) -> str:
        if scope == "ai":
            return getattr(self.s, "anthropic_api_key", "") or ""
        rt = self.runtimes.get(scope.split(":", 1)[1])
        return rt.branch.access_token if rt else ""

    def _load_auth_blocks(self) -> None:
        """Блокировки из базы. Если токен с тех пор заменили — снимаем, старые сообщения не отправляем."""
        try:
            blocks = self.store.auth_blocks()
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось прочитать блокировки 401: %s", e)
            return
        for scope, b in blocks.items():
            if b["token_fp"] != _fp(self._token_for(scope)):
                skipped = self._skip_stale(scope)
                self.store.clear_auth_block(scope)
                self._auth_resumed.append(f"{self._scope_title(scope)}: токен заменён, автоответы возобновлены; "
                                          f"старых сообщений без ответа — {skipped} (ответьте вручную)")
                log.warning("Блокировка %s снята: токен заменён; пропущено старых сообщений: %d", scope, skipped)
            else:
                self._auth[scope] = b
                log.warning("Автоответы остановлены (%s) с %s: %s", scope, b["since"], b["reason"][:200])

    def _skip_stale(self, scope: str) -> int:
        """Сообщения, пришедшие во время блокировки и уже устаревшие, помечаем обработанными без ответа."""
        before = utcnow() - AUTH_RESUME_MAX_AGE
        ids = []
        for mid, key in self.store.unprocessed_before(before):
            if scope == "ai" or self.split_key(key)[0].branch.key == scope.split(":", 1)[1]:
                ids.append(mid)
        if ids:
            self.store.mark_processed(ids)
        return len(ids)

    def _scope_title(self, scope: str) -> str:
        if scope == "ai":
            return "ИИ (ключ Anthropic)"
        rt = self.runtimes.get(scope.split(":", 1)[1])
        return f"Instagram {rt.branch.city if rt else scope}"

    def auth_blocked(self, rt: "BranchRuntime") -> str | None:
        for scope in ("ai", f"ig:{rt.branch.key}"):
            if scope in self._auth:
                return scope
        return None

    async def _auth_fail(self, scope: str, e: Exception) -> None:
        """Первая ошибка 401: останавливаем автоотправку и обращения к ИИ, блокировку сохраняем в базе."""
        if scope in self._auth:
            return
        reason = str(e)[:500]
        rec = {"scope": scope, "reason": reason, "token_fp": _fp(self._token_for(scope)), "since": utcnow()}
        self._auth[scope] = rec
        try:
            await self._db(self.store.set_auth_block, scope, reason, rec["token_fp"])
        except Exception as ex:  # noqa: BLE001
            log.warning("Блокировку %s не удалось сохранить: %s", scope, ex)
        what = ("ключ ИИ (ANTHROPIC_API_KEY)" if scope == "ai" else
                f"токен Instagram ({'IG_ACCESS_TOKEN' if self.runtimes[scope[3:]].branch.primary else 'IG_ACCESS_TOKEN_' + scope[3:].upper()})")
        log.error("Ошибка 401 (%s): автоответы остановлены до замены токена. %s", scope, reason[:200])
        if self.notifier:
            self.notifier.notify(f"⛔ {self._scope_title(scope)}: ошибка 401 — {what} отклонён.\n"
                                 "Автоответы, фото, комментарии и повторные касания остановлены, баланс ИИ не "
                                 "тратится. Сообщения клиентов сохраняются.\nЗамените токен в настройках Render — "
                                 "после перезапуска бот продолжит, старые сообщения автоматически не отправит.",
                                 dedupe=False)

    async def _check_auth(self, rt: "BranchRuntime", e: Exception, ai: bool = False) -> bool:
        if _is_auth_error(e):
            await self._auth_fail("ai" if ai else f"ig:{rt.branch.key}", e)
            return True
        return False

    # основной филиал — для совместимости со старым кодом и тестами
    @property
    def ig(self):
        return self.primary.ig

    @ig.setter
    def ig(self, value):
        self.primary.ig = value

    @property
    def agent(self):
        return self.primary.agent

    @agent.setter
    def agent(self, value):
        self.primary.agent = value

    @property
    def catalogs(self):
        return self.primary.catalogs

    # ------------------------------------------------------------------ филиалы
    async def resolve_accounts(self) -> None:
        for rt in self.runtimes.values():
            await rt.resolve_account_ids()
        for rt in self.runtimes.values():  # Instagram филиала мог стать известен только сейчас
            if hasattr(rt.agent, "rebuild_prompt"):
                rt.agent.rebuild_prompt()

    def _match(self, account_id: str) -> BranchRuntime | None:
        return next((rt for rt in self.runtimes.values() if account_id in rt.account_ids), None)

    async def runtime_for_account(self, account_id: str) -> BranchRuntime:
        rt = self._match(account_id)
        if rt is None and account_id and any(r.branch.active and not r.account_ids for r in self.runtimes.values()):
            await self.resolve_accounts()  # маркер добавили, а ID ещё не знаем — спросим у Instagram
            rt = self._match(account_id)
        if rt is None:
            if len(self.runtimes) > 1 and account_id not in self._unknown_accounts:
                self._unknown_accounts.add(account_id)
                log.warning("Сообщение для аккаунта %s, который не привязан ни к одному филиалу — отвечаем как "
                            "основной филиал (%s). Проверьте маркеры IG_ACCESS_TOKEN_*.", account_id,
                            self.primary.branch.city)
            rt = self.primary
        return rt

    def split_key(self, key: str) -> tuple[BranchRuntime, str]:
        """Ключ диалога → (филиал, IGSID клиента)."""
        prefix, sep, rest = key.partition(":")
        if sep and prefix in self.runtimes and not self.runtimes[prefix].branch.primary:
            return self.runtimes[prefix], rest
        return self.primary, key

    # ------------------------------------------------------------------ утилиты
    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    def _lock(self, user_id: str) -> asyncio.Lock:
        return self._locks.setdefault(user_id, asyncio.Lock())

    async def _db(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    # ------------------------------------------------------------------ вход
    async def handle_event(self, ev: Event) -> None:
        rt = await self.runtime_for_account(ev.account_id)
        if ev.user_id in rt.account_ids or (self.s.ig_account_id and ev.user_id == self.s.ig_account_id):
            return
        if ev.user_id in self.s.ignore_user_ids:
            return
        key = rt.branch.conv_key(ev.user_id)
        if await self._is_own_account(rt, ev.user_id, key):
            return
        log.info("[%s] %s от %s", rt.branch.key, "ответ с аккаунта" if ev.kind == "echo" else "сообщение", ev.user_id)
        if ev.kind == "echo":
            await self._handle_echo(ev, key)
        else:
            await self._handle_incoming(ev, key)

    def _own_handles(self) -> set[str]:
        return {(r.branch.instagram or "").lstrip("@").lower() for r in self.runtimes.values()} - {""}

    async def _is_own_account(self, rt: "BranchRuntime", user_id: str, key: str) -> bool:
        """Собеседник — Instagram другого нашего филиала? Тогда молчим, иначе боты зациклятся."""
        if key in self._own_accounts:
            return self._own_accounts[key]
        fn = getattr(rt.ig, "username", None)
        name = None
        if fn is not None:
            try:
                name = await asyncio.wait_for(fn(user_id), 6)
            except Exception:
                name = None
        own = bool(name) and name.lower() in self._own_handles()
        if name is not None or own:
            self._own_accounts[key] = own
        if own:
            log.warning("[%s] %s — это наш же аккаунт @%s, не отвечаем", rt.branch.key, user_id, name)
        return own

    def _loop_guard(self, key: str) -> bool:
        """True, если боту пора остановиться: слишком много ответов одному собеседнику за 10 минут."""
        now = utcnow()
        times = [t for t in self._reply_times.get(key, []) if (now - t).total_seconds() < 600]
        self._reply_times[key] = times
        return len(times) >= self.s.loop_guard_replies

    async def _handle_incoming(self, ev: Event, key: str | None = None) -> None:
        key = key or ev.user_id
        if self.s.allowed_user_ids and ev.user_id not in self.s.allowed_user_ids:
            log.info("Пропуск %s: не в ALLOWED_USER_IDS", key)
            return
        text = _render_user_text(ev)
        if not text:
            return
        await self._db(self.store.get_conv, key)
        added = await self._db(self.store.add_message, key, "user", text, ev.mid, False)
        if not added:
            return  # повтор вебхука
        now = utcnow()
        fields = {"last_user_at": now, "followup_sent": False}
        if OPT_OUT_RX.search(ev.text or ""):
            fields["opted_out"] = True
        await self._db(self.store.update_conv, key, **fields)
        imgs = [a.url for a in ev.attachments if a.type == "image" and a.url]
        if imgs:
            queue = self._pending_images.setdefault(key, [])
            for url in imgs:
                if len(queue) < self.s.max_images_per_message:
                    queue.append((added, url))
        self._schedule(key)

    def _schedule(self, user_id: str, delay: float | None = None) -> None:
        old = self._debounce.get(user_id)
        if old and not old.done():
            old.cancel()

        async def later():
            try:
                await asyncio.sleep(self.s.debounce_seconds if delay is None else delay)
            except asyncio.CancelledError:
                return
            await self.process_user(user_id)

        self._debounce[user_id] = self._spawn(later())

    async def _carry_comment_context(self, mid: str, key: str) -> None:
        """Ответ на комментарий ушёл в директ: у директа может быть свой ID — переносим туда комментарий и ответ."""
        owner = await self._db(self.store.message_owner_by_mid, mid)
        if owner and owner != key:
            if await self._db(self.store.copy_comment_context, owner, key, mid):
                log.info("Контекст комментария перенесён в переписку %s", key)

    async def handle_comment(self, ev: "CommentEvent") -> None:
        if not self.s.comments_enabled or not self.s.bot_enabled:
            return
        rt = await self.runtime_for_account(ev.account_id)
        if ev.from_id in rt.account_ids or (ev.username or "").lower() in self._own_handles():
            return  # наш же ответ или комментарий другого нашего аккаунта
        if self.s.allowed_user_ids and ev.from_id not in self.s.allowed_user_ids:
            return
        mid = f"c:{ev.comment_id}"
        if await self._db(self.store.has_mid, mid):
            return
        kind = classify(ev.text)
        key = rt.branch.conv_key(ev.from_id)
        log.info("[%s] комментарий @%s (%s): %s", rt.branch.key, ev.username, kind, ev.text[:80])
        if kind == "skip":
            return
        await self._db(self.store.get_conv, key)
        caption = ""
        if kind == "answer":
            try:
                caption = await rt.ig.media_caption(ev.media_id)
            except Exception:
                caption = ""
        note = f"[комментарий под публикацией] {ev.text}"
        if caption:
            note += f"\n[подпись к этой публикации: «{caption[:400]}»]"
        if not await self._db(self.store.add_message, key, "user", note, mid, True):
            return
        if self.auth_blocked(rt):
            log.info("[%s] комментарий не обрабатываем: остановлено после ошибки 401", rt.branch.key)
            return
        if kind == "negative":
            log.warning("Негативный комментарий @%s (%s): %s", ev.username, rt.branch.city, ev.text[:200])
            return
        async with self._lock(key):
            try:
                conv = await self._db(self.store.get_conv, key)
                history = await self._db(self.store.history, key, self.s.history_limit)
                catalog = await rt.catalogs.get()
                result = await rt.agent.reply(history, conv["state"], catalog, None, extra_system=COMMENT_SYSTEM)
                text = (result.text or "").strip()
            except Exception as e:
                if await self._check_auth(rt, e, ai=True):
                    return
                log.exception("Ошибка генерации ответа на комментарий %s", ev.comment_id)
                return
            if not text:
                return
            try:
                dm_mid = await rt.ig.private_reply(ev.comment_id, text)
            except Exception as e:
                if await self._check_auth(rt, e):
                    return
                log.warning("Не удалось ответить в директ на комментарий @%s: %s", ev.username, e)
                return
            await self._db(self.store.add_message, key, "assistant", text, dm_mid, True)
            await self._db(self.store.update_conv, key, state=result.state, last_bot_at=utcnow())
            try:
                await rt.ig.reply_to_comment(ev.comment_id, public_reply(ev.text))
            except Exception as e:
                await self._check_auth(rt, e)
                log.warning("Не удалось ответить под комментарием @%s: %s", ev.username, e)
            log.info("[%s] ответили на комментарий @%s", rt.branch.key, ev.username)

    def _is_automation(self, ev: Event, conv: dict, received_at) -> bool:
        """Автоответ рекламы или ChatPlace: пришёл через секунды после клиента или совпадает с известным текстом."""
        text = (ev.text or "").strip().lower()
        if text and any(text.startswith(t) for t in self.s.automation_texts):
            return True
        last_user = conv.get("last_user_at")
        return bool(last_user) and 0 <= (received_at - last_user).total_seconds() <= self.s.automation_echo_seconds

    async def _handle_echo(self, ev: Event, key: str | None = None) -> None:
        key = key or ev.user_id
        received_at = utcnow()
        role = await self._db(self.store.message_role_by_mid, ev.mid)
        if role in ("assistant", "manager"):
            await self._carry_comment_context(ev.mid, key)
            return
        # Echo может прийти раньше, чем мы сохранили mid своего ответа — даём боту фору
        await asyncio.sleep(self.s.echo_grace_seconds)
        role = await self._db(self.store.message_role_by_mid, ev.mid)
        if role in ("assistant", "manager"):
            return
        now = utcnow()
        conv = await self._db(self.store.get_conv, key)
        # Пустое исходящее без текста и обычных вложений — служебная карточка Instagram
        # («Благодарим за ваш отзыв» после рекламы), а не ответ менеджера
        if not (ev.text or "").strip() and not any(a.type in REAL_ATTACHMENTS for a in ev.attachments):
            log.info("Служебное пустое сообщение в диалоге %s — пропускаем", key)
            return
        known = any((ev.text or "").strip().lower().startswith(t) for t in self.s.automation_texts)
        if not known and self._is_automation(ev, conv, received_at):
            # Быстрый незнакомый автоответ: без паузы, вопрос клиента бот всё равно обработает
            await self._db(self.store.add_message, key, "manager",
                           "[автоответ] " + (_render_user_text(ev) or "[вложение]"), ev.mid)
            log.info("Быстрый автоответ в диалоге %s — бот не встаёт на паузу", key)
            return
        if known:
            # Автоответ уже ответил на вопрос клиента: в историю, но без паузы — следующее сообщение клиента
            # бот подхватит сразу
            await self._db(self.store.add_message, key, "manager",
                           "[автоответ] " + (_render_user_text(ev) or "[вложение]"), ev.mid)
            await self._db(self.store.mark_all_processed_before, key, now)
            t = self._debounce.get(key)
            if t and not t.done():
                t.cancel()
            log.info("Автоответ в диалоге %s — бот не встаёт на паузу", key)
            return
        await self._db(self.store.add_message, key, "manager", _render_user_text(ev) or "[вложение]", ev.mid)
        # всё, что клиент написал до ответа менеджера, считаем обработанным менеджером
        await self._db(self.store.mark_all_processed_before, key, now)
        await self._db(self.store.update_conv, key,
                       paused_until=now + timedelta(minutes=self.s.manager_pause_minutes),
                       last_manager_at=now, followup_sent=True)
        t = self._debounce.get(key)
        if t and not t.done():
            t.cancel()
        self._pending_images.pop(key, None)
        log.info("Менеджер ответил %s — бот на паузе %s мин", key, self.s.manager_pause_minutes)

    # ------------------------------------------------------------------ обработка
    def _blocked(self, conv: dict) -> str | None:
        if not self.s.bot_enabled:
            return "bot disabled"
        if conv["manual_mode"]:
            return "manual mode"
        if conv["paused_until"] and conv["paused_until"] > utcnow():
            return "manager pause"
        return None

    async def _pull_missed(self, rt: BranchRuntime, key: str, uid: str) -> int:
        """Перед ответом сверяемся с Instagram: клиент часто пишет несколько сообщений подряд, а вебхук
        (особенно в переписках с рекламы) приходит не на каждое. Без этого бот не видит «16 Pro Max 1 ТБ»,
        отвечает «Чем могу помочь?» и переспрашивает то, что клиент уже написал.
        Дописываем только сообщения клиента после последнего ответа магазина — так порядок истории не ломается."""
        fn = getattr(rt.ig, "recent_messages", None)
        if fn is None:
            return 0
        try:
            msgs = await asyncio.wait_for(fn(uid, 10), 8)
        except Exception as e:
            await self._check_auth(rt, e)
            log.info("Не удалось сверить переписку %s с Instagram перед ответом: %s", key, e)
            return 0
        tail = []
        for m in msgs:  # новые первыми; на первом сообщении магазина останавливаемся
            if m.get("from_id") != uid:
                break
            tail.append(m)
        added = 0
        for m in reversed(tail):
            if not m.get("id") or not (m.get("text") or "").strip():
                continue
            if await self._db(self.store.has_mid, m["id"]):
                continue
            row = await self._db(self.store.add_message, key, "user", m["text"], m["id"], False,
                                 _parse_ig_time(m.get("created_time") or "") or utcnow())
            if row:
                added += 1
                log.warning("Пропущенное сообщение от %s найдено через API перед ответом", key)
        return added

    async def process_user(self, user_id: str, followup: bool = False) -> None:
        if user_id.startswith("web-test:"):
            return  # тестовые диалоги со страницы /test в Instagram не отправляются
        rt, igsid = self.split_key(user_id)
        async with self._lock(user_id):
            conv = await self._db(self.store.get_conv, user_id)
            reason = self._blocked(conv)
            if reason:
                log.info("Не отвечаем %s: %s", user_id, reason)
                return
            if self.auth_blocked(rt):
                return  # ошибка 401: ждём замены токена, сообщения остаются в очереди
            if not followup:
                await self._pull_missed(rt, user_id, igsid)
                if self.auth_blocked(rt):
                    return
            pending = await self._db(self.store.unprocessed, user_id)
            if not pending and not followup:
                return
            images = await self._prepare_images(user_id)  # до чтения истории: описания фото попадут в неё
            history = await self._db(self.store.history, user_id, self.s.history_limit)

            extra_system = extra_note = None
            if followup:
                extra_system = (
                    "СЛУЖЕБНО: клиент перестал отвечать. Напиши ОДНО короткое сообщение (1–2 предложения) на языке "
                    "клиента, чтобы вернуть его к покупке (раздел 19). Напомни, что именно он хотел (модель, сумма "
                    "Trade-in, доплата, рассрочка), и дай понятную пользу: например, что старый телефон уменьшит "
                    "цену, что рассрочка Kaspi 0-0-24 — небольшой платёж в месяц, что можно забронировать. Закончи "
                    "одним лёгким вопросом, на который просто ответить. Если клиент спросил про оценку и не прислал "
                    "данные — попроси модель, память и процент аккумулятора и пообещай сразу назвать сумму. "
                    "Только факты из разговора и инструментов: не придумывай скидки, акции и «осталось мало». "
                    "Без ссылок. Без нового приветствия, если вы уже общались сегодня.")
                extra_note = "[служебное событие: клиент не ответил — это единственное напоминание]"

            if self._loop_guard(user_id):
                log.warning("Зацикливание с %s: %d ответов за 10 мин — пауза 30 мин", user_id,
                            len(self._reply_times[user_id]))
                # сообщения не помечаем обработанными: после паузы бот ответит на них сам
                await self._db(self.store.update_conv, user_id, paused_until=utcnow() + timedelta(minutes=30))
                self._reply_times[user_id] = []
                return

            await rt.ig.typing(igsid, True)
            try:
                catalog = await rt.catalogs.get()
                result = await rt.agent.reply(history, conv["state"], catalog, images,
                                                extra_system=extra_system, extra_user_note=extra_note)
                text = result.text
                new_state = result.state
                media = getattr(result, "media", None) or []
            except Exception as e:
                if await self._check_auth(rt, e, ai=True):
                    return  # ключ ИИ отклонён — дальше не пытаемся, сообщения остаются в очереди
                log.exception("Ошибка генерации ответа для %s", user_id)
                text, new_state = ("" if followup else fallback_text(rt.branch)), conv["state"]
                media = []
                if text and _fallback_already_sent(history):
                    # «Извините…» клиент уже получил — второй раз не шлём; сообщения оставляем
                    # необработанными, чтобы бот ответил по сути, когда ИИ снова заработает
                    log.info("«Извините» для %s уже отправлено — повторно не шлём", user_id)
                    return

            if not text:
                await self._db(self.store.mark_processed, [m["id"] for m in pending])
                return

            # пока модель думала, мог ответить менеджер или клиент дописать
            conv = await self._db(self.store.get_conv, user_id)
            if self._blocked(conv):
                log.info("Ответ для %s отменён: вмешался менеджер", user_id)
                return
            if not followup:
                newer = await self._db(self.store.unprocessed, user_id)
                if len(newer) > len(pending):
                    log.info("Клиент %s дописал — перегенерируем", user_id)
                    self._schedule(user_id, 0.5)
                    return

            try:
                mids = await rt.ig.send_text(igsid, text)
            except Exception as e:
                if _recipient_gone(e):
                    # аккаунт удалён/деактивирован, клиент заблокировал магазин или удалил переписку —
                    # повторять бессмысленно: закрываем сообщения, напоминаний не будет
                    log.warning("Клиент %s недоступен в Instagram (удалил аккаунт, заблокировал магазин "
                                "или удалил переписку) — бот больше не пытается ему писать", user_id)
                    now = utcnow()
                    await self._db(self.store.mark_processed, [m["id"] for m in pending])
                    # служебная отметка в переписке: проверка пропусков больше не считает диалог неотвеченным
                    await self._db(self.store.add_message, user_id, "manager", GONE_NOTE, None, True, now)
                    await self._db(self.store.update_conv, user_id, last_bot_at=now, followup_sent=True)
                    return
                if await self._check_auth(rt, e):
                    return  # токен Instagram отклонён — сообщения остаются необработанными
                log.exception("Не удалось отправить сообщение %s", user_id)
                return
            now = utcnow()
            self._reply_times.setdefault(user_id, []).append(now)
            for i, mid in enumerate(mids or [None]):
                await self._db(self.store.add_message, user_id, "assistant", text if i == 0 else "", mid, True, now)
            await self._send_media(rt, igsid, user_id, media)
            await self._db(self.store.mark_processed, [m["id"] for m in pending])
            fields = {"state": new_state, "last_bot_at": now}
            if followup:
                fields["followup_sent"] = True
            await self._db(self.store.update_conv, user_id, **fields)

    async def _send_media(self, rt: BranchRuntime, igsid: str, key: str, media: list[dict]) -> None:
        """Фото б/у после текста. message_id сохраняем, чтобы echo не приняли за ответ менеджера."""
        for m in media:
            sent = 0
            for url in m.get("urls", [])[:4]:
                try:
                    mid = await rt.ig.send_image(igsid, url)
                except Exception as e:
                    if await self._check_auth(rt, e):
                        return
                    log.warning("[%s] Не удалось отправить фото %s: %s", rt.branch.key, url, e)
                    continue
                note = f"[бот отправил клиенту фото: {m.get('label', '')}]" if sent == 0 else ""
                await self._db(self.store.add_message, key, "assistant", note, mid, True)
                sent += 1
            log.info("[%s] Отправлено фото %s/%s: %s", rt.branch.key, sent, len(m.get("urls", [])), m.get("label"))

    # ------------------------------------------------------------------ фото
    async def _prepare_images(self, user_id: str) -> list[IncomingImage]:
        """Скачивает фото в память, уменьшает, описывает текстом и сохраняет в БД только текст.

        Возвращает уменьшенные картинки для текущего ответа; после ответа они просто выбрасываются.
        """
        out: list[IncomingImage] = []
        rt, _ = self.split_key(user_id)
        for msg_id, url in self._pending_images.pop(user_id, []):
            async with self._img_sem:  # не больше N фото одновременно на весь сервер
                note = await self._process_one_image(url, out, rt)
            await self._db(self._replace_photo_note, msg_id, note)
        return out

    async def _process_one_image(self, url: str, out: list[IncomingImage], rt: BranchRuntime | None = None) -> str:
        rt = rt or self.primary
        got = await rt.ig.download(url, max_bytes=self.s.max_image_mb * 1024 * 1024)
        if not got:
            return "[фото: не удалось загрузить или файл слишком большой]"
        small = await asyncio.to_thread(shrink, got[0])
        del got  # исходный файл больше не нужен
        if not small:
            return "[фото: файл не распознан как изображение]"
        out.append(IncomingImage(*small))
        text = await describe(rt.agent.client, self.s.vision_model, small[0], small[1])
        return f"[фото: {text}]" if text else "[клиент отправил фото — описание недоступно]"

    def _replace_photo_note(self, msg_id: int, note: str) -> None:
        rows = [m for m in self.store.history_by_ids([msg_id])]
        if not rows:
            return
        content = rows[0]["content"]
        placeholder = ATTACHMENT_NOTES["image"]
        content = content.replace(placeholder, note, 1) if placeholder in content else f"{note} {content}"
        self.store.update_message_content(msg_id, content)

    def _may_recover(self, key: str, now) -> bool:
        """Один диалог чиним не чаще раза в час — чтобы при сбое ИИ не слать «Извините…» по кругу."""
        last = self._recovered.get(key)
        if last and (now - last).total_seconds() < 3600:
            return False
        self._recovered[key] = now
        return True

    async def recover_unanswered(self, now) -> int:
        """Сообщение клиента лежит необработанным дольше 3 минут (бот не на паузе) — отвечаем."""
        keys = await self._db(self.store.convs_unanswered, now, timedelta(minutes=3),
                              timedelta(hours=self.s.window_hours))
        n = 0
        for key in keys:
            t = self._debounce.get(key)
            if (t and not t.done()) or self._lock(key).locked() or self.auth_blocked(self.split_key(key)[0]):
                continue
            if not self._may_recover(key, now):
                continue
            log.warning("Неотвеченное сообщение в диалоге %s (висело без ответа) — отвечаем", key)
            self._spawn(self.process_user(key))
            n += 1
        return n

    async def recover_stuck(self, now) -> int:
        """Клиент написал, а бот промолчал из-за служебной карточки, принятой за менеджера, — отвечаем."""
        stuck = await self._db(self.store.convs_stuck, now, timedelta(hours=self.s.window_hours))
        stuck = [(k, ids) for k, ids in stuck if self._may_recover(k, now)]
        for key, ids in stuck:
            await self._db(self.store.mark_unprocessed, ids)
            await self._db(self.store.update_conv, key, paused_until=None)
            log.warning("Неотвеченное сообщение в диалоге %s — отвечаем", key)
            self._spawn(self.process_user(key))
        return len(stuck)

    async def _maybe_daily_report(self, now) -> None:
        """Каждый день в 9:00 по местному времени — сводка за сутки в Телеграм."""
        if not self.notifier or not self.notifier.chat_ids:
            return
        local = datetime.now(ZoneInfo(self.s.timezone))
        if local.hour != self.s.report_hour or self._last_report_day == local.date():
            return
        self._last_report_day = local.date()
        await self.send_report(now)

    async def send_report(self, now) -> None:
        st = await self._db(self.store.daily_stats, now, timedelta(hours=24))
        text = format_report(st, dict(self.notifier.counters), ZoneInfo(self.s.timezone), now)
        self.notifier.counters.clear()
        self.notifier.notify(text, dedupe=False, html=True)

    async def reconcile(self, now, since: timedelta) -> int:
        """Догружает сообщения клиентов, которые Instagram не прислал вебхуком, и отвечает на них."""
        keys = await self._db(self.store.convs_to_reconcile, now, since, timedelta(hours=self.s.window_hours))
        found = 0
        for key in keys[:40]:
            rt, uid = self.split_key(key)
            fn = getattr(rt.ig, "recent_messages", None)
            if fn is None or self.auth_blocked(rt):
                continue
            try:
                msgs = await fn(uid)
            except Exception as e:
                if await self._check_auth(rt, e):
                    continue
                log.warning("Не удалось проверить пропущенные сообщения %s: %s", key, e)
                continue
            last = await self._db(self.store.last_message, key)
            last_at = last["created_at"] if last else None
            new = []
            for m in msgs:
                if m["from_id"] != uid or not m["id"] or not m["text"].strip():
                    continue
                if await self._db(self.store.has_mid, m["id"]):
                    continue
                created = _parse_ig_time(m["created_time"])
                if created is None or (last_at and created <= last_at) or created < now - timedelta(hours=self.s.window_hours):
                    continue
                new.append((created, m))
            for created, m in sorted(new, key=lambda x: x[0]):
                log.warning("Пропущенное сообщение от %s найдено через API — отвечаем", key)
                await self._handle_incoming(Event(kind="message", user_id=uid, account_id="", mid=m["id"],
                                                  text=m["text"]), key)
                found += 1
        return found

    async def scan_new_conversations(self, now) -> int:
        """Смотрит последние переписки в Instagram: если клиент написал, а до бота это не дошло
        (в т.ч. совсем новый клиент с рекламы), — отвечаем."""
        found = 0
        for rt in self.runtimes.values():
            fn = getattr(rt.ig, "recent_conversations", None)
            if fn is None or self.auth_blocked(rt):  # без маркера Instagram список просто пустой
                continue
            try:
                convs = await fn(50)
            except Exception as e:
                if await self._check_auth(rt, e):
                    continue
                log.warning("[%s] Не удалось получить список переписок: %s", rt.branch.key, e)
                continue
            waiting = sum(1 for c in convs if c["messages"] and c["messages"][0]["from_id"] not in rt.account_ids)
            log.info("[%s] переписок в Instagram: %d, последним писал клиент: %d", rt.branch.key, len(convs), waiting)
            for conv in convs:
                msgs = conv["messages"]
                if not msgs:
                    continue
                client = next((p for p in conv["participants"] if p["id"] and p["id"] not in rt.account_ids
                               and (p.get("username") or "").lower() not in self._own_handles()), None)
                if not client:
                    continue
                uid = client["id"]
                newest = msgs[0]
                created = _parse_ig_time(newest["created_time"])
                # последнее сообщение — от клиента, не старше окна Meta и не совсем свежее (вебхук мог ещё не дойти)
                if (newest["from_id"] != uid or created is None or created < now - timedelta(hours=self.s.window_hours)
                        or created > now - timedelta(seconds=90)):
                    continue
                key = rt.branch.conv_key(uid)
                pending = []
                for m in msgs:  # новые первыми; берём сообщения клиента до первого ответа магазина
                    if m["from_id"] != uid:
                        break
                    if m["id"] and m["text"].strip() and not await self._db(self.store.has_mid, m["id"]):
                        pending.append(m)
                for m in reversed(pending):
                    log.warning("Пропущенное сообщение от %s найдено через API — отвечаем", key)
                    await self._handle_incoming(Event(kind="message", user_id=uid, account_id="", mid=m["id"],
                                                      text=m["text"]), key)
                    found += 1
        return found

    # ------------------------------------------------------------------ планировщик
    async def scheduler(self) -> None:
        fails = 0
        while True:
            try:
                await self.tick()
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                # единичный сбой (например, база перезапускается на обслуживании) — тихо повторяем через минуту;
                # тревога в Телеграм — если не проходит 3 раза подряд
                if fails >= 3:
                    log.exception("Ошибка планировщика (%d раз подряд)", fails)
                else:
                    log.warning("Сбой фоновой проверки, повтор через минуту: %s", str(e)[:300])
            await asyncio.sleep(60)

    async def tick(self) -> None:
        now = utcnow()
        if self.s.resume_after_pause:
            for uid in await self._db(self.store.convs_to_resume, now):
                await self._db(self.store.update_conv, uid, paused_until=None)
                log.info("Пауза менеджера для %s закончилась — отвечаем на ожидающие сообщения", uid)
                self._spawn(self.process_user(uid))
        await self._db(self.store.clear_expired_pauses, now)

        if self.s.reconcile_enabled and (self._last_reconcile is None or
                                         (now - self._last_reconcile).total_seconds() >= self.s.reconcile_every_minutes * 60):
            first = self._last_reconcile is None
            self._last_reconcile = now
            # при старте смотрим всё 23-часовое окно, дальше — последние 3 часа
            since = timedelta(hours=self.s.window_hours) if first else timedelta(hours=3)
            await self.recover_stuck(now)
            await self.recover_unanswered(now)
            await self.reconcile(now, since)
            await self.scan_new_conversations(now)

        await self._maybe_daily_report(now)

        if self.s.followup_enabled:
            local = datetime.now(ZoneInfo(self.s.timezone))
            # Ночью не пишем; кто «созрел» ночью, получает напоминание утром, если 23-часовое окно ещё открыто
            if self.s.followup_hour_start <= local.hour < self.s.followup_hour_end:
                uids = await self._db(self.store.convs_for_followup, now,
                                      timedelta(minutes=self.s.followup_after_minutes),
                                      timedelta(hours=self.s.window_hours), self.s.automation_texts)
                for uid in uids:
                    if self.auth_blocked(self.split_key(uid)[0]):
                        continue
                    tried = self._followup_tried.get(uid)
                    if tried and (now - tried).total_seconds() < 6 * 3600:
                        continue
                    hist = await self._db(self.store.history, uid, 8)
                    last_user = next((h for h in reversed(hist) if h["role"] == "user" and h["content"]), None)
                    last = next((h for h in reversed(hist) if h["content"]), None)
                    # клиент сам закрыл разговор («спасибо», «понял») и бот ничего не спросил — не будим
                    if (last_user and CLOSING_RX.search(last_user["content"]) and last and last["role"] == "assistant"
                            and "?" not in last["content"][-200:]):
                        await self._db(self.store.update_conv, uid, followup_sent=True)
                        continue
                    self._followup_tried[uid] = now
                    log.info("Повторное касание для %s", uid)
                    self._spawn(self.process_user(uid, followup=True))


BRANCH_NAMES = {"astana": "Астана", "shymkent": "Шымкент"}


def format_report(st: dict, c: dict, tz, now) -> str:
    """Ежедневный отчёт для Телеграма (HTML): короткие блоки, главное — жирным."""
    from html import escape

    def local(dt):
        return dt.replace(tzinfo=timezone.utc).astimezone(tz)

    end = local(now)
    start = end - timedelta(hours=24)
    un = st["unanswered"]
    out = [f"📊 <b>Отчёт ИИ-бота</b>",
           f"<i>{start:%d.%m %H:%M} — {end:%d.%m %H:%M}</i>",
           "",
           f"👥 Написали: <b>{st['total_clients']}</b>  ·  ответили: <b>{st['answered_clients']}</b>"
           + (f"  ·  без ответа: <b>{len(un)}</b>" if un else "")]
    for key in ("astana", "shymkent"):
        d = st.get(key)
        if not d:
            continue
        out += ["", f"📍 <b>{BRANCH_NAMES[key]}</b>",
                f"клиентов {d['clients']}  ·  сообщений {d['messages']}",
                f"ответил бот {d['bot']}  ·  менеджер {d['manager']}"]
    out += ["", "🤖 <b>Работа бота</b>",
            f"напоминаний клиентам: {c.get('followups', 0)}",
            f"сам нашёл и ответил пропущенным: {c.get('recovered', 0)}",
            f"ответов на комментарии: {c.get('comments', 0)}"
            + (f"  ·  негативных: <b>{c['negative']}</b>" if c.get("negative") else "")]
    kinds = [("errors", "ИИ не смог ответить"), ("send_failed", "не отправилось в Instagram"),
             ("sfon", "склад SFON недоступен"), ("loops", "пауза из-за слишком частых ответов")]
    problems = [(label, c.get(k, 0)) for k, label in kinds if c.get(k)]
    out.append("")
    if problems:
        out.append(f"⚠️ <b>Сбои: {sum(n for _, n in problems)}</b>")
        out += [f"• {label}: {n}" for label, n in problems]
    else:
        out.append("✅ Сбоев не было")
    out.append("")
    if not un:
        out.append("✅ Клиентов без ответа нет")
    else:
        out.append(f"❗ <b>Без ответа: {len(un)}</b> — ответьте вручную")
        for uid, text, at in un[:10]:
            branch = BRANCH_NAMES.get(uid.split(":")[0], "Астана") if ":" in uid else "Астана"
            out.append(f"• {branch}, {local(at):%d.%m %H:%M} — «{escape(text)}»")
        if len(un) > 10:
            out.append(f"…и ещё {len(un) - 10}")
    return "\n".join(out)
