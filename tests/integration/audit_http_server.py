"""Run the production quality routes against an isolated E2E database/report directory."""
import os
from fastapi import FastAPI
from app.api.routers.quality_router import router
import uvicorn

app = FastAPI()
app.include_router(router)

@app.get('/health')
def health():
    return {'ready': True}

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=int(os.environ['AUDIT_E2E_PORT']))
