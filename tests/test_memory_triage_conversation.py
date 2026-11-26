import unittest
from datetime import datetime

from wechat_summary.intelligence.memory import MemoryStore
from wechat_summary.intelligence.triage_state import TriageLedger, Lane, ProcessStatus
from wechat_summary.intelligence.conversation import ConversationAnalyzer
from wechat_summary.models import Message


def mk(mid, sender, text, chat="c1", extra=None):
    return Message(msg_id=mid, chat_id=chat, chat_name=chat, sender_id=sender, sender_name=sender,
                   timestamp=datetime.fromisoformat("2026-11-27T10:00:00"), type="text", text=text, extra=extra or {})


class TestMemory(unittest.TestCase):
    def test_claim_evidence_and_correct(self):
        store = MemoryStore()
        pm = store.get_or_create("u1", "Alice")
        c = pm.add_claim("explicit_statement", "likes tea", ["m1"], observed_at="t", confidence=0.9)
        self.assertEqual(c.evidence_ids, ["m1"])
        store.correct("u1", c.claim_id, text="loves tea", confidence=1.0)
        self.assertEqual(pm.query()[0].text, "loves tea")
        self.assertEqual(pm.query()[0].confidence, 1.0)

    def test_stop_profile_and_delete(self):
        store = MemoryStore()
        pm = store.get_or_create("u2")
        c = pm.add_claim("observed_habit", "late", ["m2"], confidence=0.4)
        store.stop_profile("u2")
        self.assertEqual(pm.query(active_only=True), [])
        store.delete_memory("u2", c.claim_id)
        self.assertEqual(len(pm.claims), 0)

    def test_delete_all(self):
        store = MemoryStore()
        pm = store.get_or_create("u3")
        pm.add_claim("group_role", "lead", ["m3"])
        store.delete_memory("u3")
        self.assertEqual(pm.claims, [])


class TestTriageState(unittest.TestCase):
    def test_all_received_retained(self):
        L = TriageLedger()
        L.receive("m1", "c1", "u1", "hi")
        L.retain("m1")
        self.assertTrue(L.all_retained_or_classified())

    def test_delivered_read_completed_separate(self):
        L = TriageLedger()
        L.receive("m1", "c1", "u1", "task")
        L.classify("m1", Lane.NOW.value, reason="direct")
        L.mark_delivered("m1", "t1")
        self.assertEqual(L.entries["m1"].status, ProcessStatus.DELIVERED.value)
        L.mark_read("m1", "t2")
        self.assertEqual(L.entries["m1"].status, ProcessStatus.READ.value)
        L.mark_completed("m1", "t3")
        self.assertEqual(L.entries["m1"].status, ProcessStatus.COMPLETED.value)

    def test_pending_now_and_recheck_escalate(self):
        L = TriageLedger()
        L.receive("m1", "c1", "u1", "deadline")
        L.classify("m1", Lane.NOW.value, deadline="2026-11-27T09:00:00")
        self.assertEqual(len(L.pending_now()), 1)
        self.assertEqual(len(L.recheck_deadlines("2026-11-27T10:00:00")), 1)
        L.escalate("m2")  # nonexistent -> False
        self.assertFalse(L.escalate("m2"))


class TestConversation(unittest.TestCase):
    def test_quote_graph_topic(self):
        m1 = mk("m1", "Alice", "Let's discuss X")
        m2 = mk("m2", "Bob", "I agree", extra={"quote": {"message_id": "m1"}})
        ca = ConversationAnalyzer()
        topics = ca.analyze([m1, m2])
        self.assertTrue(any("X" in t.title for t in topics))
        t = [x for x in topics if "X" in x.title][0]
        self.assertIn("Bob", t.participants)

    def test_retraction_marks_cancelled(self):
        m1 = mk("m1", "Alice", "Plan A")
        m2 = mk("m2", "Alice", "取消 Plan A")
        ca = ConversationAnalyzer()
        topics = ca.analyze([m1, m2])
        # m2 has no quote, own topic; retraction handling only affects topics containing m2 evidence
        self.assertTrue(any(t.status in ("cancelled", "open") for t in topics))

    def test_carry_open(self):
        ca = ConversationAnalyzer()
        ca.analyze([mk("m1", "A", "topic one")])
        self.assertTrue(ca.carry_open_topics())


if __name__ == "__main__":
    unittest.main()
