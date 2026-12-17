import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import WorkspaceXCredential


class CredentialUnavailable(RuntimeError):
    pass


def credential_cipher(encryption_key: str | None) -> Fernet:
    if not encryption_key:
        raise CredentialUnavailable("工作空间凭证加密密钥未配置")
    try:
        return Fernet(encryption_key.encode("ascii"))
    except (UnicodeEncodeError, ValueError) as exc:
        raise CredentialUnavailable("工作空间凭证加密密钥无效") from exc


def encrypt_workspace_x_token(token: str, encryption_key: str | None) -> tuple[str, str]:
    cipher = credential_cipher(encryption_key)
    ciphertext = cipher.encrypt(token.encode("utf-8")).decode("ascii")
    fingerprint = hmac.new(encryption_key.encode("ascii"), token.encode("utf-8"), hashlib.sha256).hexdigest()
    return ciphertext, fingerprint


def resolve_workspace_x_token(db: Session, workspace_id: str, encryption_key: str | None) -> str | None:
    credential = db.get(WorkspaceXCredential, workspace_id)
    if credential is None:
        return None
    try:
        return credential_cipher(encryption_key).decrypt(credential.encrypted_token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise CredentialUnavailable("工作空间凭证无法解密") from exc


def workspace_x_credentials_configured(db: Session, encryption_key: str | None) -> bool:
    try:
        credential_cipher(encryption_key)
    except CredentialUnavailable:
        return False
    return db.scalar(select(WorkspaceXCredential.workspace_id).limit(1)) is not None
