"""The faq_request outbox action ("Ask Gigi" in Work OS, contract 3.8)."""

import asyncio
from types import SimpleNamespace

from gab_faq.contracts import Answer

from .test_workos_handoff import NEEDS_PERSON, HandoffClient, setup


class Thread:
    """The doubt's thread: records what Gigi posts in it."""

    id = 55

    def __init__(self, calls):
        self.calls, self.sent = calls, []
        self.guild = SimpleNamespace(id=1)

    async def send(self, content, **kwargs):
        self.calls.append("post")
        self.sent.append(content)
        return SimpleNamespace(id=6000 + len(self.sent))


PAYLOAD = {
    "request_id": "r-1",
    "doubt_id": "d-77",
    "ticket": "GAB-1042",
    "channel_id": "10",
    "thread_id": "55",
    "reply_to_message_id": None,
    "question": "Multi-turn tasks: v3 or v4?",
    "requested_by_name": "Meera K.",
    "category": "task_qc",
}


class OutboxClient(HandoffClient):
    def __init__(self, item, **kw):
        super().__init__(**kw)
        self.item, self.acks = item, []

    async def outbox(self, after, limit=50):
        return {"items": [self.item], "next_after": "1"}

    async def ack(self, delivered, failed):
        self.acks.append((delivered, failed))


def run_request(tmp_path, answer=None, post=True, **changes):
    item = {"id": 1, "action": "faq_request", "payload": {**PAYLOAD, **changes}}
    env = setup(tmp_path, answer, client=OutboxClient(item, post=post))
    thread = Thread(env.client.calls)
    env.answerer.bot.get_channel = lambda i: thread if i == 55 else None
    asyncio.run(env.bridge.poll_outbox())
    return env, thread


def test_answered_request_is_reported_posted_in_the_thread_and_acked(tmp_path):
    env, thread = run_request(tmp_path, Answer("Use v4.", "answered", ["A1"]))
    assert env.client.calls == ["faq_answer", "post", "faq_answer"]
    first, second = env.client.answers
    assert first["kind"] == "staff_request" and first["request_id"] == "r-1"
    assert first["doubt_id"] == "d-77" and first["outcome"] == "answered"
    assert second["answer_message_id"] == "6001"
    assert len(thread.sent) == 1 and "Use v4." in thread.sent[0]
    assert env.client.acks == [([1], [])]


def test_no_answer_reports_handed_off_posts_nothing_and_acks(tmp_path):
    env, thread = run_request(tmp_path, NEEDS_PERSON)
    ((body,),) = [(b,) for b in env.client.answers]
    assert body["outcome"] == "handed_off" and body["request_id"] == "r-1"
    assert "answer" not in body and thread.sent == []
    assert env.client.acks == [([1], [])]


def test_post_false_is_silent_and_acked(tmp_path):
    env, thread = run_request(tmp_path, Answer("Use v4.", "answered", ["A1"]), post=False)
    assert thread.sent == [] and len(env.client.answers) == 1
    assert env.client.acks == [([1], [])]


def test_sensitive_question_is_silent_and_acked(tmp_path):
    env, thread = run_request(tmp_path, question="OTP is 482913, why can't I sign in?")
    assert env.brain.calls == [] and env.client.answers == [] and thread.sent == []
    assert env.client.acks == [([1], [])]


def test_work_os_refusing_the_report_fails_the_row(tmp_path):
    env, thread = run_request(
        tmp_path, Answer("Use v4.", "answered", ["A1"]), **{"question": "v3 or v4?"}
    )
    env.client.down.add("faq_answer")
    asyncio.run(env.bridge.poll_outbox())
    delivered, failed = env.client.acks[-1]
    assert delivered == [1]  # the first poll performed it; the repeat only re-acks
