"""Assert a retry after a failed send reuses the prepared reply (GitHub issue #103).

Drives the real LINE WORKS, DingTalk and Feishu handlers through the Flask test client
with a stub orchestrator and stub senders. No network.

Run: PYTHONPATH=. python tests/check_send_retry.py
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from app.api.routes import bp
from app.channels.dingtalk.adapter import DingTalkAdapter
from app.channels.feishu.adapter import FeishuAdapter
from app.channels.lineworks.adapter import LineWorksAdapter
from app.config import Config
from app.core import async_runner
from app.core.idempotency import IdempotencyStore
from app.core.messages import user_message_for
from app.orchestration.base import OrchestrationResult
from app.orchestration.errors import FailureCode
from flask import Flask

SECRET = "bot-secret"
TOKEN = "verification-token"


class StubOrchestrator:
    """Counts turns and gives each one a different reply, or the outcome it was told to have."""

    def __init__(self, failure: FailureCode | None = None, raises: Exception | None = None):
        self.calls = 0
        self.failure = failure
        self.raises = raises

    async def invoke(self, request):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        if self.failure is not None:
            return OrchestrationResult(text=None, failure=self.failure)
        return OrchestrationResult(text=f"Reply from run {self.calls}.")


class StubSender:
    """Stands in for a platform client: fails the first `failures` sends, then records them."""

    def __init__(self, failures: int = 1, error_payload: bool = False):
        self.failures = failures
        self.error_payload = error_payload
        self.sent: list[str] = []
        self.bot_secret = SECRET

    def validate_config(self) -> bool:
        return True

    def _send(self, text: str) -> dict:
        if self.failures > 0:
            self.failures -= 1
            if self.error_payload:
                return {"code": 230001, "msg": "send failed"}
            raise ConnectionError("platform unreachable")
        self.sent.append(text)
        return {"code": 0}

    def send_message(self, target, content):
        return self._send(content["content"]["text"])

    def send_text(self, target, text):
        return self._send(text)

    def send_text_to_chat(self, chat_id, text):
        return self._send(text)


def build(
    sender: StubSender, orchestrator: StubOrchestrator | None = None
) -> tuple[Flask, StubOrchestrator]:
    """Create an app with the real routes, adapters and store around the stubs."""
    orchestrator = orchestrator or StubOrchestrator()
    app = Flask(__name__)
    app.extensions.update({
        "lw_client": sender,
        "dingtalk_client": sender,
        "feishu_client": sender,
        "lineworks_adapter": LineWorksAdapter(sender, Config.MAX_MESSAGE_LENGTH),
        "dingtalk_adapter": DingTalkAdapter(Config, Config.MAX_MESSAGE_LENGTH),
        "feishu_adapter": FeishuAdapter(TOKEN, Config.MAX_MESSAGE_LENGTH),
        "orchestrator": orchestrator,
        "orchestrator_timeout": 5,
        "idempotency": IdempotencyStore(),
    })
    app.register_blueprint(bp)
    return app, orchestrator


def post_lineworks(client, text="How much leave do I have?"):
    body = json.dumps({
        "type": "message",
        "source": {"userId": "user-1"},
        "content": {"type": "text", "text": text},
    }).encode()
    signature = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    return client.post(
        "/lineworks/callback", data=body, content_type="application/json",
        headers={"X-WORKS-Signature": signature},
    )


WEBHOOK = "https://oapi.dingtalk.com/robot/sendBySession?session="


def post_dingtalk(client, text="How much leave do I have?", session="test"):
    return client.post("/dingtalk/callback", json={
        "msgtype": "text",
        "msgId": f"msg-{text}",
        "text": {"content": text},
        "conversationId": "conversation-1",
        "conversationType": "1",
        "senderStaffId": "user-1",
        "senderId": "sender-1",
        "sessionWebhook": WEBHOOK + session,
    })


def post_feishu(client, text="How much leave do I have?"):
    return client.post("/feishu/callback", json={
        "header": {"event_type": "im.message.receive_v1", "token": TOKEN},
        "event": {
            "sender": {"sender_id": {"user_id": "user-1"}},
            "message": {
                "message_id": f"om-{text}",
                "message_type": "text",
                "chat_id": "chat-1",
                "chat_type": "p2p",
                "content": json.dumps({"text": text}),
            },
        },
    })


def check_retry(name: str, post, failed_status: int, error_payload: bool = False) -> None:
    """Two failed sends, then a good one: one turn, one delivered message, nothing kept."""
    sender = StubSender(failures=2, error_payload=error_payload)
    app, orchestrator = build(sender)
    client = app.test_client()

    assert post(client).status_code == failed_status, name
    assert orchestrator.calls == 1, name
    assert post(client).status_code == failed_status, name
    assert post(client).status_code == 200, name
    assert orchestrator.calls == 1, f"{name}: the retry ran the orchestrator again"
    assert sender.sent == ["Reply from run 1."], (name, sender.sent)

    # A redelivery after success is still a duplicate, and a new message is still a new turn.
    assert post(client).status_code == 200, name
    assert sender.sent == ["Reply from run 1."], (name, sender.sent)
    assert post(client, "And sick leave?").status_code == 200, name
    assert sender.sent == ["Reply from run 1.", "Reply from run 2."], (name, sender.sent)
    assert not app.extensions["idempotency"]._replies, f"{name}: a delivered reply was kept"


def check_timeouts(name: str, post, failed_status: int, error_payload: bool = False) -> None:
    """A typed timeout is resent without another run. A raised outer timeout saves nothing, so a retry runs."""
    timeout_text = user_message_for(FailureCode.TIMEOUT)

    sender = StubSender(failures=1, error_payload=error_payload)
    app, orchestrator = build(sender, StubOrchestrator(failure=FailureCode.TIMEOUT))
    client = app.test_client()
    assert post(client).status_code == failed_status, name
    assert post(client).status_code == 200, name
    assert orchestrator.calls == 1, f"{name}: the timed-out turn was run again"
    assert sender.sent == [timeout_text], (name, sender.sent)

    sender = StubSender(failures=0)
    app, orchestrator = build(sender, StubOrchestrator(raises=TimeoutError("outer timeout")))
    client = app.test_client()
    assert post(client).status_code == 200, name
    assert not app.extensions["idempotency"]._replies, f"{name}: a reply was saved for a turn with none"
    orchestrator.raises = None
    assert post(client).status_code == 200, name
    assert orchestrator.calls == 2, name
    assert sender.sent == [timeout_text, "Reply from run 2."], (name, sender.sent)


def check_failed_turn(name: str, post, failed_status: int, error_payload: bool = False) -> None:
    """A turn that failed without completing is not kept: the retry runs it again and answers."""
    sender = StubSender(failures=1, error_payload=error_payload)
    app, orchestrator = build(sender, StubOrchestrator(failure=FailureCode.RATE_LIMITED))
    client = app.test_client()
    assert post(client).status_code == failed_status, name
    assert not app.extensions["idempotency"]._replies, f"{name}: an error text was kept for the retry"
    orchestrator.failure = None
    assert post(client).status_code == 200, name
    assert orchestrator.calls == 2, f"{name}: the failed turn was not run again"
    assert sender.sent == ["Reply from run 2."], (name, sender.sent)


def check_other_destination() -> None:
    """The same message ID with another reply webhook never receives the prepared reply."""
    sender = StubSender(failures=1)
    app, orchestrator = build(sender)
    client = app.test_client()
    assert post_dingtalk(client).status_code == 500
    assert post_dingtalk(client, session="other").status_code == 200
    assert sender.sent == ["Reply from run 2."], sender.sent
    assert app.extensions["idempotency"].saved_reply(
        "dingtalk:msg-How much leave do I have?", WEBHOOK + "test"
    ) == "Reply from run 1."


def check_store() -> None:
    """Prepared replies survive release(), belong to one target and are bounded like the keys."""
    store = IdempotencyStore(ttl_seconds=60, max_entries=2)
    store.claim("a")
    store.save_reply("a", "t", "one")
    store.release("a")
    assert store.saved_reply("a", "t") == "one"
    assert store.saved_reply("a", "other") is None
    store.save_reply("b", "t", "two")
    store.save_reply("c", "t", "three")
    assert store.saved_reply("a", "t") is None
    store.drop_reply("b", "t")
    assert store.saved_reply("b", "t") is None
    assert store.saved_reply("c", "t") == "three"

    expired = IdempotencyStore(ttl_seconds=-1)
    expired.save_reply("k", "t", "old")
    assert expired.saved_reply("k", "t") is None


def main() -> None:
    Config.FEISHU_VERIFICATION_TOKEN = TOKEN
    Config.DINGTALK_ALLOWED_USERS = "user-1"
    async_runner.start_background_loop()
    for check in (check_retry, check_timeouts, check_failed_turn):
        check("LINE WORKS", post_lineworks, 500)
        check("DingTalk", post_dingtalk, 500)
        check("Feishu", post_feishu, 502, error_payload=True)
    check_other_destination()
    check_store()
    print("send retry checks passed")


if __name__ == "__main__":
    main()
