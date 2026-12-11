import os
import unittest

from app import billing_worker


class BillingWorkerTest(unittest.TestCase):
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
