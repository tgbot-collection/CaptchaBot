from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
import sqlite3
import traceback
import unittest

import httpx

from spamdet.config import ConfigError, SpamLearningConfig
from spamdet.d1 import (
    D1APIError,
    D1Client,
    D1HTTPError,
    D1NotFoundError,
    ReviewOutcome,
)
from spamdet.d1_migrate import MIGRATION_PATH
from spamdet.schemas import MessageSnapshot, ModelSuggestion, SpamSample, UserSnapshot, sample_from_seed_text


class SQLiteD1Transport:
    """用 SQLite 执行 REST 请求中的 SQL，模拟 D1 Query API。"""

    def __init__(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(MIGRATION_PATH.read_text(encoding="utf-8"))
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        payload = json.loads(request.content)
        before = self.connection.total_changes
        cursor = self.connection.execute(payload["sql"], payload.get("params", []))
        rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
        self.connection.commit()
        return httpx.Response(
            200,
            request=request,
            json={
                "success": True,
                "errors": [],
                "result": [
                    {
                        "success": True,
                        "results": rows,
                        "meta": {
                            "changes": self.connection.total_changes - before,
                            "last_row_id": cursor.lastrowid,
                        },
                    }
                ],
            },
        )


def make_sample(*, chat_id: int = -100123, message_id: int = 42) -> SpamSample:
    return SpamSample(
        source="rule",
        message=MessageSnapshot(
            chat_id=chat_id,
            message_id=message_id,
            date="2026-11-04T08:00:00Z",
            text="保留原始 Unicode：收米🚀",
            caption=None,
        ),
        matched_rule="收米",
    )


def make_client(handler: Callable[[httpx.Request], httpx.Response], **kwargs: object) -> D1Client:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return D1Client(
        account_id="account",
        database_id="database",
        api_token="secret-token",
        http_client=http_client,
        retry_backoff=0,
        **kwargs,
    )


class D1ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.transport = SQLiteD1Transport()
        self.client = make_client(self.transport)

    async def asyncTearDown(self) -> None:
        await self.client._http.aclose()
        self.transport.connection.close()

    async def test_group_sample_stays_unlabeled_until_admin_review(self) -> None:
        sample = replace(make_sample(), source="group", matched_rule=None)
        sample_id = await self.client.create_pending(sample)
        self.assertEqual(sample_id, await self.client.create_pending(sample))
        pending = await self.client.next_group_pending()
        self.assertIsNotNone(pending)
        self.assertEqual(pending.label, None)
        await self.client.review(sample_id, "ham", 123)
        self.assertEqual((await self.client.get(sample_id)).label, "ham")
        self.assertIsNone(await self.client.next_group_pending())

    async def test_create_pending_is_idempotent_and_hides_identifiers_in_key(self) -> None:
        sample = make_sample()
        first_id = await self.client.create_pending(sample)
        second_id = await self.client.create_pending(sample)

        self.assertEqual(first_id, second_id)
        record = await self.client.get(first_id)
        self.assertEqual(record.sample, sample.to_dict())
        self.assertEqual(record.text, sample.message.text)
        self.assertNotIn(str(sample.message.chat_id), record.dedupe_key)
        self.assertNotIn(str(sample.message.message_id), record.dedupe_key)
        count = self.transport.connection.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        self.assertEqual(count, 1)

    async def test_manual_spam_import_is_reviewed_and_idempotent(self) -> None:
        text = "第一行\n第二行🚀"

        first = await self.client.import_manual_spam(text, 12345)
        second = await self.client.import_manual_spam(text, 12345)

        self.assertTrue(first.created)
        self.assertEqual(second, replace(first, created=False))
        record = await self.client.get(first.id)
        self.assertEqual((record.source, record.status, record.label), ("manual", "reviewed", "spam"))
        self.assertEqual(record.reviewed_by, 12345)
        self.assertEqual(record.text, text)
        self.assertEqual(record.sample["message"]["text"], text)
        self.assertIsNone(record.sample["message"]["chat_id"])
        self.assertIsNone(record.sample["message"]["message_id"])
        self.assertIsNone(record.sample["message"]["date"])
        insert_payload = json.loads(self.transport.requests[1].content)
        self.assertNotIn(text, insert_payload["sql"])
        self.assertEqual(insert_payload["params"].count(text), 2)

    async def test_manual_spam_import_rejects_existing_non_spam_state(self) -> None:
        sample_id = await self.client.create_pending(make_sample())

        with self.assertRaisesRegex(D1APIError, "拒绝自动补录"):
            await self.client.import_manual_spam(make_sample().message.text, 12345)

        record = await self.client.get(sample_id)
        self.assertEqual((record.status, record.label), ("pending", None))

    async def test_forwarded_spam_import_preserves_origin_and_is_idempotent(self) -> None:
        sample = replace(
            sample_from_seed_text("管理员确认的转发 Spam"),
            user=UserSnapshot(id=999, username="origin", first_name="原作者"),
            matched_rule="admin_forward:user",
        )

        first = await self.client.import_forwarded_spam(sample, 12345)
        second = await self.client.import_forwarded_spam(sample, 12345)

        self.assertTrue(first.created)
        self.assertEqual(second, replace(first, created=False))
        record = await self.client.get(first.id)
        self.assertEqual((record.source, record.status, record.label), ("manual", "reviewed", "spam"))
        self.assertEqual(record.reviewed_by, 12345)
        self.assertEqual(record.sample["user"]["id"], 999)
        self.assertEqual(record.sample["user"]["username"], "origin")
        self.assertNotEqual(record.sample["user"]["id"], record.reviewed_by)
        self.assertTrue(record.dedupe_key.startswith("manual-forward:v2:"))

    async def test_forwarded_spam_import_rejects_admin_as_origin(self) -> None:
        sample = replace(
            sample_from_seed_text("管理员自己的消息"),
            user=UserSnapshot(id=12345, first_name="管理员"),
            matched_rule="admin_forward:user",
        )

        with self.assertRaisesRegex(ValueError, "管理员本人"):
            await self.client.import_forwarded_spam(sample, 12345)

        count = self.transport.connection.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        self.assertEqual(count, 0)

    async def test_unavailable_prediction_persists_null_version_and_score(self) -> None:
        sample = replace(
            make_sample(),
            model=ModelSuggestion(
                version=None,
                kind="similarity",
                decision="unavailable",
                score=None,
            ),
        )

        sample_id = await self.client.create_pending(sample)
        record = await self.client.get(sample_id)

        self.assertEqual(record.prediction, "unavailable")
        self.assertIsNone(record.model_version)
        self.assertIsNone(record.prediction_score)
        self.assertEqual(record.sample["model"]["version"], None)

    async def test_repeated_review_does_not_overwrite_label(self) -> None:
        sample_id = await self.client.create_pending(make_sample())

        first = await self.client.review(sample_id, "spam", 12345)
        second = await self.client.review(sample_id, "ham", 67890)

        self.assertEqual(first, ReviewOutcome.CHANGED)
        self.assertEqual(second, ReviewOutcome.ALREADY_REVIEWED)
        record = await self.client.get(sample_id)
        self.assertEqual(record.label, "spam")
        self.assertEqual(record.reviewed_by, 12345)
        self.assertEqual(record.sample["status"], "reviewed")
        self.assertEqual(record.sample["label"], "spam")

    async def test_batch_label_updates_all_review_fields_and_can_correct_label(self) -> None:
        first_id = await self.client.create_pending(make_sample(message_id=1))
        second_id = await self.client.create_pending(make_sample(message_id=2))
        await self.client.review(second_id, "spam", 111)

        changed = await self.client.label_samples([first_id, second_id, first_id], "ham", 222)

        self.assertEqual(changed, [first_id, second_id])
        for sample_id in changed:
            record = await self.client.get(sample_id)
            self.assertEqual(record.status, "reviewed")
            self.assertEqual(record.label, "ham")
            self.assertIsNotNone(record.reviewed_at)
            self.assertEqual(record.reviewed_by, 222)
            self.assertEqual(record.sample["status"], "reviewed")
            self.assertEqual(record.sample["label"], "ham")

    async def test_batch_label_is_all_or_nothing_when_an_id_is_missing(self) -> None:
        sample_id = await self.client.create_pending(make_sample())

        with self.assertRaisesRegex(D1NotFoundError, "999"):
            await self.client.label_samples([sample_id, 999], "ham", 222)

        record = await self.client.get(sample_id)
        self.assertEqual(record.status, "pending")
        self.assertIsNone(record.label)
        self.assertIsNone(record.reviewed_at)
        self.assertIsNone(record.reviewed_by)

    async def test_review_message_reference_is_stored(self) -> None:
        sample_id = await self.client.create_pending(make_sample())

        await self.client.set_review_message(sample_id, 12345, 678)

        record = await self.client.get(sample_id)
        self.assertEqual((record.review_chat_id, record.review_message_id), (12345, 678))

    async def test_review_missing_sample_is_explicit(self) -> None:
        with self.assertRaises(D1NotFoundError):
            await self.client.review(999, "spam", 12345)

    async def test_stats_and_stable_paginated_export(self) -> None:
        ids = []
        for message_id, label in ((3, "spam"), (1, "ham"), (2, "spam")):
            sample_id = await self.client.create_pending(make_sample(message_id=message_id))
            ids.append(sample_id)
            await self.client.review(sample_id, label, 12345)
        await self.client.create_pending(make_sample(message_id=4))

        stats = await self.client.stats()
        exported = await self.client.export_reviewed(page_size=2)

        self.assertEqual((stats.total, stats.pending, stats.reviewed, stats.spam, stats.ham), (4, 1, 3, 2, 1))
        self.assertEqual([record.id for record in exported], sorted(ids))

    async def test_all_sql_values_are_sent_as_params(self) -> None:
        sample = make_sample()
        await self.client.create_pending(sample)
        payload = json.loads(self.transport.requests[0].content)

        self.assertIn("VALUES (?, ?, ?, ?, ?", payload["sql"])
        self.assertNotIn(sample.message.text, payload["sql"])
        self.assertIn(sample.message.text, payload["params"])
        self.assertTrue(all(isinstance(param, str) for param in payload["params"]))
        self.assertEqual(self.transport.requests[0].headers["Authorization"], "Bearer secret-token")


class D1ResponseHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_transient_http_error(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(503, request=request)
            return httpx.Response(
                200,
                request=request,
                json={"success": True, "result": [{"success": True, "results": []}]},
            )

        client = make_client(handler, max_retries=1)
        try:
            with self.assertNoLogs("spamdet.d1", level="WARNING"):
                self.assertEqual(await client.export_reviewed(), [])
            self.assertEqual(calls, 2)
        finally:
            await client._http.aclose()

    async def test_final_http_error_logs_status_without_request_or_response(self) -> None:
        sample = make_sample()
        for status, attempts in ((403, 1), (503, 2)):
            with self.subTest(status=status):
                calls = 0

                def handler(request: httpx.Request) -> httpx.Response:
                    nonlocal calls
                    calls += 1
                    self.assertIn(sample.message.text, json.loads(request.content)["params"])
                    return httpx.Response(status, text=f"secret-token {sample.message.text}")

                client = make_client(handler, max_retries=1)
                try:
                    with self.assertLogs("spamdet.d1", level="WARNING") as logs:
                        with self.assertRaises(D1HTTPError):
                            await client.create_pending(sample)
                    self.assertEqual(calls, attempts)
                    self.assertEqual(logs.output, [
                        f"WARNING:spamdet.d1:D1 请求失败 http_status={status} attempts={attempts}"
                    ])
                finally:
                    await client._http.aclose()

    async def test_http_200_top_level_business_failure(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                request=request,
                json={"success": False, "errors": [{"code": 7500, "message": "query failed"}]},
            )

        client = make_client(handler)
        try:
            with self.assertRaisesRegex(D1APIError, "7500"):
                await client.stats()
        finally:
            await client._http.aclose()

    async def test_http_200_statement_failure(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                request=request,
                json={"success": True, "result": [{"success": False, "error": "bad SQL"}]},
            )

        client = make_client(handler)
        try:
            with self.assertRaises(D1APIError):
                await client.stats()
        finally:
            await client._http.aclose()

    async def test_network_error_logs_type_without_exception_details(self) -> None:
        sample = make_sample()
        for error_type, attempts in ((httpx.ConnectTimeout, 2), (httpx.RemoteProtocolError, 1)):
            with self.subTest(error_type=error_type.__name__):
                calls = 0

                def handler(request: httpx.Request) -> httpx.Response:
                    nonlocal calls
                    calls += 1
                    raise error_type(f"secret-token {sample.message.text}", request=request)

                client = make_client(handler, max_retries=1)
                try:
                    with self.assertLogs("spamdet.d1", level="WARNING") as logs:
                        with self.assertRaises(D1HTTPError) as caught:
                            await client.create_pending(sample)
                    self.assertEqual(calls, attempts)
                    self.assertEqual(logs.output, [
                        f"WARNING:spamdet.d1:D1 请求失败 error_type={error_type.__name__} attempts={attempts}"
                    ])
                    formatted_error = "".join(traceback.format_exception(caught.exception))
                    self.assertNotIn("secret-token", formatted_error)
                    self.assertNotIn(sample.message.text, formatted_error)
                finally:
                    await client._http.aclose()


class D1ConfigTests(unittest.TestCase):
    def test_single_admin_config_is_required_when_enabled(self) -> None:
        with self.assertRaisesRegex(ConfigError, "SPAM_ADMIN_ID"):
            SpamLearningConfig.from_env({"SPAM_LEARNING_ENABLED": "true"})

        config = SpamLearningConfig.from_env(
            {
                "SPAM_LEARNING_ENABLED": "true",
                "SPAM_ADMIN_ID": "12345",
                "D1_ACCOUNT_ID": "account",
                "D1_DATABASE_ID": "database",
                "D1_API_TOKEN": "token",
            }
        )
        self.assertEqual(config.admin_id, 12345)

    def test_single_admin_config_rejects_lists(self) -> None:
        with self.assertRaisesRegex(ConfigError, "SPAM_ADMIN_ID"):
            SpamLearningConfig.from_env({"SPAM_ADMIN_ID": "123,456"})

    def test_capture_config_defaults_and_overrides(self) -> None:
        defaults = SpamLearningConfig.from_env({})
        self.assertEqual(
            (
                defaults.capture_queue_size,
                defaults.capture_workers,
                defaults.bio_timeout_seconds,
                defaults.bio_cache_ttl_seconds,
                defaults.bio_cache_size,
                defaults.capture_shutdown_timeout_seconds,
            ),
            (100, 2, 2.0, 300.0, 1000, 5.0),
        )
        self.assertFalse(defaults.review_dedupe_enabled)
        self.assertEqual(defaults.review_dedupe_ttl_seconds, 604800)
        self.assertEqual(defaults.review_dedupe_lease_seconds, 60)
        configured = SpamLearningConfig.from_env(
            {
                "SPAM_CAPTURE_QUEUE_SIZE": "7",
                "SPAM_CAPTURE_WORKERS": "3",
                "SPAM_INFERENCE_CONCURRENCY": "4",
                "SPAM_BIO_TIMEOUT_SECONDS": "1.5",
                "SPAM_BIO_CACHE_TTL_SECONDS": "60",
                "SPAM_BIO_CACHE_SIZE": "25",
                "SPAM_CAPTURE_SHUTDOWN_TIMEOUT_SECONDS": "4",
                "SPAM_REVIEW_DEDUPE_ENABLED": "true",
                "SPAM_REVIEW_DEDUPE_TTL_SECONDS": "900",
                "SPAM_REVIEW_DEDUPE_LEASE_SECONDS": "30",
            }
        )
        self.assertEqual(configured.capture_queue_size, 7)
        self.assertEqual(configured.capture_workers, 3)
        self.assertEqual(configured.inference_concurrency, 4)
        self.assertEqual(configured.bio_timeout_seconds, 1.5)
        self.assertEqual(configured.bio_cache_ttl_seconds, 60.0)
        self.assertEqual(configured.bio_cache_size, 25)
        self.assertEqual(configured.capture_shutdown_timeout_seconds, 4.0)
        self.assertTrue(configured.review_dedupe_enabled)
        self.assertEqual(configured.review_dedupe_ttl_seconds, 900)
        self.assertEqual(configured.review_dedupe_lease_seconds, 30)

    def test_capture_config_rejects_non_positive_values(self) -> None:
        with self.assertRaisesRegex(ConfigError, "SPAM_CAPTURE_QUEUE_SIZE"):
            SpamLearningConfig.from_env({"SPAM_CAPTURE_QUEUE_SIZE": "0"})
        with self.assertRaisesRegex(ConfigError, "SPAM_INFERENCE_CONCURRENCY"):
            SpamLearningConfig.from_env({"SPAM_INFERENCE_CONCURRENCY": "0"})
        with self.assertRaisesRegex(ConfigError, "SPAM_REVIEW_DEDUPE_TTL_SECONDS"):
            SpamLearningConfig.from_env(
                {
                    "SPAM_REVIEW_DEDUPE_TTL_SECONDS": "10",
                    "SPAM_REVIEW_DEDUPE_LEASE_SECONDS": "20",
                }
            )

    def test_d1_config_can_be_required_while_feature_is_disabled(self) -> None:
        config = SpamLearningConfig.from_env(
            {
                "D1_ACCOUNT_ID": "account",
                "D1_DATABASE_ID": "database",
                "D1_API_TOKEN": "token",
            }
        )
        self.assertFalse(config.enabled)
        self.assertEqual(config.require_d1(), ("account", "database", "token"))

    def test_missing_d1_config_is_explicit(self) -> None:
        config = SpamLearningConfig.from_env({})
        with self.assertRaisesRegex(ConfigError, "D1_ACCOUNT_ID, D1_DATABASE_ID, D1_API_TOKEN"):
            config.require_d1()


if __name__ == "__main__":
    unittest.main()
