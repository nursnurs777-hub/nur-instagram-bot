"""Защита от ошибки 401: после первой ошибки автоотправка и обращения к ИИ останавливаются,
блокировка переживает перезапуск, после замены токена бот продолжает без устаревших сообщений."""
import asyncio
from dataclasses import replace
from datetime import timedelta

from app.config import Settings
from app.db import Store, utcnow
from app.processor import Processor
from tests.test_flow import FakeAgent, FakeCatalogs, FakeIG, msg, settle


class Notifier:
    def __init__(self):
        self.sent, self.chat_ids, self.counters = [], ["1"], {}

    def notify(self, text, dedupe=True, html=False):
        self.sent.append(text)


class IG401(FakeIG):
    def __init__(self):
        super().__init__()
        self.fail = True
        self.attempts = 0

    async def send_text(self, user_id, text):
        self.attempts += 1
        if self.fail:
            raise RuntimeError('Instagram API 400: {"error":{"message":"Error validating access token",'
                               '"type":"OAuthException","code":190}}')
        return await super().send_text(user_id, text)


class AuthenticationError(Exception):
    status_code = 401


def build(tmp_path, ig, agent, token="tok1", key="ai1"):
    s = replace(Settings(), database_url=f"sqlite:///{tmp_path}/t.db", debounce_seconds=0.05, echo_grace_seconds=0.05,
                allowed_user_ids=[], ig_account_id="BIZ", bot_enabled=True, automation_echo_seconds=0,
                automation_texts=[], reconcile_enabled=False, ig_access_token=token, anthropic_api_key=key)
    proc = Processor(s, Store(s.database_url), ig, agent, FakeCatalogs())
    proc.notifier = Notifier()
    return proc


def test_instagram_401_stops_sending_and_ai(tmp_path):
    async def go():
        ig, agent = IG401(), FakeAgent()
        proc = build(tmp_path, ig, agent)
        await proc.handle_event(msg("a", "привет"))
        await settle(proc)
        assert ig.attempts == 1 and len(agent.calls) == 1
        assert proc.auth_blocked(proc.primary) == "ig:" + proc.primary.branch.key
        assert any("401" in t for t in proc.notifier.sent)
        # новые сообщения сохраняются, но ИИ не вызывается и отправки нет
        await proc.handle_event(msg("b", "алло?"))
        await settle(proc)
        assert ig.attempts == 1 and len(agent.calls) == 1
        assert len(proc.store.unprocessed("U1")) == 2
        # проверка «неотвеченных» тоже не тратит ИИ
        assert await proc.recover_unanswered(utcnow() + timedelta(minutes=10)) == 0
        assert len(proc.notifier.sent) == 1
    asyncio.run(go())


def test_block_survives_restart_and_lifts_after_token_change(tmp_path):
    async def go():
        ig, agent = IG401(), FakeAgent()
        proc = build(tmp_path, ig, agent)
        await proc.handle_event(msg("a", "привет"))
        await settle(proc)
        # перезапуск с тем же токеном — блокировка на месте
        ig2, agent2 = IG401(), FakeAgent()
        proc2 = build(tmp_path, ig2, agent2)
        assert proc2.auth_blocked(proc2.primary)
        await proc2.handle_event(msg("b", "есть кто?"))
        await settle(proc2)
        assert ig2.attempts == 0 and agent2.calls == []
        # сообщение «a» устарело: делаем его старым
        with proc2.store.engine.begin() as c:
            from app.db import messages
            c.execute(messages.update().where(messages.c.mid == "a").values(created_at=utcnow() - timedelta(hours=5)))
        # перезапуск с новым токеном — блокировка снята, старое сообщение не отправляется, свежее — да
        ig3, agent3 = IG401(), FakeAgent()
        ig3.fail = False
        proc3 = build(tmp_path, ig3, agent3, token="tok2")
        assert not proc3.auth_blocked(proc3.primary) and proc3._auth_resumed
        assert [m["content"] for m in proc3.store.unprocessed("U1")] == ["есть кто?"]
        await proc3.process_user("U1")
        assert len(ig3.sent) == 1 and "привет" not in agent3.calls[0][-1]["content"]
        assert proc3.store.auth_blocks() == {}
    asyncio.run(go())


def test_ai_key_401_stops_ai_calls(tmp_path):
    async def go():
        class BadAgent(FakeAgent):
            async def reply(self, *a, **k):
                self.calls.append(a[0])
                raise AuthenticationError("invalid x-api-key")
        ig, agent = FakeIG(), BadAgent()
        proc = build(tmp_path, ig, agent)
        await proc.handle_event(msg("a", "привет"))
        await settle(proc)
        await proc.handle_event(msg("b", "алло"))
        await settle(proc)
        assert len(agent.calls) == 1 and ig.sent == []
        assert proc.auth_blocked(proc.primary) == "ai"
        proc2 = build(tmp_path, FakeIG(), FakeAgent(), key="ai2")
        assert not proc2.auth_blocked(proc2.primary)
    asyncio.run(go())


def test_other_errors_do_not_block(tmp_path):
    async def go():
        class IGFlaky(FakeIG):
            async def send_text(self, user_id, text):
                raise RuntimeError("Instagram API 500: temporary")
        proc = build(tmp_path, IGFlaky(), FakeAgent())
        await proc.handle_event(msg("a", "привет"))
        await settle(proc)
        assert not proc.auth_blocked(proc.primary) and proc.store.auth_blocks() == {}
    asyncio.run(go())
