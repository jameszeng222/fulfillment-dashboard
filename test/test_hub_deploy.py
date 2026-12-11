"""Check the hub launcher with temporary paths and no production data/config."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import core, main
from app.datapaths import fact_database, operations_database
from deploy import run_site


class HubDeploymentTest(unittest.TestCase):
    def test_config_fills_missing_posix_home_for_duckdb_extensions(self):
        lookup = Mock(return_value=SimpleNamespace(pw_dir="/home/site-service"))
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwuid=lookup)}),
            patch.object(run_site.os, "name", "posix"),
            patch.object(run_site.os, "getuid", return_value=1234, create=True),
        ):
            for missing_home in ({}, {"HOME": ""}, {"HOME": "  "}):
                with self.subTest(missing_home=missing_home), patch.dict(os.environ, missing_home, clear=True):
                    lookup.reset_mock()
                    run_site.configure()
                    lookup.assert_called_once_with(1234)
                    self.assertEqual(os.environ["HOME"], "/home/site-service")

            lookup.reset_mock()
            os.environ["HOME"] = "/managed/site-home"
            run_site.configure()
            lookup.assert_not_called()
            self.assertEqual(os.environ["HOME"], "/managed/site-home")

            del os.environ["HOME"]
            lookup.side_effect = KeyError(1234)
            run_site.configure()
            self.assertNotIn("HOME", os.environ)

    def test_config_disables_local_access_and_resolves_data_paths(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "OPS_DATA_DIR": folder, "OPS_LOCAL_LOGIN": "true", "FULFILLMENT_OPEN_TEST": "true",
            "FULFILLMENT_PUBLIC_PREVIEW": "true", "FULFILLMENT_CLOUD_TICKETS": "true",
        }, clear=True):
            run_site.configure()
            self.assertEqual(os.environ["FULFILLMENT_HUB_SITE"], "true")
            for name in ("OPS_LOCAL_LOGIN", "FULFILLMENT_OPEN_TEST", "FULFILLMENT_PUBLIC_PREVIEW", "FULFILLMENT_CLOUD_TICKETS"):
                self.assertEqual(os.environ[name], "false")
            self.assertEqual(fact_database(), Path(folder).resolve() / "履约单.duckdb")
            self.assertEqual(operations_database(), Path(folder).resolve() / "ops.db")
            path = Path(folder) / "alternate.db"
            os.environ["OPS_OPS_DB"] = str(path)
            self.assertEqual(operations_database(), path.resolve())
            path.touch()
            with patch.object(run_site.subprocess, "run") as spawn:
                run_site.init_database()
                spawn.assert_not_called()

    def test_session_default_and_bounds_are_specific_to_managed_hub(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(core.session_seconds(), 43200)
            os.environ["SESSION_TTL_SEC"] = "2592000"
            self.assertEqual(core.session_seconds(), 43200)
            del os.environ["SESSION_TTL_SEC"]
            run_site.configure()
            self.assertEqual(core.session_seconds(), 2592000)
            for value, expected in [("28800", 28800), ("2592000", 2592000),
                                    ("2592001", 2592000), ("59", 2592000), ("invalid", 2592000)]:
                os.environ["SESSION_TTL_SEC"] = value
                self.assertEqual(core.session_seconds(), expected, value)

    def test_tls_uses_only_injected_paths(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            run_site.configure()
            self.assertEqual(fact_database().parent, run_site.ROOT / "data")
            with self.assertRaises(SystemExit):
                run_site.launch_args()
            cert, key = (Path(folder) / name for name in ("test-cert.pem", "test-key.pem"))
            cert.touch()
            key.touch()
            os.environ.update(ICS_TLS_CERT_FILE=str(cert), ICS_TLS_KEY_FILE=str(key))
            args = run_site.launch_args()
            self.assertIn("--no-proxy-headers", args)
            self.assertIn("--no-access-log", args)
            self.assertEqual(args[-4:], ["--ssl-certfile", str(cert), "--ssl-keyfile", str(key)])

    def test_lifespan_initialises_local_stores_without_source_pullers(self):
        async def enter():
            async with main.lifespan(main.app):
                pass

        with patch.object(main.winit, "init_store") as init_store,                 patch.object(main.winit, "warm_age_daily"),                 patch.object(main, "tracked", return_value=False):
            asyncio.run(enter())
            init_store.assert_called_once_with()
