"""レビュー資料とエージェントの読み取りで守るパス名。"""

from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from unicodedata import normalize

# 秘密のファイル名の唯一の一覧。claude の Read の拒否、反証役が示した位置の抜粋、
# レビューの対象の単位が引く。一覧に無い名前の秘密は拒めない
SECRET_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "*.p12",
    "credentials.json",
    "id_ecdsa",
    "id_dsa",
    "*.pfx",
    "*.jks",
    "*.keystore",
    ".git-credentials",
    ".htpasswd",
    "*.tfvars",
    "terraform.tfstate",
    ".dockerconfigjson",
)


def is_secret_file(path: str) -> bool:
    """パスの末尾の名前が SECRET_FILE_PATTERNS に当たるか。Read の拒否と同じ名前の見方。"""
    # 大文字小文字を区別しない FS では `.ENV` も同じファイルになるため、小文字にそろえる
    name = PurePosixPath(path.replace("\\", "/")).name.lower()
    return any(fnmatchcase(name, pattern.lower()) for pattern in SECRET_FILE_PATTERNS)


def read_path_key(path: str) -> str:
    # 大文字小文字や Unicode の合成が違っても、同じファイルを指しうる。
    return normalize("NFC", path).casefold()


def protected_read_path(path: str) -> bool:
    parts = read_path_key(path).split("/")
    return any(part == ".git" or is_secret_file(part) for part in parts) or (
        "/.claude/worktrees/" in f"/{'/'.join(parts)}/"
    )
