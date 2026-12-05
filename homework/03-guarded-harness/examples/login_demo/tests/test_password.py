import pytest

from demo_auth.password import PasswordError, hash_password, verify_password


def test_hash_is_salt_randomized():
    first = hash_password("correct horse battery")
    second = hash_password("correct horse battery")
    assert first != second
    assert first.startswith("pbkdf2_sha256$")


def test_verify_accepts_the_right_password():
    assert verify_password("correct horse battery", hash_password("correct horse battery"))


def test_verify_rejects_a_wrong_password():
    assert not verify_password("wrong password!", hash_password("correct horse battery"))


def test_verify_rejects_malformed_hash():
    assert not verify_password("correct horse battery", "not-a-hash")


def test_short_password_is_rejected():
    with pytest.raises(PasswordError):
        hash_password("short")
