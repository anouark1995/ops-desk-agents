from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI

from app.db import init_db
from app.router import router
from app.tracing import init_tracing

init_tracing()
init_db()

app = FastAPI(
    title="Ops Desk",
    description=(
        "A deterministic support workflow that drives LLM agents. Code decides the control "
        "flow and gates every side effect; the model supplies judgement inside those limits."
    ),
    version="0.1.0",
)

app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8300, reload=False)
