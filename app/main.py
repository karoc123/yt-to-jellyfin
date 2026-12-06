"""FastAPI application entrypoint."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import __version__, actions, db, views, worker


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    db.run_migrations()
    tasks = [asyncio.create_task(worker.run_worker()), asyncio.create_task(worker.run_scheduler())]
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="yt-to-jellyfin", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
app.include_router(actions.router)
app.include_router(views.router)
