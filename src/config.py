import os

from dotenv import load_dotenv


def get_env_variable(name: str) -> str:
    value = os.getenv(name)
    if value is None:
        raise ValueError(f"{name} environment variable is not set.")
    return value


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_csv(name: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


env_path = os.path.join(os.path.dirname(__file__), '..', '.env')
load_dotenv(dotenv_path=env_path)

# --- Misskey API関連 ---
TOKEN = get_env_variable('TOKEN')

INSTANCE_URL = get_env_variable('INSTANCE')

WS_URL = f'wss://{INSTANCE_URL}/streaming?i={TOKEN}'

# --- LLM関連 ---
LLM_ENABLE = os.getenv('LLM_ENABLE')
LLM_ENDPOINT = os.getenv('LLM_ENDPOINT')
LLM_API_KEY = os.getenv('LLM_API_KEY')
LLM_MODEL = os.getenv('LLM_MODEL')
LLM_REASONING_EFFORT = (os.getenv('LLM_REASONING_EFFORT') or '').strip().lower()
try:
    LLM_TIMEOUT = float(os.getenv('LLM_TIMEOUT', '60.0'))
except ValueError:
    LLM_TIMEOUT = 60.0


# --- Bot設定 ---
ADMIN_ID = os.getenv('ADMIN_ID')
MAX_NICKNAME_LENGTH = 10
# 同時に保持できるTodoリマインダー。1人あたりと全体の両方で制限する。
MAX_ACTIVE_TODOS_PER_USER = 5
MAX_ACTIVE_TODOS = 100

# タイムライン話題言及（独り言）機能（未設定時は無効）
TIMELINE_MONOLOGUE_ENABLE = _env_flag('TIMELINE_MONOLOGUE_ENABLE', default=False)
# FF内ユーザー情報の紹介機能（未設定時は無効）
FF_USER_INTRO_ENABLE = _env_flag('FF_USER_INTRO_ENABLE', default=False)

# Web検索機能（未設定時は無効）
WEB_SEARCH_ENABLE = _env_flag('WEB_SEARCH_ENABLE', default=False)
TAVILY_API_KEY = (os.getenv('TAVILY_API_KEY') or '').strip()
WEB_SEARCH_ENDPOINT = os.getenv('WEB_SEARCH_ENDPOINT', 'https://api.tavily.com/search')
try:
    WEB_SEARCH_TIMEOUT = float(os.getenv('WEB_SEARCH_TIMEOUT', '15.0'))
except ValueError:
    WEB_SEARCH_TIMEOUT = 15.0
WEB_SEARCH_MAX_RESULTS = 3
WEB_SEARCH_USER_COOLDOWN_SECONDS = 60.0
WEB_SEARCH_DAILY_LIMIT = 50
WEB_SEARCH_MAX_STEPS = 3
WEB_SEARCH_MAX_QUERY_LENGTH = 200
TIMELINE_MONOLOGUE_BUFFER_SIZE = 20
TIMELINE_MONOLOGUE_WINDOW_SECONDS = 7200.0
TIMELINE_MONOLOGUE_MIN_NOTES = 5
TIMELINE_MONOLOGUE_MIN_AUTHORS = 2
TIMELINE_MONOLOGUE_POST_COOLDOWN_SECONDS = 10800.0
TIMELINE_MONOLOGUE_EVAL_COOLDOWN_SECONDS = 1800.0

# 自鯖カスタム絵文字の視覚認識・リアクション活用機能（未設定時は無効）
CUSTOM_EMOJI_ENABLE = _env_flag('CUSTOM_EMOJI_ENABLE', default=False)
CUSTOM_EMOJI_CATEGORIES = _env_csv('CUSTOM_EMOJI_CATEGORIES')
CUSTOM_EMOJI_ALLOWLIST = _env_csv('CUSTOM_EMOJI_ALLOWLIST')
CUSTOM_EMOJI_PALETTE_MAX = 40
CUSTOM_EMOJI_PALETTE_CONTEXT_MAX = 20
CUSTOM_EMOJI_SCAN_BATCH_SIZE = 8
CUSTOM_EMOJI_CATALOG_TTL_SECONDS = 21600.0
CUSTOM_EMOJI_VISUAL_MAX_TEXT_CHARS = 20
CUSTOM_EMOJI_VISUAL_MAX_IMAGES = 2

# --- ファイルパス ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 旧JSONデータ。SQLiteへの移行元としてのみ使用する。
USER_DATA_FILE = os.path.join(BASE_DIR, '..', 'data', 'user_data.json')
USER_DB_FILE = os.getenv(
    'USER_DB_FILE', os.path.join(BASE_DIR, '..', 'data', 'user_data.sqlite3')
)
CUSTOM_EMOJI_DESCRIPTIONS_FILE = os.getenv(
    'CUSTOM_EMOJI_DESCRIPTIONS_FILE',
    os.path.join(BASE_DIR, '..', 'data', 'emoji_descriptions.json'),
)
