"""Per-account chat configuration. Credentials are encrypted outside run manifests."""
import os
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, update

from app.agents.model_routing import ResolvedRoute
from app.core.errors import DomainError
from app.core.models import Corpus, PersonalModel, Snapshot, User, uid


def encryption_key(settings, *, create=False):
    path = settings.storage_dir / ".personal-model.key"
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # Publish a fully written, owner-only file without overwriting a key
        # another API process may have initialized at the same time.
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp_path = temp.name
            temp.write(Fernet.generate_key())
        try:
            os.link(temp_path, path)
        except FileExistsError:
            pass
        finally:
            os.unlink(temp_path)
    return Fernet(path.read_bytes())


def lock_account(db, user_id):
    if db.bind.dialect.name == "sqlite":
        db.execute(update(User).where(User.id == user_id).values(disabled=User.disabled))
    else:
        db.scalar(select(User.id).where(User.id == user_id).with_for_update())


def save_personal_model(db, settings, user_id, base_url, model, api_key, enabled):
    lock_account(db, user_id)
    current = db.get(PersonalModel, user_id)
    if not api_key and (current is None or current.base_url != base_url):
        raise DomainError("首次配置或更换 API 地址时，请填写该地址的密钥", 422, "personal_model_key_required")
    if api_key:
        try:
            first_config = db.scalar(select(PersonalModel.user_id).limit(1)) is None
            cipher = encryption_key(settings, create=first_config)
            encrypted_key = cipher.encrypt(f"{user_id}:{api_key}".encode("ascii")).decode("ascii")
        except (OSError, ValueError):
            raise DomainError("无法保存个人模型密钥，请联系服务维护者", 503, "personal_model_key_unavailable") from None
    else:
        encrypted_key = current.encrypted_key
    if current is None:
        current = PersonalModel(user_id=user_id)
        db.add(current)
    changed = (current.base_url, current.model, current.enabled) != (base_url, model, enabled)
    if api_key or changed:
        current.revision = uid()
        current.base_url, current.model, current.enabled = base_url, model, enabled
        current.encrypted_key = encrypted_key
    db.commit()
    return current


def delete_personal_model(db, user_id):
    lock_account(db, user_id)
    current = db.get(PersonalModel, user_id)
    if current:
        db.delete(current)
    db.commit()


def personal_model_for_run(db, snapshot, user_id):
    if db.get(Corpus, snapshot.corpus_id).owner_id != user_id:
        return None
    return db.scalar(select(PersonalModel).where(PersonalModel.user_id == user_id, PersonalModel.enabled.is_(True)))


def check_personal_model(db, run):
    revision = run.config.get("personal_model_revision")
    if revision is None:
        return None
    current = db.scalar(select(PersonalModel).join(User, User.id == PersonalModel.user_id).join(
        Corpus, Corpus.owner_id == User.id).join(Snapshot, Snapshot.corpus_id == Corpus.id).where(
            Snapshot.id == run.snapshot_id, User.id == run.owner_id, User.disabled.is_(False),
            PersonalModel.enabled.is_(True), PersonalModel.revision == revision).execution_options(populate_existing=True))
    if current is None:
        raise DomainError("个人模型配置已更改或不可用，请将问题重新提交", 409, "personal_model_changed")
    return current


def personal_chat_route(current, api_key=""):
    return ResolvedRoute(current.model, current.base_url, api_key, "chat_completions")


def decrypt_personal_chat(settings, current):
    try:
        prefix = f"{current.user_id}:"
        plaintext = encryption_key(settings).decrypt(current.encrypted_key.encode("ascii")).decode("ascii")
        if not plaintext.startswith(prefix):
            raise ValueError
    except (OSError, ValueError, InvalidToken):
        raise DomainError("无法读取个人模型密钥，请联系服务维护者", 503, "personal_model_key_unavailable") from None
    return personal_chat_route(current, plaintext.removeprefix(prefix))
