"""The conversation sent with a chat question (design §21.1, AC-19.1)."""

from __future__ import annotations

from factory.chat.service import TRIMMED, history
from factory.core.models import ChatMessage


def convo(*pairs: tuple[str, str]) -> list[ChatMessage]:
    out = []
    for q, a in pairs:
        out += [ChatMessage(role="user", text=q), ChatMessage(role="assistant", text=a)]
    return out


def roles(turns: list[dict[str, str]]) -> list[str]:
    return [t["text"][:6] for t in turns]


def test_short_conversation_is_sent_whole_in_order() -> None:
    msgs = convo(("q1", "a1"), ("q2", "a2"))
    assert history(msgs, 6, 12000) == [
        {"role": "user", "text": "q1"},
        {"role": "assistant", "text": "a1"},
        {"role": "user", "text": "q2"},
        {"role": "assistant", "text": "a2"},
    ]


def test_every_question_is_kept_but_only_recent_answers() -> None:
    msgs = convo(("q1", "a1"), ("q2", "a2"), ("q3", "a3"))
    assert roles(history(msgs, 1, 12000)) == ["q1", "q2", "q3", "a3"]
    assert roles(history(msgs, 0, 12000)) == ["q1", "q2", "q3"]


def test_an_answer_that_does_not_fit_is_skipped_not_a_stop() -> None:
    msgs = convo(("q1", "a1" + "x" * 100), ("q2", "a2" + "y" * 5000), ("q3", "a3"))
    out = history(msgs, 6, 1200, answer_max=6000)
    assert roles(out) == ["q1", "a1xxxx", "q2", "q3", "a3"]  # a2 skipped, a1 still in


def test_long_answers_are_trimmed() -> None:
    msgs = convo(("q1", "a" * 9000))
    (_, answer) = history(msgs, 6, 12000, answer_max=1000)
    assert len(answer["text"]) <= 1000 and answer["text"].endswith(TRIMMED)


def test_questions_have_their_own_budget_newest_first() -> None:
    msgs = convo(("old" + "o" * 900, "a1"), ("mid" + "m" * 900, "a2"), ("new", "a3"))
    out = history(msgs, 6, 12000, user_chars=1000)
    assert [t["text"][:3] for t in out if t["role"] == "user"] == ["mid", "new"]


def test_the_led_conversation_keeps_the_hardware_description() -> None:
    """The rpi-home-assistant chat: the LED hardware was described in the 7th question; by the
    14th the old window (6 pairs, 12,000 chars, stop at the first misfit) had dropped it."""
    sizes = [  # (question, answer) lengths from that conversation
        (55, 1915),
        (45, 2501),
        (50, 2616),
        (66, 1517),
        (286, 3618),
        (142, 5538),
        (3145, 5657),
        (218, 5544),
        (64, 7224),
        (205, 3762),
        (105, 1575),
        (59, 7947),
        (71, 2231),
    ]
    msgs = convo(
        *[
            (f"Q{k:02d}" + "q" * (q - 3), f"A{k:02d}" + "a" * (a - 3))
            for k, (q, a) in enumerate(sizes)
        ]
    )
    out = history(msgs, 6, 12000)
    texts = [t["text"][:3] for t in out]
    assert "Q06" in texts  # the LED hardware (8x8 pads, 3,145 characters)
    assert all(f"Q{k:02d}" in texts for k in range(len(sizes)))  # all 4,511 chars of questions
    assert "A12" in texts  # the latest answer
    assert sum(len(t["text"]) for t in out) <= 12000
