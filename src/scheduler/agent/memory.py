"""Conversation memory in PostgreSQL: messages, tracked state and the step-by-step log."""

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select, update

from scheduler.db import Database
from scheduler.errors import InvalidStateError, NotFoundError
from scheduler.models import AgentStep, Conversation, Message
from scheduler.schemas import ConversationOut, StepOut

LEASE = timedelta(minutes=3)


class Memory:
    def __init__(self, db: Database, history_limit: int) -> None:
        self._db = db
        self._history_limit = history_limit

    async def begin_turn(
        self, conversation_id: uuid.UUID | None, user_email: str, mode: str | None
    ) -> Conversation:
        """Create or resume a conversation and reserve it until end_turn().

        The reservation is a timestamp, not a row lock, because a turn waits for an LLM and a
        transaction should not stay open that long. It expires by itself if the process dies.
        """
        async with self._db.transaction() as session:
            if conversation_id is None:
                conversation = Conversation(
                    id=uuid.uuid4(),
                    user_email=user_email,
                    mode=mode or "read_write",
                    state={},
                    turns=1,
                    busy_until=func.now() + LEASE,
                )
                session.add(conversation)
                await session.flush()
                await session.refresh(conversation)
                return conversation

            existing = await session.get(Conversation, conversation_id)
            # The same answer for "missing" and "someone else's" does not reveal which ids exist.
            if existing is None or existing.user_email != user_email:
                raise NotFoundError("No such conversation for this user.")
            if mode and mode != existing.mode:
                raise InvalidStateError(
                    "The mode is fixed when a conversation starts. Start a new one instead."
                )
            reserved = await session.scalar(
                update(Conversation)
                .where(
                    Conversation.id == conversation_id,
                    or_(Conversation.busy_until.is_(None), Conversation.busy_until < func.now()),
                )
                .values(busy_until=func.now() + LEASE, turns=Conversation.turns + 1)
                .returning(Conversation)
                .execution_options(populate_existing=True)
            )
            if reserved is None:
                raise InvalidStateError("This conversation is still working on the previous message.")
            return reserved

    async def end_turn(self, conversation_id: uuid.UUID, state: dict[str, Any]) -> None:
        async with self._db.transaction() as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(state=state, busy_until=None)
            )

    async def history(self, conversation_id: uuid.UUID) -> list[dict[str, Any]]:
        """The most recent messages, cut at a user message so no tool call loses its result."""
        async with self._db.transaction() as session:
            newest_first = await session.scalars(
                select(Message.payload)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.id.desc())
                .limit(self._history_limit)
            )
            messages = list(newest_first)[::-1]
        first_user = next(
            (i for i, message in enumerate(messages) if message["role"] == "user"), len(messages)
        )
        return messages[first_user:]

    async def add_messages(
        self, conversation_id: uuid.UUID, turn: int, payloads: list[dict[str, Any]]
    ) -> None:
        async with self._db.transaction() as session:
            for payload in payloads:
                session.add(Message(conversation_id=conversation_id, turn=turn, payload=payload))
                await session.flush()  # one at a time, so the ids follow the message order

    async def add_step(self, step: AgentStep) -> StepOut:
        async with self._db.transaction() as session:
            session.add(step)
            await session.flush()
            await session.refresh(step)
            return StepOut.model_validate(step)

    async def steps(self, conversation_id: uuid.UUID) -> list[StepOut]:
        async with self._db.transaction() as session:
            if await session.get(Conversation, conversation_id) is None:
                raise NotFoundError("No such conversation.")
            rows = await session.scalars(
                select(AgentStep).where(AgentStep.conversation_id == conversation_id).order_by(AgentStep.id)
            )
            return [StepOut.model_validate(row) for row in rows]

    async def show(self, conversation_id: uuid.UUID) -> ConversationOut:
        async with self._db.transaction() as session:
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None:
                raise NotFoundError("No such conversation.")
            payloads = await session.scalars(
                select(Message.payload).where(Message.conversation_id == conversation_id).order_by(Message.id)
            )
            return ConversationOut(
                id=conversation.id,
                user_email=conversation.user_email,
                mode=conversation.mode,
                state=conversation.state,
                messages=list(payloads),
            )
