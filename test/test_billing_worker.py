import os
import unittest
from unittest.mock import Mock, patch

from app import billing_worker


class BillingWorkerTest(unittest.TestCase):
    def test_worker_waits_for_parent_before_exit(self):
        parent = Mock()
        with patch.object(billing_worker.os, "_exit") as terminate:
            terminate.side_effect = lambda code: parent.join.assert_called_once_with()
            billing_worker._exit_with_parent(parent)
            terminate.assert_called_once_with(0)

    def test_native_process_exit_keeps_parent_available_and_replaces_worker(self):
        billing_worker.start()
        self.addCleanup(billing_worker.stop)
        original = billing_worker.run("test pid", os.getpid)
        self.assertNotEqual(original, os.getpid())

        with self.assertLogs("uvicorn.error", level="ERROR"):
            with self.assertRaises(billing_worker.BillingWorkerUnavailable):
                billing_worker.run("test exit", os._exit, 17)

        replacement = billing_worker.run("test pid", os.getpid)
        self.assertNotEqual(replacement, original)
        self.assertNotEqual(replacement, os.getpid())
