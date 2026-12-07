import unittest
from subprocess import CompletedProcess
from unittest.mock import Mock, call, patch

from live_stack import backup_before_migration, recover_application, validate_config, validate_mount, validate_publication


class LiveStackTests(unittest.TestCase):
    def config(self):
        project = "factscope-live"
        database = "factscope_live"
        db_env = {"PGHOST": "db", "PGDATABASE": database, "PGUSER": "obsidian", "PGPASSWORD": "test"}
        app = {"image": f"{project}-app", "environment": db_env.copy()}
        return {
            "name": project,
            "volumes": {"pgdata": {"name": f"{project}_pgdata"}},
            "services": {
                "db": {"environment": {"POSTGRES_DB": database, "POSTGRES_USER": "obsidian",
                                       "POSTGRES_PASSWORD": "test"},
                       "volumes": [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}]},
                "migrate": app.copy(), "api": app.copy(), "worker": app.copy(),
                "sources": app.copy(),
                "frontend": {"image": f"{project}-app", "environment": {
                    "API_URL": "http://api:8000", "FACTSCOPE_FRONTEND_MODE": "api", "FACTSCOPE_DEMO_DATA": "0"
                }},
            },
        }

    def test_previous_release_requires_versioned_new_image(self):
        from live_stack import main

        with patch("sys.argv", ["live_stack.py", "--previous-release", "/unused"]), patch("live_stack.upgrade") as upgrade:
            with self.assertRaises(SystemExit) as failure:
                main()
            self.assertEqual(failure.exception.code, 2)
            upgrade.assert_not_called()

    def test_existing_database_contract(self):
        validate_config(self.config(), "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_wrong_volume_rejected(self):
        config = self.config()
        config["volumes"]["pgdata"]["name"] = "empty_pgdata"
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_enabled_news_parser_requires_configured_model(self):
        config = self.config()
        config["services"]["sources"]["environment"] = {
            "NEWS_PARSE_INTERVAL_SECONDS": "300", "LLM_BASE_URL": "https://example.org/v1",
            "LLM_MODEL": "model", "LLM_API_KEY": "",
        }
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")
        config["services"]["sources"]["environment"]["LLM_API_KEY"] = "test"
        validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_worker_must_use_the_same_database(self):
        config = self.config()
        config["services"]["worker"] = {"image": "factscope-live-app", "environment": {
            **config["services"]["worker"]["environment"], "PGDATABASE": "factscope_demo"}}
        with self.assertRaises(ValueError):
            validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_wrong_api_or_demo_rejected(self):
        for field, value in (("API_URL", "http://old-api:8000"), ("FACTSCOPE_DEMO_DATA", "1")):
            config = self.config()
            config["services"]["frontend"]["environment"][field] = value
            with self.assertRaises(ValueError):
                validate_config(config, "factscope-live", "factscope_live", "factscope-live_pgdata")

    def test_mount_is_verified(self):
        mounts = [{"Type": "volume", "Name": "factscope-live_pgdata",
                   "Destination": "/var/lib/postgresql/data"}]
        validate_mount(mounts, "factscope-live_pgdata")
        with self.assertRaises(ValueError):
            validate_mount(mounts, "foreign_pgdata")

    def test_publication_preserves_hidden_history(self):
        before = {"companies": 6895102, "events": 3}
        for visible_count in (0, 2, 3):
            with self.subTest(visible_count=visible_count):
                stats = {**before, "visible_events": visible_count}
                validate_publication(before, stats, visible_count, 74)

    def test_publication_rejects_lost_records_or_inconsistent_api_counts(self):
        before = {"companies": 6895102, "events": 3}
        after = {**before, "visible_events": 2}
        for stats, selection_count, rules in (
            ({**after, "companies": 0}, 2, 74),
            ({**after, "events": 2}, 2, 74),
            (after, 0, 74),
            (after, 2, 14),
            (before, 3, 74),
            ({**after, "visible_events": -1}, 0, 74),
            ({**after, "visible_events": 4}, 4, 74),
            ({**after, "visible_events": True}, 1, 74),
        ):
            with self.subTest(stats=stats, selection_count=selection_count, rules=rules), self.assertRaises(ValueError):
                validate_publication(before, stats, selection_count, rules)

    def test_failed_drained_backup_restarts_original_services(self):
        dc = Mock(return_value=CompletedProcess([], 0, stdout="api\nsources\n"))
        backup = Mock(side_effect=ValueError("Invalid backup"))
        with self.assertRaisesRegex(ValueError, "Invalid backup"):
            backup_before_migration(dc, backup)
        self.assertEqual(dc.call_args_list[-3:], [
            call("stop", "sources"), call("stop", "api"), call("start", "api", "sources"),
        ])

    def test_verified_backup_is_taken_after_writers_are_drained(self):
        dc = Mock(return_value=CompletedProcess([], 0, stdout="api\nfrontend\nsources\nworker\n"))
        sequence = Mock()
        sequence.attach_mock(dc, "compose")
        self.assertEqual(backup_before_migration(dc, sequence.backup), ["api", "frontend", "sources", "worker"])
        self.assertEqual(sequence.mock_calls[-3:], [
            call.compose("stop", "sources", "worker"),
            call.compose("stop", "api", "frontend"),
            call.backup(),
        ])

    def test_recovery_after_recreation_uses_previous_release_at_same_revision(self):
        current, previous = Mock(), Mock()
        recover_application(current, previous, ["api"], recreated=True, same_revision=True, proxy=False)
        previous.assert_called_once_with("up", "-d", "--no-deps", "--no-build", "--wait", "api")
        current.assert_not_called()

    def test_recovery_before_recreation_restarts_existing_containers(self):
        current, previous = Mock(), Mock()
        recover_application(current, previous, ["api", "worker"], recreated=False,
                            same_revision=True, proxy=False)
        current.assert_called_once_with("start", "api", "worker")
        previous.assert_not_called()

    def test_recovery_refuses_old_release_after_schema_change(self):
        current, previous = Mock(), Mock()
        recover_application(current, previous, ["api"], recreated=True, same_revision=False, proxy=False)
        current.assert_not_called()
        previous.assert_not_called()


if __name__ == "__main__":
    unittest.main()
