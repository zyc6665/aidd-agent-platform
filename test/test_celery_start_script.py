from pathlib import Path


def test_celery_start_script_matches_compose_flower_endpoint():
    script = Path("scripts/start-celery.sh").read_text(encoding="utf-8")
    compose = Path("deploy/compose/docker-compose.dev.yml").read_text(encoding="utf-8")

    assert "http://localhost:9555" in script
    assert '"9555:9555"' in compose


def test_active_celery_deployment_files_use_the_real_app_module():
    active_files = (
        "scripts/start-celery.sh",
        "deploy/compose/docker-compose.dev.yml",
    )

    for file_name in active_files:
        source = Path(file_name).read_text(encoding="utf-8")
        assert "app.celery_app.celery_app" not in source
        assert "apps/api/app/celery_app" not in source
        assert "from app.celery_app" not in source
        assert "app.worker.celery_app" in source
