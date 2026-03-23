"""
Extract cookies from Chrome's local SQLite database on Windows.

Chrome 80+ encrypts cookie values with AES-256-GCM using a key stored in
the ``Local State`` JSON file. That key is itself encrypted with Windows DPAPI.
"""

import base64
import json
import os
import shutil
import sqlite3
import tempfile
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import win32crypt  # pywin32


def _get_chrome_local_state_path():
    return os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Google", "Chrome", "User Data", "Local State",
    )


def _get_chrome_cookie_db_path(profile="Default"):
    # Chrome 96+ moved cookies into a Network subfolder
    network_path = os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Google", "Chrome", "User Data", profile, "Network", "Cookies",
    )
    if os.path.exists(network_path):
        return network_path
    # Fallback for older Chrome versions
    return os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Google", "Chrome", "User Data", profile, "Cookies",
    )


def _get_encryption_key():
    """Read and decrypt Chrome's AES key from Local State."""
    with open(_get_chrome_local_state_path(), "r", encoding="utf-8") as f:
        local_state = json.load(f)
    encrypted_key = base64.b64decode(local_state["os_crypt"]["encrypted_key"])
    # Strip the 'DPAPI' prefix (first 5 bytes)
    encrypted_key = encrypted_key[5:]
    return win32crypt.CryptUnprotectData(encrypted_key, None, None, None, 0)[1]


def _decrypt_cookie_value(encrypted_value: bytes, key: bytes) -> str:
    """Decrypt a single cookie value."""
    if not encrypted_value:
        return ""
    # Chrome v80+ uses 'v10' or 'v20' prefix followed by a 12‑byte nonce then ciphertext
    if encrypted_value[:3] in (b"v10", b"v20"):
        nonce = encrypted_value[3:15]
        ciphertext = encrypted_value[15:]
        aesgcm = AESGCM(key)
        return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8", errors="replace")
    else:
        # Older DPAPI-only encryption
        try:
            return win32crypt.CryptUnprotectData(encrypted_value, None, None, None, 0)[1].decode("utf-8", errors="replace")
        except Exception:
            return ""


def get_cookies_for_domains(domains, profile="Default"):
    """
    Return a list of cookie dicts for the given domains (substring match).

    Each dict has the keys expected by ``driver.add_cookie()``:
    name, value, domain, path, secure, httpOnly, sameSite, expiry.

    Chrome must be **closed** before calling this function (the DB is locked
    while Chrome is running). We copy the DB to a temp file to be safe.
    """
    db_path = _get_chrome_cookie_db_path(profile)
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Chrome cookie database not found at {db_path}")

    key = _get_encryption_key()

    # Copy DB to a temp location to avoid locking issues
    tmp = tempfile.mktemp(suffix=".db")
    shutil.copy2(db_path, tmp)

    cookies = []
    try:
        conn = sqlite3.connect(tmp)
        cursor = conn.cursor()
        # Build WHERE clause using parameterized queries
        where_clauses = " OR ".join("host_key LIKE ?" for _ in domains)
        params = [f"%{d}%" for d in domains]
        cursor.execute(
            f"SELECT host_key, name, encrypted_value, path, is_secure, is_httponly, "
            f"samesite, expires_utc FROM cookies WHERE {where_clauses}",
            params,
        )
        for row in cursor.fetchall():
            host_key, name, encrypted_value, path, is_secure, is_httponly, samesite, expires_utc = row
            value = _decrypt_cookie_value(encrypted_value, key)
            if not value:
                continue

            same_site_map = {-1: "None", 0: "None", 1: "Lax", 2: "Strict"}
            cookie = {
                "name": name,
                "value": value,
                "domain": host_key,
                "path": path,
                "secure": bool(is_secure),
                "httpOnly": bool(is_httponly),
                "sameSite": same_site_map.get(samesite, "None"),
            }
            # Chrome stores expiry as microseconds since 1601-01-01; convert to Unix epoch
            if expires_utc and expires_utc > 0:
                # Chrome epoch offset: 11644473600 seconds
                cookie["expiry"] = int(expires_utc / 1_000_000) - 11644473600
            cookies.append(cookie)
        conn.close()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    return cookies
