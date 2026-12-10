from pathlib import Path


def test_backend_requirements_do_not_declare_unused_langgraph():
    """langgraph 在全仓无任何 import，移除后不得再回到生产依赖清单。"""
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")

    assert "langgraph" not in requirements


def test_backend_declares_secret_dependencies():
    """secret_crypto.py 依赖 cryptography，移除依赖时必须保留它。"""
    requirements = Path("apps/api/requirements.txt").read_text(encoding="utf-8")

    assert "cryptography" in requirements