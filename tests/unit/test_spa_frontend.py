"""SPA 静态托管回退（M4）：前端路由刷新不能 404，缺失资源不能被回退成页面。"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import SpaStaticFiles


def _client(dist: Path) -> TestClient:
    app = FastAPI()
    app.mount("/", SpaStaticFiles(directory=dist, html=True), name="frontend")
    return TestClient(app)


def test_unknown_extensionless_path_falls_back_to_index(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>app</html>", encoding="utf-8")
    client = _client(tmp_path)
    response = client.get("/library")
    assert response.status_code == 200
    assert "app" in response.text
    # 深链接同理
    deep = client.get("/read/doc_123")
    assert deep.status_code == 200


def test_assets_are_served_and_missing_assets_stay_404(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>app</html>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    client = _client(tmp_path)

    assert client.get("/assets/app.js").status_code == 200
    # 有扩展名但不存在：不能回退成 index.html，否则前端会拿 HTML 当 JS 执行
    assert client.get("/assets/missing.js").status_code == 404


def test_api_paths_never_fall_back_to_index(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html>app</html>", encoding="utf-8")
    client = _client(tmp_path)
    # 未匹配的 API 路径必须保持 404，由应用层返回 JSON 错误信封
    assert client.get("/api/v1/nope").status_code == 404
    assert client.get("/api/nope").status_code == 404
