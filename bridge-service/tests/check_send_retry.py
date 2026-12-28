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
from app.orchestration.base import OrchestrationResult
from flask import Flask

SECRET = "bot-secret"
TOKEN = "verification-token"


class StubOrchestrator:
    """Counts turns and gives each one a different reply."""

    def __init__(self):
        self.calls = 0

    async def invoke(self, request):
        self.calls += 1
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


def build(sender: StubSender) -> tuple[Flask, StubOrchestrator]:
    """Create an app with the real routes, adapters and store around the stubs."""
    orchestrator = StubOrchestrator()
    app = Flask(__name__)
    lineworks = LineWorksAdapter(sender, Config.MAX_MESSAGE_LENGTH)
    lineworks.verify_signature = lambda body, signature: hmac.compare_digest(
        signature, base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    )
    app.extensions.update({
        "lw_client": sender,
        "dingtalk_client": sender,
        "feishu_client": sender,
        "lineworks_adapter": lineworks,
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


def post_dingtalk(client, text="How much leave do I have?"):
    return client.post("/dingtalk/callback", json={
        "msgtype": "text",
        "msgId": f"msg-{text}",
        "text": {"content": text},
        "conversationId": "conversation-1",
        "conversationType": "1",
        "senderStaffId": "user-1",
        "senderId": "sender-1",
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=test",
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


def check_store() -> None:
    """Prepared replies survive release() and are bounded like the keys."""
    store = IdempotencyStore(ttl_seconds=60, max_entries=2)
    store.claim("a")
    store.save_reply("a", "one")
    store.release("a")
    assert store.saved_reply("a") == "one"
    store.save_reply("b", "two")
    store.save_reply("c", "three")
    assert store.saved_reply("a") is None
    store.drop_reply("b")
    assert store.saved_reply("b") is None
    assert store.saved_reply("c") == "three"

    expired = IdempotencyStore(ttl_seconds=-1)
    expired.save_reply("k", "old")
    assert expired.saved_reply("k") is None


def main() -> None:
    Config.FEISHU_VERIFICATION_TOKEN = TOKEN
    Config.DINGTALK_ALLOWED_USERS = "user-1"
    async_runner.start_background_loop()
    check_retry("LINE WORKS", post_lineworks, 500)
    check_retry("DingTalk", post_dingtalk, 500)
    check_retry("Feishu", post_feishu, 502, error_payload=True)
    check_store()
    print("send retry checks passed")


if __name__ == "__main__":
    main()
