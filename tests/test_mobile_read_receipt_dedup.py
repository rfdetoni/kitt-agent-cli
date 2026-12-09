import unittest

from kitt.context.tool_receipts import ReadResultDeduplicator


def receipt():
    return {"role": "user", "content": "[KITT TOOL RECEIPT]\ntool=kitt_runtime\nstatus=consumed\nsha256=old\noriginal_tokens=200\nexcerpt=" + "a" * 300}


def read(payload):
    return {"role": "user", "content": "kitt_runtime result from the host.\nHOST_STATUS: success\n" + payload}


class ReadReceiptDedupTests(unittest.TestCase):
    def test_identical_read_keeps_latest_full(self):
        dedup = ReadResultDeduplicator()
        payload = "a" * 800
        messages = [read(payload)]
        self.assertFalse(dedup.record(messages, "same-path", payload))
        messages[0].update(receipt())
        messages.append(read(payload))
        self.assertTrue(dedup.record(messages, "same-path", payload))
        self.assertIn("Duplicate successful read", messages[0]["content"])
        self.assertTrue(messages[1]["content"].endswith(payload))

    def test_different_read_or_changed_payload_is_preserved(self):
        dedup = ReadResultDeduplicator()
        payload = "a" * 800
        messages = [read(payload)]
        dedup.record(messages, "path-a", payload)
        messages[0].update(receipt())
        previous = messages[0]["content"]
        messages.append(read(payload))
        self.assertFalse(dedup.record(messages, "path-b", payload))
        messages.append(read("b" * 800))
        self.assertFalse(dedup.record(messages, "path-a", "b" * 800))
        self.assertEqual(previous, messages[0]["content"])

    def test_artifact_reference_and_incomplete_reads_preserved(self):
        dedup = ReadResultDeduplicator(limit=1)
        payload = "a" * 800
        messages = [read(payload)]
        dedup.record(messages, "path", payload)
        messages[0].update(receipt())
        messages[0]["content"] += "\nartifact_id=keep"
        previous = messages[0]["content"]
        messages.append(read(payload))
        self.assertFalse(dedup.record(messages, "path", payload, complete=False))
        self.assertFalse(dedup.record(messages, "path", payload))
        self.assertEqual(previous, messages[0]["content"])
