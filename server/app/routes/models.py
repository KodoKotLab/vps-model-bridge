from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import ALIASES
from app.errors import HEADERS, OpenAIError
from app.quota import snapshot

router = APIRouter()
_MODEL_IDS = ALIASES


def card(name):
    return {"id": name, "object": "model", "created": 0, "owned_by": "local"}


@router.get("/v1/models")
async def models(request: Request):
    return JSONResponse({"object": "list", "data": [card(m) for m in request.app.state.settings.chat_models]},
                        headers=HEADERS)


@router.get("/v1/models/{name}")
async def one_model(name: str, request: Request):
    if name not in request.app.state.settings.chat_models:
        raise OpenAIError("Unknown model", status_code=404, code="model_not_found")
    return JSONResponse(card(name), headers=HEADERS)


@router.get("/v1/usage")
async def usage():
    return JSONResponse(snapshot(), headers=HEADERS)
