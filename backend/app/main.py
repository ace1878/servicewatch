from fastapi import FastAPI


app = FastAPI(title="ServiceWatch")


@app.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"status": "ok"}
