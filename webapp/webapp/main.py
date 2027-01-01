"""
Pontora Outreach — admin dashboard.

Run locally:
    cd ~/code/enrollify-outreach
    source venv/bin/activate
    uvicorn webapp.webapp.main:app --reload --port 8000

Architecture:
- Reuses src/* modules directly (no duplication)
- Server-rendered HTML via Jinja2 templates
- HTMX for interactivity (no JS framework)
- Long jobs spawn subprocesses, write status to webapp/jobs/{id}.json
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# Make project root importable so we can use src/*
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from webapp.webapp import (
    routes_actions,
    routes_click_log,
    routes_coverage,
    routes_in_progress,
    routes_leads,
    routes_review,
    routes_outreach_sms,
    routes_saved_texts,
    routes_site_generator,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("webapp")

WEBAPP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEBAPP_DIR / "templates"
STATIC_DIR = WEBAPP_DIR / "static"
JOBS_DIR = WEBAPP_DIR / "jobs"
GENERATED_SITES_DIR = PROJECT_ROOT / "generated" / "full-sites" / "mocks"

JOBS_DIR.mkdir(exist_ok=True)
GENERATED_SITES_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Pontora Outreach Admin")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
# Serves generated full-site pages directly as static files — real photos
# and relative asset paths resolve for free since it's the same directory
# tree scripts/generate_full_site.py writes to (see routes_site_generator.py).
app.mount("/generated-sites/mocks", StaticFiles(directory=GENERATED_SITES_DIR, html=True), name="generated_sites")
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Clean up stale jobs on startup (any job marked running/queued whose
# subprocess died with a previous uvicorn process)
from webapp.webapp import jobs_runner
jobs_runner.cleanup_stale_jobs()

# Mount routers
app.include_router(routes_coverage.router)
app.include_router(routes_leads.router)
app.include_router(routes_review.router)
app.include_router(routes_outreach_sms.router)
app.include_router(routes_saved_texts.router)
app.include_router(routes_in_progress.router)
app.include_router(routes_click_log.router)
app.include_router(routes_site_generator.router)
app.include_router(routes_actions.router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    from src import anthropic_usage, regions
    from webapp.webapp import dashboard
    stage_counts = dashboard.compute_stage_counts()
    usage_summary = anthropic_usage.get_monthly_usage_summary()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "page_title": "Home",
            "regions_list": regions.list_region_names(),
            "stage_counts": stage_counts,
            "recommendations": dashboard.compute_recommendations(stage_counts),
            "anthropic_usage": usage_summary,
            "pipeline_alert": dashboard.compute_pipeline_alert(stage_counts),
            "running_jobs": dashboard.get_running_jobs(),
            "last_job": dashboard.get_last_finished_job(),
        },
    )
