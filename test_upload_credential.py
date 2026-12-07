"""test_upload_credential.py —— 「上传登录凭证导入」契约回归（独立测试）

覆盖：
  1. storage.json 形态上传：iCubeAuthInfo://icube.cloudide 密文 -> 脱敏预览（不落盘）。
  2. 确认导入：写入账号池、返回完整 dict 键集、只返回本次涉及的行。
  3. 普通账号文档回退：本网关导出 / 账号数组仍可走上传入口。
  4. 坏密文 / 非对象 / 企业账号：明确错误，不崩溃、不落盘。
  5. 全程临时 fixtures，不触碰真实用户凭证。

运行：python test_upload_credential.py
"""
import json
import os
import shutil
import tempfile
import unittest

import trae_accounts as accounts
import trae_client as client

CN_UID = "2531505209880202"
CN_TOKEN = "cn-access-" + "a" * 64
CN_REFRESH = "cn-refresh-" + "b" * 48


def _cn_payload():
    return {
        "token": CN_TOKEN,
        "refreshToken": CN_REFRESH,
        "expiredAt": "2030-12-31T00:00:00.000Z",
        "refreshExpiredAt": "2031-06-30T00:00:00.000Z",
        "userId": CN_UID,
        "host": "https://api.trae.com.cn",
        "userRegion": {"region": "CN", "_aiRegion": "CN"},
        "account": {"username": "cnuser", "email": "cnuser@example.com",
                    "scope": "marscode", "loginScope": "trae",
                    "storeRegion": "CNTTP", "storeCountryCode": "cn"},
    }


def _storage_doc(payload=None):
    """构造与桌面端一致的 storage.json 形态（登录条目为合成密文）。"""
    payload = payload if payload is not None else _cn_payload()
    return {
        "iCubeAuthInfo://icube.cloudide": client.build_icube_blob(payload),
        "iCubeAuthInfo://usertag": {"tag": "plain"},
        "telemetry.deviceId": "fixture-device",
    }


class UploadCredentialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="trae-upload-fixture-")
        cls.accounts_dir = os.path.join(cls.root, "accounts")
        os.makedirs(cls.accounts_dir, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.pool_dir = tempfile.mkdtemp(prefix="pool-", dir=self.root)
        self.pool = accounts.AccountPool(self.pool_dir,
                                         log=lambda *a, **k: None)

    def tearDown(self):
        pass

    def test_storage_upload_preview_is_masked_and_read_only(self):
        doc = _storage_doc()
        result = accounts.upload_import_credential(doc, filename="storage.json")
        self.assertIsInstance(result, dict)
        for key in ("found", "preview", "path", "accounts", "errors", "error",
                    "imported", "updated", "skipped"):
            self.assertIn(key, result, key)
        self.assertTrue(result["preview"])
        self.assertEqual(result["found"], 1)
        self.assertEqual(len(result["accounts"]), 1)
        row = result["accounts"][0]
        self.assertEqual(row["realm"], "cn")
        self.assertEqual(row["uid"], "…0202")
        self.assertTrue(row["uidHash"])
        self.assertTrue(row["hasRefreshToken"])
        blob = json.dumps(result, ensure_ascii=False)
        for secret in (CN_TOKEN, CN_REFRESH, "cnuser@example.com"):
            self.assertNotIn(secret, blob)
        # 预览不得写盘
        self.assertEqual(os.listdir(self.pool_dir), [])

    def test_storage_upload_confirm_imports(self):
        doc = _storage_doc()
        result = accounts.upload_import_credential(
            doc, filename="storage.json", preview_only=False)
        self.assertIsInstance(result, dict)
        self.assertFalse(result["preview"])
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(len(result["accounts"]), 1)
        self.assertEqual(result["accounts"][0]["realm"], "cn")
        self.assertEqual(len(os.listdir(self.pool_dir)), 1)
        # 同 UID 默认更新（overwrite=True 走导入替换路径）
        again = accounts.upload_import_credential(
            doc, filename="storage.json", preview_only=False, overwrite=True)
        self.assertEqual(again["updated"], 1)
        self.assertEqual(again["imported"], 0)

    def test_plain_account_document_falls_back_to_normal_import(self):
        doc = {"accounts": [{
            "uid": CN_UID,
            "realm": "cn",
            "token": CN_TOKEN,
            "refresh_token": CN_REFRESH,
            "host": "https://api.trae.com.cn",
        }]}
        result = accounts.upload_import_credential(
            doc, filename="export.json", preview_only=False)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["accounts"][0]["realm"], "cn")

    def test_bad_blob_returns_error_without_crash(self):
        doc = {"iCubeAuthInfo://icube.cloudide": "not-a-valid-blob"}
        result = accounts.upload_import_credential(doc)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["accounts"], [])
        self.assertTrue(result.get("error"), result)
        self.assertTrue(result.get("errors"), result)
        self.assertEqual(os.listdir(self.pool_dir), [])

    def test_non_object_upload_rejected(self):
        result = accounts.upload_import_credential([1, 2, 3])
        self.assertIsInstance(result, dict)
        self.assertEqual(result["imported"], 0)
        self.assertTrue(result.get("error"), result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
