"""Secrets vault: API keys and credentials encrypted at rest with Fernet.

Master key comes from JARVIS_MASTER_KEY in env (or a key file created on first
run, permissive by default for a personal machine). Secrets are stored in
data/vault.json as ciphertext only. Skill code asks the vault; it never reads
.env directly.

    vault.set("github", "ghp_xxx")
    vault.get("github")          -> "ghp_xxx" or None
    vault.require("google")      -> raises VaultError if missing
"""

import base64
import json
import os

import config

_VAULT_FILE = os.path.join(config.DATA_DIR, "vault.json")
_fernet = None


def _key():
    global _fernet
    if _fernet is None:
        from cryptography.fernet import Fernet
        master = os.getenv("JARVIS_MASTER_KEY")
        keyfile = os.path.join(config.DATA_DIR, ".master.key")
        if not master and os.path.exists(keyfile):
            with open(keyfile) as f:
                master = f.read().strip()
        if not master:
            master = base64.urlsafe_b64encode(os.urandom(32)).decode()
            with open(keyfile, "w") as f:
                f.write(master)
        _fernet = Fernet(master.encode() if isinstance(master, str) else master)
    return _fernet


class VaultError(RuntimeError):
    pass


def set(name: str, value: str) -> str:
    tok = _key().encrypt(value.encode()).decode()
    store = _load()
    store[name] = tok
    _save(store)
    return f"Secret '{name}' stored (encrypted)."


def get(name: str) -> str | None:
    store = _load()
    tok = store.get(name)
    if tok is None:
        # fall back to env: VAULT_NAME or NAME
        return os.getenv(f"VAULT_{name.upper()}") or os.getenv(name.upper())
    try:
        return _key().decrypt(tok.encode()).decode()
    except Exception:
        return None


def require(name: str) -> str:
    v = get(name)
    if v is None:
        raise VaultError(f"Secret '{name}' is not in the vault. "
                         f"Add it: python -c \"import vault; vault.set('{name}', '...')\"")
    return v


def delete(name: str) -> str:
    store = _load()
    store.pop(name, None)
    _save(store)
    return f"Secret '{name}' removed."


def list_names() -> list[str]:
    return sorted(_load().keys())


def _load() -> dict:
    if os.path.exists(_VAULT_FILE):
        with open(_VAULT_FILE) as f:
            return json.load(f)
    return {}


def _save(store: dict):
    with open(_VAULT_FILE, "w") as f:
        json.dump(store, f)


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "set":
        print(set(sys.argv[2], input("value: ")))
    elif len(sys.argv) == 2:
        v = get(sys.argv[1])
        print(v if v else "(not set)")
    else:
        print("vaults:", ", ".join(list_names()) or "(empty)")
