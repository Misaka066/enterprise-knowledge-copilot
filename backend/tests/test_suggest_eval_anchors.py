"""W-05: anchor suggestions for questions still scored by chunk ids."""

import unittest
import uuid

from app.evaluation.anchors import quote_digest, resolve_anchors, ServedChunk
from scripts.suggest_eval_anchors import ChunkText, suggest_for_question

DOC = str(uuid.uuid4())


def text(content: str, *, document_id: str = DOC, content_hash: str = "h") -> ChunkText:
    return ChunkText(id=str(uuid.uuid4()), document_id=document_id, version_id="v",
                     heading_path="差旅 > 报销", content=content, content_hash=content_hash)


class SuggestAnchorsTest(unittest.TestCase):
    def test_reindexed_chunk_gets_a_quote_that_resolves_again(self) -> None:
        old = text("差旅报销\n行程结束后 7 天内提交报销申请。逾期需部门负责人说明。")
        new = text(old.content)
        row = suggest_for_question(
            {"id": "q", "question": "报销多久提交?", "expected_chunk_ids": [old.id]},
            {old.id: old}, {DOC: [new]},
        )
        self.assertTrue(row["ready"])
        [suggestion] = row["suggestions"]
        self.assertEqual(("suggested", False, True, [new.id]), (
            suggestion["status"], suggestion["chunk_still_served"],
            suggestion["same_content_served"], suggestion["matching_served_chunk_ids"],
        ))
        [anchor] = row["proposed_evidence_anchors"]
        self.assertEqual(quote_digest(anchor["quote"]), anchor["quote_sha256"])
        self.assertEqual("差旅 > 报销", anchor["heading_path"])
        served = [ServedChunk(id=new.id, document_id=DOC, version_id="v", seq=0,
                              heading_path=new.heading_path, content=new.content)]
        self.assertEqual([{new.id}], resolve_anchors([anchor], served).groups)

    def test_questions_needing_a_person_are_not_ready(self) -> None:
        old = text("旧版：行程结束后 30 天内提交报销申请。")
        missing = str(uuid.uuid4())
        row = suggest_for_question(
            {"id": "q", "question": "报销多久提交?", "expected_chunk_ids": [old.id, missing]},
            {old.id: old}, {DOC: [text("新版：行程结束后 7 天内提交。", content_hash="new")]},
        )
        self.assertFalse(row["ready"])
        self.assertEqual([], row["proposed_evidence_anchors"])
        self.assertEqual(["quote_not_in_served_version", "chunk_missing"],
                         [item["status"] for item in row["suggestions"]])
        unserved = suggest_for_question(
            {"id": "q", "question": "q", "expected_chunk_ids": [old.id]}, {old.id: old}, {},
        )
        self.assertEqual("document_not_served", unserved["suggestions"][0]["status"])


if __name__ == "__main__":
    unittest.main()
