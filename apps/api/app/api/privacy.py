from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.exc import SQLAlchemyError

from ..auth.origin import require_allowed_origin
from ..auth.session import get_current_session
from ..privacy import DeletionError, erase, lock_database, prepare

router = APIRouter(prefix="/api/v1/privacy", tags=["privacy"], dependencies=[Depends(require_allowed_origin)])


class DeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acknowledge_uncertain: StrictBool = False
    token: str = Field(min_length=1, max_length=128)
    confirmation: str = Field(max_length=64)


def operation(request, payload=None):
    with request.app.state.database.session_factory() as db:
        try:
            lock_database(db)
            context = get_current_session(request, db)
            result = prepare(db, context.user) if payload is None else erase(db, context.user, payload.token, payload.confirmation, payload.acknowledge_uncertain)
            db.commit()
            return result
        except DeletionError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        except SQLAlchemyError as exc:
            raise HTTPException(409, "数据状态正在变化，请稍后重新预览") from exc


@router.post("/prepare")
def prepare_deletion(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return operation(request)


@router.delete("", status_code=204)
def delete_data(payload: DeleteRequest, request: Request):
    operation(request, payload)
    settings = request.app.state.settings
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(settings.session_cookie_name, path="/", secure=settings.session_cookie_secure,
                           httponly=True, samesite=settings.session_cookie_samesite)
    return response
