"""Queued conversations preserve ordering without blocking other scopes."""

import asyncio

from aiogram.methods import SendMessage, SendMessageDraft
from aiogram.types import Chat, MessageGenerationStopped
from helpers import GROUP, MEMBER, OWNER

from bot.handlers import chat as chat_handlers
from bot.services.acl import Kind


async def wait_for(condition):
    deadline = asyncio.get_running_loop().time() + 2
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def cancel_tasks(*tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_messages_are_processed_in_order_with_history(h):
    h.llm.gate = asyncio.Event()
    first = asyncio.create_task(h.send(OWNER, "first"))
    tasks = [first]
    try:
        await wait_for(lambda: len(h.llm.calls) == 1)
        for text in ("second", "third"):
            tasks.append(asyncio.create_task(h.send(OWNER, text)))
            await wait_for(lambda: chat_handlers._queues[f"p:{OWNER}"].pending == len(tasks))
        assert len(h.llm.calls) == 1
        assert not any("上一条消息还在生成中" in text for text in h.texts())
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
        assert [call[-1]["content"] for call in h.llm.calls] == ["first", "second", "third"]
        assert [m["content"] for m in h.llm.calls[1][1:]] == ["first", "Hi **there**", "second"]
        assert [m["content"] for m in h.llm.calls[2][1:]] == [
            "first", "Hi **there**", "second", "Hi **there**", "third"
        ]
        assert f"p:{OWNER}" not in chat_handlers._queues
    finally:
        await cancel_tasks(*tasks)


async def test_stop_current_continues_queue(h):
    h.llm.gate = asyncio.Event()
    first = asyncio.create_task(h.send(OWNER, "first"))
    second = None
    try:
        await wait_for(lambda: bool(h.session.of(SendMessageDraft)))
        second = asyncio.create_task(h.send(OWNER, "second"))
        await wait_for(lambda: chat_handlers._queues[f"p:{OWNER}"].pending == 2)
        draft = h.session.of(SendMessageDraft)[0]
        await h._feed(stopped_message_generation=MessageGenerationStopped(
            chat=Chat(id=OWNER, type="private"), draft_id=draft.draft_id
        ))
        await wait_for(lambda: len(h.llm.calls) == 2)
        assert [m["content"] for m in h.llm.calls[1][1:]] == ["first", "Hi", "second"]
        await wait_for(lambda: len(h.session.of(SendMessageDraft)) >= 2)
        # A delayed duplicate stop for the first draft must not stop the next reply.
        await h._feed(stopped_message_generation=MessageGenerationStopped(
            chat=Chat(id=OWNER, type="private"), draft_id=draft.draft_id
        ))
        assert not second.done()
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert f"p:{OWNER}" not in chat_handlers._queues
    finally:
        await cancel_tasks(*(t for t in (first, second) if t is not None))


async def test_group_queue_replies_to_each_message(h):
    await h.acl.add(Kind.CHAT, GROUP)
    h.llm.gate = asyncio.Event()
    messages = [h.message(MEMBER, "@testbot first", GROUP), h.message(MEMBER, "@testbot second", GROUP)]
    first = asyncio.create_task(h._feed(message=messages[0]))
    second = None
    try:
        await wait_for(lambda: len(h.llm.calls) == 1)
        second = asyncio.create_task(h._feed(message=messages[1]))
        await wait_for(lambda: chat_handlers._queues[f"g:{GROUP}:{MEMBER}"].pending == 2)
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        replies = [r.reply_parameters.message_id for r in h.session.of(SendMessage)
                   if r.reply_parameters is not None]
        assert replies == [msg.message_id for msg in messages]
        assert [call[-1]["content"] for call in h.llm.calls] == ["first", "second"]
    finally:
        await cancel_tasks(*(t for t in (first, second) if t is not None))


async def test_other_scope_does_not_wait(h):
    await h.acl.add(Kind.USER, MEMBER)
    h.llm.gate = asyncio.Event()
    first = asyncio.create_task(h.send(OWNER, "first"))
    other = None
    try:
        await wait_for(lambda: len(h.llm.calls) == 1)
        other = asyncio.create_task(h.send(MEMBER, "other"))
        await wait_for(lambda: len(h.llm.calls) == 2)
        assert not first.done() and not other.done()
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(first, other), 3)
        assert not chat_handlers._queues
    finally:
        await cancel_tasks(*(t for t in (first, other) if t is not None))


async def test_cancelled_waiter_is_removed_and_queue_continues(h):
    h.llm.gate = asyncio.Event()
    first = asyncio.create_task(h.send(OWNER, "first"))
    tasks = [first]
    try:
        await wait_for(lambda: len(h.llm.calls) == 1)
        tasks.append(asyncio.create_task(h.send(OWNER, "cancelled")))
        await wait_for(lambda: chat_handlers._queues[f"p:{OWNER}"].pending == 2)
        tasks.append(asyncio.create_task(h.send(OWNER, "next")))
        await wait_for(lambda: chat_handlers._queues[f"p:{OWNER}"].pending == 3)
        tasks[1].cancel()
        await asyncio.gather(tasks[1], return_exceptions=True)
        assert chat_handlers._queues[f"p:{OWNER}"].pending == 2
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(tasks[0], tasks[2]), 3)
        assert [call[-1]["content"] for call in h.llm.calls] == ["first", "next"]
        assert f"p:{OWNER}" not in chat_handlers._queues
    finally:
        await cancel_tasks(*tasks)


async def test_queue_limit_rejects_extra_without_losing_waiter(h, monkeypatch):
    monkeypatch.setattr(chat_handlers, "_MAX_WAITING_PER_SCOPE", 1)
    h.llm.gate = asyncio.Event()
    first = asyncio.create_task(h.send(OWNER, "first"))
    second = None
    try:
        await wait_for(lambda: len(h.llm.calls) == 1)
        second = asyncio.create_task(h.send(OWNER, "second"))
        await wait_for(lambda: chat_handlers._queues[f"p:{OWNER}"].pending == 2)
        await h.send(OWNER, "overflow")
        assert "待处理消息过多" in h.last_text()
        h.llm.gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert [call[-1]["content"] for call in h.llm.calls] == ["first", "second"]
        assert f"p:{OWNER}" not in chat_handlers._queues
    finally:
        await cancel_tasks(*(t for t in (first, second) if t is not None))
