"""Central configuration. Everything reads from env vars or .env (python-dotenv)."""

import os

from dotenv import load_dotenv

load_dotenv()

def _yaml_default_model(alias: str, fallback: str = "") -> str:
    """Resolve the first non-local model candidate for `alias` from models.yaml."""
    try:
        import yaml

        path = os.getenv(
            "MODELS_YAML_PATH",
            os.path.join(os.path.dirname(__file__), "models.yaml"),
        )
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            for cand in (data.get("aliases") or {}).get(alias, []) or []:
                s = str(cand).strip()
                if s and not s.startswith(("local:", "ollama:")):
                    return s
    except Exception:
        pass
    return fallback


# --- LLM ---
MODELS_YAML_PATH = os.getenv(
    "MODELS_YAML_PATH", os.path.join(os.path.dirname(__file__), "models.yaml")
)
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "auto").lower()   # auto | groq | openai | gemini | ollama
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "") or _yaml_default_model("reasoning")
STT_PROVIDER = os.getenv("STT_PROVIDER", "auto").lower()     # auto | groq | local
GROQ_STT_MODEL = os.getenv("GROQ_STT_MODEL", "") or _yaml_default_model("stt")

# --- Phone ---
ADB_HOST = os.getenv("ADB_HOST", "127.0.0.1:5555")
PHONE_PIN = os.getenv("PHONE_PIN", "")          # used by voice flows only, never logged

# --- Identity & voice ---
ASSISTANT_NAME = os.getenv("ASSISTANT_NAME", "aarvi").lower()
_DEFAULT_WAKE_WORDS = (
    "aarvi,hey aarvi,come on aarvi,ok aarvi,aarbi,hey aarbi"
    if ASSISTANT_NAME == "aarvi"
    else f"{ASSISTANT_NAME},hey {ASSISTANT_NAME},come on {ASSISTANT_NAME},ok {ASSISTANT_NAME}"
)
WAKE_WORDS = [w.strip().lower() for w in os.getenv(
    "WAKE_WORDS", _DEFAULT_WAKE_WORDS).split(",") if w.strip()]
VOICE_ENABLED = os.getenv("VOICE_ENABLED", "1") == "1"
TTS_ENABLED = os.getenv("TTS_ENABLED", "1") == "1"
OPENWAKEWORD_MODEL = os.getenv("OPENWAKEWORD_MODEL", "").strip()
VOICE_MUTE_HOTKEY = os.getenv("VOICE_MUTE_HOTKEY", "<cmd>+<alt>+m").strip()

# --- Telegram ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_ALLOWED_USERS = set(int(x) for x in os.getenv("TG_ALLOWED_USERS", "").split(",") if x)

# --- Safety ---
# Commands matching these are refused unless ALLOW_DANGEROUS=1
ALLOW_DANGEROUS = os.getenv("ALLOW_DANGEROUS", "0") == "1"
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT", "120"))
# 'auto' = only read/low tools run without asking; 'paranoid' = confirm everything;
# 'trusted' = everything except critical asks
PERMISSION_MODE = os.getenv("PERMISSION_MODE", "auto")
DANGEROUS_PATTERNS = [
    "format ", "del /s", "rd /s", "remove-item -recurse", "rm -rf",
    "shutdown", "restart-computer", "diskpart", "cipher /w", "reg delete",
    "bcdedit", "vssadmin delete", "invoke-expression", "downloadstring",
    "-encodedcommand", " -enc ", "schtasks /create", "net user ",
    "mkfs", ":(){",
]

# --- Storage ---
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "jarvis.db")

SERVER_HOST = os.getenv("SERVER_HOST", "127.0.0.1")
SERVER_PORT = int(os.getenv("SERVER_PORT", "8000"))
API_TOKEN = os.getenv("JARVIS_API_TOKEN", "").strip()
