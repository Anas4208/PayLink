from fastapi import FastAPI

from src.api.callbacks import router as callbacks_router

app = FastAPI()
app.include_router(callbacks_router)


@app.get("/health")
def health():
    return {"status": "UP"}
