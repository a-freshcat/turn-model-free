"""Guard the Raccoon distinction between quota and upstream temporary errors."""

import unittest
import re
from pathlib import Path


PACK = Path(__file__).resolve().parents[1] / "vendor" / "channel-pack" / "pack.js"


class RaccoonTemporaryRestrictionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = PACK.read_text(encoding="utf-8")
        start = cls.source.index("function isQuotaError(data)")
        end = cls.source.index("function isRaccoonTemporaryRestriction", start)
        cls.quota_function = cls.source[start:end]
        cls.quota_code = re.sub(r"//[^\n]*", "", cls.quota_function)

    def test_upstream_restriction_is_not_quota(self):
        self.assertNotIn("200109", self.quota_code)
        self.assertNotRegex(self.quota_code, r"/[^/]*(?:异常调用|非官方客户端)[^/]*/")
        self.assertIn("function isRaccoonTemporaryRestriction", self.source)
        self.assertNotIn("throwIfAllAccountsRateLimited(RACCOON, modelId)", self.source)
        self.assertIn('getAvailableAccount(RACCOON.id, modelId ?? "")', self.source)
        self.assertIn('getAvailableAccount(RACCOON.id, "", tried)', self.source)

    def test_http_and_sse_paths_use_temporary_error_code(self):
        self.assertIn("isTemporaryError: isRaccoonTemporaryRestriction", self.source)
        self.assertIn('"UPSTREAM_TEMPORARY", "TRANSPORT", "RATE_LIMIT"', self.source)
        self.assertIn("function raccoonTransientHttpStatus(status)", self.source)
        self.assertIn("status === 429", self.source)

    def test_official_request_shape_and_v1_fallback_are_present(self):
        self.assertIn('llmApiV1Prefix: "/api/web/llm/v1"', self.source)
        self.assertIn("function raccoonOfficialChatHeaders", self.source)
        self.assertIn('"x-client-channel": "official"', self.source)
        self.assertIn('"X-RACCOON-Turn-ID": crypto.randomUUID()', self.source)
        self.assertIn("if (isRaccoonTemporaryRestriction(authErrorPayload))", self.source)
        self.assertIn("raccoon_thinking_level", self.source)
        self.assertNotIn("raccoonThinkingExtraBody", self.source)
        self.assertIn('mode === "v1"', self.source)
        self.assertIn('body: buildBody(mode !== "v1")', self.source)
        self.assertIn("consumeRaccoonJson", self.source)

    def test_only_real_quota_writes_persistent_model_limit(self):
        self.assertIn(
            'if (accountId && !temporaryRestriction && error.code === "QUOTA_EXCEEDED")',
            self.source,
        )
        self.assertNotIn("RACCOON_RESTRICTION_COOLDOWN_MS", self.source)


if __name__ == "__main__":
    unittest.main()
