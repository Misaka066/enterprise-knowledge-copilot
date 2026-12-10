import unittest

from passlib.hash import bcrypt
from pydantic import ValidationError

from app.schemas.user import PasswordReset, UserCreate
from app.security import hash_password, pwd_context, verify_password


class SecurityTest(unittest.TestCase):
    def test_hash_and_verify_password(self) -> None:
        hashed = hash_password("admin-demo-2026")

        self.assertEqual("bcrypt_sha256", pwd_context.identify(hashed))
        self.assertTrue(verify_password("admin-demo-2026", hashed))
        self.assertFalse(verify_password("wrong", hashed))

    def test_max_length_unicode_password_is_not_truncated(self) -> None:
        password = "密" * 127 + "甲"
        same_bcrypt_prefix = "密" * 127 + "乙"
        hashed = hash_password(password)

        self.assertTrue(verify_password(password, hashed))
        self.assertFalse(verify_password(same_bcrypt_prefix, hashed))

    def test_legacy_bcrypt_hashes_remain_valid(self) -> None:
        legacy_hash = bcrypt.hash("legacy-password-2025")

        self.assertTrue(verify_password("legacy-password-2025", legacy_hash))

    def test_new_and_reset_passwords_share_length_policy(self) -> None:
        for password in ("x" * 11, "x" * 129):
            for model, payload in (
                (UserCreate, {"email": "user@example.com", "password": password}),
                (PasswordReset, {"password": password}),
            ):
                with self.subTest(model=model.__name__, length=len(password)):
                    with self.assertRaises(ValidationError) as raised:
                        model(**payload)
                    self.assertEqual(
                        "password_policy_violation",
                        raised.exception.errors()[0]["type"],
                    )

        for password in ("x" * 12, "x" * 128):
            with self.subTest(valid_length=len(password)):
                self.assertEqual(
                    password,
                    UserCreate(email="user@example.com", password=password).password,
                )
                self.assertEqual(password, PasswordReset(password=password).password)

        value = "密码短语-12345678"
        self.assertEqual(value, UserCreate(email="user@example.com", password=value).password)
        self.assertEqual(value, PasswordReset(password=value).password)


if __name__ == "__main__":
    unittest.main()
