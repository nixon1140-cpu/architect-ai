"""FastAPIアプリケーション本体（APIルーター）。

3つのエンドポイント（chat / submit_claude_json / export）と、
services層(ai_agents/iac_builder)・core層(exceptions/logging)が送出する
カスタム例外をHTTPステータスへマッピングする例外ハンドラを定義する。
仕様書 10章 参照。

DB接続:
    仕様書の確定設計判断により、同期SQLAlchemy + run_in_threadpool で統一する。
    ディレクトリ構成に専用の db.py が存在しないため、エンジン/セッション生成は
    このファイルに集約する。
"""

import json
import os
import uuid
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session as DBSession
from sqlalchemy.orm import sessionmaker

from app.core.exceptions import (
    ClaudeJSONValidationError,
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    InvalidStateTransitionError,
    OllamaConnectionError,
    OllamaModelNotFoundError,
)
from app.core.logging import get_logger, setup_logging
from app.core.security import (
    TokenError,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.models import (
    Message,
    MessageRole,
    Project,
    User,
)
from app.models import Session as SessionModel
from app.models import SessionState, is_valid_transition
from app.schemas import (
    ChatMessageRequest,
    ChatMessageResponse,
    ClaudeJSONSubmission,
    ClaudeRawSubmission,
    ClaudeSubmissionResponse,
    ProjectCreateRequest,
    ProjectCreateResponse,
    ProjectListItem,
    TokenResponse,
    UserLoginRequest,
    UserRegisterRequest,
    UserRegisterResponse,
    strip_json_fence,
)
from app.services.ai_agents import build_claude_handoff_prompt, run_hearing_turn
from app.services.iac_builder import IacFormat, build_iac_zip

setup_logging()
logger = get_logger(__name__)

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg2://architect:architect@db:5432/architectai"
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # フェーズA0でAlembicを導入して以降、スキーマ管理はAlembicのマイグレーション
    # （`alembic upgrade head`）に一本化する。ここでcreate_allを残すと、コンテナ
    # 再起動のたびにマイグレーション未適用のテーブルが先に作られてしまい、
    # 「実際にどの変更がマイグレーション経由で適用されたか」が分からなくなるため、
    # 起動時のcreate_all呼び出しは廃止した。
    logger.info("ArchitectAI backend起動完了")
    yield


app = FastAPI(title="ArchitectAI", lifespan=lifespan)

# CORSは http://localhost:4500 のみ許可（仕様書 10章）。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:4500"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 認証（フェーズA2）: 全エンドポイントでJWT認証を必須とする。
# auto_error=Falseとし、Authorizationヘッダ欠落時もFastAPI標準の403ではなく
# 401（未認証）で統一する。
# ---------------------------------------------------------------------------

bearer_scheme = HTTPBearer(auto_error=False)


def _get_user_by_id_sync(db: DBSession, user_id: uuid.UUID) -> Optional[User]:
    return db.get(User, user_id)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    db: DBSession = Depends(get_db),
) -> User:
    """Authorization: Bearer <JWT> を検証し、対応するユーザーを返す。

    トークン欠落・無効・期限切れ・対応ユーザー不在のいずれも401とする
    （どのケースかを区別して返すと情報漏洩になり得るため統一する）。
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="認証が必要です。")

    try:
        user_id = decode_access_token(credentials.credentials)
    except TokenError as exc:
        raise HTTPException(
            status_code=401, detail="トークンが無効、または有効期限が切れています。"
        ) from exc

    user = await run_in_threadpool(_get_user_by_id_sync, db, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(status_code=401, detail="トークンに対応するユーザーが見つかりません。")

    return user


# ---------------------------------------------------------------------------
# 例外ハンドラ: services層のカスタム例外を適切なHTTPステータスへマッピングする。
# 汎用500への握りつぶしは行わない。
# ---------------------------------------------------------------------------


@app.exception_handler(OllamaConnectionError)
async def handle_ollama_connection_error(request: Request, exc: OllamaConnectionError) -> JSONResponse:
    logger.error("Ollama接続エラー (502)", extra={"path": str(request.url)})
    return JSONResponse(
        status_code=502,
        content={"error": "ollama_connection_error", "message": exc.message},
    )


@app.exception_handler(OllamaModelNotFoundError)
async def handle_ollama_model_not_found_error(
    request: Request, exc: OllamaModelNotFoundError
) -> JSONResponse:
    logger.error(
        "Ollamaモデル不在エラー (404)", extra={"path": str(request.url), "model": exc.model_name}
    )
    return JSONResponse(
        status_code=404,
        content={"error": "ollama_model_not_found", "message": exc.message, "model": exc.model_name},
    )


@app.exception_handler(ClaudeJSONValidationError)
async def handle_claude_json_validation_error(
    request: Request, exc: ClaudeJSONValidationError
) -> JSONResponse:
    logger.warning(
        "Claude JSONバリデーションエラー (422)",
        extra={"path": str(request.url)},
    )
    return JSONResponse(
        status_code=422,
        content={"error": "claude_json_validation_error", "message": exc.message, "errors": exc.errors},
    )


@app.exception_handler(EmailAlreadyRegisteredError)
async def handle_email_already_registered_error(
    request: Request, exc: EmailAlreadyRegisteredError
) -> JSONResponse:
    logger.warning("メールアドレス重複エラー (409)", extra={"path": str(request.url)})
    return JSONResponse(
        status_code=409,
        content={"error": "email_already_registered", "message": exc.message},
    )


@app.exception_handler(InvalidCredentialsError)
async def handle_invalid_credentials_error(
    request: Request, exc: InvalidCredentialsError
) -> JSONResponse:
    logger.warning("認証失敗エラー (401)", extra={"path": str(request.url)})
    return JSONResponse(
        status_code=401,
        content={"error": "invalid_credentials", "message": exc.message},
    )


@app.exception_handler(InvalidStateTransitionError)
async def handle_invalid_state_transition_error(
    request: Request, exc: InvalidStateTransitionError
) -> JSONResponse:
    logger.warning(
        "不正な状態遷移エラー (409)",
        extra={"path": str(request.url)},
    )
    return JSONResponse(
        status_code=409,
        content={
            "error": "invalid_state_transition",
            "message": exc.message,
            "current_state": exc.current_state,
            "target_state": exc.target_state,
        },
    )


# ---------------------------------------------------------------------------
# DBアクセス用の同期ヘルパー（run_in_threadpool経由で呼び出す）。
# ---------------------------------------------------------------------------


def _get_user_by_email_sync(db: DBSession, email: str) -> Optional[User]:
    stmt = select(User).where(User.email == email)
    return db.execute(stmt).scalar_one_or_none()


def _create_user_sync(db: DBSession, email: str, password: str) -> User:
    if _get_user_by_email_sync(db, email) is not None:
        raise EmailAlreadyRegisteredError(email)

    user = User(email=email, hashed_password=hash_password(password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _authenticate_user_sync(db: DBSession, email: str, password: str) -> User:
    user = _get_user_by_email_sync(db, email)
    if user is None or not verify_password(password, user.hashed_password):
        raise InvalidCredentialsError()
    return user


def _get_session_sync(db: DBSession, session_id: uuid.UUID, user_id: uuid.UUID) -> SessionModel:
    """指定ユーザー自身のプロジェクトに属するセッションのみを取得する。

    他ユーザーのセッション（存在はするが所有者が違う）へのアクセスも、
    存在しないセッションへのアクセスも、区別せず同じ404として扱う
    （他ユーザーのプロジェクトの存在有無を推測させないための設計判断）。
    """
    stmt = (
        select(SessionModel)
        .join(Project, Project.id == SessionModel.project_id)
        .where(SessionModel.id == session_id, Project.user_id == user_id)
    )
    session = db.execute(stmt).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail=f"session '{session_id}' が見つかりません。")
    return session


def _persist_message_sync(
    db: DBSession, session_id: uuid.UUID, role: MessageRole, content: str
) -> Message:
    message = Message(session_id=session_id, role=role, content=content)
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def _transition_state_sync(db: DBSession, session: SessionModel, target_state: SessionState) -> None:
    if not is_valid_transition(session.current_state, target_state):
        raise InvalidStateTransitionError(session.current_state.value, target_state.value)
    session.current_state = target_state
    db.add(session)
    db.commit()
    db.refresh(session)


def _get_latest_message_by_role_sync(
    db: DBSession, session_id: uuid.UUID, role: MessageRole
) -> Optional[Message]:
    stmt = (
        select(Message)
        .where(Message.session_id == session_id, Message.role == role)
        .order_by(Message.id.desc())
        .limit(1)
    )
    return db.execute(stmt).scalar_one_or_none()


def _list_projects_sync(
    db: DBSession,
    user_id: uuid.UUID,
) -> list[tuple[Project, SessionModel, Optional[str], Optional[str]]]:
    """ログイン中ユーザー自身のプロジェクト一覧を、各プロジェクトの最新セッションと
    合わせて取得する（他ユーザーのプロジェクトは含めない）。

    現行仕様では1プロジェクトにつき常にセッションが1件（作成時に自動生成）
    しか存在しないが、将来の複数セッション化を見越して「最新のupdated_at」の
    セッションを選ぶ形にしておく。

    セッションがCLAUDE_REVIEW状態の場合のみ、画面リロード時の復元用に
    直近のClaude Webハンドオフプロンプト（chatエンドポイントが既に
    role=systemとしてmessagesへ保存している）を合わせて返す。
    セッションがCOMPLETED状態の場合のみ、確定済みJSON（整形済み文字列）を
    合わせて返す（submit_claude_json、または後続のedit_claude_jsonが
    保存した最新のrole=systemメッセージ。/exportと同じ「最新のrole=system」
    という考え方を踏襲している）。CLAUDE_REVIEWとCOMPLETEDはcurrent_stateで
    完全に排他なので、両者のrole=systemメッセージが混同されることはない。
    新規のDBスキーマ変更は行わず、既存のmessagesテーブル・既存role値の
    読み取りのみで実現している。
    """
    latest_session_subq = (
        select(
            SessionModel.project_id,
            func.max(SessionModel.updated_at).label("max_updated_at"),
        )
        .group_by(SessionModel.project_id)
        .subquery()
    )
    stmt = (
        select(Project, SessionModel)
        .join(SessionModel, SessionModel.project_id == Project.id)
        .join(
            latest_session_subq,
            (SessionModel.project_id == latest_session_subq.c.project_id)
            & (SessionModel.updated_at == latest_session_subq.c.max_updated_at),
        )
        .where(Project.user_id == user_id)
        .order_by(SessionModel.updated_at.desc())
    )
    rows = db.execute(stmt).all()

    results: list[tuple[Project, SessionModel, Optional[str], Optional[str]]] = []
    for project, session in rows:
        handoff_prompt: Optional[str] = None
        claude_json_content: Optional[str] = None

        if session.current_state == SessionState.CLAUDE_REVIEW:
            latest_system_message = _get_latest_message_by_role_sync(
                db, session.id, MessageRole.SYSTEM
            )
            handoff_prompt = (
                latest_system_message.content if latest_system_message else None
            )
        elif session.current_state == SessionState.COMPLETED:
            latest_system_message = _get_latest_message_by_role_sync(
                db, session.id, MessageRole.SYSTEM
            )
            if latest_system_message:
                try:
                    claude_json_content = json.dumps(
                        json.loads(latest_system_message.content),
                        indent=2,
                        ensure_ascii=False,
                    )
                except json.JSONDecodeError:
                    # 通常発生しないはずだが、万一に備えて生の内容をそのまま返す。
                    claude_json_content = latest_system_message.content

        results.append((project, session, handoff_prompt, claude_json_content))
    return results


def _create_project_and_session_sync(
    db: DBSession, title: str, user_id: uuid.UUID
) -> tuple[Project, SessionModel]:
    """projectsを1件作成し、続けて紐づくsessionsを1件（current_state=HEARING）自動作成する。"""
    project = Project(title=title, user_id=user_id)
    db.add(project)
    db.flush()  # session作成前にproject.idを確定させる

    session = SessionModel(project_id=project.id, current_state=SessionState.HEARING)
    db.add(session)
    db.commit()
    db.refresh(project)
    db.refresh(session)
    return project, session


def _get_project_sync(db: DBSession, project_id: uuid.UUID, user_id: uuid.UUID) -> Project:
    """指定ユーザー自身が所有するプロジェクトのみを取得する。

    他ユーザーのプロジェクト（存在するが所有者が違う）へのアクセスも、
    存在しないプロジェクトへのアクセスも、区別せず同じ404として扱う
    （他ユーザーのプロジェクトの存在有無を推測させないための設計判断）。
    """
    stmt = select(Project).where(Project.id == project_id, Project.user_id == user_id)
    project = db.execute(stmt).scalar_one_or_none()
    if project is None:
        raise HTTPException(status_code=404, detail=f"project '{project_id}' が見つかりません。")
    return project


def _delete_project_sync(db: DBSession, project_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """プロジェクトと、紐づくsessions・messagesを削除する。

    models.pyのDB外部キー自体には ondelete="CASCADE" は設定されていない
    （Project.sessions / Session.messages は SQLAlchemy ORM側の
    cascade="all, delete-orphan" のみ）。db.delete(project) をORM経由で
    呼ぶことで、SQLAlchemyがmessages -> sessions -> projectsの順に
    個別のDELETE文を発行する（DBのON DELETE句には依存しない）。
    """
    project = _get_project_sync(db, project_id, user_id)
    db.delete(project)
    db.commit()


# ---------------------------------------------------------------------------
# エンドポイント
# ---------------------------------------------------------------------------


@app.post("/api/v1/auth/register", response_model=UserRegisterResponse, status_code=201)
async def register(
    body: UserRegisterRequest,
    db: DBSession = Depends(get_db),
) -> UserRegisterResponse:
    """新規ユーザー登録エンドポイント。登録のみを行い、トークンは発行しない
    （ログインは別途 /api/v1/auth/login を呼び出す）。パスワードリセット・
    メール確認機能は今回のスコープ外。"""
    logger.info("auth/registerリクエストを受信しました", extra={"email": body.email})

    user = await run_in_threadpool(_create_user_sync, db, body.email, body.password)

    logger.info("ユーザーを登録しました", extra={"user_id": str(user.id)})

    return UserRegisterResponse(user_id=str(user.id), email=user.email)


@app.post("/api/v1/auth/login", response_model=TokenResponse)
async def login(
    body: UserLoginRequest,
    db: DBSession = Depends(get_db),
) -> TokenResponse:
    """ログインエンドポイント。認証成功時、有効期限24時間のJWTを発行する。"""
    logger.info("auth/loginリクエストを受信しました", extra={"email": body.email})

    user = await run_in_threadpool(_authenticate_user_sync, db, body.email, body.password)
    token, expires_at = create_access_token(str(user.id))

    logger.info("ログインに成功しました", extra={"user_id": str(user.id)})

    return TokenResponse(access_token=token, expires_at=expires_at)


@app.post("/api/v1/projects", response_model=ProjectCreateResponse, status_code=201)
async def create_project(
    body: ProjectCreateRequest,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ProjectCreateResponse:
    """プロジェクトを新規作成し、紐づくセッション（HEARING状態）を1件自動作成する。

    仕様書には明記されていなかったが、フロントエンドが画面を開いた直後に
    project_id / session_id をそのまま使って /chat を呼び出せるようにするための
    起点エンドポイントとして追加した。フェーズA2以降、作成したプロジェクトは
    ログイン中のユーザーに紐づける。
    """
    logger.info(
        "projectsリクエストを受信しました",
        extra={"title": body.title, "user_id": str(current_user.id)},
    )

    project, session = await run_in_threadpool(
        _create_project_and_session_sync, db, body.title, current_user.id
    )

    logger.info(
        "プロジェクト・セッションを作成しました",
        extra={"session_id": str(session.id), "project_id": str(project.id)},
    )

    return ProjectCreateResponse(
        project_id=str(project.id),
        session_id=str(session.id),
        title=project.title,
        current_state=session.current_state.value,
    )


@app.get("/api/v1/projects", response_model=list[ProjectListItem])
async def list_projects(
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ProjectListItem]:
    """プロジェクト一覧エンドポイント。ログイン中ユーザー自身のプロジェクトのみを
    対象とし、各プロジェクトの最新セッション状態も併せて返す。

    フロントエンドはこの結果を使って、左パネルの一覧表示と、
    localStorageに保存されたsession_idの生存確認（状態復元）の両方を行う。
    """
    logger.info("projects一覧リクエストを受信しました", extra={"user_id": str(current_user.id)})

    rows = await run_in_threadpool(_list_projects_sync, db, current_user.id)

    return [
        ProjectListItem(
            project_id=str(project.id),
            title=project.title,
            created_at=project.created_at,
            session_id=str(session.id),
            current_state=session.current_state.value,
            updated_at=session.updated_at,
            claude_handoff_prompt=handoff_prompt,
            claude_json_content=claude_json_content,
        )
        for project, session, handoff_prompt, claude_json_content in rows
    ]


@app.delete("/api/v1/projects/{project_id}", status_code=204)
async def delete_project(
    project_id: uuid.UUID,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """プロジェクト削除エンドポイント。紐づくsessions・messagesも合わせて削除する。
    ログイン中ユーザー自身が所有するプロジェクトのみ削除できる。"""
    logger.info(
        "project削除リクエストを受信しました",
        extra={"project_id": str(project_id), "user_id": str(current_user.id)},
    )

    await run_in_threadpool(_delete_project_sync, db, project_id, current_user.id)

    logger.info(
        "プロジェクトを削除しました（紐づくsessions/messagesも削除）",
        extra={"project_id": str(project_id)},
    )

    return Response(status_code=204)


def _proposal_not_allowed_error(current: SessionState) -> InvalidStateTransitionError:
    """構成案・ハンドオフ作成が許されない状態のときの409。文言には実際の状態を入れる。"""
    return InvalidStateTransitionError(
        current.value,
        SessionState.PROPOSED.value,
        message=f"現在の状態（{current.value}）では、構成案やハンドオフは作成できません。",
    )


@app.post("/api/v1/sessions/{session_id}/chat", response_model=ChatMessageResponse)
async def chat(
    session_id: uuid.UUID,
    body: ChatMessageRequest,
    request_proposal: bool = False,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ChatMessageResponse:
    """要件定義ヒアリング・提案エンドポイント。ログイン中ユーザー自身のプロジェクトに
    属するセッションのみ操作できる。

    request_proposal=False（既定）: 通常のヒアリング継続（HEARING状態でのみ許可）。
    request_proposal=True:
        - 現在HEARINGなら、PMに構成案を作成させてPROPOSEDへ遷移する（フェーズ1完了）。
        - 現在PROPOSEDなら、直近の提案をもとにClaude Web提出用プロンプトを作成し
          CLAUDE_REVIEWへ遷移する（フェーズ2ハンドオフ）。
    """
    logger.info(
        "chatリクエストを受信しました",
        extra={"session_id": str(session_id), "user_id": str(current_user.id)},
    )

    session = await run_in_threadpool(_get_session_sync, db, session_id, current_user.id)

    # 状態チェックはメッセージ保存より前に行う。拒否された操作を履歴に残さないため。
    if request_proposal:
        if session.current_state not in (SessionState.HEARING, SessionState.PROPOSED):
            raise _proposal_not_allowed_error(session.current_state)
    elif session.current_state != SessionState.HEARING:
        raise InvalidStateTransitionError(session.current_state.value, session.current_state.value)

    await run_in_threadpool(_persist_message_sync, db, session_id, MessageRole.USER, body.message)

    if request_proposal:
        if session.current_state == SessionState.HEARING:
            await run_in_threadpool(_transition_state_sync, db, session, SessionState.PROPOSED)
            logger.info(
                "状態遷移: HEARING -> PROPOSED",
                extra={"session_id": str(session_id)},
            )
            reply = await run_hearing_turn(body.message, str(session_id))
            await run_in_threadpool(_persist_message_sync, db, session_id, MessageRole.ASSISTANT, reply)
            return ChatMessageResponse(
                reply=reply, current_state=SessionState.PROPOSED.value, claude_handoff_prompt=None
            )

        if session.current_state == SessionState.PROPOSED:
            await run_in_threadpool(_transition_state_sync, db, session, SessionState.CLAUDE_REVIEW)
            logger.info(
                "状態遷移: PROPOSED -> CLAUDE_REVIEW",
                extra={"session_id": str(session_id)},
            )
            latest_proposal = await run_in_threadpool(
                _get_latest_message_by_role_sync, db, session_id, MessageRole.ASSISTANT
            )
            if latest_proposal is None:
                raise InvalidStateTransitionError(
                    SessionState.PROPOSED.value, SessionState.CLAUDE_REVIEW.value
                )

            handoff_prompt = build_claude_handoff_prompt(latest_proposal.content)
            await run_in_threadpool(
                _persist_message_sync, db, session_id, MessageRole.SYSTEM, handoff_prompt
            )
            return ChatMessageResponse(
                reply="Claude Webへの提出用プロンプトを生成しました。下記をコピーしてClaude Webに貼り付けてください。",
                current_state=SessionState.CLAUDE_REVIEW.value,
                claude_handoff_prompt=handoff_prompt,
            )

        # 上の事前チェックを通った場合は到達しない（防御用）。
        raise _proposal_not_allowed_error(session.current_state)

    # 通常のヒアリング継続（HEARING 状態のみ。上の事前チェックで確認済み）。
    reply = await run_hearing_turn(body.message, str(session_id))
    await run_in_threadpool(_persist_message_sync, db, session_id, MessageRole.ASSISTANT, reply)
    return ChatMessageResponse(
        reply=reply, current_state=SessionState.HEARING.value, claude_handoff_prompt=None
    )


@app.post(
    "/api/v1/sessions/{session_id}/submit_claude_json", response_model=ClaudeSubmissionResponse
)
async def submit_claude_json(
    session_id: uuid.UUID,
    body: ClaudeRawSubmission,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ClaudeSubmissionResponse:
    """Claude Web出力の受信・検証エンドポイント。ログイン中ユーザー自身のプロジェクトに
    属するセッションのみ操作できる。

    ```json フェンスの除去 -> JSONパース -> Pydanticバリデーションの順に処理し、
    いずれかに失敗した場合は具体的な異常箇所を含む ClaudeJSONValidationError を送出する。
    """
    logger.info(
        "submit_claude_jsonリクエストを受信しました",
        extra={"session_id": str(session_id), "user_id": str(current_user.id)},
    )

    session = await run_in_threadpool(_get_session_sync, db, session_id, current_user.id)

    if session.current_state != SessionState.CLAUDE_REVIEW:
        raise InvalidStateTransitionError(session.current_state.value, SessionState.COMPLETED.value)

    cleaned_text = strip_json_fence(body.raw_text)

    try:
        parsed = json.loads(cleaned_text)
    except json.JSONDecodeError as exc:
        logger.warning(
            "Claude JSON解析エラー（フェンス除去後もJSONとして不正）",
            extra={"session_id": str(session_id)},
        )
        raise ClaudeJSONValidationError(
            f"JSONとして解析できませんでした: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from exc

    try:
        submission = ClaudeJSONSubmission(**parsed)
    except PydanticValidationError as exc:
        logger.warning(
            "Claude JSONバリデーションエラー（フィールド/型不正）",
            extra={"session_id": str(session_id)},
        )
        raise ClaudeJSONValidationError(
            "Claude Web出力JSONのバリデーションに失敗しました。",
            # include_context=False: カスタムバリデータがValueErrorで送出した場合、
            # デフォルトのerrors()はctx内に生の例外オブジェクトを含めてしまい、
            # JSONResponseへのシリアライズ時にTypeErrorでクラッシュするため除外する。
            errors=exc.errors(include_context=False),
        ) from exc

    await run_in_threadpool(
        _persist_message_sync,
        db,
        session_id,
        MessageRole.SYSTEM,
        submission.model_dump_json(),
    )
    await run_in_threadpool(_transition_state_sync, db, session, SessionState.COMPLETED)
    logger.info(
        "状態遷移: CLAUDE_REVIEW -> COMPLETED",
        extra={"session_id": str(session_id)},
    )

    return ClaudeSubmissionResponse(status="ok", current_state=SessionState.COMPLETED.value)


@app.put(
    "/api/v1/sessions/{session_id}/edit_claude_json", response_model=ClaudeSubmissionResponse
)
async def edit_claude_json(
    session_id: uuid.UUID,
    body: ClaudeRawSubmission,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ClaudeSubmissionResponse:
    """確定済みJSONの直接編集・再生成エンドポイント（仕様書 Step2）。
    ログイン中ユーザー自身のプロジェクトに属するセッションのみ操作できる。

    Claude Web等によるレビュー（Human-in-the-Loop）を意図的にバイパスし、
    ユーザーが確定済みJSONを直接書き換えられるようにする設計判断であり、
    追加の承認フローや確認ダイアログはここでは挿入しない。

    対象セッションがCOMPLETED状態であることを確認したうえで、
    submit_claude_jsonと同じバリデーション（```json フェンスの除去 ->
    JSONパース -> Pydanticバリデーション、services[].name等の既存の
    サニタイズを含む）を再適用する。検証成功後は新しいrole=systemメッセージ
    として追記保存する（既存の確定JSONメッセージは削除せず履歴として残す。
    /exportは既存仕様通り常に最新のrole=systemメッセージを使う）。
    状態遷移は発生しない（COMPLETED状態のまま）。
    """
    logger.info(
        "edit_claude_jsonリクエストを受信しました",
        extra={"session_id": str(session_id), "user_id": str(current_user.id)},
    )

    session = await run_in_threadpool(_get_session_sync, db, session_id, current_user.id)

    if session.current_state != SessionState.COMPLETED:
        raise InvalidStateTransitionError(session.current_state.value, SessionState.COMPLETED.value)

    cleaned_text = strip_json_fence(body.raw_text)

    try:
        parsed = json.loads(cleaned_text)
    except json.JSONDecodeError as exc:
        logger.warning(
            "edit_claude_json JSON解析エラー（フェンス除去後もJSONとして不正）",
            extra={"session_id": str(session_id)},
        )
        raise ClaudeJSONValidationError(
            f"JSONとして解析できませんでした: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from exc

    try:
        submission = ClaudeJSONSubmission(**parsed)
    except PydanticValidationError as exc:
        logger.warning(
            "edit_claude_json バリデーションエラー（フィールド/型不正）",
            extra={"session_id": str(session_id)},
        )
        raise ClaudeJSONValidationError(
            "編集後のJSONのバリデーションに失敗しました。",
            # include_context=False: submit_claude_jsonと同じ理由
            # （生の例外オブジェクトを含めるとJSONResponseへのシリアライズで
            # TypeErrorになるため除外する）。
            errors=exc.errors(include_context=False),
        ) from exc

    await run_in_threadpool(
        _persist_message_sync,
        db,
        session_id,
        MessageRole.SYSTEM,
        submission.model_dump_json(),
    )
    logger.info(
        "確定済みJSONを編集・再保存しました（current_stateはCOMPLETEDのまま変更なし）",
        extra={"session_id": str(session_id)},
    )

    return ClaudeSubmissionResponse(status="ok", current_state=SessionState.COMPLETED.value)


@app.get("/api/v1/sessions/{session_id}/export")
async def export(
    session_id: uuid.UUID,
    output_format: IacFormat = "docker-compose",
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """確定した構成のZIPダウンロードエンドポイント。ログイン中ユーザー自身の
    プロジェクトに属するセッションのみダウンロードできる。

    output_format クエリパラメータで出力形式を選択できる
    （"docker-compose"（既定）または "terraform"）。FastAPIがIacFormat
    （Literal型）に無い値を自動的に422で拒否する。
    """
    logger.info(
        "exportリクエストを受信しました",
        extra={
            "session_id": str(session_id),
            "user_id": str(current_user.id),
            "output_format": output_format,
        },
    )

    session = await run_in_threadpool(_get_session_sync, db, session_id, current_user.id)

    if session.current_state != SessionState.COMPLETED:
        raise HTTPException(
            status_code=400,
            detail=(
                f"セッションが完了していません（現在の状態: {session.current_state.value}）。"
                "先に submit_claude_json を完了させてください。"
            ),
        )

    latest_submission_message = await run_in_threadpool(
        _get_latest_message_by_role_sync, db, session_id, MessageRole.SYSTEM
    )
    if latest_submission_message is None:
        raise HTTPException(status_code=400, detail="提出済みの構成JSONが見つかりません。")

    submission_data = json.loads(latest_submission_message.content)
    submission = ClaudeJSONSubmission(**submission_data)

    zip_bytes = build_iac_zip(submission, output_format=output_format)
    logger.info(
        "ZIPを生成しました",
        extra={"session_id": str(session_id), "output_format": output_format},
    )

    filename = f"{submission.project_name}.zip"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
